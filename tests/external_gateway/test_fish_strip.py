"""GW-STRIP-FISHAUDIO-METADATA-1: Fish Audio top-level metadata is stripped.

Pure offline: no server, no ports, no network, no LLM. Covers:
  - ``parse_chat_request`` drops session_id / user_id / fishaudio_extra_body
    from ``InternalReq.passthrough`` (and ``to_raw_request``).
  - ``_merge_passthrough`` drops the same three keys even when handed a
    passthrough mapping directly (second line of defence).
  - Normal unknown keys still ride the passthrough untouched.
  - Nothing about the three keys (names or values) enters log records.
"""

import logging

from src.external_gateway.backends import _merge_passthrough
from src.external_gateway.openai_shim import FISH_EXTRA_KEYS
from src.external_gateway.openai_shim import parse_chat_request


def _body(**over):
    body = {
        "model": "model-a",
        "messages": [{"role": "user", "content": "hello"}],
    }
    body.update(over)
    return body


def test_fish_extra_keys_constant():
    assert FISH_EXTRA_KEYS == frozenset({"session_id", "user_id", "fishaudio_extra_body"})


def test_parse_strips_fish_keys_but_keeps_normal_unknown():
    req = parse_chat_request(
        _body(
            session_id="fish_123",
            user_id="u_456",
            fishaudio_extra_body={"foo": "bar"},
            legit_extra="keep-me",
        )
    )
    assert "session_id" not in req.passthrough
    assert "user_id" not in req.passthrough
    assert "fishaudio_extra_body" not in req.passthrough
    # Normal unknown fields still ride the passthrough untouched.
    assert req.passthrough.get("legit_extra") == "keep-me"
    raw = req.to_raw_request()
    assert "session_id" not in raw
    assert "user_id" not in raw
    assert "fishaudio_extra_body" not in raw
    assert raw.get("legit_extra") == "keep-me"


def test_parse_without_fish_keys_unchanged():
    req = parse_chat_request(_body(custom_tool_opt={"a": 1}))
    assert req.passthrough == {"custom_tool_opt": {"a": 1}}


def test_merge_passthrough_strips_fish_keys_directly():
    payload = {"model": "m", "stream": False}
    out = _merge_passthrough(
        payload,
        {
            "session_id": "fish_123",
            "user_id": "u_456",
            "fishaudio_extra_body": {"foo": "bar"},
            "tools": [{"type": "function"}],
        },
    )
    assert "session_id" not in out
    assert "user_id" not in out
    assert "fishaudio_extra_body" not in out
    assert out["tools"] == [{"type": "function"}]
    assert out["model"] == "m"


def test_no_fish_identifiers_in_logs(caplog):
    builders_logger = logging.getLogger("soul_os.external_gateway.backends")
    with caplog.at_level(logging.INFO, logger=builders_logger.name):
        req = parse_chat_request(
            _body(session_id="fish_123", user_id="u_456", fishaudio_extra_body={"foo": "bar"})
        )
        _merge_passthrough({"model": "m"}, dict(req.passthrough))
        _merge_passthrough(
            {"model": "m"},
            {"session_id": "fish_123", "user_id": "u_456"},
        )
    for record in caplog.records:
        text = record.getMessage()
        assert "fish_123" not in text
        assert "u_456" not in text
        assert "session_id" not in text
        assert "fishaudio_extra_body" not in text
