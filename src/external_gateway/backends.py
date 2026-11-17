"""S7-W5 outward provider carrier: real ChatBackend over repo httpx.

Synchronous only (``httpx.Client``; no ``AsyncClient`` -- ``app.py`` calls
``backend.complete`` without ``await``). No port attach, no serve loop, no
file reads, no environment reads: the preset (model, key, base URL) arrives
ready-made from ``load_preset`` through S6.

Transparent passthrough (SHIM-OVERLAY-TRANS-1): the Harness / LLM upstream
is the authority on extra parameters. ``complete`` accepts the shim's
``passthrough`` mapping and unpacks it into the upstream payload verbatim
(key names and values untouched) on top of the fixed shape
(model / messages / temperature / max_tokens / stream=False).

Upstream tool payloads are preserved, not synthesized: ``complete``
returns a ``BackendReply`` carrying the text plus the verbatim
``tool_calls`` / ``function_call`` / ``usage`` when the provider sent
them (absent means omitted). A tool-only reply (null content together
with tool calls) passes through with empty text; empty / whitespace-only
content WITHOUT tool calls stays fail-closed 500.

Fail-closed mapping (exact, never invented):
  provider 400 -> 400 invalid_request_error (fixed copy, upstream text dropped)
  provider 429 -> 429 rate_limit_error (fixed copy)
  provider 401 / 403 (our key refused = our side config fault)
    -> 500 internal (never leak our key state to the caller)
  provider 404 (model name fault = preset config fault) -> 500 internal
  provider 5xx / network fault / timeout / non-str reply -> 500 internal

Log hygiene: every log line carries provider / preset name / status only.
Key, messages, reply text, headers, tokens, and provider text never enter
logs or error messages (``Preset`` repr already hides the key; this module
never undoes that).
"""

from __future__ import annotations

import httpx
import logging
from typing import Any, NamedTuple

from src.external_gateway.app import ChatBackend
from src.external_gateway.openai_shim import FISH_EXTRA_KEYS
from src.external_gateway.preset import Preset
from src.interfaces.schema import InterfaceError


#: Single timeout in seconds for connect, read, write, and pool alike.
PROVIDER_TIMEOUT_S = 60.0

#: First batch: only these two providers are carried here. The other two
#: names ``preset.py`` accepts (openai / gemini) fail closed in
#: ``build_backend`` below.
SUPPORTED_PROVIDERS = frozenset({"deepseek", "ollama"})

_DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"

_FIXED_400_MESSAGE = "Invalid request."
_FIXED_429_MESSAGE = "Rate limit exceeded."
_FIXED_500_MESSAGE = "Internal server error."
_FIXED_PRESET_MESSAGE = "Invalid preset configuration."

_LOGGER = logging.getLogger("soul_os.external_gateway.backends")


def _timeout() -> httpx.Timeout:
    """One timeout value applied to connect, read, write, and pool."""
    return httpx.Timeout(
        connect=PROVIDER_TIMEOUT_S,
        read=PROVIDER_TIMEOUT_S,
        write=PROVIDER_TIMEOUT_S,
        pool=PROVIDER_TIMEOUT_S,
    )


def _wire_messages(messages: Any) -> list:
    """Render internal messages to plain role/content dicts, extras intact.

    Transparent passthrough (SHIM-OVERLAY-TRANS-2): every key beyond
    ``role``/``content`` -- ``tool_call_id``, ``tool_calls``,
    ``function_call``, ``id``, ``name``, ... -- is forwarded verbatim under
    its original key. Nothing is dropped, renamed, or synthesized. A bare
    empty ``extras`` mapping renders the plain ``{"role", "content"}``
    shape, byte-identical to before.
    """
    out = []
    for m in messages:
        if isinstance(m, dict):
            item = {"role": m.get("role"), "content": m.get("content")}
            for k, v in m.items():
                if k not in ("role", "content"):
                    item[k] = v
            out.append(item)
        else:
            item = {"role": getattr(m, "role", None), "content": getattr(m, "content", None)}
            extras = getattr(m, "extras", None)
            if isinstance(extras, dict):
                item.update(extras)
            out.append(item)
    return out


