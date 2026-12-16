"""Archive complete slices and their contiguous watermarks in one transaction."""
import json
import os
import re
from dataclasses import replace
from datetime import datetime, timedelta
from time import time_ns

from . import db
from .config import read_settings, write_identity
from .dws_client import DWSClient, DwsError
from .lock import SyncLock
from .normalizer import SHANGHAI, parse_time

HISTORY_START = datetime(2015, 1, 1, tzinfo=SHANGHAI)
OVERLAP = 5 * 60
CROSS_WINDOW = 30 * 86400
CONV_WINDOW = 90 * 86400
WINDOW = CROSS_WINDOW
MAX_PAGES = 100
_FAILURES = (RuntimeError, ValueError, TypeError, KeyError, OverflowError, OSError)


def _self_open_id(client, bound):
    try:
        value = client.get_self_open_id(bound)
        return value.strip() if isinstance(value, str) else ""
    except Exception:
        # Directory access is optional and must not block chat archival.
        return ""


def _persisted_identity(conn, config, discovered):
    settings = read_settings(config.root)
    previous = json.loads(db.get_meta(conn, "self_sender_ids", "[]")) if conn else []
    name = db.get_meta(conn, "self_name") if conn else ""
    ids = previous
    if conn is None:
        # A new archive can also be initialized directly from a Config.
        if "DDB_SELF_SENDER_IDS" not in os.environ:
            ids = config.self_sender_ids
        if "DDB_SELF_NAME" not in os.environ:
            name = config.self_name
    ids = settings.get("self_sender_ids", ids)
    if isinstance(ids, str):
        ids = [item.strip() for item in ids.split(",")]
    # Merge both stores on discovery. On later runs an edited TOML list can remove IDs.
    if discovered:
        ids = [*ids, *previous, discovered]
    ids = tuple(dict.fromkeys(str(i) for i in ids if i))
    return replace(config, self_name=settings.get("self_name", name), self_sender_ids=ids), previous


def run_init(config, *, profile=None, self_name=None, self_sender_ids=(), client=None):
    client = client or DWSClient(config)
    status = client.get_auth_status(profile)
    if not status.get("authenticated"):
        raise ValueError("请先执行 dws auth login 扫码授权")
    corp, user = status.get("corp_id"), status.get("user_id")
    if not corp or not user or ":" in str(corp) or ":" in str(user):
        raise ValueError("登录信息缺少有效的企业或用户 ID")
    bound = f"{corp}:{user}"
    if config.bound_profile and config.bound_profile != bound:
        raise ValueError("配置已绑定其他账号，拒绝覆盖")
    open_id = _self_open_id(client, bound)
    with SyncLock(config.lock_path):
        with db.open_rw(config.db_path) as conn:
            existing = conn if conn.execute("PRAGMA table_info(meta)").fetchone() else None
            known = db.get_meta(conn, "self_open_id") if existing else ""
            saved, previous = _persisted_identity(existing, config, open_id if open_id != known else "")
            ids = dict.fromkeys(str(i) for i in (user, *saved.self_sender_ids, *self_sender_ids, open_id) if i)
            name = self_name if self_name is not None else saved.self_name or status.get("user_name", "")
            config = replace(saved, bound_profile=bound, self_name=name, self_sender_ids=tuple(ids))
            db.init_schema(conn, config)
            if open_id:
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('self_open_id',?)", (open_id,))
            elif known and known not in ids:
                conn.execute("DELETE FROM meta WHERE key='self_open_id'")
            if set(previous) != set(ids) or (open_id and open_id != known):
                db.recompute_self_flags(conn, config.self_sender_ids)
        write_identity(config)
    return config


def _dt(seconds):
    return datetime.fromtimestamp(seconds, SHANGHAI)


def _target(days, since, full, stop):
    if sum((days is not None, since is not None, bool(full))) > 1:
        raise ValueError("--days、--since、--full 互斥")
    if days is not None:
        if type(days) is not int or days < 1:
            raise ValueError("--days 必须为正整数")
        start = stop - timedelta(days=days)
    elif since is not None:
        if isinstance(since, str) and not re.match(r"^\d{4}-\d\d-\d\d(?:[T ]|$)", since):
            raise ValueError("--since 需要 YYYY-MM-DD 或 ISO 时间")
        start = parse_time(since)
    elif full:
        start = HISTORY_START
    else:
        return None
    if start >= stop:
        raise ValueError("起点必须早于结束时间")
    return int(start.timestamp())


