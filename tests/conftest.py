"""Synthetic pre-reader archive using the public schema before the upgrade."""
import pytest

from dingtalk_backup import db
from dingtalk_backup.config import Config, write_identity

LEGACY = """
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


@pytest.fixture
def legacy(tmp_path):
    cfg = Config(tmp_path, bound_profile="demo:123", self_sender_ids=("123",))
    cfg.data_dir.mkdir()
    write_identity(cfg)
    with db.open_rw(cfg.db_path) as conn:
        conn.executescript(LEGACY)
        conn.execute("""INSERT INTO meta VALUES ('bound_profile','demo:123'),('self_sender_ids','["123"]')""")
        conn.execute("INSERT INTO sync_watermarks VALUES ('cross_floor',1420041600), ('cross_scan',1429286400)")
        conn.execute("INSERT INTO conversations(cid,title,kind) VALUES ('c','示例','direct')")
        conn.execute("INSERT INTO contacts VALUES ('open-self','本人',0),('peer','对方',0)")
        conn.execute("""INSERT INTO messages VALUES
            (12,'c','m',1420041600000,'2015-01-01 00:00:00','2015-01-01','open-self','本人',0,
             'text','测试','引用','转发','[{"emoji":"OK"}]','{"senderId":"open-self"}'),
            (13,'c','n',1420128000000,'2015-01-02 00:00:00','2015-01-02','peer','对方',0,
             'text','最新','','','[]','{}')""")
        conn.execute("INSERT INTO messages_fts(rowid,search_tokens,sender_tokens) VALUES(12,'测 试','本 人')")
        conn.execute("""INSERT INTO attachments VALUES
            (12,'mediaId','a','sample.png','image'),(12,'fileId','b','sample.txt','file')""")
    return cfg
