"""EI-1-HG scope registration guard (AST-only, no import/subprocess, no repo write)."""
from __future__ import annotations

import ast
import copy
import hashlib
import json
from pathlib import Path

import pytest

# ── EI-1-HG fixed scope (from pre-modification authoritative baseline) ──────
# Transcribed from verification/scope-authoritative-baseline.json which was
# computed externally by main brain via repo .venv pure-AST; this worker only
# read it and did not execute or self-calculate any hash.
NEW_FILES = (
    "src/interfaces/__init__.py",
    "src/interfaces/schema.py",
    "src/interfaces/config.py",
    "src/interfaces/identity.py",
    "src/interfaces/classification.py",
    "src/interfaces/context_policy.py",
)

# ── EI-2B-PROGRAM-3 second cohort (2026-11-08) ──────────────────────────
# Fixed 8-file cohort transcribed from docs/EI-2B-PROGRAM-3-WORK-ORDER.md
# §做法 1 (decision-complete): 6 接線/承載檔 + 2 新模組, 精確路徑, 無 wildcard.
# consciousness / router / proxy 三檔早在原 scope baseline 內, 不在此列.
# method: sha256(json.dumps(sorted(EI2B_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (worker-computed, never from the file under
# test). Original digest / baseline / frozen digest all unchanged.
EI2B_FILES = (
    "src/voice/tts_service.py",
    "src/soul/diary.py",
    "src/voice/input_router.py",
    "src/io/gateway.py",
    "src/soul/dream_event.py",
    "src/llm/fish_tts_handler.py",
    "src/interfaces/coordinator.py",
    "src/interfaces/soul_lease.py",
)
EXPECTED_EI2B_COHORT_DIGEST = "e306df6256a63ebf520035dea05c8c7a4eef4364c68f7325005b42adb008d620"

# ── EI-2B-SETTLE-1 third cohort (2026-11-09) ─────────────────────────────
# Fixed 1-file cohort transcribed from the isolated-integration ticket:
# backend 終態證據純類型模組 (SETTLE-1 施工), 精確路徑, 無 wildcard.
# coordinator 記憶體 ledger 的對側；journal 持久狀態不經此檔寫入。
# method: sha256(json.dumps(sorted(SETTLE_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (worker-computed, never from the file under
# test). NEW / EI2B / original / frozen digests all unchanged.
SETTLE_FILES = (
    "src/interfaces/backend_execution.py",
)
EXPECTED_SETTLE_COHORT_DIGEST = "fd496e8e48abfc8d4b3aa87763288fa8aefe44b8df2959ee494e8e6802278c76"

# ── S5-W3-1 fourth cohort (2026-11-10) ─────────────────────────────────
# Fixed 1-file cohort: offline soul/preset routing layer (pure table lookup +
# preset loading, no server / port / network / LLM; illegal routes return
# before env reads). Precise path, no wildcard.
# method: sha256(json.dumps(sorted(S5_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / original / frozen digests all unchanged.
S5_FILES = (
    "src/external_gateway/routing.py",
)
EXPECTED_S5_COHORT_DIGEST = "63eb04af9cc591500c0644a24712712ce0ce475e32b5f2ac34190b23f7e98ef3"

# ── S6-W4 fifth cohort (2026-11-10) ────────────────────────────────────
# Fixed 1-file cohort: external LLM-interface HTTP assembly layer
# (create_external_app factory + pure-function handlers; zero transport
# binding, zero real outbound; illegal routes return before env/file reads).
# Precise path, no wildcard.
# method: sha256(json.dumps(sorted(S6_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / S5 / original / frozen digests all unchanged.
S6_FILES = (
    "src/external_gateway/app.py",
)
EXPECTED_S6_COHORT_DIGEST = "7f59de97303d8e6b266eb44bf8124781c11999efc8e419de2fb787dca907d7da"

# ── S7-W5 sixth cohort (2026-11-10) ───────────────────────────────────
# Fixed 2-file cohort: outward provider carrier (real httpx dispatch to
# ollama / deepseek, fail-closed error map, log hygiene) + trusted-LAN
# launcher (frozen-port default, fail-closed startup, no TLS).
# Precise paths, no wildcard.
# method: sha256(json.dumps(sorted(S7_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / S5 / S6 / original / frozen digests all unchanged.
S7_FILES = (
    "scripts/serve_external_gateway.py",
    "src/external_gateway/backends.py",
)
EXPECTED_S7_COHORT_DIGEST = "20fe766e141d3d3256657d79565fec322ee971ee9b23fa379bfe54a9b2a35724"

# ── SA-5 seventh cohort (2026-11-11) ───────────────────────────────────
# Fixed 11-file cohort: soul-access chain SA-0..SA-4 product surface
# (9 src/soul_access modules + harness/tool_memory.py + the additive
# middleware junction src/memory/middleware.py; src/llm/proxy.py already in
# baseline, not re-registered). Precise paths, no wildcard.
# method: sha256(json.dumps(sorted(SA_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / S5 / S6 / S7 / original / frozen digests all unchanged.
SA_FILES = (
    "src/soul_access/schema.py",
    "src/soul_access/api.py",
    "src/soul_access/bridge.py",
    "src/soul_access/release.py",
    "src/soul_access/pool.py",
    "src/soul_access/policy.py",
    "src/soul_access/loop.py",
    "src/soul_access/snapshot.py",
    "src/soul_access/admission.py",
    "harness/tool_memory.py",
    "src/memory/middleware.py",
)
EXPECTED_SA_COHORT_DIGEST = "8910323ee13f7f2369cd2ad1d6a77d2e4eba5d870658bcb093a067c711d52485"

