"""Read-only DWS commands and local resource downloads. Never echo subprocess output."""
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


class DwsError(RuntimeError):
    def __init__(self, code, message=""):
        self.code = code
        super().__init__(message or code)


def _is_entitlement_error(text):
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    return isinstance(text, str) and any(code in text.lower() for code in (
        "消息搜索权益", "search_entitlement", "searchrightsdenied"))


@dataclass
class Message:
    raw: dict
    cid: str
    kind: str = "unknown"
    title: str = ""


@dataclass
class Page:
    messages: list[Message]
    complete: bool
    next_cursor: str = ""
    has_more: bool = False


def _objects(rows):
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise DwsError("invalid_envelope")
    return rows


def _cid(row):
    return row.get("openConversationId") or row.get("conversationId")


def _directory_items(rows):
    items = []
    for row in _objects(rows):
        cid = _cid(row)
        name = row.get("conversationName") or row.get("name") or row.get("title") or ""
        if not cid or not isinstance(cid, str) or not isinstance(name, str):
            raise DwsError("invalid_envelope")
        items.append((cid, name))
    return items


def _message(raw, cid, kind, title):
    cid = _cid(raw) or cid
    if not isinstance(cid, str) or not cid:
        raise DwsError("missing_conversation")
    if isinstance(raw.get("singleChat"), bool):
        kind = "direct" if raw["singleChat"] else "group"
    return Message(raw, cid, kind, raw.get("conversationTitle") or title or "")


def _native_bin(binary):
    path = Path(shutil.which(binary) or binary)
    if os.name == "nt" and path.name.lower() == "dws.cmd":
        exe = path.parent / "node_modules/dingtalk-workspace-cli/vendor/dws.exe"
        if exe.is_file():
            return str(exe)
    return str(path)


