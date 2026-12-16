import ctypes
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

from dingtalk_backup import db, gui
from dingtalk_backup.config import Config


@pytest.fixture
def panel(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = Config(root=tmp_path, port=sock.getsockname()[1])
    config.db_path.parent.mkdir()
    with db.open_rw(config.db_path) as conn:
        db.init_schema(conn, config)
    controller = gui.ControlCenterController(config)
    try:
        yield controller
    finally:
        controller.shutdown()


def test_overview(tmp_path, panel):
    empty = gui.ControlCenterController(Config(root=tmp_path / "empty"))
    assert empty.load_overview()["messages"] == 0
    assert not empty.config.db_path.exists()
    empty.config.db_path.parent.mkdir(parents=True)
    empty.config.db_path.touch()
    assert empty.load_overview()["latest"] is None
    with db.open_rw(panel.config.db_path) as conn:
        db.remember(conn, "c")
        conn.execute("INSERT INTO sync_watermarks VALUES ('cross_scan',10), ('conv_scan',20)")
        conn.execute("INSERT INTO sync_gaps(scope) VALUES ('cross')")
    stats = panel.load_overview()
    assert (stats["conversations"], stats["messages"], stats["latest"], stats["sync_gaps"]) == (1, 0, 20, 1)


def test_managed_reader(panel, monkeypatch):
    assert panel.probe().status == "stopped"
    state = panel.start_server()
    proc = panel.server
    assert state.status == "running" and state.managed
    conn = http.client.HTTPConnection(panel.endpoint, timeout=3)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        assert response.getheader("X-DDB-Launch-Id") == panel.launch_id
        assert json.load(response) == dict(ok=True, status="ok", service="dingtalk_backup",
                                           archive_id=panel.config.archive_id, pid=state.pid)
    finally:
        conn.close()
    other = gui.ControlCenterController(panel.config)
    assert other.probe() == gui.ReaderState("running", state.pid, launch_id=panel.launch_id)
    browser = Mock(return_value=True)
    monkeypatch.setattr(gui.webbrowser, "open", browser)
    panel.open_reader()
    browser.assert_called_once_with("http://" + panel.endpoint)
    assert panel.server is proc
    assert panel.stop_server().status == "stopped"
    assert proc.returncode == 0


def test_detach(panel):
    state = panel.start_server()
    path = panel.config.db_path.with_name(".reader.json")
    info = json.loads(path.read_text("utf-8"))
    assert info["pid"] == state.pid
    assert info["launch_id"] == state.launch_id
    assert info["archive_id"] == panel.config.archive_id
    assert info["control_host"] == "127.0.0.1"
    assert len(bytes.fromhex(info["control_token"])) == 32
    if os.name == "posix":
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600
    with socket.create_connection((info["control_host"], info["control_port"]), timeout=2) as sock:
        sock.sendall(b"wrong\n")
        assert sock.recv(1) == b""
    panel.shutdown(stop_on_close=False)
    assert panel.server is None
    other = gui.ControlCenterController(panel.config)
    assert other.probe() == gui.ReaderState("running", state.pid, launch_id=state.launch_id)
    assert other.stop_server().status == "stopped"
    deadline = time.monotonic() + 3
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not path.exists()


def test_stop_unhealthy_child_preserves_new_credentials(panel):
    panel.start_server()
    proc = panel.server
    path = panel.config.db_path.with_name(".reader.json")
    path.write_text('{"launch_id":"new"}', encoding="utf-8")
    panel.config.db_path.rename(panel.config.db_path.with_suffix(".moved"))
    assert panel.probe().status == "conflict"
    assert panel.stop_server().status == "stopped"
    assert proc.returncode == 0
    assert json.loads(path.read_text("utf-8")) == {"launch_id": "new"}


def test_parent_pipe_eof_stops_reader(panel):
    panel.start_server()
    panel.server.stdin.close()
    assert panel.server.wait(timeout=6) == 0
    assert panel.probe().status == "stopped"


def test_silent_port_conflict(panel):
    with socket.socket() as sock:
        sock.bind((panel.host, panel.config.port))
        assert panel.probe().status == "conflict"
        with pytest.raises(RuntimeError, match="冲突"):
            panel.start_server()
        with pytest.raises(RuntimeError, match="冲突"):
            panel.stop_server()
        sock.listen()


def test_untrusted_health_cannot_target_other_process(panel):
    data = dict(ok=True, service="dingtalk_backup", archive_id=panel.config.archive_id)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response_only(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with HTTPServer((panel.host, panel.config.port), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 creationflags=gui.NO_WINDOW)
        try:
            for pid in (True, -1, 0, 2**32, "123"):
                data["pid"] = pid
                assert panel.probe().status == "conflict"
            data["pid"] = child.pid
            for key in ("service", "archive_id"):
                data[key], old = "other", data[key]
                with pytest.raises(RuntimeError, match="冲突"):
                    panel.start_server()
                data[key] = old
            with pytest.raises(RuntimeError, match="Ctrl"):
                panel.stop_server()
            assert child.poll() is None
        finally:
            child.kill()
            child.wait(timeout=5)
            server.shutdown()
            thread.join()


def test_fake_http_owner_survives(panel):
    script = """
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response_only(200)
        self.send_header("X-DDB-Launch-Id", "fake")
        self.end_headers()
        self.wfile.write(json.dumps(dict(ok=True, service="dingtalk_backup",
                              archive_id=sys.argv[2], pid=os.getpid())).encode())
server = HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler)
print(os.getpid())
server.serve_forever()
"""
    with subprocess.Popen([sys.executable, "-u", "-c", script, str(panel.config.port),
                           panel.config.archive_id], stdout=subprocess.PIPE,
                          creationflags=gui.NO_WINDOW) as child:
        try:
            # Windows venv launchers can have a different PID from their interpreter.
            pid = int(child.stdout.readline())
            state = gui.ReaderState("running", pid, launch_id="fake")
            assert panel.probe() == state
            with pytest.raises(RuntimeError, match="无法通过控制器停止此外部进程"):
                panel.stop_server()
            assert child.poll() is None
            assert panel.probe() == state
        finally:
            child.terminate()


def test_external_requires_matching_local_credentials(panel, monkeypatch):
    state = gui.ReaderState("running", 123, launch_id="abc")
    path = panel.config.db_path.with_name(".reader.json")
    info = dict(archive_id=panel.config.archive_id, launch_id="abc", control_host=panel.host,
                control_port=12345, control_token="0" * 64)
    connect = Mock()
    monkeypatch.setattr(socket, "create_connection", connect)
    for changes in ({"launch_id": "ABC"}, {"archive_id": "wrong"}, {"control_host": "example.org"},
                    {"control_token": "bad\n"}, {"control_port": True}):
        path.write_text(json.dumps(info | changes), encoding="utf-8")
        with pytest.raises(RuntimeError, match="Ctrl"):
            panel._stop_external(state)
    connect.assert_not_called()


@pytest.mark.parametrize("prefix", [b"HTTP/1.1 200 OK\r\nX-Slow: ",
                                    b"HTTP/1.1 200 OK\r\nContent-Length: 32\r\n\r\n"])
def test_probe_deadline(panel, prefix):
    with socket.create_server((panel.host, panel.config.port)) as server:
        def drip():
            conn, _ = server.accept()
            with conn:
                try:
                    conn.recv(4096)
                    conn.sendall(prefix)
                    for _ in range(32):
                        conn.sendall(b"x")
                        time.sleep(0.1)
                except OSError:
                    pass

        thread = threading.Thread(target=drip, daemon=True)
        thread.start()
        start = time.monotonic()
        assert panel.probe().status == "conflict"
        duration = time.monotonic() - start
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert 1 <= duration < 2


def test_sync_output_exclusion_and_cancel(panel, monkeypatch):
    popen = subprocess.Popen
    dws_bin = str(panel.config.root / "中文 路径" / "dws.cmd")
    monkeypatch.setenv("DDB_DWS_BIN", "wrong")
    monkeypatch.setenv("DDB_ROOT", "wrong")
    panel.config = gui.load_config(panel.config.root, dws_bin=dws_bin, port=panel.config.port)

    def fake_sync(args, **kwargs):
        assert args == [sys.executable, "-u", "-m", "dingtalk_backup.cli",
                        "--root", str(panel.config.root), "--dws-bin", dws_bin, "sync"]
        assert kwargs["cwd"] == panel.config.root
        assert "DDB_PANEL_LAUNCH_ID" not in kwargs["env"]
        return popen([sys.executable, "-u", "-c",
                      "import time; print('同步中'); time.sleep(60)"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_sync)
    panel.start_sync()
    proc = panel.task
    kind, line = panel.events.get(timeout=5)
    assert kind == "log" and "同步中" in line
    with pytest.raises(RuntimeError, match="已有同步任务"):
        panel.start_sync()
    monkeypatch.undo()
    panel.cancel_task()
    assert proc.poll() is not None and panel.task is None


@pytest.mark.parametrize("stop,command", [(True, "stop"), (False, "detach")])
def test_shutdown_collects_failures(panel, monkeypatch, stop, command):
    monkeypatch.setattr(panel, "server", Mock())
    monkeypatch.setattr(panel, "cancel_task", Mock(side_effect=subprocess.TimeoutExpired("sync", 5)))
    release = Mock(side_effect=OSError("reader"))
    monkeypatch.setattr(panel, "_release", release)
    with pytest.raises(RuntimeError) as caught:
        panel.shutdown(stop)
    release.assert_called_once_with(command)
    assert "sync" in str(caught.value) and "reader" in str(caught.value)


def test_close_failure_keeps_window_for_retry(panel, monkeypatch):
    tk, root = Mock(), Mock()
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    monkeypatch.setitem(sys.modules, "tkinter.scrolledtext", Mock())
    monkeypatch.setattr(gui, "threading", Mock())
    gui.threading.Thread.side_effect = lambda target, daemon: Mock(start=target)
    app = gui.ControlPanelApp(root, panel)
    assert any(str(panel.config.root) in call.kwargs.get("text", "")
               for call in tk.ttk.Label.call_args_list)
    monkeypatch.setattr(panel, "cancel_task", Mock(side_effect=[TimeoutError("超时"), None]))
    app._close()
    app._poll()
    root.destroy.assert_not_called()
    assert not app.closing and not app.busy
    assert "超时" in app.logs.insert.call_args.args[1]
    for button in app.buttons:
        button.configure.assert_called_with(state="normal")
    app._close()
    app._poll()
    root.destroy.assert_called_once_with()


@pytest.mark.parametrize("executable", ["python.exe", "pythonw.exe", "ddb-gui.exe"])
def test_windows_init_error_dialog(monkeypatch, executable):
    windll = Mock()
    monkeypatch.setattr(ctypes, "windll", windll, raising=False)
    monkeypatch.setattr(gui, "os", Mock())
    gui.os.name = "nt"
    monkeypatch.setattr(gui, "load_config", Mock(side_effect=ValueError("sensitive")))
    stderr = None if executable == "python.exe" else io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(sys, "executable", executable)
    assert gui.main() == 1
    dialog = windll.user32.MessageBoxW
    msg = dialog.call_args.args[1]
    dialog.assert_called_once_with(0, msg, "钉钉归档 · 总控面板", 0x10)
    assert "配置" in msg and "sensitive" not in msg
    if stderr is not None:
        assert stderr.getvalue().strip() == msg


def test_panel_launcher():
    raw = (Path(__file__).resolve().parents[1] / "总控面板.cmd").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    assert "\n" not in text.replace("\r\n", "") and "\r" not in text.replace("\r\n", "")
    assert 'setlocal\r\nset "DDB_ROOT=%~dp0"\r\n' in text
