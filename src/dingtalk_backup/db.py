import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .lock import SyncLock
from .normalizer import build_fts_query, extract_highlights, normalize, sender_ids

_CONVERSATION_COLUMNS = {
    "alias": "TEXT", "is_pinned": "INTEGER NOT NULL DEFAULT 0", "is_noisy": "INTEGER NOT NULL DEFAULT 0",
    "first_time": "TEXT", "last_time": "TEXT", "last_preview": "TEXT DEFAULT ''",
    "message_count": "INTEGER NOT NULL DEFAULT 0", "date_count": "INTEGER NOT NULL DEFAULT 0",
    "my_message_count": "INTEGER NOT NULL DEFAULT 0", "updated_at": "TEXT",
}
_FLAGS = {
    "has_media": "EXISTS(SELECT 1 FROM attachments a WHERE a.cid=messages.cid AND a.mid=messages.mid)",
    "has_quote": "coalesce(quote_text,'')<>''",
    "has_forward": "coalesce(forward_text,'')<>''",
    "has_reactions": "coalesce(trim(reactions_json),'') NOT IN ('','[]','{}','null')",
}
_MESSAGE_COLUMNS = dict.fromkeys(_FLAGS, "INTEGER NOT NULL DEFAULT 0")


def _columns(columns):
    return ", ".join(f"{name} {kind}" for name, kind in columns.items())


_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conversations(
    cid TEXT PRIMARY KEY, title TEXT DEFAULT '', kind TEXT DEFAULT 'unknown',
    peer_id TEXT DEFAULT '', sync_note TEXT DEFAULT '', last_checked INTEGER DEFAULT 0,
    {_columns(_CONVERSATION_COLUMNS)}
);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY, cid TEXT NOT NULL REFERENCES conversations(cid), mid TEXT NOT NULL,
    ts_ms INTEGER NOT NULL, tm TEXT, day TEXT, sender_id TEXT, sender_name TEXT, is_self INTEGER,
    msg_type TEXT, clean_text TEXT, quote_text TEXT, forward_text TEXT,
    reactions_json TEXT, {_columns(_MESSAGE_COLUMNS)}, raw_json TEXT NOT NULL, UNIQUE(cid, mid)
);
CREATE INDEX IF NOT EXISTS timeline ON messages(cid, ts_ms, id);
CREATE INDEX IF NOT EXISTS calendar ON messages(cid, day);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    search_tokens, sender_tokens, tokenize = "unicode61 remove_diacritics 2 tokenchars '_'"
);
CREATE TABLE IF NOT EXISTS attachments(
    id INTEGER PRIMARY KEY AUTOINCREMENT, cid TEXT NOT NULL, mid TEXT NOT NULL,
    resource_type TEXT NOT NULL, resource_id TEXT NOT NULL,
    file_name TEXT NOT NULL DEFAULT '', media_kind TEXT NOT NULL DEFAULT 'unknown',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','downloaded','failed','expired','no_permission')),
    local_path TEXT, sha256 TEXT, detected_mime TEXT NOT NULL DEFAULT '', size_bytes INTEGER,
    downloaded_at TEXT, error_msg TEXT, UNIQUE(cid,mid,resource_type,resource_id)
);
CREATE INDEX IF NOT EXISTS attachment_status ON attachments(status);
CREATE INDEX IF NOT EXISTS attachment_message ON attachments(cid,mid);
CREATE INDEX IF NOT EXISTS attachment_hash ON attachments(sha256);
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


