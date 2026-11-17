"""Thin voice Responses context assembly (SA-THIN-VOICE-ASSEMBLY-1, additive).

Thin-side, read-only, pre-forward assembly for ``POST /{soul}/primary/v1/responses``
voice calls. The caller sends only the current voice text (+ session_id via the
``x-opencode-session`` header); this module composes the full upstream ``input``
in a fixed order:

  1. full persona (``personas/agent_{soul}.md`` verbatim, top-level ``system``);
  2. memory conclusions (one ``system`` block headed
     ``[當前記憶結論與內在狀態]``, omitted when empty);
  3. filtered cross-platform history (oldest first, verbatim roles);
  4. the current voice text (closing ``user`` item).

Persona protection (priority 0): the persona text is never truncated, trimmed,
compressed, or rewritten -- it rides byte-identical or not at all. Over-budget
pressure drops the oldest history rounds first (FIFO); only if that is still not
enough are the lowest-weight memory propositions dropped.

B-plan filtering (Owner 2026-11-11): tool names / parameters / raw outputs /
sentinels stay in the harness and never ride upstream nor enter the SAGE queue.
Only rounds carrying data-exfiltration or injection features are dropped whole;
clean natural-language conclusions pass through. ``queue_clean_conversation``
enqueues a SAGE sedimentation record only when both sides are clean.

No I/O beyond persona file reads (UTF-8, cached); no SAGE internals touched;
no sockets, no ports, no ``data/**`` writes. The SAGE outbox is an in-process
``queue.Queue`` drained by the route's ``BackgroundTasks`` after the response
completes, so the forward chain is never blocked.
"""

from __future__ import annotations

import queue
from pathlib import Path

#: Token safety waterline (tokens). Character budget is derived as
#: ``budget_tokens * _CHARS_PER_TOKEN``.
SAFE_BUDGET_TOKENS = 28000

#: Rough CJK-friendly chars-per-token factor used ONLY for the truncation
#: budget. The persona itself is never estimated-or-cut; this factor only
#: decides how many history/memory chars may ride along.
_CHARS_PER_TOKEN = 4

#: Memory block header (exact literal asserted in tests).
MEMORY_HEADER = "[當前記憶結論與內在狀態]"

#: B-plan tool/injection markers (lowercase substring match). Any history or
#: memory text containing one of these is treated as contaminated: it is
#: dropped from the upstream body AND refused by the SAGE queue.
_TOOL_MARKERS = frozenset({
    "tool_call",
    "toolcall",
    "[tool",
    "function_call",
    "functioncall",
    "<tool",
    "tool_result",
    "tool_output",
    "tooluse",
    "arguments",
    "parameters",
    "people.",
    "action.",
    "<function",
    "mcp__",
    "sentinel",
    "哨兵",
})

#: SAGE sedimentation outbox: clean ``(session_id, soul, user, assistant)``
#: records only. Drained by the thin route's ``BackgroundTasks``.
SAGE_QUEUE: "queue.Queue[dict]" = queue.Queue()

#: Persona text cache keyed by resolved path string (read-only).
_PERSONA_CACHE: dict = {}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _persona_default_path(soul: str) -> Path:
    return _repo_root() / "personas" / ("agent_%s.md" % soul)


def load_persona_text(soul: str, persona_path=None):
    """Read one soul persona file (UTF-8, cached). ``None`` on any fault."""
    if persona_path is None:
        path = _persona_default_path(soul)
    else:
        path = Path(persona_path)
    key = str(path)
    if key in _PERSONA_CACHE:
        return _PERSONA_CACHE[key]
    try:
        text = Path(path).read_text(encoding="utf-8")
    except Exception:
        return None
    if not isinstance(text, str) or not text:
        return None
    _PERSONA_CACHE[key] = text
    return text


def verify_persona_intact(text, soul: str, persona_path=None) -> bool:
    """Report whether ``text`` is byte-identical to the persona file."""
    expected = load_persona_text(soul, persona_path)
    return isinstance(text, str) and expected is not None and text == expected


def is_contaminated(text) -> bool:
    """Report whether ``text`` carries tool/injection features (fail-closed).

    Non-string input reads as contaminated (dropped, never forwarded).
    """
    if not isinstance(text, str) or not text:
        return True if not isinstance(text, str) else False
    lowered = text.lower()
    for marker in _TOOL_MARKERS:
        if marker in lowered:
            return True
    return False


