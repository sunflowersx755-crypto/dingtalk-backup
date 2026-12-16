import argparse
import json
import os
import secrets
import socket
import sqlite3
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path

from .config import load_config
from .db import get_stats, open_ro, search_messages, upgrade_if_needed
from .sync import run_init, run_sync


def serve_managed(app, config):
    import uvicorn

    host = "::1" if config.host == "::1" else "127.0.0.1"
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=config.port,
                                           access_log=False, proxy_headers=False))
    launch_id = os.environ["DDB_PANEL_LAUNCH_ID"]
    token = secrets.token_hex(32)
    path = config.db_path.with_name(".reader.json")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        path.parent.chmod(0o700)

    def listen():
        try:
            # A socket stop can exit while this thread is still waiting on stdin.
            if sys.stdin.buffer.raw.readline(32).rstrip(b"\r\n") == b"detach":
                with open(os.devnull, "wb") as sink:
                    for stream in (sys.stdout, sys.stderr):
                        os.dup2(sink.fileno(), stream.fileno())
                return
        except OSError:
            pass
        server.should_exit = True

    def control():
        while not server.should_exit:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn, suppress(OSError):
                conn.settimeout(0.5)
                with conn.makefile("rb") as stream:
                    line = stream.readline(65)
                if line.endswith(b"\n") and secrets.compare_digest(line[:-1], token.encode()):
                    server.should_exit = True

    # Claim the HTTP port before replacing a running reader's credentials.
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    with socket.create_server((host, config.port), family=family) as web, \
            socket.create_server((host, 0), family=family) as listener:
        info = dict(archive_id=config.archive_id, launch_id=launch_id, control_host=host,
                    control_port=listener.getsockname()[1], control_token=token, pid=os.getpid())
        temp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
        try:
            with temp:
                if os.name == "posix":
                    os.chmod(temp.name, 0o600)
                json.dump(info, temp)
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        try:
            threading.Thread(target=control, daemon=True).start()
            threading.Thread(target=listen, daemon=True).start()
            server.run(sockets=[web])
        finally:
            with suppress(OSError, ValueError, AttributeError, RecursionError):
                if json.loads(path.read_text("utf-8")).get("launch_id") == launch_id:
                    path.unlink()


def main():
    parser = argparse.ArgumentParser(prog="ddb", description="个人钉钉聊天记录本地归档")
    parser.add_argument("--root", help="归档项目目录，默认当前目录")
    parser.add_argument("--dws-bin", help="dws 可执行文件")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="绑定已登录的账号")
    init.add_argument("--profile")
    init.add_argument("--self-name")
    init.add_argument("--self-sender-id", action="append", default=[])
    sync = commands.add_parser("sync", help="同步消息，不指定范围时增量续传")
    group = sync.add_mutually_exclusive_group()
    group.add_argument("--days", type=int, help="最近 N 天，建议先试 7 天")
    group.add_argument("--since", help="YYYY-MM-DD 或 ISO 时间")
    group.add_argument("--full", action="store_true", help="从 2015 年起回填")
    sync.add_argument("--end", help="截止时间，默认当前时间")
    sync.add_argument("--reconcile-limit", type=int, help="对账会话数，全量默认不限，其他默认 50")
    sync.add_argument("--cross-only", action="store_true", help="跳过会话对账")
    search = commands.add_parser("search", help="搜索正文、引用、转发、文件名或发送者")
    search.add_argument("query")
    search.add_argument("--cid")
    search.add_argument("--limit", type=int, default=30)
    media = commands.add_parser("media", help="按需拉取附件到本地")
    selection = media.add_mutually_exclusive_group()
    selection.add_argument("--attachment-id", type=int)
    selection.add_argument("--cid")
    selection.add_argument("--days", type=int)
    media.add_argument("--limit", type=int, default=50)
    media.add_argument("--include-stickers", action="store_true")
    commands.add_parser("stats", help="显示归档统计")
    commands.add_parser("gui", help="打开桌面控制面板")
    serve = commands.add_parser("serve", help="打开本机阅读器")
    serve.add_argument("--host", choices=["127.0.0.1", "localhost", "::1"])
    serve.add_argument("--port", type=int)
    args = parser.parse_args()
    try:
        config = load_config(args.root, dws_bin=args.dws_bin, host=getattr(args, "host", None),
                             port=getattr(args, "port", None))
        if args.command == "init":
            run_init(config, profile=args.profile, self_name=args.self_name, self_sender_ids=args.self_sender_id)
            print("绑定完成。建议运行 ddb sync --days 7")
        elif args.command == "sync":
            run_sync(config, days=args.days, since=args.since, full=args.full, end=args.end,
                     reconcile_limit=args.reconcile_limit, cross_only=args.cross_only,
                     progress=lambda line: print(line, file=sys.stderr, flush=True))
        elif args.command == "media":
            from .media import run_media
            report = run_media(config, attachment_id=args.attachment_id, cid=args.cid, days=args.days,
                               limit=args.limit, include_stickers=args.include_stickers)
            print(json.dumps(report["counts"], ensure_ascii=False))
        elif args.command == "gui":
            from . import gui
            return gui.main(config)
        elif not config.db_path.is_file():
            raise ValueError("请先运行 ddb init")
        elif args.command == "serve":
            import uvicorn
            from .web.app import create_app
            app = create_app(config)
            if "DDB_PANEL_LAUNCH_ID" in os.environ:
                serve_managed(app, config)
            else:
                host = "::1" if config.host == "::1" else "127.0.0.1"
                uvicorn.run(app, host=host, port=config.port, access_log=False, proxy_headers=False)
        else:
            if args.command == "search":
                upgrade_if_needed(config.db_path, config.bound_profile)
            with open_ro(config.db_path) as conn:
                if args.command == "stats":
                    print(json.dumps(get_stats(conn), ensure_ascii=False, indent=2))
                else:
                    rows = search_messages(conn, args.query, cid=args.cid, limit=args.limit)
                    for item in rows:
                        hits = item["highlights"]
                        snippet = hits[0]["fragments"][0]["text"] if hits else item["clean_text"]
                        line = f"{item['tm']}  {item['title']}  {item['sender_name']}  {snippet}"
                        print("".join(c if c.isprintable() else " " for c in line))
                    print(f"返回 {len(rows)} 条")
    except (OSError, RuntimeError, ValueError, sqlite3.Error, OverflowError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