def _raise_for_status(status: Any) -> None:
    """Map a provider HTTP status to its exact InterfaceError. Never returns."""
    if status == 400:
        raise InterfaceError(400, "invalid_request_error", "preset", _FIXED_400_MESSAGE)
    if status == 429:
        raise InterfaceError(429, "rate_limit_error", "ratelimit", _FIXED_429_MESSAGE)
    raise InterfaceError(500, "internal", None, _FIXED_500_MESSAGE)


def _fail_closed() -> None:
    """Refuse with the fixed 500 copy. Never returns."""
    raise InterfaceError(500, "internal", None, _FIXED_500_MESSAGE)


#: Hosts allowed to speak plain HTTP to an Ollama base URL (loopback only).
#: Anything else must arrive over HTTPS. Parsed with plain string ops on
#: purpose: the G1 import pin forbids adding a URL-parsing import here.
_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class BackendReply(NamedTuple):
    """One upstream chat reply: text plus verbatim tool payloads.

    ``tool_calls`` / ``function_call`` / ``usage`` are the provider's own
    objects (or None when the provider sent none). They are forwarded
    as-is by the app layer -- present means forwarded, absent means
    omitted, never synthesized, never forged.
    """

    text: str
    tool_calls: Any = None
    function_call: Any = None
    usage: Any = None


def _merge_passthrough(payload: dict, passthrough: Any) -> dict:
    """Unpack the shim passthrough into the upstream payload verbatim.

    Second line of defence for Fish Audio client metadata: even if a
    ``passthrough`` mapping containing ``FISH_EXTRA_KEYS`` is handed in
    directly (bypassing ``parse_chat_request``), those keys are dropped
    here and never reach the upstream provider.
    """
    if passthrough:
        for k, v in dict(passthrough).items():
            if k not in FISH_EXTRA_KEYS:
                payload[k] = v
    return payload


def _parse_reply(data: Any) -> BackendReply:
    """Split one provider payload into text + verbatim tool payloads.

    Raises InterfaceError(500, internal) via ``_fail_closed`` on any bad
    shape. A tool-only reply (null content together with tool calls)
    passes with empty text; empty / whitespace-only content WITHOUT tool
    calls stays fail-closed 500.
    """
    try:
        message = data["choices"][0]["message"]
        content = message.get("content")
        tool_calls = message.get("tool_calls")
        function_call = message.get("function_call")
        usage = data.get("usage")
    except Exception:
        _fail_closed()
    if content is None and (tool_calls is not None or function_call is not None):
        content = ""
    if not isinstance(content, str):
        _fail_closed()
    if not content.strip() and tool_calls is None and function_call is None:
        _fail_closed()
    if not isinstance(usage, dict):
        usage = None
    return BackendReply(
        text=content,
        tool_calls=tool_calls,
        function_call=function_call,
        usage=usage,
    )


def _ollama_base_allowed(base_url: Any) -> bool:
    """True when an Ollama base URL may be dialed (https anywhere, else loopback)."""
    if not isinstance(base_url, str):
        return False
    text = base_url.strip().lower()
    if text.startswith("https://"):
        return True
    if not text.startswith("http://"):
        return False
    hostport = text[len("http://"):].split("/", 1)[0]
    if "@" in hostport:
        hostport = hostport.rsplit("@", 1)[-1]
    if hostport.startswith("["):
        host = hostport[1:].split("]", 1)[0]
    else:
        host = hostport.split(":", 1)[0]
    return host in _LOCAL_HTTP_HOSTS