def _estimate_tokens(text: str) -> int:
    try:
        return max(0, len(text) // _CHARS_PER_TOKEN)
    except Exception:
        return 0


def _clean_history(history) -> list:
    """Drop contaminated/non-conforming history entries, keep order."""
    cleaned = []
    if history is None:
        return cleaned
    try:
        entries = list(history)
    except Exception:
        return cleaned
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        content = entry.get("content")
        if role not in ("user", "assistant", "system"):
            continue
        if not isinstance(content, str) or not content:
            continue
        if is_contaminated(content):
            continue
        cleaned.append({"role": role, "content": content})
    return cleaned


def _clean_memories(memories) -> list:
    """Normalize memories to ``(weight, text)``; drop contaminated ones.

    Accepts plain strings (default weight 1.0) or ``{"text":..., "weight":...}``
    mappings. Order is preserved; weight decides truncation priority only.
    """
    cleaned = []
    if memories is None:
        return cleaned
    try:
        entries = list(memories)
    except Exception:
        return cleaned
    for entry in entries:
        weight = 1.0
        if isinstance(entry, dict):
            text = entry.get("text")
            try:
                weight = float(entry.get("weight", 1.0))
            except (TypeError, ValueError):
                weight = 1.0
        elif isinstance(entry, str):
            text = entry
        else:
            continue
        if not isinstance(text, str) or not text:
            continue
        if is_contaminated(text):
            continue
        cleaned.append((weight, text))
    return cleaned


def _memory_block(items) -> str:
    lines = [MEMORY_HEADER]
    for _weight, text in items:
        lines.append("- " + text)
    return "\n".join(lines)


def build_responses_input(
    *,
    soul: str,
    voice_text: str,
    history=None,
    memories=None,
    budget_tokens: int = SAFE_BUDGET_TOKENS,
    persona_text=None,
    persona_path=None,
):
    """Assemble the upstream Responses ``input`` list (pure, read-only).

    Returns ``(items, persona_text)`` where ``items`` is ordered
    persona → memory block (when non-empty) → history (oldest first) →
    current voice text. ``persona_text`` is the verbatim persona used
    (``None`` when the persona file is unreadable -- the caller then
    falls back to the verbatim path).
    """
    if persona_text is None:
        persona_text = load_persona_text(soul, persona_path)
    if not isinstance(persona_text, str) or not persona_text:
        return ([], None)
    if not isinstance(voice_text, str) or not voice_text:
        voice_text = ""
    try:
        budget = int(budget_tokens)
    except (TypeError, ValueError):
        budget = SAFE_BUDGET_TOKENS
    if budget <= 0:
        budget = SAFE_BUDGET_TOKENS

    cleaned_history = _clean_history(history)
    cleaned_memories = _clean_memories(memories)

    def _over(items) -> bool:
        total = _estimate_tokens(persona_text)
        for item in items:
            total += _estimate_tokens(item.get("content", ""))
        total += _estimate_tokens(voice_text)
        return total * _CHARS_PER_TOKEN > budget * _CHARS_PER_TOKEN

    # Truncation order: oldest history first (FIFO), then lowest-weight
    # memory propositions. The persona is never touched.
    mem_items = list(cleaned_memories)
    hist_items = list(cleaned_history)
    while hist_items and _over(
        ([{"content": _memory_block(mem_items)}] if mem_items else [])
        + hist_items
    ):
        hist_items.pop(0)
    while mem_items and _over(
        ([{"content": _memory_block(mem_items)}] if mem_items else [])
        + hist_items
    ):
        drop_idx = min(
            range(len(mem_items)), key=lambda i: (mem_items[i][0], i)
        )
        mem_items.pop(drop_idx)

    items = [{"role": "system", "content": persona_text}]
    if mem_items:
        items.append({"role": "system", "content": _memory_block(mem_items)})
    items.extend(hist_items)
    if voice_text:
        items.append({"role": "user", "content": voice_text})
    return (items, persona_text)


def queue_clean_conversation(session_id, soul, user_text, assistant_text="") -> bool:
    """Enqueue one clean conversation record for SAGE sedimentation.

    Returns ``True`` when enqueued. Refuses (``False``, zero enqueue) when
    the user text is empty/non-string or either side carries tool/injection
    features. Never raises.
    """
    try:
        if not isinstance(user_text, str) or not user_text:
            return False
        if not isinstance(assistant_text, str):
            assistant_text = ""
        if is_contaminated(user_text):
            return False
        if assistant_text and is_contaminated(assistant_text):
            return False
        SAGE_QUEUE.put({
            "session_id": session_id,
            "soul": soul,
            "user_text": user_text,
            "assistant_text": assistant_text,
        })
        return True
    except Exception:
        return False


def drain_sage_queue() -> list:
    """Drain the SAGE outbox (tests / route diagnostics only)."""
    drained = []
    try:
        while True:
            drained.append(SAGE_QUEUE.get_nowait())
    except queue.Empty:
        pass
    except Exception:
        pass
    return drained
