import os
import re
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import db

STATIC = Path(__file__).with_name("static")
HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?", re.I)
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "connect-src 'self'; img-src 'self'; base-uri 'none'; "
                               "frame-ancestors 'none'; form-action 'none'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def create_app(config):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def protect(request, call_next):
        hosts = request.headers.getlist("host")
        match = HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
        if not match or (match[1] and not 0 < int(match[1]) <= 65535):
            response = Response(status_code=421)
        elif request.method not in ("GET", "HEAD"):
            response = Response(status_code=405, headers={"Allow": "GET, HEAD"})
        else:
            try:
                response = await call_next(request)
            except sqlite3.Error:
                response = Response(status_code=503)
        response.headers.update(HEADERS)
        return response

    def read(path):
        return app.api_route(path, methods=["GET", "HEAD"])

    @read("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC))

    @read("/api/health")
    def health(response: Response):
        if "DDB_PANEL_LAUNCH_ID" in os.environ:
            response.headers["X-DDB-Launch-Id"] = os.environ["DDB_PANEL_LAUNCH_ID"]
        return {"ok": config.db_path.is_file(), "service": "dingtalk_backup",
                "pid": os.getpid(), "archive_id": config.archive_id}

    @read("/api/status")
    def status():
        with db.open_ro(config.db_path) as conn:
            return db.get_stats(conn)

    @read("/api/contacts")
    def contacts():
        with db.open_ro(config.db_path) as conn:
            return {"items": [dict(r) for r in conn.execute(
                "SELECT display_name,is_self FROM contacts ORDER BY display_name")]}

    @read("/api/conversations")
    def conversations(q: str = Query("", max_length=256)):
        with db.open_ro(config.db_path) as conn:
            rows = conn.execute("""SELECT c.cid,c.title,c.kind,c.sync_note,m.tm,substr(m.clean_text,1,90) preview
                FROM conversations c LEFT JOIN messages m ON m.id=(
                    SELECT id FROM messages WHERE cid=c.cid ORDER BY ts_ms DESC,id DESC LIMIT 1)
                WHERE instr(lower(c.title),lower(?)) OR instr(lower(c.cid),lower(?))
                ORDER BY m.ts_ms DESC,c.cid""", (q, q))
            return {"items": [dict(row) for row in rows]}

    @read("/api/conversation/days")
    def days(cid: str):
        with db.open_ro(config.db_path) as conn:
            return {"days": [row[0] for row in conn.execute(
                "SELECT DISTINCT day FROM messages WHERE cid=? ORDER BY day", (cid,))]}

    @read("/api/search")
    def search(q: str = Query(max_length=256), cid: str | None = None,
               limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, lt=2**63)):
        with db.open_ro(config.db_path) as conn:
            return {"items": db.search_messages(conn, q, cid=cid, limit=limit, offset=offset)}

    @read("/api/messages")
    def messages(cid: str, before: int | None = None, after: int | None = None,
                 around: int | None = None, day: str | None = None, limit: int = Query(50, ge=1, le=200)):
        if sum(x is not None for x in (before, after, around, day)) > 1:
            raise HTTPException(400, "只能指定一种定位方式")
        with db.open_ro(config.db_path) as conn:
            anchor = next((x for x in (before, after, around) if x is not None), None)
            point = None
            if anchor is not None:
                if not 0 < anchor < 2**63:
                    raise HTTPException(400, "无效位置")
                point = conn.execute("SELECT ts_ms,id FROM messages WHERE cid=? AND id=?", (cid, anchor)).fetchone()
                if not point:
                    raise HTTPException(404, "找不到消息")

            def page(op, size):
                backwards = op in ("", "<")
                direction = "DESC" if backwards else "ASC"
                condition, params = "", []
                if point:
                    condition, params = f" AND (m.ts_ms,m.id) {op} (?,?)", list(point)
                elif day:
                    condition, params = " AND m.day>=?", [day]
                rows = conn.execute(f"""SELECT {db.PUBLIC} FROM messages m JOIN conversations c ON c.cid=m.cid
                    WHERE m.cid=? {condition} ORDER BY m.ts_ms {direction},m.id {direction} LIMIT ?""",
                                    (cid, *params, size)).fetchall()
                return rows[::-1] if backwards else rows

            if around is not None:
                rows = page("<", limit // 2) + page(">=", limit - limit // 2)
            else:
                rows = page("<" if before else ">" if after or day else "", limit)
            return {"items": [db.present(conn, row) for row in rows]}

    return app
