"""Loopback-only reader. Archive identifiers are opaque query/body values."""
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from threading import Lock
from typing import Literal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from .. import db, media
from ..dws_client import DwsError
from ..lock import SyncLockError
from ..normalizer import SHANGHAI, build_fts_query, clean, extract_highlights, normalize_reactions

STATIC = Path(__file__).with_name("static")
HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::([1-9][0-9]{0,4}))?", re.ASCII | re.I)
CSP = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; base-uri 'none'"
SAFE_INLINE_MIMES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
CONVERSATION = """cid,kind,title,alias,coalesce(nullif(alias,''),nullif(title,''),cid) AS display_title,
                  is_pinned,is_noisy,first_time,last_time,last_preview,message_count,date_count,
                  my_message_count,last_checked,last_checked/1000000 AS last_checked_ts_ms,sync_note"""
MESSAGE_FIELDS = "id cid mid tm ts_ms day sender_id sender_name is_self msg_type clean_text".split()
ATTACHMENT_FIELDS = "id resource_type media_kind file_name status detected_mime size_bytes error_msg".split()


class ConversationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cid: str
    alias: str | None = None
    is_pinned: bool | None = None
    is_noisy: bool | None = None


def conversation(conn, cid):
    row = conn.execute(f"SELECT {CONVERSATION} FROM conversations WHERE cid=?", (cid,)).fetchone()
    if row is None:
        raise HTTPException(404, "会话不存在")
    return dict(row)


def attachment(row):
    data = {k: row[k] for k in ATTACHMENT_FIELDS}
    data["can_inline"] = row["status"] == "downloaded" and row["detected_mime"] in SAFE_INLINE_MIMES
    return data


def find_attachment(conn, aid):
    row = conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
    if row is None:
        raise HTTPException(404, "附件不存在")
    return row


def rich_message(value):
    obj = value if isinstance(value, dict) else {}
    sender = obj.get("sender")
    if isinstance(sender, dict):
        sender = sender.get("name") or sender.get("nick")
    return {"sender": str(sender or obj.get("senderName") or ""),
            "tm": str(obj.get("tm") or obj.get("time") or obj.get("createTime") or ""),
            "mid": str(obj.get("mid") or obj.get("openMessageId") or obj.get("messageId") or ""),
            "text": clean(value)}


def serialize(conn, rows):
    if not rows:
        return []
    # Join each batch by stable row ID, including search results spanning multiple conversations.
    marks = ",".join("?" for _ in rows)
    files = defaultdict(list)
    for row in conn.execute(f"""SELECT m.id AS message_id,a.* FROM messages m JOIN attachments a
            ON a.cid=m.cid AND a.mid=m.mid WHERE m.id IN ({marks}) ORDER BY a.id""", [r["id"] for r in rows]):
        files[row["message_id"]].append(attachment(row))
    result = []
    for row in rows:
        raw = json.loads(row["raw_json"])
        quoted = raw.get("quotedMessage") or row["quote_text"]
        forwards = raw.get("forwardMessages") or raw.get("forwarded") or row["forward_text"] or []
        if isinstance(forwards, dict):
            forwards = forwards.get("messages") or [forwards]
        items = [rich_message(f) for f in (forwards if isinstance(forwards, list) else [forwards])]
        msg = {k: row[k] for k in MESSAGE_FIELDS}
        msg.update(quote=rich_message(quoted) if quoted else None,
                   forwards=[{k: v for k, v in f.items() if k != "mid"} for f in items],
                   reactions=normalize_reactions(json.loads(row["reactions_json"] or "[]")),
                   attachments=files[row["id"]])
        result.append(msg)
    return result


def check_day(day):
    if day is not None:
        try:
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "日期须为 YYYY-MM-DD")