# ── SA-LIVE-WIRING-1 eighth cohort (2026-11-12) ──────────────────────────
# Fixed 1-file cohort: soul-access live wiring surface (thin forwarder +
# internal live-route mount + generate adapter; bridge/api/release untouched).
# Precise paths, no wildcard.
# method: sha256(json.dumps(sorted(SALW_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / S5 / S6 / S7 / SA / original / frozen digests all unchanged.
SALW_FILES = (
    "src/soul_access/wiring.py",
)
EXPECTED_SALW_COHORT_DIGEST = "ed3703a1b8e930903b005cd7130f922cd84b45da78e06bf557b1d030a8876b03"

# ── INTERFACE-GAPS-1 ninth cohort (2026-11-13) ──────────────────────────
# Fixed 2-file cohort: journal persistence + runtime port (precise paths,
# no wildcard).
# method: sha256(json.dumps(sorted(INTERFACE_GAPS_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / S5 / S6 / S7 / SA / SALW / original / frozen digests all unchanged.
INTERFACE_GAPS_FILES = (
    "src/interfaces/journal.py",
    "src/interfaces/runtime_port.py",
)
EXPECTED_INTERFACE_GAPS_COHORT_DIGEST = "7a167b963c9f3e1110076799677c7ed7f1027cc41e3c16a0f181a268e3a2d0b9"

# ── SA-EVIDENCE-SCOPE-1 tenth cohort (2026-11-14) ───────────────────────
# Fixed 1-file cohort: replayable evidence channel (request/response pair,
# zero live calls; precise path, no wildcard).
# method: sha256(json.dumps(sorted(EVIDENCE_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / S5 / S6 / S7 / SA / SALW / INTERFACE_GAPS /
# original / frozen digests all unchanged.
EVIDENCE_FILES = (
    "src/soul_access/evidence.py",
)
EXPECTED_EVIDENCE_COHORT_DIGEST = "a687a9a1d99a404099321763ad1de98d4fc94675acf95e93c5799b35e01c8b3c"

# ── LC-NIGHT-WRITE-GATE-1 eleventh cohort (2026-11-21) ────────────────
# Fixed 1-file cohort: strict read-error semantics for node reads
# (ENOTDIR parent-chain confirmation on Windows; only true FileNotFoundError
# returns [] as zero candidates). Precise path, no wildcard.
# method: sha256(json.dumps(sorted(WRITE_GATE_4_FILES),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
# computed from THIS fixed list (never from the file under test).
# NEW / EI2B / SETTLE / S5 / S6 / S7 / SA / SALW / INTERFACE_GAPS / EVIDENCE /
# original / frozen digests all unchanged.
WRITE_GATE_4_FILES = (
    "src/inner_life/emergent_projection.py",
)
EXPECTED_WRITE_GATE_4_COHORT_DIGEST = "82924d0c5df32a3926b5c7390f8093fd77d257821e58efd68ce63d1124a57602"

# method: sha256(json.dumps(sorted(allowed),ensure_ascii=True,separators=(',',':')).encode('utf-8'))
EXPECTED_ORIGINAL_ALLOWED_DIGEST = "e7689f3572cfd1b12ee3499170dc5866b324df773491645bda3147f514088929"
# method: sha256(json.dumps(frozen_ordered,ensure_ascii=True,separators=(',',':')).encode('utf-8')) in original tuple order
EXPECTED_FROZEN_DIGEST = "f0a47fcc450baa55c0a5fadeecba26753982903a445ca270603b6e03ea058739"

# Baseline original allowed (sorted) — constant copy for pure-set original-guard proof.
# Must NOT be derived from the modified file under test.
_BASELINE_SORTED_ORIGINAL_ALLOWED = [
    "src/agency/inner_life_gate.py",
    "src/agent/consciousness.py",
    "src/agent/emotion.py",
    "src/agent/registry.py",
    "src/agent/speaker_token.py",
    "src/fsio/__init__.py",
    "src/fsio/atomic_append.py",
    "src/inner_life/contradiction_accumulator_prototype.py",
    "src/inner_life/contradiction_backend_llm.py",
    "src/inner_life/contradiction_judge_prototype.py",
    "src/inner_life/contradiction_prefilter.py",
    "src/inner_life/contradiction_probe.py",
    "src/inner_life/drive_profile.py",
    "src/inner_life/elevation_adapter.py",
    "src/inner_life/epistemic_action.py",
    "src/inner_life/epistemic_tension_scheduler.py",
    "src/inner_life/piggyback_queue.py",
    "src/inner_life/recall_prompt.py",
    "src/inner_life/revision_chain.py",
    "src/inner_life/tension_closure_loop.py",
    "src/inner_life/tension_scoring.py",
    "src/inner_life/tension_thinking.py",
    "src/io/accept_resilience.py",
    "src/io/channels/router.py",
    "src/llm/proxy.py",
    "src/memory/sage/graph_store.py",
    "src/memory/sage/provider.py",
    "src/memory/store.py",
    "src/memory/v1/store.py",
    "src/paths.py",
    "src/soul/scheduler.py",
    "src/voice/fish_tts.py",
    "src/world/world_log.py",
]

_TARGET_REL = Path("tests/test_observability_completeness_1.py")


