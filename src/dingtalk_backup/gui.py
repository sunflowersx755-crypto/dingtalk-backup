"""Local reader and incremental sync controls. Tk is optional."""
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from queue import Queue
from uuid import uuid4

from . import db
from .config import load_config
from .normalizer import SHANGHAI

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TITLE = "钉钉归档 · 总控面板"


class _ProbeSocket(socket.socket):
    def limit(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.settimeout(remaining)

    def recv_into(self, *args):
        # HTTPResponse buffers headers and body, potentially making many reads per call.
        self.limit()
        return super().recv_into(*args)


@dataclass(frozen=True)
class ReaderState:
    status: str
    pid: int = 0
    managed: bool = False
    launch_id: str | None = None


def _stop_tree(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run([Path(os.environ["SystemRoot"]) / "System32/taskkill.exe",
                        "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                       creationflags=NO_WINDOW, timeout=8)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait(timeout=5)


class ControlCenterController:
    def __init__(self, config):
        self.config = config
        self.host = "::1" if config.host == "::1" else "127.0.0.1"
        self.family = socket.AF_INET6 if self.host == "::1" else socket.AF_INET
        self.endpoint = f"{'[::1]' if self.host == '::1' else self.host}:{config.port}"
        self.events = Queue()
        self.server = self.launch_id = self.task = None
        self.task_lock = threading.Lock()

    def log(self, text):
        self.events.put(("log", f"{time.strftime('%H:%M:%S')}  {text}"))

    def _port_free(self):
        try:
            with socket.socket(self.family) as check:
                if os.name == "nt":
                    check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                check.bind((self.host, self.config.port))
        except OSError:
            return False
        return True

    def probe(self):
        deadline = time.monotonic() + 1.2
        # Do not compete with our child for the port during startup.
        alive = self.server is not None and self.server.poll() is None
        if not alive and self._port_free():
            return ReaderState("stopped")
        conn = http.client.HTTPConnection(self.host, self.config.port)
        try:
            conn.sock = sock = _ProbeSocket(self.family)
            sock.deadline = deadline
            sock.limit()
            try:
                sock.connect((self.host, self.config.port))
            except (ConnectionRefusedError, TimeoutError):
                if alive:
                    return ReaderState("starting", self.server.pid)
                raise
            sock.limit()
            conn.request("GET", "/api/health", headers={"Connection": "close"})
            with conn.getresponse() as response:
                data = json.loads(response.read(4096))
                launch_id = response.getheader("X-DDB-Launch-Id")
            if (response.status == 200 and isinstance(data, dict) and data.get("ok") is True
                    and data.get("service") == "dingtalk_backup"
                    and data.get("archive_id") == self.config.archive_id
                    and type(data.get("pid")) is int and 0 < data["pid"] <= 0xffffffff):
                managed = (alive and self.server.poll() is None and self.launch_id is not None
                           and launch_id == self.launch_id)
                return ReaderState("running", data["pid"], managed, launch_id)
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        return ReaderState("conflict")

    def _spawn(self, *args):
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        env.pop("DDB_PANEL_LAUNCH_ID", None)
        serving = args[0] == "serve"
        if serving:
            env["DDB_PANEL_LAUNCH_ID"] = self.launch_id
        elif args[0] == "sync":
            args = ("--dws-bin", self.config.dws_bin, *args)
        return subprocess.Popen(
            [sys.executable, "-u", "-m", "dingtalk_backup.cli", "--root", str(self.config.root), *args],
            cwd=self.config.root, env=env, stdin=subprocess.PIPE if serving else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", creationflags=NO_WINDOW, start_new_session=os.name != "nt")

    def _output(self, proc):
        with proc.stdout as lines:
            for line in lines:
                self.log(line.rstrip())
        # Detach closes the output pipe early. Reap the child when it eventually exits.
        return proc.wait()

    def start_server(self):
        state = self.probe()
        if state.status == "running":
            return state
        if state.status != "stopped":
            raise RuntimeError("端口冲突或阅读器正在启动，已取消启动。")
        if not self.config.db_path.is_file():
            raise RuntimeError("归档尚未初始化，请先运行 ddb init。")
        self.launch_id = uuid4().hex
        self.server = proc = self._spawn("serve", "--host", self.config.host,
                                         "--port", str(self.config.port))
        threading.Thread(target=self._output, args=(proc,), daemon=True).start()
        self.events.put(("state", ReaderState("starting", proc.pid)))
        try:
            deadline = time.monotonic() + 15
            while proc.poll() is None and time.monotonic() < deadline:
                state = self.probe()
                if state.managed:
                    return state
                time.sleep(0.1)
            raise RuntimeError("阅读器启动失败，请查看日志。")
        except Exception:
            self._release("stop")
            raise

    def open_reader(self):
        self.start_server()
        if not webbrowser.open("http://" + self.endpoint):
            self.log("请在浏览器中打开 http://" + self.endpoint)

    def _release(self, command):
        proc = self.server
        try:
            if not proc.stdin.closed:
                with proc.stdin:
                    if proc.poll() is None:
                        proc.stdin.write(command + "\n")
                        proc.stdin.flush()
            if command == "stop":
                proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            _stop_tree(proc)
        self.server = self.launch_id = None

    def _stop_external(self, state):
        path = self.config.db_path.with_name(".reader.json")
        try:
            info = json.loads(path.read_text("utf-8"))
            host, port, token = info["control_host"], info["control_port"], info["control_token"]
            if (not state.launch_id or info["launch_id"] != state.launch_id
                    or info["archive_id"] != self.config.archive_id
                    or host not in ("127.0.0.1", "::1") or type(port) is not int
                    or not 0 < port <= 65535 or not re.fullmatch("[0-9a-f]{64}", token)):
                raise ValueError
            with socket.create_connection((host, port), timeout=1) as conn:
                conn.sendall((token + "\n").encode())
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise RuntimeError("无法通过控制器停止此外部进程，请在其原终端按 Ctrl+C") from None
        deadline = time.monotonic() + 5
        while not self._port_free():
            if time.monotonic() >= deadline:
                raise RuntimeError("阅读器未在 5 秒内释放端口，请在其原终端按 Ctrl+C")
            time.sleep(0.05)

    def stop_server(self):
        if self.server is not None:
            self._release("stop")
            return self.probe()
        state = self.probe()
        if state.status == "conflict":
            raise RuntimeError("端口冲突，拒绝停止其他程序。")
        if state.status == "running":
            self._stop_external(state)
            return self.probe()
        return state

    def start_sync(self):
        with self.task_lock:
            if self.task is not None:
                raise RuntimeError("已有同步任务正在运行。")
            self.task = self._spawn("sync")
            threading.Thread(target=self._sync_output, args=(self.task,), daemon=True).start()

    def _sync_output(self, proc):
        code = self._output(proc)
        with self.task_lock:
            if self.task is proc:
                self.task = None
                self.log("同步完成" if code == 0 else f"同步失败（退出码 {code}）")
                self.events.put(("synced", None))

    def cancel_task(self):
        with self.task_lock:
            if self.task is not None:
                _stop_tree(self.task)
                self.task = None
                self.log("已停止同步")

    def shutdown(self, stop_on_close=True):
        errors = []
        try:
            self.cancel_task()
        except Exception as exc:
            errors.append(f"取消同步失败：{exc}")
        try:
            if self.server is not None:
                self._release("stop" if stop_on_close else "detach")
        except Exception as exc:
            errors.append(f"清理阅读器失败：{exc}")
        if errors:
            raise RuntimeError("\n".join(errors))

    def load_overview(self):
        if self.config.db_path.is_file():
            with db.open_ro(self.config.db_path) as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
                    stats = db.get_stats(conn)
                    stats["latest"] = conn.execute(
                        "SELECT max(value) FROM sync_watermarks WHERE key IN "
                        "('cross_scan','recent_scan','conv_scan')").fetchone()[0]
                    return stats
        return dict(conversations=0, messages=0, sync_gaps=0, latest=None)


class ControlPanelApp:
    def __init__(self, root, controller):
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText

        self.root, self.controller = root, controller
        self.busy = self.closing = False
        root.title(TITLE)
        frame = ttk.Frame(root, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="本机阅读器", font=("TkDefaultFont", 15, "bold")).pack(anchor="w")
        ttk.Label(frame, text=f"归档目录：{controller.config.root}", wraplength=600).pack(anchor="w")
        self.status = ttk.Label(frame)
        self.status.pack(anchor="w", pady=6)
        self.stats = ttk.Label(frame, text="正在读取归档…")
        self.stats.pack(anchor="w")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=12)
        self.buttons = []
        for title, action in (("启动并打开阅读器", controller.open_reader),
                              ("停止阅读器", controller.stop_server),
                              ("手动增量同步", controller.start_sync), ("刷新状态", None)):
            button = ttk.Button(row, text=title, command=lambda fn=action: self._run(fn))
            button.pack(side="left", padx=(0, 8))
            self.buttons.append(button)
        self.auto_stop = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text="关闭窗口时自动停止阅读器服务",
                        variable=self.auto_stop).pack(anchor="w")
        ttk.Label(frame, text="运行日志").pack(anchor="w", pady=(14, 4))
        self.logs = ScrolledText(frame, width=76, height=13, state="disabled", wrap="word")
        self.logs.pack(fill="both", expand=True)
        root.protocol("WM_DELETE_WINDOW", self._close)
        self._run()
        self._poll()

    def _close(self):
        self.closing = True
        if not self.busy:
            stop = self.auto_stop.get()
            self._run(lambda: self.controller.shutdown(stop))

    def _run(self, action=None):
        c = self.controller
        closing = self.closing
        self.busy = True
        for button in self.buttons:
            button.configure(state="disabled")

        def work():
            ok = True
            try:
                if action:
                    action()
            except Exception as exc:
                ok = False
                c.log(str(exc))
            try:
                if not closing:
                    c.events.put(("state", c.probe()))
                    c.events.put(("stats", c.load_overview()))
            except Exception as exc:
                ok = False
                c.log(str(exc))
            finally:
                c.events.put(("done", (closing, ok)))

        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        c = self.controller
        while not c.events.empty():
            kind, value = c.events.get()
            if kind == "log":
                self.logs.configure(state="normal")
                self.logs.insert("end", value + "\n")
                self.logs.see("end")
                self.logs.configure(state="disabled")
            elif kind == "state":
                label = {"running": "运行中", "stopped": "已停止",
                         "starting": "正在启动", "conflict": "端口冲突"}[value.status]
                pid = f"  PID {value.pid}" if value.pid else ""
                self.status.configure(text=f"{label}{pid}     http://{c.endpoint}")
            elif kind == "stats":
                stamp = value["latest"]
                latest = datetime.fromtimestamp(stamp, SHANGHAI).strftime("%Y-%m-%d %H:%M:%S") if stamp else "暂无"
                self.stats.configure(text=f"会话 {value['conversations']}    消息 {value['messages']}    "
                                          f"最新同步 {latest}    待处理缺口 {value['sync_gaps']}")
            elif kind == "synced" and not self.busy:
                self._run()
            elif kind == "done":
                closing, ok = value
                if closing and ok:
                    self.root.destroy()
                    return
                if closing:
                    self.closing = False
                self.busy = False
                if self.closing:
                    self._close()
                else:
                    sync = c.cancel_task if c.task else c.start_sync
                    self.buttons[2].configure(text="停止同步" if c.task else "手动增量同步",
                                              command=lambda: self._run(sync))
                    for button in self.buttons:
                        button.configure(state="normal")
        self.root.after(100, self._poll)


def main(config=None):
    try:
        config = config or load_config()
        if os.name == "nt":
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except (AttributeError, OSError):
                pass
        import tkinter as tk
        root = tk.Tk()
        ControlPanelApp(root, ControlCenterController(config))
        root.mainloop()
        return 0
    except Exception as exc:
        msg = ("当前 Python 缺少图形界面依赖，请检查 tkinter。" if isinstance(exc, ImportError)
               else "总控面板启动失败，请检查归档配置和图形界面环境。")
        if sys.stderr is not None:
            print(msg, file=sys.stderr)
        if os.name == "nt" and (sys.stderr is None or
                               Path(sys.executable).name.lower() in ("pythonw.exe", "ddb-gui.exe")):
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, TITLE, 0x10)
        return 1