def message_page(conn, cid, before, after, mid, day, limit, only_self, has_media):
    conversation(conn, cid)
    for pair in (before, after):
        if (pair[0] is None) != (pair[1] is None):
            raise HTTPException(422, "时间戳与行号必须同时提供")
    if sum(x is not None for x in (before[0], after[0], mid, day)) > 1:
        raise HTTPException(422, "分页和定位模式互斥")
    check_day(day)
    where = "cid=?"
    if only_self:
        where += " AND is_self=1"
    if has_media:
        where += " AND has_media=1"
    anchor = None
    bypass = False
    if mid is not None:
        anchor = conn.execute("SELECT * FROM messages WHERE cid=? AND mid=?", (cid, mid)).fetchone()
        if anchor is None:
            raise HTTPException(404, "原消息不在此会话归档中")
        bypass = bool((only_self and not anchor["is_self"]) or (has_media and not anchor["has_media"]))
        if bypass:
            where = "cid=?"
    elif day is not None:
        anchor = conn.execute(f"SELECT * FROM messages WHERE {where} AND day>=? ORDER BY ts_ms,id LIMIT 1",
                              (cid, day)).fetchone()
        if anchor is None:
            anchor = conn.execute(f"SELECT * FROM messages WHERE {where} ORDER BY ts_ms DESC,id DESC LIMIT 1",
                                  (cid,)).fetchone()

    def slice_rows(older, cursor, count, columns="*"):
        comparison, order = ("<", "DESC") if older else (">", "ASC")
        sql = f"SELECT {columns} FROM messages WHERE {where}"
        args = [cid]
        if cursor[0] is not None:
            sql += f" AND (ts_ms,id) {comparison} (?,?)"
            args.extend(cursor)
        return conn.execute(sql + f" ORDER BY ts_ms {order}, id {order} LIMIT ?", [*args, count]).fetchall()

    def key(row):
        return row["ts_ms"], row["id"]

    if anchor:
        older_count = limit // 2 if mid is not None else min(10, limit - 1)
        older = slice_rows(True, key(anchor), older_count)
        rows = older[::-1] + [anchor] + slice_rows(False, key(anchor), limit - len(older) - 1)
    elif after[0] is not None:
        rows = slice_rows(False, after, limit)
    else:
        rows = slice_rows(True, before, limit)[::-1]
    return {"items": serialize(conn, rows), "anchor_id": anchor["id"] if anchor else None,
            "anchor_mid": anchor["mid"] if anchor else None, "filter_bypassed": bypass,
            "has_older": bool(rows and slice_rows(True, key(rows[0]), 1, "1")),
            "has_newer": bool(rows and slice_rows(False, key(rows[-1]), 1, "1"))}


def search_page(conn, q, exact, cid, sender_id, only_self, start_day, end_day, has_media, exclude_noisy,
                offset, limit):
    q = q.strip()
    expression = build_fts_query(q)
    if not q or (not exact and not expression):
        return {"total_returned": 0, "has_more": False, "items": []}
    # Token prefixes miss literal substrings inside words and punctuation-only queries.
    if exact:
        needle = q.casefold()
        conn.create_function("contains_text", 1, lambda value: needle in (value or "").casefold())
        clauses = ["""(contains_text(m.clean_text) OR contains_text(m.quote_text)
            OR contains_text(m.forward_text) OR contains_text(m.sender_name)
            OR (m.has_media AND EXISTS(SELECT 1 FROM attachments a WHERE a.cid=m.cid AND a.mid=m.mid
                      AND contains_text(a.file_name))))"""]
        args = []
    else:
        clauses = ["m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)"]
        args = [expression]
    for condition, value in (("m.cid=?", cid), ("m.sender_id=?", sender_id), ("m.day>=?", start_day),
                             ("m.day<=?", end_day)):
        if value is not None:
            clauses.append(condition)
            args.append(value)
    for condition, enabled in (("m.is_self=1", only_self), ("m.has_media=1", has_media),
                               ("c.is_noisy=0", exclude_noisy)):
        if enabled:
            clauses.append(condition)
    # Sort only row IDs before loading potentially large message payloads.
    sql = f"""WITH page AS (
        SELECT m.id FROM messages m JOIN conversations c ON c.cid=m.cid
        WHERE {" AND ".join(clauses)} ORDER BY m.ts_ms DESC,m.id DESC LIMIT ? OFFSET ?)
        SELECT m.*,coalesce(nullif(c.alias,''),nullif(c.title,''),c.cid) AS display_title
        FROM page JOIN messages m ON m.id=page.id JOIN conversations c ON c.cid=m.cid
        ORDER BY m.ts_ms DESC,m.id DESC"""
    rows = conn.execute(sql, [*args, limit + 1, offset]).fetchall()
    items = serialize(conn, rows[:limit])
    for row, msg in zip(rows, items):
        sources = [("body", row["clean_text"]), ("quote", row["quote_text"]),
                   ("forward", row["forward_text"]), ("sender", row["sender_name"])]
        sources.extend(("file", a["file_name"]) for a in msg["attachments"])
        for location, value in sources:
            value = value or ""
            if exact and needle not in value.casefold():
                continue
            if exact:
                match = re.search(re.escape(q), value, re.I)
                if match:
                    start, end = match.span()
                    left = max(0, start - 60)
                    highlight = dict(location=location, matches=[match.span()], fragments=[
                        dict(start=left, end=min(len(value), end + 60), text=value[left:end + 60],
                             matches=[(start - left, end - left)])])
                    break
            highlight = extract_highlights(value, q, location=location)
            if highlight["matches"] or exact:
                break
        msg.update(display_title=row["display_title"], highlight=highlight)
    return {"items": items, "has_more": len(rows) > limit, "total_returned": len(items)}