def _digest_sorted(items) -> str:
    canon = json.dumps(sorted(items), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _digest_ordered(items) -> str:
    canon = json.dumps(list(items), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _extract_str_list(node: ast.AST):
    if not isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return None
    out = []
    for elt in node.elts:
        if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
            return None
        out.append(elt.value)
    return out


def _targets_name(node: ast.AST, name: str) -> bool:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id == name:
                return True
            if isinstance(t, ast.Starred) and isinstance(t.value, ast.Name) and t.value.id == name:
                return True
        return False
    if isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
        tgt = getattr(node, "target", getattr(node, "targets", None))
        targets = tgt if isinstance(tgt, list) else [tgt]
        for t in targets:
            if isinstance(t, ast.Name) and t.id == name:
                return True
        return False
    return False


def validate_scope(source_text: str) -> bool:
    """Pure AST check of TestBoundedAndFrozenDiscipline.test_no_frozen_contract_file_touched.

    Returns False on syntax/literal/structure error. True only if:
    - exactly one class TestBoundedAndFrozenDiscipline in module,
    - exactly one method test_no_frozen_contract_file_touched in that class,
    - exactly one allowed assignment and exactly one frozen_dirs assignment
      inside that method (a second assignment bypass is rejected even when
      the first literal is correct),
    - allowed/frozen_dirs literals exist and are all-strings,
    - no duplicate literal entries, no wildcard/dir entry,
    - NEW_FILES (exactly these 6) subset of allowed,
    - EI2B_FILES (exactly these 8) subset of allowed,
    - SETTLE_FILES (exactly this 1) subset of allowed,
    - S5_FILES (exactly this 1) subset of allowed,
    - S6_FILES (exactly this 1) subset of allowed,
    - S7_FILES (exactly these 2) subset of allowed,
    - SA_FILES (exactly these 11) subset of allowed,
    - SALW_FILES (exactly this 1) subset of allowed,
    - INTERFACE_GAPS_FILES (exactly these 2) subset of allowed,
    - EVIDENCE_FILES (exactly this 1) subset of allowed,
    - WRITE_GATE_4_FILES (exactly this 1) subset of allowed,
    - the eleven cohorts mutually exclusive (pairwise disjoint),
    - digest(sorted(allowed - NEW_FILES - EI2B_FILES - SETTLE_FILES - S5_FILES - S6_FILES - S7_FILES - SA_FILES - SALW_FILES - INTERFACE_GAPS_FILES - EVIDENCE_FILES)) == EXPECTED_ORIGINAL_ALLOWED_DIGEST,
    - digest(sorted(EI2B_FILES)) == EXPECTED_EI2B_COHORT_DIGEST,
    - digest(sorted(SETTLE_FILES)) == EXPECTED_SETTLE_COHORT_DIGEST,
    - digest(sorted(S5_FILES)) == EXPECTED_S5_COHORT_DIGEST,
    - digest(sorted(S6_FILES)) == EXPECTED_S6_COHORT_DIGEST,
    - digest(sorted(S7_FILES)) == EXPECTED_S7_COHORT_DIGEST,
    - digest(sorted(SA_FILES)) == EXPECTED_SA_COHORT_DIGEST,
    - digest(sorted(SALW_FILES)) == EXPECTED_SALW_COHORT_DIGEST,
    - digest(sorted(INTERFACE_GAPS_FILES)) == EXPECTED_INTERFACE_GAPS_COHORT_DIGEST,
    - digest(sorted(EVIDENCE_FILES)) == EXPECTED_EVIDENCE_COHORT_DIGEST,
    - digest(sorted(WRITE_GATE_4_FILES)) == EXPECTED_WRITE_GATE_4_COHORT_DIGEST,
    - digest(frozen in source order) == EXPECTED_FROZEN_DIGEST.
    Exact-set digest pins unknown wrapper/other-runtime/dir/wildcard/extra-scope.
    """
    try:
        tree = ast.parse(source_text)
        # Exactly one specified class in the whole module.
        class_nodes = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.ClassDef) and n.name == "TestBoundedAndFrozenDiscipline"
        ]
        if len(class_nodes) != 1:
            return False
        cls = None
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "TestBoundedAndFrozenDiscipline":
                cls = node
                break
        if cls is None:
            return False
        # Exactly one specified method as a direct child of that class.
        method_nodes = [
            n
            for n in cls.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == "test_no_frozen_contract_file_touched"
        ]
        if len(method_nodes) != 1:
            return False
        fn = method_nodes[0]
        # Exactly one assignment per name inside the method (no second-assign bypass).
        allowed_assign_count = 0
        frozen_assign_count = 0
        for node in ast.walk(fn):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                if _targets_name(node, "allowed"):
                    allowed_assign_count += 1
                if _targets_name(node, "frozen_dirs"):
                    frozen_assign_count += 1
        if allowed_assign_count != 1 or frozen_assign_count != 1:
            return False
        allowed_list = None
        frozen_list = None
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                nid = node.targets[0].id
                if nid == "allowed" and allowed_list is None:
                    allowed_list = _extract_str_list(node.value)
                elif nid == "frozen_dirs" and frozen_list is None:
                    if not isinstance(node.value, (ast.Tuple, ast.List)):
                        return False
                    frozen_list = _extract_str_list(node.value)
        if allowed_list is None or frozen_list is None:
            return False
        # literal hygiene: no duplicates
        if len(allowed_list) != len(set(allowed_list)):
            return False
        if len(frozen_list) != len(set(frozen_list)):
            return False
        # no wildcard / no directory entry (exact files only)
        for s in allowed_list:
            if ("*" in s) or ("?" in s) or ("[" in s) or s.endswith("/"):
                return False
            if s in ("src/interfaces", "src/interfaces/"):
                return False
        for s in frozen_list:
            if ("*" in s) or ("?" in s) or ("[" in s):
                return False
        # NEW_FILES fixed six subset
        if len(NEW_FILES) != 6 or len(set(NEW_FILES)) != 6:
            return False
        # EI2B_FILES fixed eight subset, disjoint from NEW_FILES and SETTLE_FILES
        if len(EI2B_FILES) != 8 or len(set(EI2B_FILES)) != 8:
            return False
        if set(NEW_FILES) & set(EI2B_FILES):
            return False
        # second cohort digest pins exactly these eight (from this fixed
        # list, never from the file under test)
        if _digest_sorted(EI2B_FILES) != EXPECTED_EI2B_COHORT_DIGEST:
            return False
        # SETTLE_FILES fixed one subset, disjoint from both earlier cohorts
        if len(SETTLE_FILES) != 1 or len(set(SETTLE_FILES)) != 1:
            return False
        if set(SETTLE_FILES) & (set(NEW_FILES) | set(EI2B_FILES)):
            return False
        # third cohort digest pins exactly this one (from this fixed
        # list, never from the file under test)
        if _digest_sorted(SETTLE_FILES) != EXPECTED_SETTLE_COHORT_DIGEST:
            return False
        # S5_FILES fixed one subset, disjoint from all three earlier cohorts
        if len(S5_FILES) != 1 or len(set(S5_FILES)) != 1:
            return False
        if set(S5_FILES) & (set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES)):
            return False
        # fourth cohort digest pins exactly this one (from this fixed
        # list, never from the file under test)
        if _digest_sorted(S5_FILES) != EXPECTED_S5_COHORT_DIGEST:
            return False
        # S6_FILES fixed one subset, disjoint from all four earlier cohorts
        if len(S6_FILES) != 1 or len(set(S6_FILES)) != 1:
            return False
        if set(S6_FILES) & (set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES) | set(S5_FILES)):
            return False
        # fifth cohort digest pins exactly this one (from this fixed
        # list, never from the file under test)
        if _digest_sorted(S6_FILES) != EXPECTED_S6_COHORT_DIGEST:
            return False
        # S7_FILES fixed two subset, disjoint from all five earlier cohorts
        if len(S7_FILES) != 2 or len(set(S7_FILES)) != 2:
            return False
        if set(S7_FILES) & (
            set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES) | set(S5_FILES) | set(S6_FILES)
        ):
            return False
        # sixth cohort digest pins exactly these two (from this fixed
        # list, never from the file under test)
        if _digest_sorted(S7_FILES) != EXPECTED_S7_COHORT_DIGEST:
            return False
        # SA_FILES fixed eleven subset, disjoint from all six earlier cohorts
        if len(SA_FILES) != 11 or len(set(SA_FILES)) != 11:
            return False
        if set(SA_FILES) & (
            set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES) | set(S5_FILES) | set(S6_FILES) | set(S7_FILES)
        ):
            return False
        # seventh cohort digest pins exactly these eleven (from this fixed
        # list, never from the file under test)
        if _digest_sorted(SA_FILES) != EXPECTED_SA_COHORT_DIGEST:
            return False
        # SALW_FILES fixed one subset, disjoint from all seven earlier cohorts
        if len(SALW_FILES) != 1 or len(set(SALW_FILES)) != 1:
            return False
        if set(SALW_FILES) & (
            set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES) | set(S5_FILES) | set(S6_FILES) | set(S7_FILES) | set(SA_FILES)
        ):
            return False
        # eighth cohort digest pins exactly this one (from this fixed
        # list, never from the file under test)
        if _digest_sorted(SALW_FILES) != EXPECTED_SALW_COHORT_DIGEST:
            return False
        # INTERFACE_GAPS_FILES fixed two subset, disjoint from all eight earlier cohorts
        if len(INTERFACE_GAPS_FILES) != 2 or len(set(INTERFACE_GAPS_FILES)) != 2:
            return False
        if set(INTERFACE_GAPS_FILES) & (
            set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES) | set(S5_FILES) | set(S6_FILES) | set(S7_FILES) | set(SA_FILES) | set(SALW_FILES)
        ):
            return False
        # ninth cohort digest pins exactly these two (from this fixed
        # list, never from the file under test)
        if _digest_sorted(INTERFACE_GAPS_FILES) != EXPECTED_INTERFACE_GAPS_COHORT_DIGEST:
            return False
        # EVIDENCE_FILES fixed one subset, disjoint from all nine earlier cohorts
        if len(EVIDENCE_FILES) != 1 or len(set(EVIDENCE_FILES)) != 1:
            return False
        if set(EVIDENCE_FILES) & (
            set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES) | set(S5_FILES) | set(S6_FILES) | set(S7_FILES) | set(SA_FILES) | set(SALW_FILES) | set(INTERFACE_GAPS_FILES)
        ):
            return False
        # tenth cohort digest pins exactly this one (from this fixed
        # list, never from the file under test)
        if _digest_sorted(EVIDENCE_FILES) != EXPECTED_EVIDENCE_COHORT_DIGEST:
            return False
        # WRITE_GATE_4_FILES fixed one subset, disjoint from all ten earlier cohorts
        if len(WRITE_GATE_4_FILES) != 1 or len(set(WRITE_GATE_4_FILES)) != 1:
            return False
        if set(WRITE_GATE_4_FILES) & (
            set(NEW_FILES) | set(EI2B_FILES) | set(SETTLE_FILES) | set(S5_FILES) | set(S6_FILES) | set(S7_FILES) | set(SA_FILES) | set(SALW_FILES) | set(INTERFACE_GAPS_FILES) | set(EVIDENCE_FILES)
        ):
            return False
        # eleventh cohort digest pins exactly this one (from this fixed
        # list, never from the file under test)
        if _digest_sorted(WRITE_GATE_4_FILES) != EXPECTED_WRITE_GATE_4_COHORT_DIGEST:
            return False
        allowed_set = set(allowed_list)
        if not set(NEW_FILES) <= allowed_set:
            return False
        if not set(EI2B_FILES) <= allowed_set:
            return False
        if not set(SETTLE_FILES) <= allowed_set:
            return False
        if not set(S5_FILES) <= allowed_set:
            return False
        if not set(S6_FILES) <= allowed_set:
            return False
        if not set(S7_FILES) <= allowed_set:
            return False
        if not set(SA_FILES) <= allowed_set:
            return False
        if not set(SALW_FILES) <= allowed_set:
            return False
        if not set(INTERFACE_GAPS_FILES) <= allowed_set:
            return False
        if not set(EVIDENCE_FILES) <= allowed_set:
            return False
        if not set(WRITE_GATE_4_FILES) <= allowed_set:
            return False
        # old-scope digest must be unchanged (exact set, order-insensitive
        # via sorted) after removing all ELEVEN cohorts
        remainder = (
            allowed_set
            - set(NEW_FILES)
            - set(EI2B_FILES)
            - set(SETTLE_FILES)
            - set(S5_FILES)
            - set(S6_FILES)
            - set(S7_FILES)
            - set(SA_FILES)
            - set(SALW_FILES)
            - set(INTERFACE_GAPS_FILES)
            - set(EVIDENCE_FILES)
            - set(WRITE_GATE_4_FILES)
        )
        if _digest_sorted(remainder) != EXPECTED_ORIGINAL_ALLOWED_DIGEST:
            return False
        # frozen full-sequence digest must be unchanged (order-sensitive)
        if _digest_ordered(frozen_list) != EXPECTED_FROZEN_DIGEST:
            return False
        return True
    except SyntaxError:
        return False
    except Exception:
        return False


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _read_target_source() -> str:
    return (_repo_root() / _TARGET_REL).read_text(encoding="utf-8")