def _existing(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def needs_upgrade(conn):
    return ("status" not in _existing(conn, "attachments")
            or not _FLAGS.keys() <= _existing(conn, "messages")
            or not _CONVERSATION_COLUMNS.keys() <= _existing(conn, "conversations")
            or "target_end" not in _existing(conn, "sync_gaps"))


def _add_columns(conn, table, columns):
    existing = _existing(conn, table)
    missing = [name for name in columns if name not in existing]
    for name in missing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {columns[name]}")
    return missing


def check_profile(conn, expected_profile):
    if expected_profile and get_meta(conn, "bound_profile") != expected_profile:
        raise ValueError("配置与归档绑定身份不一致")


def upgrade_if_needed(db_path, expected_profile=""):
    with open_ro(db_path) as conn:
        check_profile(conn, expected_profile)
        if not needs_upgrade(conn):
            return
    with SyncLock(Path(db_path).with_suffix(".lock")), open_rw(db_path) as conn:
        check_profile(conn, expected_profile)
        if needs_upgrade(conn):
            ensure_schema(conn)


def ensure_schema(conn):
    # executescript implicitly commits pending writes. Keep DDL and all backfills atomic.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT upgrade")
    try:
        old = _existing(conn, "attachments")
        migrate = old and "status" not in old
        if migrate:
            conn.execute("ALTER TABLE attachments RENAME TO old_attachments")
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        if migrate:
            moved = conn.execute("""INSERT INTO attachments
                (cid,mid,resource_type,resource_id,file_name,media_kind,status)
                SELECT m.cid,m.mid,a.resource_type,a.resource_id,coalesce(a.file_name,''),
                       coalesce(a.media_kind,'unknown'),'pending'
                FROM old_attachments a JOIN messages m ON m.id=a.message_id""")
            if moved.rowcount != conn.execute("SELECT count(*) FROM old_attachments").fetchone()[0]:
                raise ValueError("存在无法关联消息的附件，已取消升级")
            conn.execute("DROP TABLE old_attachments")
        ensure_gap_end(conn)
        added = _add_columns(conn, "messages", _MESSAGE_COLUMNS)
        if added:
            conn.execute("UPDATE messages SET " + ",".join(f"{k}={v}" for k, v in _FLAGS.items()))
        for name, fields in (("self_timeline", "cid,is_self,ts_ms,id"),
                             ("media_timeline", "cid,has_media,ts_ms,id"),
                             ("day_timeline", "day,cid,ts_ms"), ("sender_timeline", "sender_id,ts_ms")):
            conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON messages({fields})")
        if _add_columns(conn, "conversations", _CONVERSATION_COLUMNS):
            refresh_conversations(conn)
    except BaseException:
        conn.execute("ROLLBACK TO upgrade")
        raise
    finally:
        conn.execute("RELEASE upgrade")


def ensure_gap_end(conn):
    if not any(r[1] == "target_end" for r in conn.execute("PRAGMA table_info(sync_gaps)")):
        conn.execute("ALTER TABLE sync_gaps ADD COLUMN target_end INTEGER")


def init_schema(conn, config):
    ensure_schema(conn)
    previous = get_meta(conn, "bound_profile")
    if previous and previous != config.bound_profile:
        raise ValueError("归档已绑定其他账号，拒绝覆盖")
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
        ("bound_profile", config.bound_profile), ("self_name", config.self_name),
        ("self_sender_ids", json.dumps(config.self_sender_ids))])


def refresh_conversations(conn, cids=None):
    if cids is None:
        cids = [row[0] for row in conn.execute("SELECT cid FROM conversations")]
    conn.executemany("""UPDATE conversations SET
        (message_count,date_count,my_message_count,first_time,last_time)=(
            SELECT count(*),count(DISTINCT day),coalesce(sum(is_self),0),min(tm),max(tm)
            FROM messages WHERE cid=:cid),
        last_preview=coalesce((SELECT substr(clean_text,1,120) FROM messages
            WHERE cid=:cid ORDER BY ts_ms DESC,id DESC LIMIT 1),''),
        updated_at=CURRENT_TIMESTAMP WHERE cid=:cid""", ({"cid": cid} for cid in cids))


def _stored_sender_ids(row):
    try:
        raw = json.loads(row["raw_json"])
    except (ValueError, TypeError):
        raw = None
    uid, oid = sender_ids(raw) if isinstance(raw, dict) else ("", "")
    return uid or row["sender_id"] or "", oid