def _time(seconds):
    return datetime.fromtimestamp(seconds, SHANGHAI).strftime("%Y-%m-%d %H:%M:%S") if seconds is not None else None


def status_report(conn):
    archive = dict(conn.execute("""SELECT count(*) AS conversation_count,count(CASE WHEN kind='direct' THEN 1 END)
        AS direct_count,count(CASE WHEN kind='group' THEN 1 END) AS group_count,
        coalesce(sum(message_count),0) AS message_count,coalesce(sum(my_message_count),0) AS my_message_count,
        min(first_time) AS first_time,max(last_time) AS last_time FROM conversations""").fetchone())
    archive["bound_profile"] = db.get_meta(conn, "bound_profile")
    watermarks = dict.fromkeys(("cross_scan", "cross_floor", "recent_scan", "conv_scan"))
    for key, value in conn.execute("SELECT key,value FROM sync_watermarks"):
        if key in watermarks:
            watermarks[key] = {"ts_ms": value * 1000, "tm": _time(value)}
    reconciliation = dict(conn.execute("""SELECT count(*) AS total,count(nullif(last_checked,0)) AS checked,
        min(nullif(last_checked,0))/1000000 AS oldest_checked_ts_ms,count(nullif(sync_note,'')) AS note_count
        FROM conversations""").fetchone())
    reconciliation["notes"] = [dict(r) for r in conn.execute("""SELECT cid,title,sync_note FROM conversations
                                  WHERE nullif(sync_note,'') IS NOT NULL ORDER BY cid LIMIT 20""")]
    counts = dict.fromkeys(("downloaded", "pending", "expired", "no_permission", "failed"), 0)
    counts.update(conn.execute("SELECT status,count(*) FROM attachments GROUP BY status"))
    size = conn.execute("""SELECT coalesce(sum(bytes),0) FROM (SELECT max(size_bytes) AS bytes FROM attachments
              WHERE status='downloaded' AND local_path IS NOT NULL GROUP BY local_path)""").fetchone()[0]
    return {"archive": archive, "watermarks": watermarks, "reconciliation": reconciliation,
            "media": {"counts": counts, "downloaded_bytes": size},
            "gaps_and_runs": {"unresolved_count": conn.execute("SELECT count(*) FROM sync_gaps").fetchone()[0],
                              "gaps": [dict(r, window_start=_time(r["target_start"]), window_end=_time(r["target_end"]))
                                       for r in conn.execute("SELECT * FROM sync_gaps ORDER BY run_id DESC LIMIT 20")],
                              "runs": [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY started_at DESC,rowid DESC LIMIT 10")]}}


def create_app(config):
    app = FastAPI(title="钉钉聊天归档", docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.config = config
    archive_id = config.archive_id
    launch_id = os.environ.get("DDB_PANEL_LAUNCH_ID")
    token = secrets.token_urlsafe(32)
    homepage = (STATIC / "index.html").read_text("utf-8").replace("__DDB_TOKEN__", token)

    # Keep /health responsive even when first opening a large pre-upgrade archive.
    upgrade_lock = Lock()
    ready = False

    def ensure_archive():
        nonlocal ready
        if not config.db_path.is_file():
            raise HTTPException(503, "尚未建立归档，请先运行 ddb init")
        with upgrade_lock:
            if not ready:
                try:
                    db.upgrade_if_needed(config.db_path, config.bound_profile)
                except SyncLockError as exc:
                    raise HTTPException(503, "同步任务正在运行，请稍后刷新") from exc
                except ValueError as exc:
                    raise HTTPException(403, str(exc)) from exc
                ready = True

    @contextmanager
    def read():
        ensure_archive()
        with db.open_ro(config.db_path) as conn:
            conn.execute("BEGIN")
            yield conn

    def get(path, **kwargs):
        return app.api_route(path, methods=["GET", "HEAD"], **kwargs)

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        hosts = request.headers.getlist("host")
        match = HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
        path = request.scope["path"]
        method = request.method
        response = None
        if not match or (match[1] and int(match[1]) > 65535):
            response = JSONResponse({"detail": "Host 不属于本机回环地址"}, status_code=421)
        elif method not in {"GET", "HEAD"}:
            if not ((method == "PATCH" and path == "/api/conversation") or
                    (method == "POST" and re.fullmatch(r"/api/attachments/[0-9]+/fetch", path))):
                response = Response(status_code=405, headers={"Allow": "GET, HEAD"})
            else:
                origins = request.headers.getlist("origin")
                tokens = request.headers.getlist("x-ddb-token")
                if (len(origins) != 1 or origins[0].lower() != "http://" + hosts[0].lower()
                        or len(tokens) != 1 or not secrets.compare_digest(tokens[0].encode(), token.encode())):
                    response = JSONResponse({"detail": "来源或阅读器令牌无效，请刷新本机页面"}, status_code=403)
        if response is None:
            try:
                response = await call_next(request)
            except sqlite3.Error:
                response = JSONResponse({"detail": "归档暂不可用，请检查数据库或稍后重试"}, status_code=503)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin"})
        response.headers.setdefault("Content-Security-Policy", CSP)
        return response

    @get("/", response_class=HTMLResponse)
    def home():
        return homepage

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @get("/api/health")
    def health(response: Response):
        if launch_id:
            response.headers["X-DDB-Launch-Id"] = launch_id
        return {"ok": config.db_path.is_file(), "status": "ok", "service": "dingtalk_backup", "pid": os.getpid(), "archive_id": archive_id}

    @get("/api/conversations")
    def conversations(kind: Literal["all", "direct", "group"] = "all", q: str = "", pinned_only: bool = False,
                      include_noisy: bool = True, sort: Literal["last_time", "message_count"] = "last_time"):
        with read() as conn:
            rows = conn.execute(f"""SELECT {CONVERSATION} FROM conversations WHERE (?='all' OR kind=?)
                AND (NOT ? OR is_pinned=1) AND (? OR is_noisy=0) ORDER BY is_pinned DESC,{sort} DESC,cid""",
                                (kind, kind, pinned_only, include_noisy))
            term = q.casefold()
            return [dict(r) for r in rows if not term or any(term in (r[k] or "").casefold() for k in ("title", "alias"))]

    @app.patch("/api/conversation")
    def patch(body: ConversationPatch):
        changes = body.model_dump(exclude_unset=True, exclude={"cid"})
        if "alias" in changes:
            changes["alias"] = (changes["alias"] or "").strip() or None
        updates = {k: v for k, v in changes.items() if v is not None or k == "alias"}
        try:
            config.for_archive()
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
        ensure_archive()
        with db.open_rw(config.db_path) as conn:
            if updates:
                columns = ",".join(f"{k}=?" for k in updates)
                conn.execute(f"UPDATE conversations SET {columns},updated_at=CURRENT_TIMESTAMP WHERE cid=?",
                             [*updates.values(), body.cid])
            return conversation(conn, body.cid)

    @get("/api/messages")
    def messages(cid: str, before_ts_ms: int | None = None, before_id: int | None = None,
                 after_ts_ms: int | None = None, after_id: int | None = None, around_mid: str | None = None,
                 around_day: str | None = None, limit: int = Query(80, ge=1, le=200),
                 only_self: bool = False, has_media: bool = False):
        with read() as conn:
            return message_page(conn, cid, (before_ts_ms, before_id), (after_ts_ms, after_id), around_mid,
                                around_day, limit, only_self, has_media)

    @get("/api/conversation/days")
    def days(cid: str):
        with read() as conn:
            conversation(conn, cid)
            return {"cid": cid, "days": [dict(r) for r in conn.execute("""SELECT day,count(*) AS count FROM
                    messages WHERE cid=? GROUP BY day ORDER BY day DESC""", (cid,))]}

    @get("/api/search")
    def search(q: str = Query(max_length=256), exact: bool = False, cid: str | None = None, sender_id: str | None = None,
               only_self: bool = False, start_day: str | None = None, end_day: str | None = None,
               has_media: bool = False, exclude_noisy: bool = True, offset: int = Query(0, ge=0),
               limit: int = Query(40, ge=1, le=100)):
        check_day(start_day)
        check_day(end_day)
        with read() as conn:
            return search_page(conn, q, exact, cid, sender_id, only_self, start_day, end_day, has_media,
                               exclude_noisy, offset, limit)

    @get("/api/contacts")
    def contacts(q: str = "", limit: int = Query(50, ge=1, le=5000)):
        with read() as conn:
            if not conn.execute("SELECT 1 FROM contacts LIMIT 1").fetchone():
                # When the directory is empty, seek to each distinct sender
                # in the existing (sender_id, ts_ms) index without scanning their history.
                rows = conn.execute("""WITH RECURSIVE senders(id) AS (
                    SELECT min(sender_id) FROM messages WHERE sender_id>''
                    UNION ALL SELECT (SELECT min(sender_id) FROM messages WHERE sender_id>s.id)
                    FROM senders s WHERE s.id IS NOT NULL)
                    SELECT m.sender_id,coalesce(nullif(m.sender_name,''),m.sender_id) AS display_name,m.is_self
                    FROM senders s JOIN messages m ON m.id=(SELECT id FROM messages WHERE sender_id=s.id
                        ORDER BY ts_ms DESC,id DESC LIMIT 1)
                    WHERE instr(lower(display_name),lower(?)) OR instr(lower(m.sender_id),lower(?))
                    ORDER BY is_self DESC,display_name,sender_id LIMIT ?""", (q, q, limit))
                return [dict(r) for r in rows]
            return [dict(r) for r in conn.execute("""SELECT sender_id,coalesce(nullif(display_name,''),sender_id)
                AS display_name,is_self FROM contacts WHERE instr(lower(display_name),lower(?)) OR
                instr(lower(sender_id),lower(?)) ORDER BY is_self DESC,display_name,sender_id LIMIT ?""", (q, q, limit))]

    @get("/api/attachments/{attachment_id}/file")
    def file(attachment_id: int, download: bool = False):
        with read() as conn:
            row = find_attachment(conn, attachment_id)
        if row["status"] != "downloaded" or not row["local_path"]:
            raise HTTPException(404, "附件尚未下载")
        try:
            path = media.media_path(config.data_dir, row["local_path"])
            with path.open("rb") as stream:
                real_mime = media.detect_mime(stream.read(4096))
        except (ValueError, OSError, RuntimeError):
            raise HTTPException(404, "归档媒体路径无效或文件不可读")
        if not download and real_mime in SAFE_INLINE_MIMES:
            return FileResponse(path, media_type=real_mime, headers={"Content-Disposition": "inline",
                                "Content-Security-Policy": "default-src 'none'; img-src 'self'"})
        name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", row["file_name"]).strip(" .") or "attachment"
        return FileResponse(path, media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
            "Content-Security-Policy": "sandbox"})

    @app.post("/api/attachments/{attachment_id}/fetch")
    def fetch(attachment_id: int):
        with read() as conn:
            find_attachment(conn, attachment_id)
        try:
            bound = config.for_archive()
            client = media.DWSClient(bound)
            client.verify_profile(bound.bound_profile)
            media._shared_download(bound, client, attachment_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except DwsError as exc:
            raise HTTPException(502, f"DWS 请求失败：{exc.code}")
        except OSError:
            raise HTTPException(502, "无法读取或写入本地附件")
        with read() as conn:
            return attachment(find_attachment(conn, attachment_id))

    @get("/api/status")
    def status():
        with read() as conn:
            return status_report(conn)

    return app