def _with_modified_scope(source_text: str, *, new_allowed=None, new_frozen=None) -> str:
    """In-memory AST mutation only; never writes back to repo. Returns unparsed source."""
    tree = ast.parse(source_text)
    tree2 = copy.deepcopy(tree)
    cls = next(
        n for n in tree2.body if isinstance(n, ast.ClassDef) and n.name == "TestBoundedAndFrozenDiscipline"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "test_no_frozen_contract_file_touched"
    )
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            nid = node.targets[0].id
            if nid == "allowed" and new_allowed is not None:
                node.value = ast.Set(elts=[ast.Constant(value=s) for s in list(new_allowed)])
                ast.fix_missing_locations(node.value)
            if nid == "frozen_dirs" and new_frozen is not None:
                node.value = ast.Tuple(elts=[ast.Constant(value=s) for s in list(new_frozen)], ctx=ast.Load())
                ast.fix_missing_locations(node.value)
    return ast.unparse(tree2)


def _append_second_assignment(source_text: str, *, second_allowed=None, second_frozen=None) -> str:
    """Append a second allowed/frozen_dirs assignment to the method body (in-memory only)."""
    tree = ast.parse(source_text)
    tree2 = copy.deepcopy(tree)
    cls = next(
        n for n in tree2.body if isinstance(n, ast.ClassDef) and n.name == "TestBoundedAndFrozenDiscipline"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "test_no_frozen_contract_file_touched"
    )
    if second_allowed is not None:
        stmt = ast.Assign(
            targets=[ast.Name(id="allowed", ctx=ast.Store())],
            value=ast.Set(elts=[ast.Constant(value=s) for s in list(second_allowed)]),
        )
        ast.fix_missing_locations(stmt)
        fn.body.append(stmt)
    if second_frozen is not None:
        stmt = ast.Assign(
            targets=[ast.Name(id="frozen_dirs", ctx=ast.Store())],
            value=ast.Tuple(elts=[ast.Constant(value=s) for s in list(second_frozen)], ctx=ast.Load()),
        )
        ast.fix_missing_locations(stmt)
        fn.body.append(stmt)
    return ast.unparse(tree2)