def recompute_self_flags(conn, self_sender_ids):
    ids = {i for i in self_sender_ids if i}
    own_contacts = ids.copy()
    touched = set()
    for row in conn.execute("SELECT id,cid,sender_id,raw_json,is_self FROM messages ORDER BY id"):
        uid, oid = _stored_sender_ids(row)
        mine = int(uid in ids or oid in ids)
        if mine:
            own_contacts.update((uid, oid))
        if mine != row["is_self"]:
            conn.execute("UPDATE messages SET is_self=? WHERE id=?", (mine, row["id"]))
            touched.add(row["cid"])
    own_contacts.discard("")
    for sender, previous in conn.execute("SELECT sender_id,is_self FROM contacts"):
        mine = int(sender in own_contacts)
        if mine != previous:
            conn.execute("UPDATE contacts SET is_self=? WHERE sender_id=?", (mine, sender))
    for cid, peer in conn.execute("SELECT cid,peer_id FROM conversations WHERE kind='direct'"):
        if peer not in ids:
            continue
        last = conn.execute("""SELECT sender_id,raw_json FROM messages WHERE cid=? AND is_self=0
            ORDER BY ts_ms DESC,id DESC LIMIT 1""", (cid,)).fetchone()
        uid, oid = _stored_sender_ids(last) if last else ("", "")
        conn.execute("UPDATE conversations SET peer_id=? WHERE cid=?", (oid or uid, cid))
    refresh_conversations(conn, touched)


def remember(conn, cid, title="", kind="unknown", peer_id=""):
    conn.execute("""INSERT INTO conversations(cid,title,kind,peer_id) VALUES(?,?,?,?)
        ON CONFLICT(cid) DO UPDATE SET
        title=coalesce(nullif(excluded.title,''),title),
        kind=coalesce(nullif(excluded.kind,'unknown'),kind),
        peer_id=coalesce(nullif(excluded.peer_id,''),peer_id)""", (cid, title, kind, peer_id))


_DETAILS = ("quotedMessage", "resourceRefs", "resources", "forwarded", "forwardMessages",
            "reactions", "emotionReplyList")
_COLUMNS = ("cid", "mid", "ts_ms", "tm", "day", "sender_id", "sender_name", "is_self",
            "msg_type", "clean_text", "quote_text", "forward_text", "reactions_json", *_FLAGS, "raw_json")
_UPSERT = (f"INSERT INTO messages({','.join(_COLUMNS)}) VALUES({','.join(':'+k for k in _COLUMNS)}) "
           "ON CONFLICT(cid,mid) DO UPDATE SET " +
           ",".join(f"{k}=excluded.{k}" for k in _COLUMNS[2:]) + " RETURNING id")


def ingest(conn, raw, *, cid=None, mid=None, tm=None, kind="unknown", title="",
           detailed=False, identity=None, touched=None):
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
    conn.executemany("""INSERT INTO attachments(cid,mid,resource_type,resource_id,file_name,media_kind)
        VALUES (:cid,:mid,:resource_type,:resource_id,:file_name,:media_kind)
        ON CONFLICT(cid,mid,resource_type,resource_id) DO UPDATE SET
        file_name=coalesce(nullif(excluded.file_name,''),file_name),
        media_kind=coalesce(nullif(excluded.media_kind,'unknown'),media_kind)""",
        (a | {"cid": msg["cid"], "mid": msg["mid"]} for a in msg["attachments"]))
    if previous and not msg["has_media"]:
        conn.execute(f"UPDATE messages SET has_media={_FLAGS['has_media']} WHERE id=?", (rowid,))
    if touched is None:
        refresh_conversations(conn, [msg["cid"]])
    else:
        touched.add(msg["cid"])
    return rowid


PUBLIC = """m.id,m.cid,m.mid,m.tm,m.day,m.sender_name,m.is_self,m.msg_type,m.clean_text,
            m.quote_text,m.forward_text,m.reactions_json,c.title"""


def present(conn, row, query=""):
    item = dict(row)
    item["reactions"] = json.loads(item.pop("reactions_json"))
    item["attachments"] = [dict(r) for r in conn.execute(
        "SELECT file_name,media_kind FROM attachments WHERE cid=? AND mid=?", (item["cid"], item["mid"]))]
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
    stats.update(conn.execute("SELECT key,value FROM sync_watermarks WHERE key IN ('cross_scan','cross_floor','recent_scan','conv_scan')"))
    last = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    stats["last_run"] = dict(last) if last else None
    return stats
