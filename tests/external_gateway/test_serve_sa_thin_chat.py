"""SA-THIN-CHAT-1 Fish chat/completions compatibility route (sandbox only).

Decision-complete scope: the product change is additive-only in
``scripts/serve_sa_thin.py`` (``mount_chat_completions_route`` mounts one
exact ``/{soul}/primary/v1/chat/completions`` route per ``RESPONSES_SOULS``
soul). The frozen gateway assembly, configs, ``:8000`` and every Frozen
contract are untouched. No server is started, no production port is bound,
no real request leaves the process, nothing under ``data/**`` is touched.

Transport is memory-only: the thin app is driven through ``TestClient``
(in-process, never a port). Upstream is a fake ``httpx.Client.post`` layer
(the ``test_thin_soul_overlay.py`` idiom, split by outgoing URL): the real
``PresetRoutingBackend`` / ``OllamaBackend`` chat path and the real native
``forward_responses_request`` path both run end to end. ``TestClient``
defines its own ``post``/``request``, so the class-level patch only diverts
the in-app upstream calls, never the test driver. Storage is sandbox-only:
tmp registry / presets / release copies. The only key material is a
synthetic sandbox token (``issue_credential``) plus a synthetic
``OLLAMA_API_KEY`` value. Sync tests only.

Coverage (ticket acceptance mapping):
  a. five souls x non-stream 200: the reply echoes the caller model while
     upstream runs the soul preset model at the preset base URL with the
     preset key (model rides through verbatim, preset wins upstream);
  b. an unknown caller model string still answers 200 (never a refusal)
     with a model-passthrough audit line, upstream on the preset model;
  c. stream:true answers standard SSE ``text/event-stream`` ending in a
     ``data: [DONE]`` frame;
  d. missing / wrong credential refuses 401 with zero upstream calls;
  e. an unknown soul (yua) refuses 404 with zero upstream calls;
  f. an SA-marked envelope body rides the frozen live loop (closed door ->
     403, zero upstream);
  g. the native /responses route still answers its upstream verbatim
     (the chat addition leaves it unaffected).
"""

from __future__ import annotations

import json
import socket

import httpx
import pytest
from fastapi.testclient import TestClient

import scripts.serve_sa_thin as thin_mod
from src.interfaces.credentials import issue_credential
from src.soul_access import api as sa_api
from src.soul_access import schema as sa_schema


OWNER = "sa-thin-chat-owner"
SCOPE = "owner_private"
SOULS = ("rem", "mai", "ruka", "akane", "mahiru")
PRESET = "primary"
MODEL = "deepseek-v4.1-flash:1017"
BASE_URL = "https://sa-thin-chat.invalid"
KEY_REF = "OLLAMA_API_KEY"
FAKE_KEY = "sa-thin-chat-sandbox-fake-key"
FAKE_REPLY = "sa-thin-chat-fake-reply"
WRONG_TOKEN = "sa-thin-chat-wrong-token"
UNKNOWN_MODEL = "fish-unknown-model-9f3"

NATIVE_UPSTREAM = {
    "id": "sa-thin-chat-native-0001",
    "object": "response",
    "created_at": 1763000000,
    "model": MODEL,
    "output": [
        {
            "type": "message",
            "id": "msg-1",
            "status": "completed",
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": "hi-from-native-mock", "annotations": []}
            ],
        }
    ],
    "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8},
}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError("SA-THIN-CHAT: tests must not dial out (socket blocked)")

    monkeypatch.setattr(socket, "create_connection", _blocked, raising=True)


def _registry_raw(token_digest):
    def _route(soul):
        return {
            "soul_alias": soul,
            "backend_alias": PRESET,
            "agent_id": "agent_" + soul,
            "public_model_id": "sa-chat-%s-%s" % (soul, PRESET),
            "backend_ref": "sa-chat",
            "context_window_tokens": 4096,
        }

    return {
        "owner_principal_id": OWNER,
        "backends": ["sa-chat"],
        "routes": [_route(soul) for soul in SOULS],
        "clients": [
            {
                "client_id": "client-sa-thin-chat",
                "principal_id": OWNER,
                "purpose": "interactive",
                "allowed_routes": ["%s/%s" % (soul, PRESET) for soul in SOULS],
                "scope": SCOPE,
                "allow_persistent_memory": True,
                "credential_sha256": token_digest,
            }
        ],
    }