class DWSClient:
    def __init__(self, config, profile=None):
        self.root = config.root
        self.bin = _native_bin(config.dws_bin)
        self.profile = profile or config.bound_profile

    def _request(self, args, *, profile=None, allow_partial=False):
        if args[0] == "chat":
            profile = self.profile
            if not profile:
                raise DwsError("profile_missing")
        argv = [self.bin, *args, "--format", "json"]
        if profile:
            argv.extend(["--profile", profile])
        if self.bin.lower().endswith((".cmd", ".bat")):
            if any(c in arg for arg in argv[1:] for c in '\r\n"&|<>^%!()'):
                raise DwsError("unsafe_batch_argument", "批处理参数不安全，请使用 dws.exe")
        download = args[:2] in (["chat", "+messages-resource-download"], ["chat", "+messages-mget"])
        for attempt in range(3):
            try:
                result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                        cwd=self.root, timeout=180,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired as exc:
                raise DwsError("client_timeout") from exc
            except OSError as exc:
                raise DwsError("process_error", "无法启动 dws，请检查安装和路径") from exc
            if result.returncode and any(_is_entitlement_error(s) for s in (result.stdout, result.stderr)):
                raise DwsError("search_entitlement_required", "当前账号暂无跨会话历史消息搜索权益")
            try:
                obj = json.loads(result.stdout or result.stderr)
            except ValueError as exc:
                raise DwsError("invalid_json") from exc
            if isinstance(obj, list) and args[:3] == ["contact", "user", "get-self"]:
                obj = {"result": obj}
            if not isinstance(obj, dict):
                raise DwsError("invalid_envelope")
            error = obj.get("error")
            has_error = isinstance(error, dict) or bool(error)
            partial = (result.returncode == 7 or obj.get("outcome") == "partial_failure"
                       or (download and (obj.get("partial") or obj.get("complete") is False))
                       or (result.returncode != 0 and not has_error
                           and any(isinstance(obj.get(k), list) and obj[k]
                                   for k in ("messages", "conversations", "groups"))))
            try:
                err = json.loads(result.stderr or b"{}")
            except ValueError:
                err = {}
            payloads = [item for item in (obj, err) if isinstance(item, dict)]
            fields = ("error", "message", "errorMessage", "error_message", "reason",
                      "code", "errorCode", "error_code", "server_error_code")
            for payload in payloads:
                if isinstance(payload.get("error"), dict):
                    payloads.append(payload["error"])
                if any(_is_entitlement_error(payload.get(k)) for k in fields):
                    raise DwsError("search_entitlement_required", "当前账号暂无跨会话历史消息搜索权益")
            is_timeout = any(str(x.get(k)).lower() == "upstream_execution_timeout"
                             for x in payloads for k in fields)
            retry = is_timeout or any(x.get("retryable") is True for x in payloads)
            if (not result.returncode and not partial and not has_error and not retry
                    and obj.get("success") is not False and obj.get("ok") is not False
                    and obj.get("outcome") not in ("error", "failure")):
                return obj, False
            if download:
                if allow_partial and partial:
                    return obj, True
                for payload in reversed(payloads):
                    code = payload.get("code") or payload.get("errorCode") or payload.get("error_code")
                    if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", code):
                        raise DwsError(code)
                raise DwsError("download_failed")
            if retry and attempt < 2:
                time.sleep((2, 5)[attempt])
                continue
            if partial and allow_partial:
                return obj, True
            if retry:
                raise DwsError("upstream_execution_timeout" if is_timeout else "retryable_error")
            data = obj.get("data", obj)
            if args[0] == "auth":
                if isinstance(data, dict) and data.get("authenticated") is False:
                    return obj, False
                raise DwsError("profile_unauthenticated", "无法确认登录状态，请先执行 dws auth login")
            raise DwsError("partial_failure" if partial else f"dws_exit_{result.returncode}")

    def call(self, args):
        partial_ledger = args[:2] == ["chat", "+messages-mget"] and "--download-resources" in args
        if not partial_ledger and args[:2] != ["chat", "+messages-resource-download"]:
            raise ValueError("仅支持附件下载命令")
        obj, partial = self._request(args, allow_partial=partial_ledger)
        return obj | {"partial": True} if partial else obj

    def get_self_open_id(self, profile=None):
        self.employee_user_id = self.employee_name = ""
        profile = profile or self.profile
        corp, _, user = profile.partition(":")
        if not corp or not user or ":" in user:
            return ""

        def employees(value):
            if isinstance(value, list):
                for item in value:
                    yield from employees(item)
            elif isinstance(value, dict):
                if any(key in value and str(value[key]) != expected for key, expected in (
                        ("userId", user), ("orgUserId", user), ("corpId", corp))):
                    return
                if "openDingTalkId" in value:
                    yield value
                for key in ("result", "data", "orgEmployeeModel"):
                    if key in value:
                        yield from employees(value[key])

        try:
            obj, _ = self._request(["contact", "user", "get-self"], profile=profile)
        except DwsError:
            return ""
        candidates = {}
        for employee in employees(obj):
            oid = employee.get("openDingTalkId")
            if isinstance(oid, str) and oid.strip():
                candidates.setdefault(oid.strip(), employee)
        if len(candidates) != 1:
            return ""
        oid, employee = candidates.popitem()
        self.employee_user_id = str(employee.get("userId") or employee.get("orgUserId") or "")
        self.employee_name = str(employee.get("orgUserName") or "")
        return oid

    def get_auth_status(self, profile=None):
        obj, _ = self._request(["auth", "status"], profile=profile)
        data = obj.get("data", obj)
        if not isinstance(data, dict):
            raise DwsError("invalid_envelope")
        status = {key: str(data.get(key) or "") for key in ("corp_id", "corp_name", "user_id", "user_name")}
        status["authenticated"] = data.get("authenticated") is True
        status["profile"] = data.get("profile") or profile or (
            f"{status['corp_id']}:{status['user_id']}" if status["corp_id"] and status["user_id"] else "")
        return status

    def verify_profile(self, bound_profile):
        if not bound_profile:
            raise DwsError("profile_missing", "请先运行 ddb init")
        status = self.get_auth_status(bound_profile)
        if not status["authenticated"]:
            raise DwsError("profile_unauthenticated", "请先执行 dws auth login")
        if (not status["corp_id"] or not status["user_id"]
                or bound_profile != f"{status['corp_id']}:{status['user_id']}"):
            raise DwsError("profile_mismatch", "登录身份与归档不符")
        self.profile = bound_profile

    def fetch_list_all(self, start_str, end_str, cursor="0", limit=100, page_limit=100):
        args = ["chat", "message", "list-all", "--start", start_str, "--end", end_str,
                "--page-all", "--limit", str(limit), "--page-limit", str(page_limit)]
        if cursor and cursor != "0":
            args += ["--cursor", cursor]
        obj, _ = self._request(args)
        paging, result = obj.get("paging"), obj.get("result")
        if obj.get("success") is not True or not isinstance(paging, dict) or not isinstance(result, dict):
            raise DwsError("invalid_envelope")
        messages = []
        for bucket in _objects(result.get("conversationMessagesList")):
            single = bucket.get("singleChat")
            kind = ("direct" if single else "group") if isinstance(single, bool) else "unknown"
            messages.extend(_message(m, _cid(bucket), kind, bucket.get("title"))
                            for m in _objects(bucket.get("messages")))
        complete = (paging.get("sourceExhausted") is True and paging.get("truncated") is False
                    and paging.get("hasMore") is False and result.get("hasMore") is False)
        return Page(messages, complete, str(result.get("nextCursor") or paging.get("lastCursor") or ""),
                    paging.get("hasMore") is True or result.get("hasMore") is True)

    def fetch_recent_conversations(self, start_iso, end_iso):
        obj, partial = self._request(["chat", "+recent-conversations", "--start", start_iso, "--end",
                                      end_iso, "--limit", "100", "--page-limit", "500"], allow_partial=True)
        data = obj.get("data")
        if not isinstance(data, dict):
            raise DwsError("invalid_envelope")
        rows = data.get("succeeded", data.get("conversations", [])) if partial else data.get("conversations")
        if isinstance(rows, dict):
            rows = rows.get("conversations")
        items = [c for row in _objects(rows) for c in _objects(row.get("conversations", [row]))]
        if any(not _cid(c) for c in items):
            raise DwsError("missing_conversation")
        meta = obj.get("meta")
        pagination = meta.get("pagination") if isinstance(meta, dict) else None
        complete = (not partial and obj.get("ok") is True and obj.get("outcome") == "success"
                    and data.get("complete") is True
                    and isinstance(pagination, dict) and pagination.get("endpoint_exhausted") is True)
        return items, complete

    def _directory(self, args):
        obj, partial = self._request(["chat", *args], allow_partial=True)
        items = _directory_items(obj.get("conversations"))
        return items, not (partial or obj.get("complete") is False or
                           any(obj.get(k) for k in ("partial", "truncated", "hasMore", "failures")))

    def fetch_conversation_list(self, limit=100, page_limit=50):
        return self._directory(["+conversation-list", "--page-all", "--limit", str(limit),
                                "--page-limit", str(page_limit)])

    def fetch_unread_chats(self):
        return self._directory(["+unread-chats"])

    def fetch_my_groups(self, limit=200, page_limit=50):
        obj, partial = self._request(["chat", "+my-groups", "--page-all", "--limit", str(limit),
                                      "--page-limit", str(page_limit)], allow_partial=True)
        items = _directory_items(obj.get("groups", obj.get("conversations")))
        complete = (not partial and obj.get("complete") is True and obj.get("hasMore") is False
                    and not obj.get("partial") and not obj.get("truncated") and not obj.get("failures"))
        return [(cid, name, "group") for cid, name in items], complete

    def fetch_chat_messages(self, cid, start_iso, end_iso, kind="group", peer_id=None, page_limit=100, title=""):
        def fetch(flag, value):
            return self._request(["chat", "+chat-messages", flag, value, "--start", start_iso,
                                  "--end", end_iso, "--order", "asc", "--page-all",
                                  "--page-limit", str(page_limit)], allow_partial=True)

        try:
            obj, partial = fetch("--group", cid)
        except DwsError as exc:
            if kind != "direct" or not peer_id or exc.code in (
                    "unsafe_batch_argument", "client_timeout", "upstream_execution_timeout", "retryable_error"):
                raise
            obj, partial = fetch("--open-dingtalk-id", peer_id)
        messages = [_message(m, cid, kind, title) for m in _objects(obj.get("messages"))]
        if any(m.cid != cid for m in messages):
            raise DwsError("unexpected_conversation")
        exhausted = all(obj.get(k) is False for k in ("partial", "truncated", "hasMore"))
        failures, count = obj.get("failures"), obj.get("failedCount")
        ok = not partial and obj.get("complete") is True and count == 0 and not failures
        reactions_only = (obj.get("paginationKnown") is True and obj.get("stopReason") in ("source_complete", "range_end")
                          and isinstance(failures, list) and count == len(failures) and count > 0
                          and all(isinstance(f, dict) and f.get("stage") == "reaction" for f in failures))
        return Page(messages, exhausted and type(count) is int and (ok or reactions_only),
                    has_more=obj.get("truncated") is True or obj.get("hasMore") is True)
