import json
import os
import subprocess
import sys
from dataclasses import replace
from unittest.mock import Mock

import pytest

from dingtalk_backup import cli, db, sync
from dingtalk_backup.config import Config, load_config, write_identity
from dingtalk_backup.dws_client import DWSClient, DwsError, Message, Page
from dingtalk_backup.normalizer import parse_time

STOP = "2015-04-20"
AUTH = dict(authenticated=True, corp_id="demo-corp", user_id="demo-user", user_name="测试用户")
BOUND = "demo-corp:demo-user"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("real process"))
    monkeypatch.setattr("time.sleep", lambda *_: None)


@pytest.fixture
def archive(tmp_path):
    client = Mock()
    client.get_auth_status.return_value = AUTH
    client.fetch_list_all.return_value = Page([], True)
    client.fetch_recent_conversations.return_value = ([], True)
    client.fetch_conversation_list.return_value = ([], True)
    client.fetch_my_groups.return_value = ([], True)
    client.fetch_unread_chats.return_value = ([], True)
    client.fetch_chat_messages.return_value = Page([], True)
    return sync.run_init(Config(tmp_path), client=client), client


def test_binding_and_refuse_rebind(archive):
    cfg, client = archive
    client.get_auth_status.assert_called_once_with(None)
    assert cfg.bound_profile == BOUND
    assert cfg.self_name == AUTH["user_name"]
    assert cfg.self_sender_ids == ("demo-user",)
    sync.run_init(cfg, client=client, profile="demo", self_sender_ids=("extra", "demo-user"), self_name='"\n示例')
    assert load_config(cfg.root).self_sender_ids == ("demo-user", "extra")
    assert load_config(cfg.root).self_name == '"\n示例'
    previous = (cfg.root / "config.toml").read_bytes()
    client.get_auth_status.return_value = AUTH | {"user_id": "other"}
    with pytest.raises(ValueError, match="拒绝"):
        sync.run_init(Config(cfg.root), client=client)
    assert previous == (cfg.root / "config.toml").read_bytes()
    with db.open_ro(cfg.db_path) as conn:
        assert db.get_meta(conn, "bound_profile") == BOUND


def test_requires_login(tmp_path):
    client = Mock()
    client.get_auth_status.return_value = dict(authenticated=False)
    with pytest.raises(ValueError, match="dws auth login"):
        sync.run_init(Config(tmp_path), client=client)
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("kwargs", [{}, {"days": 0}, {"days": True}, {"days": -1}, {"days": 7, "full": True},
                                     {"since": STOP, "full": True}, {"since": "bad"}, {"since": STOP}])
def test_range_validation(archive, kwargs):
    cfg, client = archive
    with pytest.raises(ValueError):
        sync.run_sync(cfg, client=client, end=STOP, **kwargs)
    client.fetch_list_all.assert_not_called()


def test_future_end_rejected_before_sync(archive):
    cfg, client = archive
    with pytest.raises(ValueError, match="结束时间不能晚于当前时间"):
        sync.run_sync(cfg, days=1, end="2099-01-01", client=client)
    client.verify_profile.assert_not_called()
    client.fetch_list_all.assert_not_called()


def test_dual_track_history_forward_and_increment(archive):
    cfg, client = archive
    raw = dict(messageId="m", text="早期", time="2015-01-02")
    client.fetch_list_all.side_effect = lambda a, b, cursor: Page(
        [Message(raw, "cross")] if a.startswith("2015-01-01") else [], True)
    client.fetch_recent_conversations.return_value = ([{"conversationId": "recent"}], True)
    client.fetch_conversation_list.return_value = ([("list", "目录"), ("cross", "跨会话")], True)
    client.fetch_unread_chats.return_value = ([("unread", "")], True)

    def detail(cid, start, end, **options):
        if start.startswith("2015-01-01"):
            return Page([Message(raw | dict(quotedMessage={"text": "详情"}, resources=[{"fileId": "f"}]), cid)], True)
        return Page([], True)

    client.fetch_chat_messages.side_effect = detail
    lines = []
    trial = sync.run_sync(cfg, days=7, end=STOP, client=client, progress=lines.append)
    assert lines and trial["conversations"] == 4 and trial["messages"] == 0
    assert trial["cross_floor"] == parse_time("2015-04-13").timestamp()
    result = sync.run_sync(cfg, full=True, end="2015-04-21", client=client)
    assert result["messages"] == result["attachments"] == 4
    assert result["cross_floor"] == sync.HISTORY_START.timestamp()
    assert result["cross_scan"] == parse_time("2015-04-21").timestamp()
    assert client.fetch_list_all.call_args_list[1].args[0] == "2015-04-19 23:55:00"
    with db.open_ro(cfg.db_path) as conn:
        assert len(db.search_messages(conn, "详情")) == 4
        for cid in ("cross", "recent", "list", "unread"):
            assert sync._watermark(conn, "conv:" + cid) == result["cross_scan"]
            assert sync._watermark(conn, "conv_floor:" + cid) == result["cross_floor"]
    sync.run_sync(cfg, end="2015-04-22", client=client)
    assert client.fetch_list_all.call_args.args[0] == "2015-04-20 23:55:00"
    client.verify_profile.assert_called_with(BOUND)