class DeepSeekBackend:
    """DeepSeek chat carrier (key travels in the header, never in logs)."""

    def __init__(self, api_key: str, model: str) -> None:
        self._api_key = api_key
        self._model = model

    def complete(
        self, route: Any, preset: Any, messages: Any, params: Any, passthrough: Any = None
    ) -> BackendReply:
        try:
            payload = _merge_passthrough(
                {
                    "model": self._model,
                    "messages": _wire_messages(messages),
                    "temperature": params["temperature"],
                    "max_tokens": params["max_tokens"],
                    "stream": False,
                },
                passthrough,
            )
        except (KeyError, TypeError):
            _LOGGER.info("ext provider=%s preset=%s status=%s", "deepseek", preset.name, 500)
            _fail_closed()
        headers = {"Authorization": "Bearer " + self._api_key}
        try:
            with httpx.Client(timeout=_timeout()) as client:
                resp = client.post(_DEEPSEEK_URL, headers=headers, json=payload)
        except InterfaceError:
            raise
        except httpx.TimeoutException:
            _LOGGER.info("ext provider=%s preset=%s status=%s", "deepseek", preset.name, 500)
            _fail_closed()
        except Exception:
            _LOGGER.info("ext provider=%s preset=%s status=%s", "deepseek", preset.name, 500)
            _fail_closed()
        if resp.status_code != 200:
            _LOGGER.info(
                "ext provider=%s preset=%s status=%s", "deepseek", preset.name, resp.status_code
            )
            _raise_for_status(resp.status_code)
        try:
            data = resp.json()
            reply = _parse_reply(data)
        except InterfaceError:
            raise
        except Exception:
            _LOGGER.info("ext provider=%s preset=%s status=%s", "deepseek", preset.name, 500)
            _fail_closed()
        _LOGGER.info("ext provider=%s preset=%s status=%s", "deepseek", preset.name, 200)
        return reply


class OllamaBackend:
    """Ollama chat carrier (OpenAI-compatible path; Bearer always attached)."""

    def __init__(self, base_url: str, model: str, api_key: str) -> None:
        self._base_url = base_url
        self._model = model
        self._api_key = api_key

    def _url(self) -> str:
        base = self._base_url if isinstance(self._base_url, str) else ""
        stripped = base.rstrip("/")
        lowered = stripped.lower()
        if lowered.endswith("/v1/chat/completions"):
            return stripped
        if lowered.endswith("/v1"):
            return stripped + "/chat/completions"
        return stripped + "/v1/chat/completions"

    def complete(
        self, route: Any, preset: Any, messages: Any, params: Any, passthrough: Any = None
    ) -> BackendReply:
        if not _ollama_base_allowed(self._base_url):
            _LOGGER.info("ext provider=%s preset=%s status=%s", "ollama", preset.name, 500)
            _fail_closed()
        try:
            payload = _merge_passthrough(
                {
                    "model": self._model,
                    "messages": _wire_messages(messages),
                    "temperature": params["temperature"],
                    "max_tokens": params["max_tokens"],
                    "stream": False,
                },
                passthrough,
            )
        except (KeyError, TypeError):
            _LOGGER.info("ext provider=%s preset=%s status=%s", "ollama", preset.name, 500)
            _fail_closed()
        headers = {"Authorization": "Bearer " + self._api_key}
        try:
            with httpx.Client(timeout=_timeout()) as client:
                resp = client.post(self._url(), headers=headers, json=payload)
        except InterfaceError:
            raise
        except httpx.TimeoutException:
            _LOGGER.info("ext provider=%s preset=%s status=%s", "ollama", preset.name, 500)
            _fail_closed()
        except Exception:
            _LOGGER.info("ext provider=%s preset=%s status=%s", "ollama", preset.name, 500)
            _fail_closed()
        if resp.status_code != 200:
            _LOGGER.info(
                "ext provider=%s preset=%s status=%s", "ollama", preset.name, resp.status_code
            )
            _raise_for_status(resp.status_code)
        try:
            data = resp.json()
            reply = _parse_reply(data)
        except InterfaceError:
            raise
        except Exception:
            _LOGGER.info("ext provider=%s preset=%s status=%s", "ollama", preset.name, 500)
            _fail_closed()
        _LOGGER.info("ext provider=%s preset=%s status=%s", "ollama", preset.name, 200)
        return reply


class PresetRoutingBackend:
    """Per-call dispatch: pick the carrier from the preset on every call.

    This is the single object handed to ``create_external_app``.
    """

    def complete(
        self, route: Any, preset: Preset, messages: Any, params: Any, passthrough: Any = None
    ) -> BackendReply:
        return build_backend(preset).complete(route, preset, messages, params, passthrough=passthrough)


def build_backend(preset: Preset) -> ChatBackend:
    """Build the carrier for one resolved preset. Unknown provider: 500."""
    provider = getattr(preset, "provider", None)
    if provider == "deepseek":
        return DeepSeekBackend(api_key=preset.api_key, model=preset.model)
    if provider == "ollama":
        return OllamaBackend(base_url=preset.base_url, model=preset.model, api_key=preset.api_key)
    raise InterfaceError(500, "invalid_preset", "preset", _FIXED_PRESET_MESSAGE)
