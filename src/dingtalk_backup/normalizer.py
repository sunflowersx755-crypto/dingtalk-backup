"""Plain text projections for local display and unicode61 indexing."""
import json
import re
from datetime import datetime, timedelta, timezone

SHANGHAI = timezone(timedelta(hours=8))
CJK = r"\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003347f\u3040-\u30ff\uac00-\ud7af"
_CHAR = re.compile(f"[{CJK}]")


def tokenize_cjk(text):
    return " ".join(_CHAR.sub(r" \g<0> ", text.lower()).split())


def _terms(query):
    return [t for t in re.findall(f"[{CJK}a-z0-9_]+", query.lower())
            if t not in {"and", "or", "not", "near"}]


def build_fts_query(raw_query):
    return " ".join(f'"{tokenize_cjk(t)}"' if _CHAR.search(t) else f'"{t}"*'
                    for t in _terms(raw_query))


def extract_highlights(text, raw_query, context_chars=60, *, location="body"):
    """Return half-open Unicode character offsets, including fragment-local spans."""
    if context_chars < 0:
        raise ValueError("上下文长度不能为负")
    spans = []
    for term in set(_terms(raw_query)):
        pattern = r"\W*".join(tokenize_cjk(term).split())
        if not _CHAR.match(term):
            pattern = rf"(?<![^\W{CJK}])" + pattern
        if _CHAR.search(term) and not _CHAR.match(term[-1]):
            pattern += rf"(?![^\W{CJK}])"
        spans.extend(m.span() for m in re.finditer(pattern, text, re.I))
    matches, fragments = [], []
    for a, b in sorted(spans):
        if matches and matches[-1][1] > a:
            matches[-1] = (matches[-1][0], max(b, matches[-1][1]))
        else:
            matches.append((a, b))
    for a, b in matches:
        left, right = max(0, a - context_chars), min(len(text), b + context_chars)
        if not fragments or fragments[-1]["end"] < left:
            fragments.append(dict(start=left, matches=[]))
        fragment = fragments[-1]
        fragment["end"] = right
        fragment["matches"].append((a - fragment["start"], b - fragment["start"]))
    for fragment in fragments:
        fragment["text"] = text[fragment["start"]:fragment["end"]]
    return dict(location=location, matches=matches, fragments=fragments)


def _readable(value):
    if isinstance(value, str):
        value = value.strip()
        if value.startswith(("{", "[")):
            try:
                return _readable(json.loads(value))
            except ValueError:
                pass
        return value
    if isinstance(value, dict):
        keys = ("title", "textContent", "text", "content", "card", "cardContent", "richText",
                "markdown", "summary", "description", "fileName", "messages", "forwarded",
                "forwardMessages", "quotedMessage")
        return "\n".join(dict.fromkeys(filter(None, (_readable(value.get(k)) for k in keys))))
    if isinstance(value, list):
        return "\n".join(filter(None, map(_readable, value)))
    return ""


def _attachments(raw, kind):
    items = {}
    for key in ("resourceRefs", "resources"):
        refs = raw.get(key) or []
        for ref in refs if isinstance(refs, list) else [refs]:
            if not isinstance(ref, dict):
                continue
            types = [ref.get(k) for k in ("type", "resourceIdType", "resourceType", "idType", "resource_type")]
            for typ in ("mediaId", "fileId"):
                rid = ref.get(typ)
                if not rid and typ in types:
                    rid = ref.get("resourceId") or ref.get("id") or ref.get("value") or ref.get("resource_id")
                if not rid:
                    continue
                default = kind if kind in {"audio", "image", "file", "video", "sticker"} else (
                    "file" if typ == "fileId" else "image")
                item = items.setdefault((typ, str(rid)), dict(resource_type=typ, resource_id=str(rid),
                                                            file_name="", media_kind=default))
                item["file_name"] = str(ref.get("fileName") or ref.get("file_name")
                                        or ref.get("name") or item["file_name"])
                media = ref.get("mediaKind") or ref.get("media_kind") or ref.get("kind")
                item["media_kind"] = media or next((t for t in types if t in ("image", "audio", "video", "file")),
                                                   item["media_kind"])
                if raw.get("isEmotion"):
                    item["media_kind"] = "sticker"
    return list(items.values())


def normalize_reactions(value):
    if isinstance(value, dict):
        value = (value.get("counts") or []) + (value.get("details") or [])
    groups = {}
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict):
            continue
        emoji = entry.get("emoji") or entry.get("emotion")
        if not isinstance(emoji, str) or not emoji:
            continue
        group = groups.setdefault(emoji, dict(emoji=emoji, count=0, users=[]))
        for user in entry.get("users") or entry.get("replyUsers") or []:
            name = (user.get("name") or user.get("nick")) if isinstance(user, dict) else user
            if name and isinstance(name, str) and name not in group["users"]:
                group["users"].append(name)
        try:
            count = int(entry.get("count", 1))
        except (ValueError, TypeError, OverflowError):
            count = 1
        group["count"] = max(group["count"], len(group["users"]), count)
    return list(groups.values())