def _duplicate_class(source_text: str) -> str:
    """Duplicate the whole guard class (in-memory only)."""
    tree = ast.parse(source_text)
    tree2 = copy.deepcopy(tree)
    cls = next(
        n for n in tree2.body if isinstance(n, ast.ClassDef) and n.name == "TestBoundedAndFrozenDiscipline"
    )
    tree2.body.append(copy.deepcopy(cls))
    ast.fix_missing_locations(tree2)
    return ast.unparse(tree2)


def _duplicate_method(source_text: str) -> str:
    """Duplicate the guard method inside its class (in-memory only)."""
    tree = ast.parse(source_text)
    tree2 = copy.deepcopy(tree)
    cls = next(
        n for n in tree2.body if isinstance(n, ast.ClassDef) and n.name == "TestBoundedAndFrozenDiscipline"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "test_no_frozen_contract_file_touched"
    )
    cls.body.append(copy.deepcopy(fn))
    ast.fix_missing_locations(tree2)
    return ast.unparse(tree2)


def _current_allowed_list(source_text: str):
    tree = ast.parse(source_text)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TestBoundedAndFrozenDiscipline")
    fn = next(
        n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "test_no_frozen_contract_file_touched"
    )
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id == "allowed":
                vals = _extract_str_list(node.value)
                assert vals is not None
                return vals
    raise AssertionError("allowed literal not found")


def _current_frozen_list(source_text: str):
    tree = ast.parse(source_text)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TestBoundedAndFrozenDiscipline")
    fn = next(
        n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "test_no_frozen_contract_file_touched"
    )
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id == "frozen_dirs":
                vals = _extract_str_list(node.value)
                assert vals is not None
                return vals
    raise AssertionError("frozen_dirs literal not found")


# ── positive ─────────────────────────────────────────────────────────────


def test_new_files_constant_is_exactly_six():
    assert tuple(NEW_FILES) == (
        "src/interfaces/__init__.py",
        "src/interfaces/schema.py",
        "src/interfaces/config.py",
        "src/interfaces/identity.py",
        "src/interfaces/classification.py",
        "src/interfaces/context_policy.py",
    )


