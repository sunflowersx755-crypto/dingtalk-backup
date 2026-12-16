import pytest

from dingtalk_backup.normalizer import (build_fts_query, extract_highlights, normalize,
                                       normalize_reactions, tokenize_cjk)


def test_cjk_prefix_and_literal_operators():
    assert tokenize_cjk("中文 Test_1") == "中 文 test_1"
    assert build_fts_query('中文 OR "Test_1"*') == '"中 文" "test_1"*'
    assert build_fts_query("* - ( )") == ""
    hit = extract_highlights("🌿中 文 abc_def", "中文 ABC_", 0)
    assert hit["matches"] == [(1, 4), (5, 9)]
    assert hit["fragments"][1] == dict(start=5, end=9, text="abc_", matches=[(0, 4)])


@pytest.mark.parametrize("time", [1609459200, "1609459200000", "2021-01-01T00:00:00Z", "2021-01-01 08:00:00"])
def test_timestamp_and_direct_identity(time):
    row = dict(messageId="m", conversationId="c", createTime=time, singleChat=True,
               sender={"userId": "demo", "openDingTalkId": "peer"}, text="你好")
    msg = normalize(row)
    assert msg["tm"] == "2021-01-01 08:00:00"
    assert msg["peer_id"] == "peer"
    assert not normalize(row, self_sender_ids=("demo",))["peer_id"]


def test_readable_nested_data():
    raw = dict(openMessageId="m", time="2020-02-01", text='{"card":{"title":"标题"}}',
               forwarded=[{"messages": [{"text": "转发"}]}], quotedMessage={"content": "引用"},
               resourceRefs=[dict(resourceIdType="fileId", resourceId="f")],
               resources=[dict(fileId="f", fileName="demo.txt"), dict(mediaId="i")])
    msg = normalize(raw, cid="demo")
    assert (msg["clean_text"], msg["quote_text"], msg["forward_text"]) == ("标题", "引用", "转发")
    assert len(msg["attachments"]) == 2
    assert msg["attachments"][0]["file_name"] == "demo.txt"
    assert "demo.txt" in msg["search_tokens"]


def test_reactions_deduplicate():
    assert normalize_reactions(dict(counts=[dict(emoji="👍", count=3)],
                                    details=[dict(emotion="👍", replyUsers=["A", "A", {"nick": "B"}])])) == [
        dict(emoji="👍", count=3, users=["A", "B"])]


def test_missing_id():
    with pytest.raises(ValueError):
        normalize({})


@pytest.mark.parametrize("noise", ["注意：如需下载使用dws chat message download-media命令下载",
                                    "注意: 如需下载使用 DWS chat download"])
def test_strip_download_prompt(noise):
    msg = normalize({"text": "保留\n" + noise + "\n下一行", "quotedMessage": {"text": "引用\n" + noise},
                     "forwarded": [{"text": noise}]}, cid="c", mid="m", tm="2026-01-01")
    assert msg["clean_text"] == "保留\n下一行"
    assert msg["quote_text"] == "引用" and not msg["forward_text"]
    assert msg["has_quote"] and not any(msg[k] for k in ("has_media", "has_forward", "has_reactions"))
    assert "dws" not in msg["search_tokens"]