def parse_time(value):
    if isinstance(value, (int, float)) or re.fullmatch(r"\d+(\.\d+)?", str(value)):
        n = float(value)
        return datetime.fromtimestamp(n / 1000 if n >= 1e11 else n, SHANGHAI)
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt.astimezone(SHANGHAI) if dt.tzinfo else dt.replace(tzinfo=SHANGHAI)


def clean(value, contacts_map=None):
    text = re.sub(r"\[图片消息\]\s*[（(]\s*mediaId\s*=[^)）]*[)）]", "[图片]", _readable(value), flags=re.I)
    text = re.sub(r"(?im)^[ \t]*资源\s+mediaId\s*[:：=]?\s*\S+[ \t]*(?:\r?\n|$)", "", text).strip()
    text = re.sub(r"注意[:：]\s*如需下载使用\s*dws\s+[^\n]+\n?", "", text, flags=re.I).strip()
    if contacts_map:
        text = re.sub(r"@([\w.:-]+)", lambda m: "@" + contacts_map.get(m[1], m[1]), text)
    return text


def sender_ids(raw):
    sender = raw.get("sender")
    info = sender if isinstance(sender, dict) else {}
    uid = str(raw.get("senderId") or info.get("senderId") or info.get("userId") or "")
    oid = str(raw.get("senderOpenDingTalkId") or info.get("openDingTalkId") or "")
    return uid, oid


def normalize(raw, *, cid=None, mid=None, tm=None, kind="unknown", title="", self_name="",
              self_sender_ids=(), contacts_map=None):
    cid = cid or raw.get("openConversationId") or raw.get("conversationId")
    mid = mid or raw.get("openMessageId") or raw.get("messageId")
    if not cid or not mid:
        raise ValueError("消息缺少会话或消息 ID")
    dt = parse_time(raw.get("createTime") or tm or raw.get("time"))
    sender = raw.get("sender")
    info = sender if isinstance(sender, dict) else {}
    uid, oid = sender_ids(raw)
    mine = bool(({uid, oid} - {""}).intersection(self_sender_ids))
    name = (sender if isinstance(sender, str) else info.get("name") or info.get("nick"))
    name = name or raw.get("senderName") or (self_name if mine else "")
    if isinstance(raw.get("singleChat"), bool):
        kind = "direct" if raw["singleChat"] else "group"

    quote = clean(raw.get("quotedMessage"), contacts_map)
    forward = clean(raw.get("forwardMessages") or raw.get("forwarded"), contacts_map)
    typ = str(raw.get("msgType") or raw.get("messageType") or raw.get("type") or "").lower()
    typ = {"picture": "image", "photo": "image", "pic": "image", "voice": "audio",
           "emotion": "sticker", "chatrecord": "forward", "actioncard": "card"}.get(typ, typ)
    if raw.get("isEmotion"):
        typ = "sticker"
    files = _attachments(raw, typ)
    body = clean(raw.get("text"), contacts_map) or clean(raw.get("content"), contacts_map)
    if not typ:
        typ = "forward" if forward else files[0]["media_kind"] if files else "text"
    labels = {"audio": "[语音]", "video": "[视频]", "image": "[图片]", "file": "[文件]",
              "sticker": "[表情]", "forward": "[转发消息]", "card": "[卡片]"}
    body = body or labels.get(typ, "[引用消息]" if quote else "[消息]")
    reactions = normalize_reactions(raw.get("reactions")) or normalize_reactions(raw.get("emotionReplyList"))
    return dict(cid=str(cid), mid=str(mid), kind=kind, title=raw.get("conversationTitle") or title,
                peer_id=(oid or uid) if kind == "direct" and not mine else "",
                sender_id=uid or oid, sender_name=name, is_self=int(mine), msg_type=typ,
                ts_ms=round(dt.timestamp() * 1000), tm=dt.strftime("%Y-%m-%d %H:%M:%S"), day=dt.date().isoformat(),
                clean_text=body, quote_text=quote, forward_text=forward, attachments=files,
                has_media=int(bool(files)), has_quote=int(bool(quote)), has_forward=int(bool(forward)),
                has_reactions=int(bool(reactions)), reactions_json=json.dumps(reactions, ensure_ascii=False),
                search_tokens=tokenize_cjk("\n".join([body, quote, forward, *(f["file_name"] for f in files)])),
                sender_tokens=tokenize_cjk(name))