def test_ei2b_files_constant_is_exactly_eight():
    assert tuple(EI2B_FILES) == (
        "src/voice/tts_service.py",
        "src/soul/diary.py",
        "src/voice/input_router.py",
        "src/io/gateway.py",
        "src/soul/dream_event.py",
        "src/llm/fish_tts_handler.py",
        "src/interfaces/coordinator.py",
        "src/interfaces/soul_lease.py",
    )


def test_ei2b_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(EI2B_FILES) == EXPECTED_EI2B_COHORT_DIGEST
    assert set(NEW_FILES).isdisjoint(set(EI2B_FILES))


def test_settle_files_constant_is_exactly_one():
    assert tuple(SETTLE_FILES) == (
        "src/interfaces/backend_execution.py",
    )


def test_settle_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(SETTLE_FILES) == EXPECTED_SETTLE_COHORT_DIGEST
    assert set(SETTLE_FILES).isdisjoint(set(NEW_FILES))
    assert set(SETTLE_FILES).isdisjoint(set(EI2B_FILES))


def test_s5_files_constant_is_exactly_one():
    assert tuple(S5_FILES) == (
        "src/external_gateway/routing.py",
    )


def test_s5_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(S5_FILES) == EXPECTED_S5_COHORT_DIGEST
    assert set(S5_FILES).isdisjoint(set(NEW_FILES))
    assert set(S5_FILES).isdisjoint(set(EI2B_FILES))
    assert set(S5_FILES).isdisjoint(set(SETTLE_FILES))


def test_s6_files_constant_is_exactly_one():
    assert tuple(S6_FILES) == (
        "src/external_gateway/app.py",
    )


def test_s6_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(S6_FILES) == EXPECTED_S6_COHORT_DIGEST
    assert set(S6_FILES).isdisjoint(set(NEW_FILES))
    assert set(S6_FILES).isdisjoint(set(EI2B_FILES))
    assert set(S6_FILES).isdisjoint(set(SETTLE_FILES))
    assert set(S6_FILES).isdisjoint(set(S5_FILES))


def test_s7_files_constant_is_exactly_two():
    assert tuple(S7_FILES) == (
        "scripts/serve_external_gateway.py",
        "src/external_gateway/backends.py",
    )


def test_s7_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(S7_FILES) == EXPECTED_S7_COHORT_DIGEST
    assert set(S7_FILES).isdisjoint(set(NEW_FILES))
    assert set(S7_FILES).isdisjoint(set(EI2B_FILES))
    assert set(S7_FILES).isdisjoint(set(SETTLE_FILES))
    assert set(S7_FILES).isdisjoint(set(S5_FILES))
    assert set(S7_FILES).isdisjoint(set(S6_FILES))


def test_sa_files_constant_is_exactly_eleven():
    assert tuple(SA_FILES) == (
        "src/soul_access/schema.py",
        "src/soul_access/api.py",
        "src/soul_access/bridge.py",
        "src/soul_access/release.py",
        "src/soul_access/pool.py",
        "src/soul_access/policy.py",
        "src/soul_access/loop.py",
        "src/soul_access/snapshot.py",
        "src/soul_access/admission.py",
        "harness/tool_memory.py",
        "src/memory/middleware.py",
    )


def test_sa_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(SA_FILES) == EXPECTED_SA_COHORT_DIGEST
    assert set(SA_FILES).isdisjoint(set(NEW_FILES))
    assert set(SA_FILES).isdisjoint(set(EI2B_FILES))
    assert set(SA_FILES).isdisjoint(set(SETTLE_FILES))
    assert set(SA_FILES).isdisjoint(set(S5_FILES))
    assert set(SA_FILES).isdisjoint(set(S6_FILES))
    assert set(SA_FILES).isdisjoint(set(S7_FILES))


def test_interface_gaps_files_constant_is_exactly_two():
    assert tuple(INTERFACE_GAPS_FILES) == (
        "src/interfaces/journal.py",
        "src/interfaces/runtime_port.py",
    )


def test_interface_gaps_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(INTERFACE_GAPS_FILES) == EXPECTED_INTERFACE_GAPS_COHORT_DIGEST
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(NEW_FILES))
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(EI2B_FILES))
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(SETTLE_FILES))
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(S5_FILES))
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(S6_FILES))
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(S7_FILES))
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(SA_FILES))
    assert set(INTERFACE_GAPS_FILES).isdisjoint(set(SALW_FILES))


def test_evidence_files_constant_is_exactly_one():
    assert tuple(EVIDENCE_FILES) == (
        "src/soul_access/evidence.py",
    )


