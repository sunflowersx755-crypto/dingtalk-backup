import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from dingtalk_backup import config, db, lock
from dingtalk_backup.config import Config, load_config
from dingtalk_backup.lock import SyncLock, SyncLockError


def test_ingest_projection_and_detail_protection(tmp_path):
    cfg = Config(tmp_path, self_sender_ids=("demo",))
    base = dict(conversationId="c", messageId="m", text="初稿", time="2025-01-01",
                senderId="demo", senderName="测试发送者")
    fields = dict(quotedMessage={"text": "引用"}, forwarded=[{"content": "内容"}],
                  forwardMessages=[{"text": "转发"}], resourceRefs=[{"mediaId": "i"}],
                  resources=[{"fileId": "f", "fileName": "Demo_1.txt"}],
                  reactions=[{"emoji": "👍"}], emotionReplyList=[{"emoji": "🌿"}])
    with db.open_rw(":memory:") as conn:
        db.init_schema(conn, cfg)
        msg_id = db.ingest(conn, base)
        db.ingest(conn, base | fields, detailed=True)
        for empty in (None, [], {}, [{"short": True}]):
            assert db.ingest(conn, base | dict.fromkeys(fields, empty) | {"text": "终稿"}) == msg_id
        raw = json.loads(conn.execute("SELECT raw_json FROM messages").fetchone()[0])
        assert all(raw[k] == v for k, v in fields.items())
        assert db.search_messages(conn, "初稿") == []
        assert db.search_messages(conn, "终稿", cid="other") == []
        for q in ("终稿", "引用", "转发", "demo_", "发送者"):
            hit, = db.search_messages(conn, q)
            assert hit["is_self"] and hit["highlights"]
        stats = db.get_stats(conn)
        assert stats["messages"] == stats["contacts"] == 1
        assert stats["attachments"] == 2
        assert conn.execute("SELECT count(*) FROM messages_fts").fetchone()[0] == 1


@pytest.mark.parametrize("empty", [None, "", [], {}])
def test_brief_empty_fields_preserve_detail_and_search(tmp_path, empty):
    fields = dict(text="完整正文", content={"text": "正文"}, senderName="发送者", conversationTitle="会话",
                  quotedMessage={"text": "引用"})
    base = dict(conversationId="c", messageId="m", time="2025-01-01")
    with db.open_rw(":memory:") as conn:
        db.init_schema(conn, Config(tmp_path))
        db.ingest(conn, base | fields, detailed=True)
        db.ingest(conn, base | dict.fromkeys(fields, empty))
        assert json.loads(conn.execute("SELECT raw_json FROM messages").fetchone()[0]) == base | fields
        hit, = db.search_messages(conn, "完整正文")
        assert (hit["sender_name"], hit["title"]) == ("发送者", "会话")


def test_posix_archive_permissions(tmp_path, monkeypatch):
    cfg = Config(tmp_path)
    folder = cfg.db_path.parent
    folder.mkdir(mode=0o755)
    if os.name != "posix":
        posix = Mock(wraps=os)
        posix.name = "posix"
        posix.chmod = Mock()
        for module in (config, db, lock):
            monkeypatch.setattr(module, "os", posix)
        monkeypatch.setitem(sys.modules, "fcntl", Mock(LOCK_EX=2, LOCK_NB=4))
    with SyncLock(cfg.lock_path):
        with db.open_rw(cfg.db_path) as conn:
            db.init_schema(conn, cfg)
        config.write_identity(cfg)
    if os.name == "posix":
        assert folder.stat().st_mode & 0o777 == 0o700
        for path in (cfg.db_path, tmp_path / "config.toml"):
            assert path.stat().st_mode & 0o777 == 0o600
    else:
        calls = posix.chmod.call_args_list
        assert calls[:2] == [call(folder, 0o700), call(cfg.db_path, 0o600)]
        path, mode = calls[2].args
        assert Path(path).match(".config-*.tmp") and mode == 0o600


def test_readonly_and_wal(tmp_path):
    cfg = Config(tmp_path)
    cfg.db_path.parent.mkdir()
    with db.open_rw(cfg.db_path) as conn:
        db.init_schema(conn, cfg)
    with db.open_ro(cfg.db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM messages")


def test_lock_contention_and_release(tmp_path):
    path = tmp_path / "test.lock"
    with SyncLock(path):
        with pytest.raises(SyncLockError):
            with SyncLock(path):
                pytest.fail("second writer")
    with SyncLock(path):
        assert path.exists()


def test_config_priority(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('port=1234\nself_name="demo"\n', encoding="utf-8")
    monkeypatch.setenv("DDB_ROOT", str(tmp_path))
    monkeypatch.setenv("DDB_PORT", "4321")
    monkeypatch.setenv("DDB_SELF_SENDER_IDS", "a,b")
    assert load_config().port == 4321
    assert load_config().self_sender_ids == ("a", "b")
    assert load_config(port=2345).port == 2345
    assert load_config().self_name == "demo"
    with pytest.raises(ValueError):
        load_config(host="0.0.0.0")