def _watermark(conn, key):
    row = conn.execute("SELECT value FROM sync_watermarks WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _advance(conn, key, stop):
    conn.execute("INSERT INTO sync_watermarks VALUES (?,?) ON CONFLICT(key) "
                 "DO UPDATE SET value=max(value,excluded.value)", (key, stop))


def _check_range(floor, scan, target, stop):
    if (floor is not None and stop < floor) or (target is not None and scan is not None and target > scan):
        raise ValueError("同步范围与已有水位不连续，请直接运行 ddb sync 衔接增量或调整范围")


def _scan(conn, client, config, target, stop, run_id, progress, conversation=None, active=None,
          runtime_ids=()):
    """Use second boundaries. Adjacent requests share the boundary, deduped by cid/mid."""
    if conversation:
        cid = conversation["cid"]
        low, high = "conv_floor:" + cid, "conv:" + cid
    else:
        low, high = "cross_floor", "cross_scan"
    floor, scan = _watermark(conn, low), _watermark(conn, high)
    window = CONV_WINDOW if conversation else CROSS_WINDOW
    if conversation:
        _check_range(floor, scan, target, stop)
    identity = config.self_name, config.self_sender_ids
    timeout_splits = 0
    probing = probe_read = False

    def fetch(a, b, cursor="0"):
        if conversation:
            peer = conversation["peer_id"]
            if peer in config.self_sender_ids or peer in runtime_ids:
                peer = ""
            return client.fetch_chat_messages(cid, _dt(a).isoformat(), _dt(b).isoformat(),
                                              kind=conversation["kind"], peer_id=peer,
                                              title=conversation["title"])
        return client.fetch_list_all(_dt(a).strftime("%Y-%m-%d %H:%M:%S"),
                                     _dt(b).strftime("%Y-%m-%d %H:%M:%S"), cursor=cursor)

    def split(a, b, backwards):
        mid = (a + b) // 2
        parts = [(a, mid), (mid, b)]
        for left, right in reversed(parts) if backwards else parts:
            piece(left, right, backwards)

    def piece(a, b, backwards):
        nonlocal timeout_splits, probe_read
        if not conversation:
            progress(f"跨会话 {_dt(a):%Y-%m-%d %H:%M:%S} → {_dt(b):%Y-%m-%d %H:%M:%S}")
        try:
            page = fetch(a, b)
        except DwsError as exc:
            if (exc.code in ("client_timeout", "upstream_execution_timeout")
                    and timeout_splits < 20 and b - a >= 120):
                timeout_splits += 1
                progress("请求超时，自动二分缩窗重试")
            elif (not conversation and backwards and exc.code == "search_entitlement_required"
                  and b - a > 86400):
                progress("缩小跨会话窗口，定位消息搜索权益边界")
            else:
                raise
            return split(a, b, backwards)
        if not page.complete and b - a > 1:
            if conversation and not page.has_more:
                raise DwsError("incomplete_conversation")
            return split(a, b, backwards)
        seen = {"0"}
        with conn:
            count = 0
            touched = set()
            while True:
                for msg in page.messages:
                    if conversation and msg.cid != cid:
                        raise DwsError("unexpected_conversation")
                    db.ingest(conn, msg.raw, cid=msg.cid, title=msg.title, kind=msg.kind,
                              detailed=bool(conversation), identity=identity, touched=touched)
                    if active is not None:
                        active.add(msg.cid)
                    count += 1
                if page.complete:
                    break
                cursor = str(page.next_cursor or "").strip()
                if conversation or not page.has_more or not cursor or cursor in seen or len(seen) >= MAX_PAGES:
                    raise DwsError("cursor_not_exhausted")
                seen.add(cursor)
                page = fetch(a, b, cursor)
            db.refresh_conversations(conn, touched)
            if probing:
                probe_read = True
            else:
                conn.execute("INSERT INTO sync_watermarks VALUES (?,?) ON CONFLICT(key) "
                             "DO UPDATE SET value=min(value,excluded.value)", (low, a))
                _advance(conn, high, b)
            conn.execute("UPDATE sync_runs SET fetched=fetched+? WHERE id=?", (count, run_id))

    def backfill(lower, right):
        while right > lower:
            left = max(lower, right - window)
            piece(left, right, True)
            right = left

    scope = high if conversation else "cross"
    start = target if target is not None else max(floor, scan - OVERLAP)
    try:
        if scan is not None and (scan < stop or (target is None and scan == stop)):
            left = max(start, scan - OVERLAP)
            try:
                while left < stop:
                    right = min(stop, left + window)
                    piece(left, right, False)
                    left = right
            except DwsError as exc:
                if conversation or scan == stop or exc.code != "search_entitlement_required":
                    raise
                # A readable suffix cannot bridge the gap at the old continuous watermark.
                start = scan
                probing = True
                recent = _watermark(conn, "recent_scan") or scan
                backfill(max(scan, recent - OVERLAP), stop)
                raise
            if not conversation:
                with conn:
                    conn.execute("DELETE FROM sync_watermarks WHERE key='recent_scan' AND value<=?", (stop,))
        if target is not None:
            backfill(target, stop if floor is None else floor)
    except _FAILURES as exc:
        code = getattr(exc, "code", type(exc).__name__)
        _gap(conn, scope, run_id, code, start, stop)
        if probe_read and code == "search_entitlement_required":
            with conn:
                _advance(conn, "recent_scan", stop)
        if not conversation:
            raise
        return False
    _gap(conn, scope, run_id)
    return True


def _gap(conn, scope, run_id, note="", start=None, stop=None):
    previous = conn.execute("SELECT note,target_start,target_end FROM sync_gaps WHERE scope=?", (scope,)).fetchone()
    old_note, old_start, old_stop = previous or ("", None, None)
    with conn:
        if note:
            if old_start is not None:
                start = old_start if start is None else min(start, old_start)
            if old_stop is not None:
                stop = old_stop if stop is None else max(stop, old_stop)
            conn.execute("INSERT OR REPLACE INTO sync_gaps VALUES (?,?,?,?,?)", (scope, note, run_id, start, stop))
        elif previous:
            if scope == "cross" or scope.startswith("conv:"):
                start = _watermark(conn, "cross_floor" if scope == "cross" else "conv_floor:" + scope[5:])
                stop = _watermark(conn, "cross_scan" if scope == "cross" else scope)
            if ((old_start is None or (start is not None and start <= old_start))
                    and (old_stop is None or (stop is not None and stop >= old_stop))):
                conn.execute("DELETE FROM sync_gaps WHERE scope=?", (scope,))
            else:
                note = old_note
        if scope.startswith("conv:"):
            conn.execute("UPDATE conversations SET sync_note=?,last_checked=? WHERE cid=?",
                         (note, time_ns(), scope[5:]))


def _discover(conn, client, start, stop, run_id, progress, active):
    gap = conn.execute("SELECT target_start FROM sync_gaps WHERE scope='recent'").fetchone()
    if gap and gap[0] is not None:
        start = min(start, gap[0])
    known = {r[0] for r in conn.execute("SELECT cid FROM conversations")} if active is not None else set()
    sources = [
        ("recent", lambda: client.fetch_recent_conversations(_dt(start).isoformat(), _dt(stop).isoformat())),
        ("directory", client.fetch_conversation_list),
        ("groups", client.fetch_my_groups),
        ("unread", client.fetch_unread_chats),
    ]
    for scope, fetch in sources:
        progress(f"发现会话 · {scope}")
        try:
            rows, complete = fetch()
            with conn:
                for row in rows:
                    if isinstance(row, dict):
                        cid = row.get("openConversationId") or row.get("conversationId")
                        if not cid:
                            raise ValueError("会话 ID 缺失")
                        kind = row.get("conversationType") or row.get("type")
                        peer = row.get("peerOpenDingTalkId") or row.get("openDingTalkId") or ""
                        direct = row.get("singleChat") or str(kind).lower() in ("direct", "single", "1")
                        db.remember(conn, cid, row.get("title") or row.get("conversationName") or row.get("name") or "",
                                    "direct" if direct else "unknown", peer)
                    else:
                        db.remember(conn, *row)
                        cid = row[0]
                    if active is not None and (scope not in ("directory", "groups") or cid not in known):
                        active.add(cid)
            note = "" if complete else "partial_failure"
        except _FAILURES as exc:
            note = getattr(exc, "code", type(exc).__name__)
        if scope == "recent":
            _gap(conn, scope, run_id, note, start, stop)
        else:
            _gap(conn, scope, run_id, note)


def run_sync(config, *, days=None, since=None, full=False, end=None, reconcile_limit=None,
             cross_only=False, client=None, progress=None):
    now = datetime.now(SHANGHAI).replace(microsecond=0)
    stop_dt = parse_time(end) if end is not None else now
    if stop_dt > now:
        raise ValueError("结束时间不能晚于当前时间")
    stop_dt = stop_dt.replace(microsecond=0)
    stop = int(stop_dt.timestamp())
    target = _target(days, since, full, stop_dt)
    if reconcile_limit is None:
        reconcile_limit = -1 if full else 50
    elif type(reconcile_limit) is not int or reconcile_limit < 1:
        raise ValueError("--reconcile-limit 必须为正整数")
    if not config.bound_profile or not config.db_path.is_file():
        raise ValueError("请先运行 ddb init")
    progress = progress or (lambda line: None)
    client = client or DWSClient(config)
    with SyncLock(config.lock_path), db.open_rw(config.db_path) as conn:
        if db.get_meta(conn, "bound_profile") != config.bound_profile:
            raise ValueError("配置与归档绑定身份不一致")
        scan = _watermark(conn, "cross_scan")
        if target is not None or end is not None:
            _check_range(_watermark(conn, "cross_floor"), scan, target, stop)
        cross_target = target
        if target is None:
            reference = scan if scan is not None else _watermark(conn, "conv_scan")
            if reference is None:
                raise ValueError("首次同步请先用 --days 7 试跑，或指定 --since / --full")
            if stop < reference:
                raise ValueError("结束时间早于已有水位")
            if scan is None:
                cross_target = max(int(HISTORY_START.timestamp()), reference - OVERLAP)
        client.verify_profile(config.bound_profile)
        with conn:
            db.ensure_schema(conn)
        known = db.get_meta(conn, "self_open_id")
        discovered = "" if known else _self_open_id(client, config.bound_profile)
        saved, previous = _persisted_identity(conn, config, discovered)
        ids = saved.self_sender_ids
        with conn:
            if discovered or set(previous) != set(ids):
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('self_sender_ids',?)", (json.dumps(ids),))
                db.recompute_self_flags(conn, ids)
                if discovered:
                    conn.execute("INSERT OR REPLACE INTO meta VALUES ('self_open_id',?)", (discovered,))
                    write_identity(saved)
                elif known and known not in ids:
                    conn.execute("DELETE FROM meta WHERE key='self_open_id'")
            run_id = conn.execute("INSERT INTO sync_runs DEFAULT VALUES").lastrowid
        # Archive projections use the saved identity. Also exclude runtime IDs from peer fallback.
        try:
            active = set() if reconcile_limit > 0 and not cross_only else None
            try:
                _scan(conn, client, saved, cross_target, stop, run_id, progress, active=active)
            except DwsError as exc:
                if cross_only or exc.code != "search_entitlement_required":
                    raise
                progress("已触及跨会话消息搜索权益边界，已记录缺口，将通过群列表与会话目录逐会话补齐历史")
            if not cross_only:
                recent = stop - 7 * 86400
                floor = _watermark(conn, "cross_floor")
                if floor is not None:
                    recent = max(recent, floor)
                if cross_target is not None:
                    recent = max(recent, cross_target)
                _discover(conn, client, recent, stop, run_id, progress, active)
                if active is not None:
                    active.update(r[0] for r in conn.execute(
                        "SELECT substr(scope,6) FROM sync_gaps WHERE scope LIKE 'conv:%'"))
                else:
                    active = set()
                conn.create_function("active", 1, active.__contains__)
                rows = conn.execute("""SELECT * FROM conversations ORDER BY active(cid) DESC, last_checked,
                    (SELECT max(ts_ms) FROM messages m WHERE m.cid=conversations.cid) DESC, cid LIMIT ?""",
                                    (reconcile_limit,)).fetchall()
                for i, conv in enumerate(rows, 1):
                    progress(f"会话对账 {i}/{len(rows)}")
                    cid = conv["cid"]
                    start = target
                    if start is None and _watermark(conn, "conv:" + cid) is None:
                        start = cross_target if cross_target is not None else recent
                    if not _scan(conn, client, saved, start, stop, run_id, progress, conv,
                                 runtime_ids=config.self_sender_ids):
                        progress(f"会话 {i} 未完成，已记录缺口")
        finally:
            with conn:
                conn.execute("UPDATE sync_runs SET finished_at=CURRENT_TIMESTAMP WHERE id=?", (run_id,))
        with conn:
            if not cross_only:
                _advance(conn, "conv_scan", stop)
            conn.execute("UPDATE sync_runs SET complete=NOT EXISTS(SELECT 1 FROM sync_gaps) WHERE id=?", (run_id,))
        stats = db.get_stats(conn)
        progress(f"归档 {stats['messages']} 条，待处理缺口 {stats['sync_gaps']} 个")
        return stats