def test_failed_slice_resume(archive):
    cfg, client = archive
    client.fetch_list_all.side_effect = [Page([], True), DwsError("timeout")]
    with pytest.raises(DwsError):
        sync.run_sync(cfg, full=True, end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert sync._watermark(conn, "cross_floor") == parse_time(STOP).timestamp() - sync.WINDOW
        assert db.get_stats(conn)["last_run"]["complete"] == 0
    client.fetch_list_all.side_effect = None
    stats = sync.run_sync(cfg, full=True, end=STOP, client=client)
    assert client.fetch_list_all.call_count == 5
    assert client.fetch_list_all.call_args_list[2].args == client.fetch_list_all.call_args_list[1].args
    assert stats["sync_gaps"] == 0


@pytest.mark.parametrize("kwargs", [
    dict(since="2015-03-01", end="2015-04-01"), dict(end="2015-04-01"),
    dict(full=True, end="2015-04-01"), dict(days=1, end="2015-04-22"),
])
def test_disjoint_range_rejected_before_fetch(archive, kwargs):
    cfg, client = archive
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    client.reset_mock()
    with pytest.raises(ValueError, match="不连续.*ddb sync"):
        sync.run_sync(cfg, client=client, **kwargs)
    assert not client.mock_calls


def test_explicit_range_stays_within_both_edges(archive):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([("demo", "")], True)
    trial = sync.run_sync(cfg, days=7, end=STOP, client=client)
    result = sync.run_sync(cfg, since="2015-03-01", end="2015-04-13", client=client)
    assert result["cross_scan"] == trial["cross_scan"]
    assert result["cross_floor"] == parse_time("2015-03-01").timestamp()
    assert [call.args for call in client.fetch_list_all.call_args_list[1:]] == [
        ("2015-03-14 00:00:00", "2015-04-13 00:00:00"),
        ("2015-03-01 00:00:00", "2015-03-14 00:00:00")]
    client.reset_mock()
    sync.run_sync(cfg, since="2015-03-10", end="2015-04-01", client=client)
    client.fetch_list_all.assert_not_called()
    client.fetch_chat_messages.assert_not_called()
    sync.run_sync(cfg, since=STOP, end="2015-04-21", client=client)
    assert client.fetch_list_all.call_args.args == ("2015-04-20 00:00:00", "2015-04-21 00:00:00")
    for fetch in (client.fetch_chat_messages, client.fetch_recent_conversations):
        assert fetch.call_args.args[-2:] == ("2015-04-20T00:00:00+08:00", "2015-04-21T00:00:00+08:00")


def test_disjoint_conversation_does_not_jump_watermark(archive):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    sync.run_sync(cfg, end="2015-04-23", cross_only=True, client=client)
    client.reset_mock()
    with pytest.raises(ValueError, match="不连续.*ddb sync"):
        sync.run_sync(cfg, days=1, end="2015-04-23", client=client)
    client.fetch_chat_messages.assert_not_called()
    with db.open_ro(cfg.db_path) as conn:
        assert sync._watermark(conn, "conv:demo") == parse_time(STOP).timestamp()


@pytest.mark.parametrize("code", ["client_timeout", "upstream_execution_timeout"])
@pytest.mark.parametrize("forward", [False, True])
def test_timeout_bisects_both_tracks(archive, code, forward):
    cfg, client = archive
    client.fetch_my_groups.return_value = ([("g", "", "group")], True)
    if forward:
        sync.run_sync(cfg, days=1, end="2015-04-19", client=client)
        client.reset_mock()
    for fetch, prefix in [(client.fetch_list_all, "cross"), (client.fetch_chat_messages, "conv")]:
        fetch.side_effect = [DwsError(code)] + [
            Page([Message(dict(messageId=prefix + str(i), time=STOP), "g")], True) for i in range(2)]
    lines = []
    stats = sync.run_sync(cfg, days=None if forward else 1, end=STOP, client=client, progress=lines.append)
    assert stats["messages"] == 4 and stats["sync_gaps"] == 0
    assert sum("缩窗" in line for line in lines) == 2
    for fetch in (client.fetch_list_all, client.fetch_chat_messages):
        whole, first, second = [tuple(map(parse_time, call.args[-2:])) for call in fetch.call_args_list]
        left, right = (first, second) if forward else (second, first)
        assert (left[0], right[1]) == whole
        assert left[1] == right[0] == whole[0] + (whole[1] - whole[0]) / 2
    with db.open_ro(cfg.db_path) as conn:
        assert sync._watermark(conn, "conv_floor:g") == stats["cross_floor"]
        assert sync._watermark(conn, "conv:g") == stats["cross_scan"] == parse_time(STOP).timestamp()


def test_full_resumes_forward_before_history_wall(archive):
    cfg, client = archive
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    client.reset_mock()

    def cross(a, b, cursor):
        if a < "2015-04-13":
            raise DwsError("search_entitlement_required")
        return Page([Message(dict(messageId="new", time="2015-04-29"), "new")], True)

    client.fetch_list_all.side_effect = cross
    stats = sync.run_sync(cfg, full=True, end="2015-04-30", client=client)
    assert client.fetch_list_all.call_args_list[0].args == ("2015-04-19 23:55:00", "2015-04-30 00:00:00")
    assert stats["cross_scan"] == parse_time("2015-04-30").timestamp()
    assert stats["cross_floor"] == parse_time("2015-04-13").timestamp()
    assert stats["messages"] == stats["sync_gaps"] == 1


def test_entitlement_boundary_and_full_resume(archive):
    cfg, client = archive
    sync.run_sync(cfg, days=15, end=STOP, client=client)
    boundary = parse_time(STOP).timestamp() - 90 * 86400

    def cross(a, b, cursor):
        if parse_time(a).timestamp() < boundary:
            raise DwsError("search_entitlement_required")
        return Page([Message(dict(messageId=a, time=a), "direct", "direct")], True)

    def detail(cid, start, end, **options):
        if start.startswith("2015-01-01"):
            return Page([Message(dict(messageId="old", time="2015-01-02"), cid)], True)
        return Page([], True)

    client.fetch_list_all.side_effect = cross
    client.fetch_my_groups.return_value = ([("g", "示例群", "group")], True)
    client.fetch_chat_messages.side_effect = detail
    lines = []
    stats = sync.run_sync(cfg, full=True, end=STOP, client=client, progress=lines.append)
    assert stats["cross_floor"] == boundary and stats["sync_gaps"] == 1
    assert stats["messages"] == 5 and not stats["last_run"]["complete"]
    assert any("权益边界" in line and "逐会话" in line for line in lines)
    a, b = map(parse_time, client.fetch_list_all.call_args.args)
    assert b.timestamp() == boundary and (b - a).total_seconds() <= 86400
    with db.open_ro(cfg.db_path) as conn:
        assert tuple(conn.execute("SELECT scope,note FROM sync_gaps").fetchone()) == (
            "cross", "search_entitlement_required")
        assert {r[0] for r in conn.execute("SELECT cid FROM messages WHERE mid='old'")} == {"direct", "g"}
        assert tuple(conn.execute("SELECT title,kind,peer_id FROM conversations WHERE cid='g'").fetchone()) == (
            "示例群", "group", "")
        for cid in ("direct", "g"):
            assert sync._watermark(conn, "conv_floor:" + cid) == sync.HISTORY_START.timestamp()

    client.reset_mock()
    client.fetch_my_groups.return_value = ([("new", "", "group")], True)
    client.fetch_chat_messages.side_effect = [Page([], True), DwsError("interrupted")]
    assert sync.run_sync(cfg, full=True, end=STOP, client=client)["sync_gaps"] == 2
    assert parse_time(client.fetch_list_all.call_args_list[0].args[1]).timestamp() == boundary
    client.fetch_chat_messages.reset_mock()
    client.fetch_chat_messages.side_effect = detail
    stats = sync.run_sync(cfg, full=True, end=STOP, client=client)
    client.fetch_chat_messages.assert_called_once()
    cid, start, end = client.fetch_chat_messages.call_args.args
    assert cid == "new" and parse_time(start) == sync.HISTORY_START and parse_time(end).timestamp() == boundary
    assert stats["messages"] == 6 and stats["sync_gaps"] == 1


@pytest.mark.parametrize("days, recent", [(None, "2015-04-13"), (2, "2015-04-18")])
def test_no_cross_floor_still_discovers_and_backfills(archive, days, recent):
    cfg, client = archive
    client.fetch_list_all.side_effect = DwsError("search_entitlement_required")
    client.fetch_conversation_list.return_value = ([("old", "")], True)
    client.fetch_chat_messages.return_value = Page([Message(dict(messageId="m", time=STOP), "old")], True)
    stats = sync.run_sync(cfg, full=days is None, days=days, end=STOP, client=client)
    assert stats.get("cross_floor") is None and stats["messages"] == stats["sync_gaps"] == 1
    assert client.fetch_recent_conversations.call_args.args[0].startswith(recent)
    assert client.fetch_chat_messages.call_args.args[1].startswith("2015-01-01" if days is None else recent)


def test_daily_sync_after_conversation_only_bootstrap(archive):
    cfg, client = archive
    client.fetch_list_all.side_effect = DwsError("search_entitlement_required")
    client.fetch_conversation_list.return_value = ([("g", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    with pytest.raises(ValueError, match="早于"):
        sync.run_sync(cfg, end="2015-04-19", client=client)
    for i, end in enumerate(("2015-04-21", "2015-04-22"), 1):
        client.reset_mock()
        client.fetch_chat_messages.return_value = Page([Message(dict(messageId=end, time=end), "g")], True)
        stats = sync.run_sync(cfg, end=end, client=client)
        assert stats["messages"] == i and stats["sync_gaps"] == 1
        expected = parse_time(end).timestamp() - 86400 - sync.OVERLAP
        for fetch in (client.fetch_list_all, client.fetch_chat_messages, client.fetch_recent_conversations):
            assert parse_time(fetch.call_args_list[0].args[-2]).timestamp() == expected
        with db.open_ro(cfg.db_path) as conn:
            assert sync._watermark(conn, "conv_scan") == parse_time(end).timestamp()
            assert sync._watermark(conn, "cross_scan") is None
    client.fetch_list_all.side_effect = None
    stats = sync.run_sync(cfg, end="2015-04-23", client=client)
    assert stats["cross_scan"] == parse_time("2015-04-23").timestamp()
    assert stats["sync_gaps"] == 1  # Earlier history is still missing.


def test_stale_cross_scan_probes_recent_until_entitlement_returns(archive):
    cfg, client = archive
    initial = sync.run_sync(cfg, days=7, end=STOP, client=client)
    with db.open_rw(cfg.db_path) as conn:
        db.remember(conn, "cold")

    def cross(a, b, cursor):
        if parse_time(a).timestamp() < stop - 90 * 86400:
            raise DwsError("search_entitlement_required")
        messages = [Message(dict(messageId=end, time=b), "active")] if b.startswith(end) else []
        return Page(messages, True)

    client.fetch_list_all.side_effect = cross
    for i, end in enumerate(("2015-09-01", "2015-09-02"), 1):
        stop = parse_time(end).timestamp()
        client.reset_mock()
        stats = sync.run_sync(cfg, end=end, reconcile_limit=1, client=client)
        calls = client.fetch_list_all.call_args_list
        assert calls[0].args[0] == "2015-04-19 23:55:00"
        assert calls[1].args[1].startswith(end)
        if i == 2:
            assert len(calls) == 2 and calls[1].args[0] == "2015-08-31 23:55:00"
        assert stats["messages"] == i and stats["sync_gaps"] == 1
        assert client.fetch_chat_messages.call_args.args[0] == "active"
        assert stats["cross_scan"] == initial["cross_scan"] and stats["cross_floor"] == initial["cross_floor"]
        with db.open_ro(cfg.db_path) as conn:
            assert sync._watermark(conn, "recent_scan") == stop
            gap = conn.execute("SELECT note,target_start,target_end FROM sync_gaps WHERE scope='cross'").fetchone()
            assert tuple(gap) == ("search_entitlement_required", initial["cross_scan"], stop)

    client.fetch_list_all.side_effect = None
    stats = sync.run_sync(cfg, end="2015-09-03", client=client)
    assert stats["cross_scan"] == parse_time("2015-09-03").timestamp() and stats["sync_gaps"] == 0
    with db.open_ro(cfg.db_path) as conn:
        assert sync._watermark(conn, "recent_scan") is None


def test_entitlement_cross_only_and_forward(archive):
    cfg, client = archive
    client.fetch_list_all.side_effect = DwsError("search_entitlement_required")
    with pytest.raises(DwsError, match="search_entitlement_required"):
        sync.run_sync(cfg, cross_only=True, days=1, end=STOP, client=client)
    client.fetch_my_groups.assert_not_called()
    with db.open_ro(cfg.db_path) as conn:
        assert sync._watermark(conn, "conv_scan") is None
    client.fetch_list_all.side_effect = None
    sync.run_sync(cfg, days=1, end=STOP, client=client)
    client.reset_mock()
    client.fetch_list_all.side_effect = DwsError("search_entitlement_required")
    assert sync.run_sync(cfg, end="2015-04-24", client=client)["sync_gaps"] == 1
    assert client.fetch_list_all.call_args_list[1].args == ("2015-04-20 00:00:00", "2015-04-24 00:00:00")
    client.fetch_my_groups.assert_called_once()


def test_group_gap_isolated_and_retried(archive):
    cfg, client = archive
    client.fetch_my_groups.side_effect = [DwsError("unavailable"), ([("g", "", "group")], False), ([], True)]
    client.fetch_unread_chats.return_value = ([("unread", "")], True)
    for note in ("unavailable", "partial_failure"):
        assert sync.run_sync(cfg, days=1, end=STOP, client=client)["sync_gaps"] == 1
        with db.open_ro(cfg.db_path) as conn:
            assert tuple(conn.execute("SELECT scope,note FROM sync_gaps").fetchone()) == ("groups", note)
    assert [call.args[0] for call in client.fetch_chat_messages.call_args_list] == ["unread", "g"]
    assert sync.run_sync(cfg, days=1, end=STOP, client=client)["sync_gaps"] == 0


def test_bisect_then_cursor(archive):
    cfg, client = archive
    client.fetch_list_all.side_effect = [Page([], False), Page([], False, "next", True),
                                        Page([], True), Page([], True)]
    result = sync.run_sync(cfg, since="2015-04-19T23:59:58+08:00", end=STOP, client=client, cross_only=True)
    assert result["cross_scan"] - result["cross_floor"] == 2
    calls = client.fetch_list_all.call_args_list
    assert calls[1].args[0].endswith("59:59")
    assert calls[2].kwargs["cursor"] == "next"
    client.fetch_recent_conversations.assert_not_called()


@pytest.mark.parametrize("cursors", [[""], ["dup", "dup"], ["a", "b", "c"]])
def test_cursor_guards_and_rollback(archive, monkeypatch, cursors):
    cfg, client = archive
    monkeypatch.setattr(sync, "MAX_PAGES", 3)
    m = Message(dict(messageId="m", time=STOP), "demo")
    client.fetch_list_all.side_effect = [Page([m], False, c, True) for c in cursors]
    with pytest.raises(DwsError, match="cursor"):
        sync.run_sync(cfg, since="2015-04-19 23:59:59", end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert db.get_stats(conn)["messages"] == 0
        assert sync._watermark(conn, "cross_scan") is None


def test_gap_isolation_limit_and_resume(archive):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([(f"demo-{i}", "") for i in range(51)], True)
    client.fetch_chat_messages.side_effect = [DwsError("err")] + [Page([], True)] * 49
    result = sync.run_sync(cfg, days=7, client=client, end=STOP)
    assert client.fetch_chat_messages.call_count == 50
    assert result["sync_gaps"] == 1
    with db.open_ro(cfg.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM conversations WHERE sync_note='err'").fetchone()[0] == 1
    client.fetch_chat_messages.side_effect = None
    client.fetch_chat_messages.reset_mock()
    result = sync.run_sync(cfg, full=True, client=client, end=STOP)
    assert result["sync_gaps"] == 0
    assert len({call.args[0] for call in client.fetch_chat_messages.call_args_list}) == 51


def test_conversation_floor_survives_partial_failure(archive):
    cfg, client = archive
    client.fetch_unread_chats.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, client=client, end=STOP)
    client.fetch_chat_messages.side_effect = [Page([], True), Page([], False)]
    assert sync.run_sync(cfg, full=True, client=client, end=STOP)["sync_gaps"] == 1
    client.fetch_chat_messages.side_effect = None
    client.fetch_chat_messages.reset_mock()
    sync.run_sync(cfg, full=True, client=client, end=STOP)
    client.fetch_chat_messages.assert_called_once()
    assert client.fetch_chat_messages.call_args.args[2].startswith("2015-01-13")


@pytest.mark.parametrize("track", ["cross", "conversation"])
def test_daily_increment_does_not_clear_history_gap(archive, track):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    if track == "cross":
        client.fetch_list_all.side_effect = DwsError("timeout")
        with pytest.raises(DwsError):
            sync.run_sync(cfg, full=True, end=STOP, client=client)
        client.fetch_list_all.side_effect = None
    else:
        client.fetch_chat_messages.side_effect = DwsError("timeout")
        sync.run_sync(cfg, full=True, end=STOP, client=client)
        client.fetch_chat_messages.side_effect = None
    assert sync.run_sync(cfg, end="2015-04-21", client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, full=True, end="2015-04-21", client=client)["sync_gaps"] == 0


def test_legacy_gap_migrates_only_after_identity_check(archive):
    cfg, client = archive
    with db.open_rw(cfg.db_path) as conn:
        conn.execute("ALTER TABLE sync_gaps DROP COLUMN target_end")
        conn.execute("INSERT INTO sync_gaps VALUES ('cross','timeout',NULL,123)")
    client.verify_profile.side_effect = DwsError("profile_mismatch")
    with pytest.raises(DwsError, match="profile_mismatch"):
        sync.run_sync(cfg, days=7, end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert tuple(conn.execute("SELECT * FROM sync_gaps").fetchone()) == ("cross", "timeout", None, 123)
    client.verify_profile.side_effect = None
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    with db.open_ro(cfg.db_path) as conn:
        assert tuple(conn.execute("SELECT * FROM sync_gaps").fetchone()) == ("cross", "timeout", None, 123, None)


@pytest.mark.parametrize("scope", ["cross", "conv:demo"])
def test_old_range_cannot_clear_increment_gap(archive, scope):
    cfg, client = archive
    client.fetch_unread_chats.return_value = ([("demo", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, client=client)
    fetch = client.fetch_list_all if scope == "cross" else client.fetch_chat_messages
    fetch.side_effect = DwsError("timeout")
    for kwargs in (dict(end="2015-04-22"), dict(since=STOP, end="2015-04-21")):
        if scope == "cross":
            with pytest.raises(DwsError):
                sync.run_sync(cfg, client=client, **kwargs)
        else:
            sync.run_sync(cfg, client=client, **kwargs)
    fetch.side_effect = None
    assert sync.run_sync(cfg, days=3, end=STOP, client=client)["sync_gaps"] == 1
    with db.open_ro(cfg.db_path) as conn:
        gap = conn.execute("SELECT scope,target_start,target_end FROM sync_gaps").fetchone()
        assert tuple(gap) == (scope, parse_time(STOP).timestamp() - sync.OVERLAP,
                              parse_time("2015-04-22").timestamp())
    assert sync.run_sync(cfg, end="2015-04-22", client=client)["sync_gaps"] == 0


def test_recent_gap_replays_failed_window_until_fully_covered(archive):
    cfg, client = archive
    client.fetch_recent_conversations.side_effect = [DwsError("timeout"), ([], False), ([], True), ([], True)]
    assert sync.run_sync(cfg, days=7, end=STOP, client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, end="2015-05-01", client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, days=2, end=STOP, client=client)["sync_gaps"] == 1
    assert sync.run_sync(cfg, end="2015-05-10", client=client)["sync_gaps"] == 0
    assert all(call.args[0] == "2015-04-13T00:00:00+08:00"
               for call in client.fetch_recent_conversations.call_args_list)


def test_active_and_gapped_conversations_precede_cold_directory(archive):
    cfg, client = archive
    with db.open_rw(cfg.db_path) as conn:
        for cid in ("cold", "cross", "recent", "unread", "gap"):
            db.remember(conn, cid)
        conn.execute("UPDATE conversations SET last_checked=1 WHERE cid!='cold'")
        conn.execute("INSERT INTO sync_gaps(scope,note) VALUES('conv:gap','timeout')")
    client.fetch_list_all.return_value = Page([Message(dict(messageId="m", time=STOP), "cross")], True)
    client.fetch_recent_conversations.return_value = ([{"conversationId": "recent"}], True)
    client.fetch_conversation_list.return_value = ([("cold", ""), ("new", "")], True)
    client.fetch_unread_chats.return_value = ([("unread", "")], True)
    sync.run_sync(cfg, days=7, end=STOP, reconcile_limit=5, client=client)
    assert [call.args[0] for call in client.fetch_chat_messages.call_args_list] == [
        "new", "cross", "gap", "recent", "unread"]


def proc(obj, code=0, err=None):
    return subprocess.CompletedProcess([], code, json.dumps(obj).encode(), json.dumps(err).encode())


def test_dws_auth_argv_and_mismatch(archive, monkeypatch):
    cfg, _ = archive
    run = Mock(return_value=proc(dict(success=True, data=AUTH)))
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(cfg)
    assert client.get_auth_status()["profile"] == BOUND
    assert run.call_args.args[0][1:] == ["auth", "status", "--format", "json"]
    with pytest.raises(DwsError):
        client.verify_profile("demo:wrong")
    assert run.call_args.args[0][-2:] == ["--profile", "demo:wrong"]


def test_windows_batch_guard(archive):
    client = DWSClient(archive[0])
    client.bin = "dws.cmd"
    with pytest.raises(DwsError, match="dws.exe"):
        client.get_auth_status("bad&profile")


@pytest.mark.skipif(os.name != "nt", reason="Windows npm shim")
def test_native_preferred(tmp_path):
    shim = tmp_path / "dws.cmd"
    shim.touch()
    native = tmp_path / "node_modules/dingtalk-workspace-cli/vendor/dws.exe"
    native.parent.mkdir(parents=True)
    native.touch()
    assert DWSClient(Config(tmp_path, dws_bin=str(shim))).bin == str(native)


@pytest.mark.parametrize("obj, err", [
    ({}, {"error": {"message": "当前用户暂无消息搜索权益", "retryable": True}}),
    ({"reason": "NO_SEARCH_ENTITLEMENT"}, {}),
    ({"error": {"code": "search_entitlement"}}, {}),
    ({}, {"errorCode": "no_search_entitlement"}),
    ({}, {"error": {"error": {"server_error_code": "search_entitlement_required"}}}),
])
def test_entitlement_error_is_sanitized(archive, monkeypatch, obj, err):
    run = Mock(return_value=proc(obj, 1, err | {"debug": "never-echo"}))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(DwsError) as caught:
        DWSClient(archive[0]).fetch_list_all("a", "b")
    run.assert_called_once()
    assert caught.value.code == "search_entitlement_required"
    assert str(caught.value) == "当前账号暂无跨会话历史消息搜索权益"


@pytest.mark.parametrize("response", [
    subprocess.CompletedProcess([], 1, b"", b"SearchRightsDenied"),
    proc({"error": "search_entitlement_required", "debug": "never-echo"}),
    proc({"error": "当前用户暂无消息搜索权益", "debug": "never-echo"}),
    subprocess.CompletedProcess([], 1, b"", "消息搜索权益 never-echo".encode()),
    subprocess.CompletedProcess([], 1, b"SEARCH_ENTITLEMENT_REQUIRED never-echo", b""),
])
def test_entitlement_text_falls_back_without_echo(archive, monkeypatch, response):
    cfg, client = archive
    monkeypatch.setattr(subprocess, "run", Mock(return_value=response))
    client.fetch_list_all = DWSClient(cfg).fetch_list_all
    with pytest.raises(DwsError) as caught:
        client.fetch_list_all("a", "b")
    assert caught.value.code == "search_entitlement_required"
    assert str(caught.value) == "当前账号暂无跨会话历史消息搜索权益"
    lines = []
    assert sync.run_sync(cfg, days=1, end=STOP, client=client, progress=lines.append)["sync_gaps"] == 1
    client.fetch_my_groups.assert_called_once()
    assert "never-echo" not in "".join(lines)
    with db.open_ro(cfg.db_path) as conn:
        assert conn.execute("SELECT note FROM sync_gaps").fetchone()[0] == "search_entitlement_required"


def test_partial_groups_keep_rows_and_gap(archive, monkeypatch):
    cfg, client = archive
    payload = dict(groups=[dict(conversationId="g")], complete=True, hasMore=False, partial=True)
    monkeypatch.setattr(subprocess, "run", Mock(return_value=proc(payload)))
    client.fetch_my_groups = DWSClient(cfg).fetch_my_groups
    for end in (STOP, "2015-04-21"):
        assert sync.run_sync(cfg, days=1, end=end, client=client)["sync_gaps"] == 1
        with db.open_ro(cfg.db_path) as conn:
            assert tuple(conn.execute("SELECT scope,note FROM sync_gaps").fetchone()) == ("groups", "partial_failure")
            assert conn.execute("SELECT kind FROM conversations WHERE cid='g'").fetchone()[0] == "group"


def test_my_groups_parsing_and_partial(archive, monkeypatch):
    rows = [dict(conversationId="g", name="示例群", type="group")]
    payload = dict(groups=rows, complete=True, hasMore=False)
    run = Mock(side_effect=[proc(payload), proc(dict(conversations=rows, complete=True, hasMore=False)),
                            proc(payload | {"complete": False}), proc(payload, 7), proc(payload, 1),
                            proc(payload | {"hasMore": True}), proc(payload | {"truncated": True}),
                            proc(payload | {"failures": [{}]})])
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(archive[0])
    for complete in [True, True, False, False, False, False, False, False]:
        assert client.fetch_my_groups() == ([("g", "示例群", "group")], complete)
    assert run.call_args.args[0][1:8] == ["chat", "+my-groups", "--page-all", "--limit", "200", "--page-limit", "50"]


def test_rate_limit_retries_without_splitting(archive, monkeypatch):
    cfg, client = archive
    run = Mock(return_value=proc({}, 1, {"error": {"code": "rate_limited", "retryable": True}}))
    monkeypatch.setattr(subprocess, "run", run)
    client.fetch_list_all = DWSClient(cfg).fetch_list_all
    with pytest.raises(DwsError, match="retryable_error"):
        sync.run_sync(cfg, days=1, end=STOP, client=client)
    assert run.call_count == 3


def test_timeout_split_budget_and_minimum_window(archive):
    cfg, client = archive
    client.fetch_list_all.side_effect = DwsError("client_timeout")
    with pytest.raises(DwsError, match="client_timeout"):
        sync.run_sync(cfg, since="2015-04-19 23:58:00", end=STOP, client=client)
    assert client.fetch_list_all.call_count == 2  # 120s -> 60s, no smaller.

    def slow(a, b, cursor):
        if (parse_time(b) - parse_time(a)).total_seconds() > 600:
            raise DwsError("upstream_execution_timeout")
        return Page([], True)

    client.fetch_list_all.side_effect = slow
    lines = []
    with pytest.raises(DwsError, match="upstream_execution_timeout"):
        sync.run_sync(cfg, days=1, end=STOP, client=client, progress=lines.append)
    assert sum("缩窗" in line for line in lines) == 20


def test_timeout_capped(archive, monkeypatch):
    run = Mock(return_value=proc({}, 1, {"error": {"reason": "upstream_execution_timeout"}}))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(DwsError, match="upstream_execution_timeout"):
        DWSClient(archive[0]).fetch_unread_chats()
    assert run.call_count == 3


def test_partial_results_and_direct_fallback(archive, monkeypatch):
    reaction = dict(partial=False, truncated=False, hasMore=False, paginationKnown=True,
                    stopReason="range_end", failedCount=1, failures=[{"stage": "reaction"}], messages=[])
    run = Mock(side_effect=[
        proc(dict(data={"succeeded": [{"conversations": [{"conversationId": "c"}]}]}), 7),
        proc(dict(conversations=[dict(openConversationId="c", name="demo")], outcome="partial_failure")),
        proc({}, 1), proc(reaction, 7), proc(reaction | {"failures": [{"stage": "messages"}]}, 7)])
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(archive[0])
    assert client.fetch_recent_conversations("a", "b") == ([{"conversationId": "c"}], False)
    assert client.fetch_conversation_list() == ([("c", "demo")], False)
    assert client.fetch_chat_messages("c", "a", "b", kind="direct", peer_id="peer").complete
    assert "--open-dingtalk-id" in run.call_args.args[0]
    assert not client.fetch_chat_messages("c", "a", "b").complete


@pytest.mark.parametrize("meta", [None, {"pagination": None}])
def test_recent_nullable_paging_is_incomplete(archive, monkeypatch, meta):
    payload = dict(ok=True, outcome="success", data=dict(complete=True, conversations=[]), meta=meta)
    monkeypatch.setattr(subprocess, "run", Mock(return_value=proc(payload)))
    assert DWSClient(archive[0]).fetch_recent_conversations("a", "b") == ([], False)


@pytest.mark.parametrize("payload", [{"error": {"code": "invalid_group"}, "messages": []},
                                     {"error": {}, "messages": [{}]}, {"messages": []}])
def test_direct_group_failure_retries_peer(archive, monkeypatch, payload):
    success = dict(messages=[], partial=False, truncated=False, hasMore=False, failedCount=0, complete=True)
    run = Mock(side_effect=[proc(payload, 1), proc(success)])
    monkeypatch.setattr(subprocess, "run", run)
    assert DWSClient(archive[0]).fetch_chat_messages("c", "a", "b", kind="direct", peer_id="peer").complete
    assert [call.args[0][3:5] for call in run.call_args_list] == [["--group", "c"], ["--open-dingtalk-id", "peer"]]


def test_nonzero_with_nonempty_rows_still_partial(archive, monkeypatch):
    run = Mock(return_value=proc({"conversations": [{"conversationId": "c"}]}, 1))
    monkeypatch.setattr(subprocess, "run", run)
    assert DWSClient(archive[0]).fetch_conversation_list() == ([("c", "")], False)


def test_list_all_requires_exhaustion(archive, monkeypatch):
    payload = dict(success=True, paging=dict(sourceExhausted=True, truncated=False, hasMore=False),
                   result=dict(hasMore=False, conversationMessagesList=[
                       dict(openConversationId="c", singleChat=True, messages=[{"messageId": "m"}])]))
    run = Mock(side_effect=[proc(payload), proc(payload | {"paging": {}}), proc(payload, 7)])
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(archive[0])
    page = client.fetch_list_all("a", "b")
    assert page.complete and page.messages[0].kind == "direct"
    assert not client.fetch_list_all("a", "b").complete
    with pytest.raises(DwsError, match="partial_failure"):
        client.fetch_list_all("a", "b")


def test_cli_roundtrip(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DDB_ROOT", str(tmp_path))
    auth = proc(dict(success=True, data=AUTH))
    payload = dict(success=True, paging=dict(sourceExhausted=True, truncated=False, hasMore=False),
                   result=dict(hasMore=False, conversationMessagesList=[
                       dict(openConversationId="demo", messages=[dict(messageId="m", time=STOP, text="示例")])]))
    contact = proc({"result": [{"orgEmployeeModel": {"openDingTalkId": "demo-open"}}]})
    run = Mock(side_effect=[auth, contact, auth, proc(payload)])
    monkeypatch.setattr(subprocess, "run", run)

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["ddb", *args])
        assert cli.main() == 0
        return capsys.readouterr()

    command("init")
    report = command("sync", "--days", "7", "--end", STOP, "--cross-only")
    assert "跨会话" in report.err and not report.out
    assert "示例" in command("search", "示例").out
    assert json.loads(command("stats").out)["messages"] == 1
    assert run.call_count == 4


@pytest.mark.parametrize("wrapped", [True, False])
def test_self_lookup_init_and_sync(tmp_path, monkeypatch, wrapped):
    model = {"orgEmployeeModel": {"openDingTalkId": " open-self ", "userId": "123", "orgUserName": "本人"}}
    contact = proc({"result": [model] if wrapped else model})
    auth = proc({"data": AUTH | {"user_id": "123"}})
    run = Mock(side_effect=[auth, contact])
    monkeypatch.setattr(subprocess, "run", run)
    client = DWSClient(Config(tmp_path))
    cfg = sync.run_init(Config(tmp_path), client=client)
    assert run.call_args.args[0][1:] == ["contact", "user", "get-self", "--format", "json",
                                        "--profile", cfg.bound_profile]
    assert (client.employee_user_id, client.employee_name) == ("123", "本人")
    assert load_config(tmp_path).self_sender_ids == cfg.self_sender_ids == ("123", "open-self")
    reader = Mock()
    reader.fetch_list_all.return_value = Page([Message(
        {"senderOpenDingTalkId": "open-self", "messageId": "m", "time": STOP}, "c")], True)
    sync.run_sync(cfg, days=1, end=STOP, cross_only=True, client=reader)
    reader.get_self_open_id.assert_not_called()
    with db.open_ro(cfg.db_path) as conn:
        assert json.loads(db.get_meta(conn, "self_sender_ids")) == ["123", "open-self"]
        assert conn.execute("SELECT is_self FROM messages").fetchone()[0] == 1
        assert conn.execute("SELECT my_message_count FROM conversations").fetchone()[0] == 1


@pytest.mark.parametrize("payload", [{"error": {"code": "FORBIDDEN"}}, {"result": []},
                                     {"result": {"orgEmployeeModel": {"openDingTalkId": 7}}}])
def test_optional_directory_lookup(tmp_path, payload, monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(return_value=proc(payload)))
    assert DWSClient(Config(tmp_path, bound_profile=BOUND)).get_self_open_id() == ""


@pytest.mark.parametrize("models,expected", [
    ([{"userId": "other", "openDingTalkId": "wrong"}], ""),
    ([{"orgUserId": "other", "userId": "123", "openDingTalkId": "wrong"}], ""),
    ([{"corpId": "other", "openDingTalkId": "wrong"}], ""),
    ([{"openDingTalkId": "one"}, {"openDingTalkId": "two"}], ""),
    ([{"corpId": "other", "openDingTalkId": "wrong"},
      {"corpId": "demo", "orgUserId": 123, "openDingTalkId": " one "},
      {"openDingTalkId": "one"}], "one"),
])
def test_directory_requires_single_matching_identity(tmp_path, monkeypatch, models, expected):
    client = DWSClient(Config(tmp_path, bound_profile="demo:123"))
    run = Mock(return_value=proc({"data": {"result": [{"orgEmployeeModel": m} for m in models]}}))
    monkeypatch.setattr(subprocess, "run", run)
    assert client.get_self_open_id() == expected
    assert run.call_args.args[0][-2:] == ["--profile", "demo:123"]
    if not expected:
        assert client.employee_user_id == client.employee_name == ""


@pytest.mark.parametrize("action", ["init", "sync"])
def test_discovery_keeps_persisted_identity_despite_environment(archive, monkeypatch, action):
    cfg, client = archive
    write_identity(replace(cfg, self_name="人工", self_sender_ids=("demo-user", "manual")))
    with db.open_rw(cfg.db_path) as conn:
        conn.execute("UPDATE meta SET value=? WHERE key='self_sender_ids'", (json.dumps(["demo-user", "db-id"]),))
        conn.execute("UPDATE meta SET value='人工' WHERE key='self_name'")
    client.get_self_open_id.return_value = "verified"
    with monkeypatch.context() as env:
        env.setenv("DDB_SELF_SENDER_IDS", "temporary")
        env.setenv("DDB_SELF_NAME", "临时")
        runtime = load_config(cfg.root)
        assert runtime.self_sender_ids == ("temporary",) and runtime.self_name == "临时"
        if action == "init":
            sync.run_init(runtime, client=client)
        else:
            client.fetch_list_all.return_value = Page([
                Message({"senderId": sender, "messageId": sender, "time": STOP}, "c")
                for sender in ("verified", "temporary")], True)
            sync.run_sync(runtime, days=1, end=STOP, client=client, cross_only=True)
    saved = load_config(cfg.root)
    assert saved.self_sender_ids == ("demo-user", "manual", "db-id", "verified")
    assert saved.self_name == "人工"
    with db.open_ro(cfg.db_path) as conn:
        assert json.loads(db.get_meta(conn, "self_sender_ids")) == list(saved.self_sender_ids)
        assert db.get_meta(conn, "self_name") == "人工"
        assert db.get_meta(conn, "self_open_id") == "verified"
        if action == "sync":
            for table, name in (("messages", "sender_name"), ("contacts", "display_name")):
                rows = conn.execute(f"SELECT sender_id,{name},is_self FROM {table}")
                assert {tuple(row) for row in rows} == {("verified", "人工", 1), ("temporary", "", 0)}


@pytest.mark.parametrize("action", ["init", "sync"])
def test_manual_id_removal_recomputes_with_cached_open_id(archive, action):
    cfg, client = archive
    client.get_self_open_id.return_value = "verified"
    saved = sync.run_init(cfg, client=client, self_sender_ids=("wrong",))
    with db.open_rw(cfg.db_path) as conn:
        db.ingest(conn, {"senderId": "wrong"}, cid="c", mid="m", tm=STOP)
        assert conn.execute("SELECT is_self FROM messages").fetchone()[0] == 1
    write_identity(replace(saved, self_sender_ids=("demo-user", "verified")))
    if action == "init":
        sync.run_init(load_config(cfg.root), client=client)
    else:
        sync.run_sync(load_config(cfg.root), days=1, end=STOP, client=client, cross_only=True)
    with db.open_ro(cfg.db_path) as conn:
        assert json.loads(db.get_meta(conn, "self_sender_ids")) == ["demo-user", "verified"]
        assert conn.execute("SELECT is_self FROM messages").fetchone()[0] == 0
        assert conn.execute("SELECT is_self FROM contacts").fetchone()[0] == 0
        assert conn.execute("SELECT my_message_count FROM conversations").fetchone()[0] == 0


def test_sync_never_uses_self_as_direct_fallback(archive):
    cfg, client = archive
    client.fetch_conversation_list.return_value = ([
        {"conversationId": "c", "singleChat": True, "peerOpenDingTalkId": "demo-user"}], True)
    sync.run_sync(cfg, days=1, end=STOP, client=client)
    client.fetch_chat_messages.assert_called_once()
    assert client.fetch_chat_messages.call_args.kwargs["peer_id"] == ""


def test_cli_search_profile_mismatch_keeps_legacy_schema(legacy, monkeypatch, capsys):
    monkeypatch.setenv("DDB_ROOT", str(legacy.root))
    monkeypatch.setenv("DDB_BOUND_PROFILE", "demo:other")
    monkeypatch.setattr(sys, "argv", ["ddb", "search", "测试"])
    assert cli.main() == 1
    assert "配置与归档绑定身份不一致" in capsys.readouterr().err
    with db.open_ro(legacy.db_path) as conn:
        assert db.needs_upgrade(conn)


def test_increment_repairs_self_without_refetching_old_messages(legacy):
    client = Mock()
    client.get_self_open_id.return_value = "open-self"
    client.fetch_list_all.return_value = Page([], True)
    stats = sync.run_sync(legacy, client=client, end=STOP, cross_only=True)
    assert stats["messages"] == stats["attachments"] == 2
    assert stats["cross_floor"] == 1420041600
    assert client.fetch_list_all.call_args.args[0].startswith("2015-04-")
    client.get_self_open_id.assert_called_once_with("demo:123")
    assert load_config(legacy.root).self_sender_ids == ("123", "open-self")
    with db.open_ro(legacy.db_path) as conn:
        assert json.loads(db.get_meta(conn, "self_sender_ids")) == ["123", "open-self"]
        assert tuple(conn.execute("SELECT message_count,my_message_count FROM conversations").fetchone()) == (2, 1)
        assert [r[0] for r in conn.execute("SELECT is_self FROM messages ORDER BY id")] == [1, 0]
        assert dict(conn.execute("SELECT sender_id,is_self FROM contacts")) == {"open-self": 1, "peer": 0}
        assert dict(conn.execute("SELECT resource_id,status FROM attachments")) == {"a": "pending", "b": "pending"}
