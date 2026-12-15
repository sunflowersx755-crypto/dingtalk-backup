import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .normalizer import build_fts_query, extract_highlights, normalize

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conversations(
    cid TEXT PRIMARY KEY, title TEXT DEFAULT '', kind TEXT DEFAULT 'unknown',
    peer_id TEXT DEFAULT '', sync_note TEXT DEFAULT '', last_checked INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY, cid TEXT NOT NULL REFERENCES conversations(cid), mid TEXT NOT NULL,
    ts_ms INTEGER NOT NULL, tm TEXT, day TEXT, sender_id TEXT, sender_name TEXT, is_self INTEGER,
    msg_type TEXT, clean_text TEXT, quote_text TEXT, forward_text TEXT,
    reactions_json TEXT, raw_json TEXT NOT NULL, UNIQUE(cid, mid)
);
CREATE INDEX IF NOT EXISTS timeline ON messages(cid, ts_ms, id);
CREATE INDEX IF NOT EXISTS calendar ON messages(cid, day);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    search_tokens, sender_tokens, tokenize = "unicode61 remove_diacritics 2 tokenchars '_'"
);
CREATE TABLE IF NOT EXISTS attachments(
    message_id INTEGER REFERENCES messages(id), resource_type TEXT, resource_id TEXT,
    file_name TEXT, media_kind TEXT, PRIMARY KEY(message_id,resource_type,resource_id)
);
CREATE TABLE IF NOT EXISTS contacts(sender_id TEXT PRIMARY KEY, display_name TEXT, is_self INTEGER);
CREATE TABLE IF NOT EXISTS sync_watermarks(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sync_runs(
    id INTEGER PRIMARY KEY, started_at TEXT DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT, complete INTEGER DEFAULT 0, fetched INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sync_gaps(
    scope TEXT PRIMARY KEY, note TEXT, run_id INTEGER REFERENCES sync_runs(id),
    target_start INTEGER, target_end INTEGER
);
"""


@contextmanager
def open_rw(db_path):
    new_file = os.name == "posix" and db_path != ":memory:" and not Path(db_path).exists()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if new_file:
            os.chmod(db_path, 0o600)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def open_ro(db_path):
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def get_meta(conn, key, default=""):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def ensure_gap_end(conn):
    if not any(r[1] == "target_end" for r in conn.execute("PRAGMA table_info(sync_gaps)")):
        conn.execute("ALTER TABLE sync_gaps ADD COLUMN target_end INTEGER")


def init_schema(conn, config):
    conn.executescript(_SCHEMA)
    previous = get_meta(conn, "bound_profile")
    if previous and previous != config.bound_profile:
        raise ValueError("归档已绑定其他账号，拒绝覆盖")
    ensure_gap_end(conn)
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
        ("bound_profile", config.bound_profile), ("self_name", config.self_name),
        ("self_sender_ids", json.dumps(config.self_sender_ids))])


def remember(conn, cid, title="", kind="unknown", peer_id=""):
    conn.execute("""INSERT INTO conversations(cid,title,kind,peer_id) VALUES(?,?,?,?)
        ON CONFLICT(cid) DO UPDATE SET
        title=coalesce(nullif(excluded.title,''),title),
        kind=coalesce(nullif(excluded.kind,'unknown'),kind),
        peer_id=coalesce(nullif(excluded.peer_id,''),peer_id)""", (cid, title, kind, peer_id))


_DETAILS = ("quotedMessage", "resourceRefs", "resources", "forwarded", "forwardMessages",
            "reactions", "emotionReplyList")
_COLUMNS = ("cid", "mid", "ts_ms", "tm", "day", "sender_id", "sender_name", "is_self",
            "msg_type", "clean_text", "quote_text", "forward_text", "reactions_json", "raw_json")
_UPSERT = (f"INSERT INTO messages({','.join(_COLUMNS)}) VALUES({','.join(':'+k for k in _COLUMNS)}) "
           "ON CONFLICT(cid,mid) DO UPDATE SET " +
           ",".join(f"{k}=excluded.{k}" for k in _COLUMNS[2:]) + " RETURNING id")


def ingest(conn, raw, *, cid=None, mid=None, tm=None, kind="unknown", title="", detailed=False, identity=None):
    cid = cid or raw.get("openConversationId") or raw.get("conversationId")
    mid = mid or raw.get("openMessageId") or raw.get("messageId")
    previous = conn.execute("SELECT raw_json FROM messages WHERE cid=? AND mid=?", (cid, mid)).fetchone()
    if previous:
        old = json.loads(previous[0])
        # List-all can send missing, empty or abbreviated versions of rich fields.
        raw = old | {k: v for k, v in raw.items() if v is not None
                     and (detailed or v not in ("", [], {}))
                     and (k not in _DETAILS or not old.get(k) or (detailed and v))}
    if identity is None:
        identity = get_meta(conn, "self_name"), json.loads(get_meta(conn, "self_sender_ids", "[]"))
    msg = normalize(raw, cid=cid, mid=mid, tm=tm, kind=kind, title=title,
                    self_name=identity[0], self_sender_ids=identity[1])
    remember(conn, msg["cid"], msg["title"], msg["kind"], msg["peer_id"])
    msg["raw_json"] = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
    rowid = conn.execute(_UPSERT, msg).fetchone()[0]
    if msg["sender_id"]:
        conn.execute("""INSERT INTO contacts VALUES (:sender_id,:sender_name,:is_self)
            ON CONFLICT(sender_id) DO UPDATE SET
            display_name=coalesce(nullif(excluded.display_name,''),display_name),
            is_self=max(is_self,excluded.is_self)""", msg)
    conn.execute("DELETE FROM messages_fts WHERE rowid=?", (rowid,))
    conn.execute("INSERT INTO messages_fts(rowid,search_tokens,sender_tokens) VALUES (?,?,?)",
                 (rowid, msg["search_tokens"], msg["sender_tokens"]))
    conn.execute("DELETE FROM attachments WHERE message_id=?", (rowid,))
    conn.executemany("""INSERT INTO attachments VALUES
        (:id,:resource_type,:resource_id,:file_name,:media_kind)""",
        (a | {"id": rowid} for a in msg["attachments"]))
    return rowid


PUBLIC = """m.id,m.cid,m.tm,m.day,m.sender_name,m.is_self,m.msg_type,m.clean_text,
            m.quote_text,m.forward_text,m.reactions_json,c.title"""


def present(conn, row, query=""):
    item = dict(row)
    item["reactions"] = json.loads(item.pop("reactions_json"))
    item["attachments"] = [dict(r) for r in conn.execute(
        "SELECT file_name,media_kind FROM attachments WHERE message_id=?", (item["id"],))]
    if query:
        sources = [("body", item["clean_text"]), ("quote", item["quote_text"]),
                   ("forward", item["forward_text"]), ("sender", item["sender_name"])]
        sources.extend(("file", a["file_name"]) for a in item["attachments"])
        item["highlights"] = [hit for key, value in sources if value and
                              (hit := extract_highlights(value, query, location=key))["matches"]]
    return item


def search_messages(conn, query, *, cid=None, limit=50, offset=0):
    match = build_fts_query(query)
    if not match:
        return []
    if len(query) > 256 or not 1 <= limit <= 200 or offset < 0:
        raise ValueError("搜索参数超出范围")
    rows = conn.execute(f"""SELECT {PUBLIC} FROM messages_fts
        JOIN messages m ON m.id=messages_fts.rowid JOIN conversations c ON c.cid=m.cid
        WHERE messages_fts MATCH ? AND (? IS NULL OR m.cid=?)
        ORDER BY m.ts_ms DESC,m.id DESC LIMIT ? OFFSET ?""", (match, cid, cid, limit, offset))
    return [present(conn, row, query) for row in rows]


def get_stats(conn):
    stats = {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
             for table in ("messages", "conversations", "contacts", "attachments", "sync_gaps")}
    stats.update(conn.execute("SELECT key,value FROM sync_watermarks WHERE key IN ('cross_scan','cross_floor')"))
    last = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    stats["last_run"] = dict(last) if last else None
    return stats
