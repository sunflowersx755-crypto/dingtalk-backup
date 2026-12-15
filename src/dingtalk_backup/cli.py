import argparse
import json
import sqlite3
import sys

from .config import load_config
from .db import get_stats, open_ro, search_messages
from .sync import run_init, run_sync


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
    commands.add_parser("stats", help="显示归档统计")
    serve = commands.add_parser("serve", help="打开本机只读服务")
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
        elif not config.db_path.is_file():
            raise ValueError("请先运行 ddb init")
        elif args.command == "serve":
            import uvicorn
            from .web.app import create_app
            host = "::1" if config.host == "::1" else "127.0.0.1"
            uvicorn.run(create_app(config), host=host, port=config.port, access_log=False, proxy_headers=False)
        else:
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