def _sandbox_files(tmp_path, token_digest):
    registry_path = tmp_path / "registry.json"
    presets_path = tmp_path / "presets.json"
    release_path = tmp_path / "release.json"
    registry_path.write_text(json.dumps(_registry_raw(token_digest)), encoding="utf-8")
    presets_path.write_text(
        json.dumps(
            {
                "presets": [
                    {
                        "name": PRESET,
                        "provider": "ollama",
                        "model": MODEL,
                        "params": {
                            "temperature": 0.5,
                            "max_tokens": 8,
                            "base_url": BASE_URL,
                        },
                        "key_ref": KEY_REF,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    release_path.write_text(json.dumps({"status": "closed"}), encoding="utf-8")
    return (registry_path, presets_path, release_path)


class _FakeChatResp:
    status_code = 200

    def json(self):
        return {"choices": [{"message": {"role": "assistant", "content": FAKE_REPLY}}]}


class _FakeNativeResp:
    status_code = 200

    def json(self):
        return NATIVE_UPSTREAM


def _setup_thin(tmp_path, monkeypatch):
    """Build the real thin app + TestClient; upstream captured into ``seen``."""
    monkeypatch.setenv(KEY_REF, FAKE_KEY)
    token, digest = issue_credential()
    registry_path, presets_path, release_path = _sandbox_files(tmp_path, digest)
    seen = []

    def _fake_post(self, url, headers=None, json=None, **kw):
        seen.append({"url": url, "headers": dict(headers or {}), "json": json})
        if "/v1/responses" in url:
            return _FakeNativeResp()
        return _FakeChatResp()

    monkeypatch.setattr(httpx.Client, "post", _fake_post, raising=True)
    app = thin_mod.build_thin_app(
        str(registry_path), str(presets_path), release_path=str(release_path)
    )
    return (TestClient(app), token, seen)


def _auth(token):
    return {"Authorization": "Bearer " + token}


def _chat_body(model=MODEL, text="sa-thin-chat probe"):
    return {"model": model, "messages": [{"role": "user", "content": text}]}


def _chat_url(soul):
    return "/%s/%s/v1/chat/completions" % (soul, PRESET)


# -- a. five souls x non-stream 200 (model echo + preset upstream) --------------


@pytest.mark.parametrize("soul", SOULS)
def test_chat_non_stream_all_souls_model_echo_preset_upstream(
    tmp_path, monkeypatch, soul
):
    client, token, seen = _setup_thin(tmp_path, monkeypatch)
    resp = client.post(_chat_url(soul), headers=_auth(token), json=_chat_body())
    assert resp.status_code == 200
    # Caller model rides through verbatim into the rendered reply ...
    assert resp.json()["model"] == MODEL
    assert resp.json()["choices"][0]["message"]["content"] == FAKE_REPLY
    # ... while upstream runs the soul preset model at the preset base URL.
    assert len(seen) == 1
    outgoing = seen[0]
    assert outgoing["url"] == BASE_URL + "/v1/chat/completions"
    assert outgoing["headers"]["Authorization"] == "Bearer " + FAKE_KEY
    assert outgoing["json"]["model"] == MODEL
    assert outgoing["json"]["messages"][-1] == {
        "role": "user",
        "content": "sa-thin-chat probe",
    }
    assert FAKE_KEY not in resp.text


# -- b. unknown caller model: 200 + audit, preset still wins upstream -----------


def test_chat_unknown_model_passthrough_never_refuses(tmp_path, monkeypatch, caplog):
    import logging as _logging

    client, token, seen = _setup_thin(tmp_path, monkeypatch)
    with caplog.at_level(_logging.INFO):
        resp = client.post(
            _chat_url("rem"), headers=_auth(token), json=_chat_body(model=UNKNOWN_MODEL)
        )
    assert resp.status_code == 200
    assert resp.json()["model"] == UNKNOWN_MODEL
    assert resp.json()["choices"][0]["message"]["content"] == FAKE_REPLY
    assert len(seen) == 1
    assert seen[0]["json"]["model"] == MODEL
    assert "model-passthrough" in caplog.text


# -- c. stream:true answers standard SSE ending in data: [DONE] -----------------


def test_chat_stream_sse_content_type_and_done_frame(tmp_path, monkeypatch):
    client, token, seen = _setup_thin(tmp_path, monkeypatch)
    body = _chat_body()
    body["stream"] = True
    resp = client.post(_chat_url("mai"), headers=_auth(token), json=body)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    # Upstream stays non-streaming: exactly one upstream call.
    assert len(seen) == 1
    lines = resp.text.splitlines()
    assert "data: [DONE]" in lines
    assert any(FAKE_REPLY in line for line in lines)
    assert any(line.startswith("data: ") and '"model"' in line for line in lines)


# -- d. credential failures refuse 401 with zero upstream -----------------------


def test_chat_missing_credential_refused_401_zero_upstream(tmp_path, monkeypatch):
    client, _token, seen = _setup_thin(tmp_path, monkeypatch)
    resp = client.post(_chat_url("rem"), json=_chat_body())
    assert resp.status_code == 401
    assert seen == []


def test_chat_wrong_credential_refused_401_zero_upstream(tmp_path, monkeypatch):
    client, _token, seen = _setup_thin(tmp_path, monkeypatch)
    resp = client.post(_chat_url("rem"), headers=_auth(WRONG_TOKEN), json=_chat_body())
    assert resp.status_code == 401
    assert seen == []


# -- e. unknown soul refuses 404 with zero upstream -----------------------------


def test_chat_unknown_soul_refused_404_zero_upstream(tmp_path, monkeypatch):
    client, token, seen = _setup_thin(tmp_path, monkeypatch)
    resp = client.post(
        "/yua/%s/v1/chat/completions" % PRESET,
        headers=_auth(token),
        json=_chat_body(),
    )
    assert resp.status_code == 404
    assert seen == []


# -- f. SA-marked envelope rides the frozen live loop (closed -> 403) -----------


def _identity(req, key):
    return sa_schema.RequestIdentity(
        request_id=req,
        conversation_id="chat",
        branch_id="root",
        turn_id="turn-%s" % req,
        idempotency_key=key,
    )


def _dedup(agent, req, key):
    return sa_schema.DedupKey(
        principal_id=OWNER,
        agent_id=agent,
        scope=SCOPE,
        conversation_id="chat",
        branch_id="root",
        idempotency_key=key,
    )


def _envelope_body(n=1):
    req = "req-chat-%04d" % n
    key = "key-chat-%04d" % n
    snapshot = sa_schema.SoulSnapshot(
        identity=_identity(req, key),
        dedup=_dedup("agent_rem", req, key),
        backend_alias=PRESET,
        model=MODEL,
        params=(("temperature", "0.5"), ("max_tokens", "8"),),
        budget_tokens=512,
        deadline_utc="2026-11-18T00:00:00Z",
        personality_version="personality-chat-v1",
        emotion_state="calm",
        relationship_state="trusted",
        chrono_state="2026-11-18T00:00:00Z",
        inner_life_state="inner-chat-v1",
        projection_state="projection-chat-v1",
        recall_version="recall-chat-v1",
        recall_items=("recall-chat-item-1",),
        history_pool_version="pool-chat-v1",
        clean_history=("hist-chat-item-1",),
    )
    envelope = sa_api.build_envelope(
        snapshot=snapshot,
        messages=(("user", "chat probe"),),
        created_utc="2026-11-18T00:00:00Z",
    )
    body = sa_api.envelope_to_body(envelope)
    body["model"] = MODEL
    return body


def test_chat_sa_envelope_closed_door_403_zero_upstream(tmp_path, monkeypatch):
    client, token, seen = _setup_thin(tmp_path, monkeypatch)
    resp = client.post(
        _chat_url("rem"), headers=_auth(token), json=_envelope_body()
    )
    assert resp.status_code == 403
    assert seen == []


# -- g. the native /responses route still answers verbatim ----------------------


def test_chat_addition_leaves_responses_route_unaffected(tmp_path, monkeypatch):
    client, token, seen = _setup_thin(tmp_path, monkeypatch)
    resp = client.post(
        "/rem/%s/v1/responses" % PRESET,
        headers=_auth(token),
        json={"model": MODEL, "input": "responses still native", "stream": False},
    )
    assert resp.status_code == 200
    assert resp.json() == NATIVE_UPSTREAM
    assert len(seen) == 1
    assert seen[0]["url"] == BASE_URL + "/v1/responses"
    # And the chat route on the same app still answers afterwards.
    chat_resp = client.post(_chat_url("rem"), headers=_auth(token), json=_chat_body())
    assert chat_resp.status_code == 200
    assert chat_resp.json()["choices"][0]["message"]["content"] == FAKE_REPLY