def test_evidence_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(EVIDENCE_FILES) == EXPECTED_EVIDENCE_COHORT_DIGEST
    assert set(EVIDENCE_FILES).isdisjoint(set(NEW_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(EI2B_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(SETTLE_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(S5_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(S6_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(S7_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(SA_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(SALW_FILES))
    assert set(EVIDENCE_FILES).isdisjoint(set(INTERFACE_GAPS_FILES))


def test_write_gate_4_files_constant_is_exactly_one():
    assert tuple(WRITE_GATE_4_FILES) == (
        "src/inner_life/emergent_projection.py",
    )


def test_write_gate_4_cohort_digest_matches_fixed_list():
    # Pinned from this fixed list, never from the file under test.
    assert _digest_sorted(WRITE_GATE_4_FILES) == EXPECTED_WRITE_GATE_4_COHORT_DIGEST
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(NEW_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(EI2B_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(SETTLE_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(S5_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(S6_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(S7_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(SA_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(SALW_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(INTERFACE_GAPS_FILES))
    assert set(WRITE_GATE_4_FILES).isdisjoint(set(EVIDENCE_FILES))


def test_real_updated_file_positive():
    src = _read_target_source()
    assert validate_scope(src) is True


def test_only_registering_six_is_legal_positive():
    # Reordered allowed with exactly original+6 still passes (order-insensitive, no extra).
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    assert set(NEW_FILES) <= set(allowed)
    reordered = list(reversed(allowed))
    mutated = _with_modified_scope(src, new_allowed=reordered)
    assert validate_scope(mutated) is True


# ── negative: unknown / wildcard / missing / old-deleted ──────────────────


def test_unknown_interfaces_wrapper_rejected():
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/interfaces/unreviewed_bridge.py"])
    assert validate_scope(mutated) is False


def test_unknown_other_runtime_rejected():
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/llm/unreviewed.py"])
    assert validate_scope(mutated) is False


def test_wildcard_rejected():
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/interfaces/*"])
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(EI2B_FILES))
def test_missing_any_ei2b_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(SETTLE_FILES))
def test_missing_settle_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(S5_FILES))
def test_missing_s5_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(S6_FILES))
def test_missing_s6_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(S7_FILES))
def test_missing_s7_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(SA_FILES))
def test_missing_sa_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(INTERFACE_GAPS_FILES))
def test_missing_interface_gaps_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(EVIDENCE_FILES))
def test_missing_evidence_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_ninth_cohort_is_required():
    # Removing INTERFACE_GAPS_FILES while keeping all eight earlier cohorts
    # must still fail: the journal/runtime_port registration is required,
    # not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(INTERFACE_GAPS_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_tenth_cohort_is_required():
    # Removing EVIDENCE_FILES while keeping all nine earlier cohorts
    # must still fail: the evidence.py registration is required,
    # not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(EVIDENCE_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_tenth_cohort_does_not_absorb_ninth():
    # Removing INTERFACE_GAPS_FILES while keeping EVIDENCE_FILES must
    # still fail: both cohorts are required, mutually exclusive.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(INTERFACE_GAPS_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_ninth_cohort_does_not_absorb_tenth():
    # Removing EVIDENCE_FILES while keeping INTERFACE_GAPS_FILES must
    # still fail (mirror direction of the absorbency check).
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(EVIDENCE_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_eleventh_cohort_is_required():
    # Removing WRITE_GATE_4_FILES while keeping all ten earlier cohorts
    # must still fail: the emergent_projection.py registration is required,
    # not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(WRITE_GATE_4_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_eleventh_cohort_does_not_absorb_tenth():
    # Removing EVIDENCE_FILES while keeping WRITE_GATE_4_FILES must
    # still fail: both cohorts are required, mutually exclusive.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(EVIDENCE_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_tenth_cohort_does_not_absorb_eleventh():
    # Removing WRITE_GATE_4_FILES while keeping EVIDENCE_FILES must
    # still fail (mirror direction of the absorbency check).
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(WRITE_GATE_4_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_unregistered_evidence_adjacent_path_rejected():
    # Tenth-cohort negative control: an unreviewed evidence-adjacent path
    # next to the registered evidence.py must still fail.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/soul_access/evidence_v2.py"])
    assert validate_scope(mutated) is False


def test_unregistered_journal_adjacent_path_rejected():
    # Ninth-cohort negative control: an unreviewed journal-adjacent path
    # next to the registered journal.py must still fail.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/interfaces/journal_v2.py"])
    assert validate_scope(mutated) is False


def test_unregistered_backend_adjacent_path_rejected():
    # Third-cohort negative control: an unreviewed backend-adjacent path
    # next to the registered backend_execution.py must still fail.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/interfaces/backend_probe.py"])
    assert validate_scope(mutated) is False


def test_extra_ei2b_scope_file_rejected():
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/soul/extra_probe.py"])
    assert validate_scope(mutated) is False


def test_second_cohort_does_not_absorb_first():
    # Removing NEW_FILES while keeping EI2B_FILES must still fail: both
    # cohorts are required, mutually exclusive.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(NEW_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_third_cohort_does_not_absorb_second():
    # Removing EI2B_FILES while keeping NEW_FILES + SETTLE_FILES + S5_FILES
    # + S6_FILES + S7_FILES must still fail: all six cohorts are required, mutually exclusive.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(EI2B_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_second_cohort_does_not_absorb_third():
    # Removing SETTLE_FILES while keeping NEW_FILES + EI2B_FILES + S5_FILES
    # must still fail: the backend_execution.py registration is required,
    # not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(SETTLE_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_fourth_cohort_does_not_absorb_third():
    # Removing SETTLE_FILES while keeping NEW_FILES + EI2B_FILES + S5_FILES
    # must still fail (four-cohort variant of the absorbency check).
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(SETTLE_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_fourth_cohort_is_required():
    # Removing S5_FILES while keeping NEW_FILES + EI2B_FILES + SETTLE_FILES
    # must still fail: the routing.py registration is required, not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(S5_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_fifth_cohort_is_required():
    # Removing S6_FILES while keeping NEW_FILES + EI2B_FILES + SETTLE_FILES
    # + S5_FILES must still fail: the app.py registration is required,
    # not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(S6_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_fifth_cohort_does_not_absorb_fourth():
    # Removing S5_FILES while keeping NEW_FILES + EI2B_FILES + SETTLE_FILES
    # + S6_FILES + S7_FILES must still fail (six-cohort variant of the absorbency check).
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(S5_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_sixth_cohort_is_required():
    # Removing S7_FILES while keeping NEW_FILES + EI2B_FILES + SETTLE_FILES
    # + S5_FILES + S6_FILES must still fail: the backends.py / serve-script
    # registration is required, not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(S7_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_sixth_cohort_does_not_absorb_fifth():
    # Removing S6_FILES while keeping NEW_FILES + EI2B_FILES + SETTLE_FILES
    # + S5_FILES + S7_FILES must still fail (six-cohort variant of the
    # absorbency check).
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(S6_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_seventh_cohort_is_required():
    # Removing SA_FILES while keeping all six earlier cohorts must still
    # fail: the soul-access chain registration is required, not optional.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(SA_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_seventh_cohort_does_not_absorb_sixth():
    # Removing S7_FILES while keeping NEW_FILES + EI2B_FILES + SETTLE_FILES
    # + S5_FILES + S6_FILES + SA_FILES must still fail (seven-cohort variant
    # of the absorbency check).
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s not in set(S7_FILES)]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_unregistered_soul_access_adjacent_path_rejected():
    # Seventh-cohort negative control: an unreviewed soul-access-adjacent
    # path next to the registered chain must still fail.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/soul_access/loop_v2.py"])
    assert validate_scope(mutated) is False


def test_unregistered_app_adjacent_path_rejected():
    # Fifth-cohort negative control: an unreviewed app-adjacent path
    # next to the registered app.py must still fail.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/external_gateway/app_v2.py"])
    assert validate_scope(mutated) is False


def test_unregistered_serve_adjacent_path_rejected():
    # Sixth-cohort negative control: an unreviewed launcher-adjacent path
    # next to the registered serve script must still fail.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["scripts/serve_external_gateway_v2.py"])
    assert validate_scope(mutated) is False


def test_unregistered_backends_adjacent_path_rejected():
    # Sixth-cohort negative control: an unreviewed carrier-adjacent path
    # next to the registered backends.py must still fail.
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/external_gateway/backends_v2.py"])
    assert validate_scope(mutated) is False


@pytest.mark.parametrize("missing", list(NEW_FILES))
def test_missing_any_new_file_rejected(missing):
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    trimmed = [s for s in allowed if s != missing]
    assert missing not in trimmed
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_deleting_old_allowed_rejected():
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    assert "src/paths.py" in allowed
    trimmed = [s for s in allowed if s != "src/paths.py"]
    mutated = _with_modified_scope(src, new_allowed=trimmed)
    assert validate_scope(mutated) is False


def test_extra_scope_file_rejected():
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _with_modified_scope(src, new_allowed=allowed + ["src/soul/extra_probe.py"])
    assert validate_scope(mutated) is False


# ── negative: second assignment / duplicate definition bypass ─────────────


def test_second_allowed_assignment_rejected_even_when_first_is_correct():
    # First literal stays correct; a later reassignment must still fail.
    src = _read_target_source()
    assert validate_scope(src) is True
    allowed = _current_allowed_list(src)
    mutated = _append_second_assignment(src, second_allowed=list(allowed))
    assert validate_scope(mutated) is False


def test_second_allowed_assignment_with_extra_rejected():
    src = _read_target_source()
    allowed = _current_allowed_list(src)
    mutated = _append_second_assignment(src, second_allowed=allowed + ["src/llm/unreviewed.py"])
    assert validate_scope(mutated) is False


def test_second_frozen_assignment_rejected_even_when_first_is_correct():
    src = _read_target_source()
    assert validate_scope(src) is True
    frozen = _current_frozen_list(src)
    mutated = _append_second_assignment(src, second_frozen=list(frozen))
    assert validate_scope(mutated) is False


def test_second_frozen_assignment_with_change_rejected():
    src = _read_target_source()
    frozen = _current_frozen_list(src)
    changed = list(frozen)
    changed[0] = "src/agency/stages_v2.py"
    mutated = _append_second_assignment(src, second_frozen=changed)
    assert validate_scope(mutated) is False


def test_duplicate_class_rejected():
    src = _read_target_source()
    assert validate_scope(src) is True
    mutated = _duplicate_class(src)
    assert validate_scope(mutated) is False


def test_duplicate_method_rejected():
    src = _read_target_source()
    assert validate_scope(src) is True
    mutated = _duplicate_method(src)
    assert validate_scope(mutated) is False


# ── negative: frozen ─────────────────────────────────────────────────────


def test_frozen_delete_rejected():
    src = _read_target_source()
    frozen = _current_frozen_list(src)
    mutated = _with_modified_scope(src, new_frozen=frozen[1:])
    assert validate_scope(mutated) is False


def test_frozen_change_rejected():
    src = _read_target_source()
    frozen = _current_frozen_list(src)
    changed = list(frozen)
    changed[0] = "src/agency/stages_v2.py"
    mutated = _with_modified_scope(src, new_frozen=changed)
    assert validate_scope(mutated) is False


def test_frozen_reorder_rejected():
    src = _read_target_source()
    frozen = _current_frozen_list(src)
    reordered = list(reversed(frozen))
    assert reordered != frozen
    mutated = _with_modified_scope(src, new_frozen=reordered)
    assert validate_scope(mutated) is False


def test_malformed_source_rejected():
    assert validate_scope("def broken(:\n") is False
    assert validate_scope("# empty") is False


# ── original guard would still reject unregistered new path (pure set logic) ──


def test_truly_missing_new_path_rejected_by_original_guard():
    # Pure set judgement mirroring the original assertion
    # `src_changes <= allowed_original`; never executes the original pytest function.
    baseline_original = set(_BASELINE_SORTED_ORIGINAL_ALLOWED)
    # Baseline digest constant pins this exact set (recomputed here from baseline constant,
    # never from the modified file under test).
    assert _digest_sorted(baseline_original) == EXPECTED_ORIGINAL_ALLOWED_DIGEST
    # A new EI-1 file is NOT in the pre-ticket allowed set => original guard rejects.
    assert ({"src/interfaces/schema.py"} <= baseline_original) is False
    assert ({"src/interfaces/schema.py"} - baseline_original) == {"src/interfaces/schema.py"}
    # And the current file does register it (positive control via pure set, no pytest run).
    current_allowed = set(_current_allowed_list(_read_target_source()))
    assert {"src/interfaces/schema.py"} <= current_allowed
