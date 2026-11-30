"""TEST-INFRA-ROOT-SCRIPTS-1 (D3) — AST guard: no production spawn / blind kill / pinned address.

Context
-------
Ten ``test_*.py`` scripts used to live at the repo root. They were never collected
by ``pytest -q tests``, but a **bare** ``pytest`` at the repo root does collect
them (default ``python_files = test_*.py``), and for several of them collection
alone executes the module body:

  * ``test_chat.py`` / ``test_fix.py`` / ``test_minimax.py`` —
    ``subprocess.Popen([sys.executable, 'scripts/run_server.py'])``: a **second
    production service on the service port**.
  * ``test_telegram.py`` and ``test_stage41_ws_ping{,2,3}.py`` — a bare
    ``asyncio.run(main())`` at module level: import-time side effects against the
    live service (real Telegram pollers / real WebSocket traffic).
  * an earlier revision of ``test_ui.py`` carried a module-level
    ``subprocess.run(['pkill', '-f', 'run_server'])`` — a blind, command-line
    pattern kill that matches the **production** process.

This file is the guardrail that makes the whole class impossible to reintroduce.
Its companion (``tests/test_infra_no_pattern_process_kill.py``, from
``TEST-INFRA-UI-PKILL``) covers pattern kills; this one adds the categorical
production-spawn ban, the pinned-service-address ban and the "repo root must stay
free of ``test_*.py``" rule.

Why AST and not a text search
-----------------------------
These are *negative* assertions (expected hit count 0). A text search quietly
passes whenever the scanner itself breaks — wrong path, empty file list, bad
regex. To keep this from being a fake guardrail, the module also:

  * asserts how many files it actually scanned (an empty/broken scan fails loudly),
  * fails loudly on any file it cannot parse (never silently skips),
  * self-checks its classifier against known-bad AND known-good synthetic sources,
    so a neutered classifier (a rule deleted, a token list emptied) turns red,
  * locks both allowlists by an explicit expected size, so a real offender cannot
    be silenced by quietly appending one entry.

Scan scope
----------
Repo-root ``*.py`` **plus** ``tests/**/*.py``. The root level is included on
purpose: ``pytest -q tests`` never collected the incident files, so a
``tests/``-only scanner would be blind to its own precedent.

R5 — the structural backstop (TEST-INFRA-COLLECTION-LEAK-1)
----------------------------------------------------------
R1–R3 match on the *string literals* of a spawn call, so they are bypassable by
construction: put the command in a variable, or split the token
(``"run_" + "server.py"``), and no literal ever carries the banned word. **R5
closes that whole surface categorically**: *every* ``subprocess.*`` /
``os.system`` / ``os.popen`` / ``os.spawn*`` call in the scanned tree must be
explicitly allowlisted by ``(file, line)`` with a stated reason, or this module
fails — regardless of what the arguments look like. The allowlist is size-locked
by ``EXPECTED_SUBPROCESS_ALLOWLIST_SIZE`` and additionally checked for *stale*
entries (a rule that no longer matches reality is a dead rule and also fails).

R5 additionally resolves static import aliases (``import subprocess as sp``,
``from subprocess import run as r``) so that renaming the module locally does not
hide a spawn site.

Known residual gaps — stated honestly, not covered by R5: a module obtained
without a static import binding (``importlib``, ``getattr(subprocess, "run")``,
``ctypes``), an interpreter reached through a non-Python shell, or an import form
this resolver does not map. R5 raises the cost of a reintroduction; it is not a
sandbox.
"""
from __future__ import annotations

import ast
import fnmatch
import functools
import re
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = REPO_ROOT / "tests"

#: Process-spawning entry points whose string arguments are treated as commands.
SPAWN_ATTRS: Dict[str, frozenset] = {
    "subprocess": frozenset({
        "Popen", "run", "call", "check_call", "check_output",
        "getoutput", "getstatusoutput",
    }),
    "os": frozenset({
        "system", "popen",
        "spawn", "spawnl", "spawnle", "spawnlp", "spawnlpe",
        "spawnv", "spawnve", "spawnvp", "spawnvpe",
    }),
}

#: R1 — name/command-pattern kill primitives. Matched case-insensitively.
KILL_TOKENS: Tuple[str, ...] = ("pkill", "killall", "stop-process", "stop-service")

#: R2 — the production service module. Any spawn call carrying this token is banned.
PRODUCTION_MODULE_TOKEN = "run_server"

#: R3 — the production service address. ``(?:\d)`` grouping keeps this module free
#: of the very literal it bans, so the guard is not an exception to itself.
_P = r"(?:8000)"
ADDRESS_RE = re.compile(
    r"(?:https?|wss?)://[^\s'\"<>()]*:" + _P + r"(?!\d)"
    r"|(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):" + _P + r"(?!\d)",
    re.IGNORECASE,
)

#: Minimum files the scanner must see; a scan that walks nothing fails loudly.
#: Lowered 300 → 280 by TEST-INFRA-COLLECTION-LEAK-1 (D4): that ticket archived and
#: removed the 26 untracked one-off ``tests/_verify_*.py`` drivers, so the scanned
#: inventory legitimately shrank from 318 to 292 files. The floor stays a
#: "the scan walked nothing" tripwire (a broken scan yields ~0, not 280), not a
#: tripwire on ordinary file-count changes.
MIN_SCANNED_FILES = 280

#: pytest's default ``python_files`` (pytest docs, "Conventions for Python test
#: discovery"). A file matching **either** pattern is collected by a bare ``pytest``
#: run, so both are landmine patterns.
#:
#: TEST-INFRA-COLLECTION-PATTERN-GAP-1 (D3): round 1 of this cleanup only knew about
#: ``test_*.py`` and therefore left two ``*_test.py`` scripts collectable in
#: ``scripts/`` (``run_memory_test.py``, ``smoke_test.py``). An auditor proved that
#: gap by temporarily removing ``testpaths``: collecting ``run_memory_test.py`` died
#: with ``ModuleNotFoundError: No module named 'test_memory_split'``. Both patterns
#: are now enforced together.
PYTEST_DEFAULT_PYTHON_FILES: Tuple[str, ...] = ("test_*.py", "*_test.py")

#: How many allowlist entries exist today. Any growth is a deliberate act.
#: TEST-INFRA-COLLECTION-LEAK-1 (D4): 28 → 9. The 19 removed entries existed only
#: for the archived ``tests/_verify_*.py`` drivers (which are gone), and two
#: survivors were re-keyed because this ticket shifted their line numbers
#: (``tests/test_private_chat.py`` 31/32 → 29/30 after the ``--server`` spawn path
#: was deleted; ``tests/test_infra_no_pattern_process_kill.py`` 398 → 425 after the
#: D3 assertion was inverted). No dead rule is left behind.
#
# 2026-10-27（G-3 收尾夜的回歸對帳）9 → 7：移除 `tests/test_identity.py`
# 的 2 筆條目。移除理由不是「已修好」，而是那 2 筆的理由**本來就是錯的**：
# 該檔案會對生產服務送出 `USER_MESSAGE`（寫生產對話／記憶、跑真實 LLM），
# 不是 read-only。現已把硬寫位址移除、改由環境變數明確指定目標（能力移除），
# 並新增 tests/infra/test_live_service_probes_are_opt_in.py 釘住這條規則。
#
# 2026-10-27（FEAT-LIFECYCLE-CLI-TYPE-NEUTRAL B 段）7 → 3：再移除 4 筆條目
# —— `tests/test_private_chat.py` ×2、`tests/test_plan_a_launcher_v1.py` ×1、
# `tests/test_server_ops_python_path_v1.py` ×1。移除理由**不是「已修好」**，而是
# 「這 4 個探針已改為 env 驅動 opt-in」：目標位址改由環境變數
# `SOUL_OS_LIVE_SERVICE_BASE_URL` 提供且**預設空字串**
# ⇒ 環境未設定時「沒有目標」⇒「沒有能力」（能力移除，不是加條件比較）；
# 測試本身以 skip 閘門釘住同一個 env ⇒ 預設 skip、不發任何請求。
# 同時由 tests/infra/test_live_service_probes_are_opt_in.py 的 R1/R2/R4 把這條
# 規則釘住（遞迴追蹤模組常數 ＋ 掃描 tests/** 全部程式碼字串常數 ＋ http 目標）。
EXPECTED_ADDRESS_ALLOWLIST_SIZE = 3
EXPECTED_KILL_ALLOWLIST_SIZE = 1


class Hit(NamedTuple):
    path: str
    lineno: int
    kind: str
    reason: str
    detail: str


class ScanResult(NamedTuple):
    scanned_files: List[str]
    unparseable: List[Tuple[str, str]]
    spawn_hits: List[Hit]
    kill_hits: List[Hit]
    address_hits: List[Hit]
    allowed_kills: List[Hit]


# ───────────────────────────────────────────────────────────
# Allowlists — explicit, reasoned, size-locked
# ───────────────────────────────────────────────────────────
#
# These are the *only* tolerated hard-coded production addresses in the scanned
# tree. Every entry carries a reason, and the list is size-locked below, so
# neither can grow silently. Note that **none** of them is a live connection:
# each one exists either to be handed to an adapter that never dials it, or to
# be compared against so that the code REFUSES to dial it.
#
# 2026-10-27（FEAT-LIFECYCLE-CLI-TYPE-NEUTRAL B 段）：移除 4 筆（2 個私聊探針位址
# ＋ 2 個 /health 探針位址）—— 理由見上方
# `EXPECTED_ADDRESS_ALLOWLIST_SIZE` 的說明：那 4 個探針已改為 env 驅動 opt-in。

ADDRESS_ALLOWLIST: Dict[Tuple[str, int], str] = {
    # -- an OpenAI-compatible base URL that is handed to an adapter and never dialled
    ("tests/clients/test_vc_perf_opt_1.py", 303): "OpenAI-compatible base URL handed to an adapter (never dialled)",
    # -- the address-pattern fixtures of the companion guard
    ("tests/test_infra_no_pattern_process_kill.py", 430):
        "synthetic classifier fixture (a sample source string, not a live address)",
    # -- the production-port red line in the isolated e2e harness: the port value is
    #    asserted against so that the harness REFUSES to dial it.
    # (原 68 → 69) SOUL-BUG-003 2026-10-16：該檔新增一行 `import urllib.error`
    # （`test_inject_tick_endpoint_is_retired` 需要 `urllib.error.HTTPError` 來接 404），
    # 使其下方**所有行號整組 +1**。探測程式碼本身未改動，僅行號漂移。
    # 本白名單以 (路徑, 行號) 為鍵，故需同步更新；**大小維持 9 不變**。
    ("tests/test_websocket_e2e.py", 69):
        "PRODUCTION_PORT red line: value is compared against to refuse dialling it",
    # NOTE (TEST-INFRA-COLLECTION-LEAK-1 D4): 19 entries used to sit here, one per
    # untracked `tests/_verify_*.py` one-off live driver. Those drivers were
    # archived to `docs/legacy/root-scripts/_verify_*.py.txt` and deleted from
    # `tests/`, so every entry that existed only for them was removed with them —
    # no rule survives for a file that no longer exists.
}

#: PID-scoped kills: the repo's own convention (see
#: tests/test_infra_no_pattern_process_kill.py R2) permits tree cleanup of a pid the
#: test itself owns, and bans name/pattern matching. Kept here as a counted allowlist.
KILL_ALLOWLIST: Dict[Tuple[str, int], str] = {
    ("tests/test_ts3_official_mcp_server.py", 108):
        "PID-scoped `taskkill /PID <pid> /T /F` tree cleanup of an npx child we started",
}

#: R5 (TEST-INFRA-COLLECTION-LEAK-1 D5) — every process-spawning call site in the
#: scanned tree, listed individually with the reason it is legitimate. R1–R3 only
#: inspect a call's *string literals*, so a command held in a variable — or split
#: into tokens (`"run_" + "server.py"`) — passes them unnoticed. R5 does not look at
#: the arguments at all: an unlisted `subprocess.*` / `os.system` / `os.popen` /
#: `os.spawn*` call site is red by construction.
#:
#: There is deliberately **no** directory-level, glob-level or class-level
#: exemption here: each site is named by `(path, line)` and carries its own reason,
#: so "temporarily" spawning a service from a new test cannot ride along on an
#: existing waiver.
SUBPROCESS_ALLOWLIST: Dict[Tuple[str, int], str] = {
    ("tests/soul/test_life_thread_origins_m4.py", 981):
        "read-only `git grep -n` evidence probe, raw bytes (shows the cp950 decode failure)",
    ("tests/soul/test_life_thread_origins_m4.py", 993):
        "read-only `git grep -n` probe re-run under the legacy locale decoding (the defect under test)",
    ("tests/soul/test_life_thread_origins_m4.py", 994):
        "read-only `git grep -n` probe re-run with utf-8/errors=replace (the fix under test)",
    ("tests/test_crash_obs3_faulthandler_enable.py", 126):
        "`_git_show`: read-only `git show <rev>:<path>` of an archived revision",
    ("tests/test_crash_obs3_faulthandler_enable.py", 250):
        "child interpreter running a tmp-written probe that only arms faulthandler and prints; "
        "proves the handler is installed in a real process (utf-8 env forced, 300s timeout)",
    ("tests/soul/test_life_thread_sim_time.py", 508):
        "read-only git runner helper (_git_bytes) extracting revision bytes into tmp_path",
    ("tests/soul/test_life_thread_sim_time.py", 538):
        "read-only git cat-file -e probe checking commit object availability",
    ("tests/test_epistemic_mind_eh42.py", 327):
        "nested `pytest -q` regression run over 3 sibling test files (read-only, cwd=repo)",
    # (原 244 → 332) SOUL-TECH-DEBT-001 A′ 校準過期部署腳本斷言時，於 test_i
    # 上方新增 rotation helper 與改寫測試，導致這處**既有**唯讀 Tokenize 探測位移。
    # 呼叫點本身未改動，純行號漂移；白名單總數不變。
    ("tests/test_log_backup_fix_v2.py", 332):
        "PowerShell `PSParser::Tokenize` fed the script text on stdin — parses, never executes",
    # (原 200 → 215) 2026-10-27 FEAT-TEST-ENV-ISOLATION-CLEANUP：該檔把
    # `test_10` 的多個 skip 判據（生產日誌內容＋git 歷史）改成 env opt-in 閘門
    # （`SOUL_OS_NIGHT_400_FIX_CHECK`），使其下方行號整組 +15。被 allowlist 的
    # 呼叫點本身**未改動**（仍是同一個唯讀
    # `subprocess.run(["git", "log", "--oneline", "--grep=M1.5"], ...)`），
    # 純行號漂移；白名單總數不變。
    ("tests/test_m1_5_night_400_fix.py", 215):
        "read-only `git log --oneline --grep=M1.5` commit-marker check",
    # (原 762 → 780) SOUL-TECH-DEBT-001 C 類校準 dispatcher priority 斷言時，
    # 該檔上方淨增行數，導致這處**既有**唯讀 git diff 探測位移。純行號漂移；
    # 白名單總數不變。
    ("tests/test_m3_1_phase_c.py", 780):
        "read-only `git diff --stat <file>` frozen-file check",
    ("tests/test_m3_world_awareness.py", 579):
        "nested `pytest -q` regression run over 3 sibling test files, SOUL_OS_DATA_DIR removed from the child env",
    ("tests/test_observability_completeness_1.py", 762):
        "read-only `git diff --name-only HEAD` frozen-contract scope check",
    # (原 102 → 113 → 131) 2026-10-27 FEAT-LIFECYCLE-CLI-TYPE-NEUTRAL B 段：該檔的
    # /health 探針改為 env 驅動 opt-in（新增 `import os` ＋ 模組層級 `LIVE_BASE`
    # ＋ 說明註解），使其下方**所有行號整組 +11**。被 allowlist 的呼叫點本身
    # **未改動**（仍是同一個 `subprocess.run([... powershell.exe -File <不存在> ...])`
    # ，且它的前提是該 .ps1 不存在 ⇒ 斷言是「它失敗」⇒ 什麼都啟動不了），
    # 純行號漂移；本白名單以 (路徑, 行號) 為鍵，故需同步更新。
    # (113 → 131) 2026-10-27 FEAT-TEST-ENV-ISOLATION-CLEANUP：該檔把
    # 「`scripts/_start_plan_a.ps1` 存在與否」的 **skip 判據**改成 env opt-in
    # 閘門（`SOUL_OS_PLAN_A_LAUNCHER_PATH`）＋ 明確斷言（`assertFalse(target.exists())`
    # ，**在** subprocess 呼叫**之前**）⇒ 行號再 +18。呼叫點本身未改動。
    # **大小維持 22 不變**。
    ("tests/test_plan_a_launcher_v1.py", 131):
        "v1 baseline: powershell -File against a path asserted ABSENT (the env gate "
        "SOUL_OS_PLAN_A_LAUNCHER_PATH + `assertFalse(target.exists())` run first — the "
        "assertion IS the guard, so the path is proven absent before the subprocess call) — "
        "the assertion IS that it fails, so nothing can be launched. (原 68 → 102："
        "SOUL-TECH-DEBT-001 校準上方過期 baseline 測試後淨增 34 行，純行號漂移；"
        "再於 2026-10-27 FEAT-LIFECYCLE-CLI-TYPE-NEUTRAL B 段 +11 行 → 113；"
        "再於 2026-10-27 FEAT-TEST-ENV-ISOLATION-CLEANUP +18 行 → 131。)",
    ("tests/test_ts3_official_mcp_server.py", 108):
        "PID-scoped `taskkill /PID <pid> /T /F` tree cleanup of the npx child this test started",
    ("tests/test_ts3_official_mcp_server.py", 158):
        "PowerShell process census (read-only), timeout path only",
    ("tests/test_ts3_official_mcp_server.py", 253):
        "spawns the official MCP filesystem server via `npx -y` in a temp whitelist dir "
        "(DEVNULL/PIPE, timeout; module skips itself when npx is unavailable)",
    ("tests/test_watchdog_tg_health.py", 528):
        "`_run_ps` runs a driver.ps1 generated into tmp_path by this very test (Windows PowerShell 5.1)",
    # (原 290 → 291) 與上方 `("tests/test_websocket_e2e.py", 69)` 同一次行號漂移
    # （該檔新增一行 `import urllib.error`）。spawn 呼叫點的程式碼未改動。
    ("tests/test_websocket_e2e.py", 291):
        "isolated e2e harness: launches the TEST-ONLY launcher `tests/_ws_e2e_server.py` on an ephemeral "
        "port with a nonce; it refuses the production port and blanks all provider keys + Telegram tokens",
    ("tests/test_work_adapter.py", 381):
        "spawns the node work-adapter script with a JSON request on stdin, cwd=tmp_path",
    ("tests/test_work_adapter.py", 699):
        "read-only `git status --porcelain -- src/work` scope-containment check",
    ("tests/soul/test_decay_worker_import_inert.py", 215):
        "clean-child-interpreter import-inertness probe: runs a tmp-written script that "
        "imports `src.agent.decay_worker` under a disposable SOUL_OS_DATA_DIR (set before "
        "the child starts) with production credentials stripped, then reports what the "
        "import did NOT touch (no emotion/run_server import, no SQLite, no files, no "
        "sockets, no event loop). Read-only w.r.t. the repo; never imports run_server "
        "in-process and never binds a port (180s timeout)",
    # B-LC-NIGHT-WRITE-GATE-1 t25b（單一批核新增）：冷啟動子行程跑 CLI 本體，
    # TEMP/TMPDIR/TMP 毒化指向生產相鄰 evil 目錄，證明 mkdtemp 前硬拒（exit 2）
    # 且零寫入（report 不得落地、stderr 點名 TEMP）；180s timeout；斷言的是拒絕本身。
    ("tests/inner_life/test_lifecycle_write_gate.py", 2300):
        "t25b coldstart: real child interpreter runs scripts/eval_lifecycle_cli.py "
        "with poisoned TEMP/TMPDIR/TMP to prove mkdtemp hard-refuses (exit 2) before "
        "mkdir with zero writes (report absent, stderr names TEMP; 180s timeout)",
}

#: R5 lock: the spawn allowlist may not grow (or shrink) without a deliberate edit.
EXPECTED_SUBPROCESS_ALLOWLIST_SIZE = 23


# ───────────────────────────────────────────────────────────
# Scanner
# ───────────────────────────────────────────────────────────


def scanned_python_files() -> List[Path]:
    """Repo-root ``*.py`` plus ``tests/**/*.py`` (recursive)."""
    root_py = sorted(p for p in REPO_ROOT.glob("*.py") if p.is_file())
    under_tests = sorted(p for p in TESTS_DIR.rglob("*.py") if p.is_file())
    return sorted(set(root_py) | set(under_tests))


def matches_python_files(name: str) -> bool:
    """True iff ``name`` matches pytest's default ``python_files`` — either pattern.

    ``fnmatch`` is the same glob dialect pytest uses for ``python_files``, so this is
    the semantics under test rather than a hand-rolled prefix/suffix test that could
    drift from it.
    """
    return any(fnmatch.fnmatch(name, pat) for pat in PYTEST_DEFAULT_PYTHON_FILES)


def collectable_script_files() -> List[str]:
    """Collectable-by-name files under the repo root and ``scripts/**`` (recursive).

    The root walk is deliberately **non-recursive**: recursing would also swallow
    ``tests/`` (which has its own rules) and ``.venv/``. ``scripts/`` is walked
    recursively on purpose — a landmine in a subdirectory is collected just the same.
    """
    candidates = [p for p in REPO_ROOT.glob("*.py") if p.is_file()]
    scripts_dir = REPO_ROOT / "scripts"
    if scripts_dir.is_dir():
        candidates += [p for p in scripts_dir.rglob("*.py") if p.is_file()]
    return sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in candidates
        if matches_python_files(p.name)
    )


def _docstring_nodes(tree: ast.AST) -> Set[int]:
    """``id()`` of every docstring constant, so prose is not read as code."""
    ids: Set[int] = set()
    holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if isinstance(node, holders):
            body = getattr(node, "body", None)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _call_kind(call: ast.Call) -> Optional[str]:
    func = call.func
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
        return None
    module, attr = func.value.id, func.attr
    if attr in SPAWN_ATTRS.get(module, frozenset()):
        return f"{module}.{attr}"
    return None


def _string_literals(call: ast.Call) -> List[str]:
    out: List[str] = []
    for arg in list(call.args) + [kw.value for kw in call.keywords if kw.value is not None]:
        for node in ast.walk(arg):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                out.append(node.value)
    return out


def scan_source(src: str, path: str = "<synthetic>") -> ScanResult:
    """Classify every spawn call and address literal in ``src``.

    Raises ``SyntaxError`` for unparseable source (callers must never skip it).
    """
    tree = ast.parse(src)
    is_test_tree = path.startswith("tests/") or path.startswith("tests\\")
    # Computed once per file: recomputing this inside the node loop made the scan
    # quadratic and unacceptably slow on the larger test files.
    doc_ids = _docstring_nodes(tree)

    spawn_hits: List[Hit] = []
    kill_hits: List[Hit] = []
    address_hits: List[Hit] = []
    allowed_kills: List[Hit] = []

    for node in ast.walk(tree):
        # -- R1/R2: spawn-call argument literals ------------------------------
        if isinstance(node, ast.Call):
            kind = _call_kind(node)
            if kind is not None:
                literals = _string_literals(node)
                low = [lit.lower() for lit in literals]
                stripped = [lit.strip().lower() for lit in literals]

                for token in KILL_TOKENS:
                    if any(token in lit for lit in low):
                        kill_hits.append(Hit(
                            path, node.lineno, kind,
                            f"name/pattern-based process kill ({token!r})",
                            f"literals={literals!r}",
                        ))

                if any("taskkill" in lit for lit in low):
                    name_pattern = any(s in ("/im", "/fi") for s in stripped)
                    has_pid = any(s == "/pid" for s in stripped)
                    if name_pattern or not has_pid:
                        kill_hits.append(Hit(
                            path, node.lineno, kind,
                            "taskkill without an explicit /PID (name/pattern kill)",
                            f"literals={literals!r}",
                        ))
                    else:
                        allowed_kills.append(Hit(
                            path, node.lineno, kind,
                            "PID-scoped taskkill (PID-scoped tree cleanup)",
                            f"literals={literals!r}",
                        ))

                if any(PRODUCTION_MODULE_TOKEN in lit for lit in low):
                    spawn_hits.append(Hit(
                        path, node.lineno, kind,
                        f"production service ({PRODUCTION_MODULE_TOKEN!r}) spawn — "
                        "categorically banned in the scanned tree",
                        f"literals={literals!r}",
                    ))

            # -- R3b: `port=8000` keyword ------------------------------------
            for kw in node.keywords:
                if (
                    kw.arg == "port"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value == 8000
                ):
                    address_hits.append(Hit(
                        path, node.lineno, "kwarg",
                        "pinned production service port (port=8000)",
                        "port=8000 keyword",
                    ))

        # -- R3b: `SOMETHING_PORT = 8000` ------------------------------------
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if node.value.value == 8000 and not isinstance(node.value.value, bool):
                for target in node.targets:
                    if isinstance(target, ast.Name) and "PORT" in target.id.upper():
                        address_hits.append(Hit(
                            path, node.lineno, "assign",
                            "pinned production service port (PORT-named = 8000)",
                            f"{target.id} = 8000",
                        ))

        # -- R3: pinned service-address string literals (tests/** only) -------
        if (
            is_test_tree
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
        ):
            match = ADDRESS_RE.search(node.value)
            if match:
                address_hits.append(Hit(
                    path, node.lineno, "literal",
                    "pinned production service address",
                    f"matched={match.group(0)!r} in {node.value[:80]!r}",
                ))

    return ScanResult([path], [], spawn_hits, kill_hits, address_hits, allowed_kills)


def scan_files(paths: List[Path]) -> ScanResult:
    scanned: List[str] = []
    unparseable: List[Tuple[str, str]] = []
    spawn_hits: List[Hit] = []
    kill_hits: List[Hit] = []
    address_hits: List[Hit] = []
    allowed_kills: List[Hit] = []

    for path in paths:
        rel = path.relative_to(REPO_ROOT).as_posix()
        scanned.append(rel)
        try:
            src = path.read_text(encoding="utf-8", errors="replace")
            result = scan_source(src, rel)
        except SyntaxError as exc:
            unparseable.append((rel, f"{exc.__class__.__name__}: {exc}"))
            continue
        spawn_hits.extend(result.spawn_hits)
        kill_hits.extend(result.kill_hits)
        address_hits.extend(result.address_hits)
        allowed_kills.extend(result.allowed_kills)

    return ScanResult(scanned, unparseable, spawn_hits, kill_hits, address_hits, allowed_kills)


def _fmt(hits: List[Hit]) -> str:
    return "\n".join(f"  {h.path}:{h.lineno} [{h.kind}] {h.reason} | {h.detail}" for h in hits)


@functools.lru_cache(maxsize=1)
def scan_tree() -> ScanResult:
    """One scan per process, shared by every rule test (parsing 300+ files is not free).

    Per-process caching is what makes the mutations in D4 observable: each mutated
    run is a fresh pytest process, so it re-scans from disk.
    """
    return scan_files(scanned_python_files())


# ───────────────────────────────────────────────────────────
# R5 scanner — arguments-agnostic spawn inventory
# ───────────────────────────────────────────────────────────


class SpawnSite(NamedTuple):
    path: str
    lineno: int
    kind: str
    detail: str


def _import_aliases(
    tree: ast.AST,
) -> Tuple[Dict[str, str], Dict[str, Tuple[str, str]]]:
    """Resolve static import aliases so a renamed module cannot hide a spawn site.

    ``import subprocess as sp`` → ``{"sp": "subprocess"}``;
    ``from os import system as sh`` → ``{"sh": ("os", "system")}``.
    """
    modules: Dict[str, str] = {}
    functions: Dict[str, Tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in SPAWN_ATTRS:
                    modules[alias.asname or alias.name] = alias.name
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module in SPAWN_ATTRS
        ):
            for alias in node.names:
                if alias.name in SPAWN_ATTRS[node.module]:
                    functions[alias.asname or alias.name] = (node.module, alias.name)
    return modules, functions


def _spawn_kind(
    call: ast.Call,
    modules: Dict[str, str],
    functions: Dict[str, Tuple[str, str]],
) -> Optional[str]:
    """``"subprocess.run"`` etc. for any recognised spawn entry point (aliases resolved)."""
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        module = modules.get(func.value.id, func.value.id)
        if func.attr in SPAWN_ATTRS.get(module, frozenset()):
            return f"{module}.{func.attr}"
        return None
    if isinstance(func, ast.Name) and func.id in functions:
        module, attr = functions[func.id]
        return f"{module}.{attr}"
    return None


def scan_spawn_sites(src: str, path: str = "<synthetic>") -> List[SpawnSite]:
    """Every spawn call site in ``src`` — regardless of what its arguments look like.

    Raises ``SyntaxError`` for unparseable source (callers must never skip it).
    """
    tree = ast.parse(src)
    modules, functions = _import_aliases(tree)
    sites: List[SpawnSite] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            kind = _spawn_kind(node, modules, functions)
            if kind is not None:
                detail = " ".join((ast.get_source_segment(src, node) or kind).split())
                sites.append(SpawnSite(path, node.lineno, kind, detail[:120]))
    return sites


def scan_spawn_sites_in_files(
    paths: List[Path],
) -> Tuple[List[str], List[Tuple[str, str]], List[SpawnSite]]:
    scanned: List[str] = []
    unparseable: List[Tuple[str, str]] = []
    sites: List[SpawnSite] = []

    for path in paths:
        rel = path.relative_to(REPO_ROOT).as_posix()
        scanned.append(rel)
        try:
            src = path.read_text(encoding="utf-8", errors="replace")
            sites.extend(scan_spawn_sites(src, rel))
        except SyntaxError as exc:
            unparseable.append((rel, f"{exc.__class__.__name__}: {exc}"))

    return scanned, unparseable, sites


@functools.lru_cache(maxsize=1)
def spawn_sites() -> Tuple[List[str], List[Tuple[str, str]], List[SpawnSite]]:
    """One R5 scan per process (shared by the rule test and its inventory report)."""
    return scan_spawn_sites_in_files(scanned_python_files())


# ───────────────────────────────────────────────────────────
# The guardrail itself
# ───────────────────────────────────────────────────────────


def test_no_production_service_spawn_in_scanned_tree(capsys):
    """R1: zero spawn calls carrying the production module name."""
    result = scan_tree()

    assert not result.unparseable, (
        "掃描器無法解析以下檔案（不得靜默跳過）:\n"
        + "\n".join(f"  {p}: {e}" for p, e in result.unparseable)
    )
    assert len(result.scanned_files) >= MIN_SCANNED_FILES, (
        f"掃描器只掃到 {len(result.scanned_files)} 個檔 (< {MIN_SCANNED_FILES})；"
        "掃描範圍可能已損壞（負例型護欄不得靜默放行）"
    )

    with capsys.disabled():
        print(
            f"\n[ROOT-SCRIPTS-GUARD] scanned={len(result.scanned_files)} "
            f"spawn_hits={len(result.spawn_hits)} kill_hits={len(result.kill_hits)} "
            f"address_hits={len(result.address_hits)} allowed_kills={len(result.allowed_kills)}"
        )

    assert result.spawn_hits == [], (
        f"偵測到 {len(result.spawn_hits)} 處生產服務 spawn"
        f"（subprocess/os 呼叫引數字串含 {PRODUCTION_MODULE_TOKEN!r}）:\n"
        + _fmt(result.spawn_hits)
    )


def test_no_blind_process_kill_in_scanned_tree():
    """R2: zero name/pattern kills; PID-scoped kills must be the allowlisted ones."""
    result = scan_tree()

    assert result.kill_hits == [], (
        f"偵測到 {len(result.kill_hits)} 處盲殺/名稱模式殺進程呼叫:\n" + _fmt(result.kill_hits)
    )

    found_allowed = {(h.path, h.lineno) for h in result.allowed_kills}
    unexpected = found_allowed - set(KILL_ALLOWLIST)
    assert not unexpected, (
        "出現未經允許的 PID-scoped kill 站點（allowlist 不得任意增長）:\n"
        + "\n".join(f"  {p}:{ln}" for p, ln in sorted(unexpected))
    )
    assert len(KILL_ALLOWLIST) == EXPECTED_KILL_ALLOWLIST_SIZE, (
        f"kill allowlist 大小 {len(KILL_ALLOWLIST)} != 鎖定的 "
        f"{EXPECTED_KILL_ALLOWLIST_SIZE}（放寬白名單必須是刻意行為）"
    )


def test_no_pinned_service_address_in_tests():
    """R3: no pinned service address anywhere under ``tests/**``."""
    result = scan_tree()

    found = {(h.path, h.lineno) for h in result.address_hits}
    unexpected = found - set(ADDRESS_ALLOWLIST)
    assert not unexpected, (
        "偵測到未經允許的硬寫生產服務位址（tests/** 不得出現 :8000 服務位址）:\n"
        + _fmt([h for h in result.address_hits if (h.path, h.lineno) in unexpected])
    )

    # The allowlist is the only tolerated surface, and it is size-locked: adding a
    # new entry to silence a real offender is a visible, deliberate edit.
    assert len(ADDRESS_ALLOWLIST) == EXPECTED_ADDRESS_ALLOWLIST_SIZE, (
        f"address allowlist 大小 {len(ADDRESS_ALLOWLIST)} != 鎖定的 "
        f"{EXPECTED_ADDRESS_ALLOWLIST_SIZE}（白名單不得任意增長）"
    )


def test_repo_root_has_no_test_scripts():
    """R4: the repo root must stay free of ``test_*.py`` — the landmines' address.

    A bare ``pytest`` at the repo root collects ``test_*.py`` from the rootdir, and
    several of the removed scripts executed on import. If one ever comes back, this
    fails immediately.
    """
    at_root = sorted(p.name for p in REPO_ROOT.glob("test_*.py") if p.is_file())
    assert at_root == [], (
        f"repo 根目錄不得存在 test_*.py（裸跑 pytest 會收集並可能在 import 時執行）: {at_root}"
    )


def test_scanner_inventory_covers_root_and_tests():
    """The scan scope must include both the root and the tests tree."""
    files = {p.relative_to(REPO_ROOT).as_posix() for p in scanned_python_files()}
    assert "tests/infra/test_no_production_spawn_guard.py" in files
    assert "tests/conftest.py" in files
    assert len(files) >= MIN_SCANNED_FILES, f"掃描檔數 {len(files)} < {MIN_SCANNED_FILES}"


def test_scripts_tree_has_no_collectable_test_scripts():
    """R4b: no collectable-by-name script under ``scripts/**`` or the repo root.

    TEST-INFRA-COLLECTION-LEAK-1 (D1): ``scripts/`` carried 15 ``test_*.py`` scripts.
    ``pytest -q tests`` never collected them, but a **bare** ``pytest`` at the repo
    root did — and for three of them the module body fires on import (one posts six
    times to a paid LLM API, two open a WebSocket to the already-running service).
    They were renamed to ``manual_*.py`` for exactly that reason.

    TEST-INFRA-COLLECTION-PATTERN-GAP-1 (D3) widened the rule, because round 1 only
    matched pytest's **first** default pattern and so left two ``*_test.py`` scripts
    collectable: ``scripts/run_memory_test.py`` and ``scripts/smoke_test.py`` (both
    since renamed to ``manual_run_memory.py`` / ``manual_smoke.py``). The rule now
    matches **both** entries of ``python_files`` by ``fnmatch``, over the repo root
    *and* ``scripts/**`` recursively, so neither pattern can return anywhere on that
    surface — ``manual_*.py`` matches neither, which is what makes the rename stick.
    """
    found = collectable_script_files()

    # Teeth: a neutered matcher (one pattern dropped, the tuple emptied) would make
    # the negative assertion below pass silently, so both directions are self-checked.
    for must_match in (
        "test_probe.py", "zz_probe_test.py", "run_memory_test.py", "smoke_test.py",
    ):
        assert matches_python_files(must_match), (
            f"收集模式比對器漏掉 {must_match!r}——護欄的比對器已被削弱（漏放行）"
        )
    for must_not_match in (
        "manual_run_memory.py", "manual_smoke.py", "manual_memory_split.py",
        "run_test_auto.py", "_test_docstring.py", "run_server.py",
    ):
        assert not matches_python_files(must_not_match), (
            f"收集模式比對器誤判 {must_not_match!r}（pytest 不會收集它）"
        )

    assert found == [], (
        "repo 根目錄與 scripts/**（遞迴）不得存在符合 pytest 預設 python_files "
        f"{PYTEST_DEFAULT_PYTHON_FILES} 的檔案——裸跑 pytest 會收集，且部分在 import "
        f"時就有真實副作用（付費 API／對執行中的服務開 WebSocket）: {found}"
    )


def test_no_unlisted_process_spawn_in_scanned_tree(capsys):
    """R5: every process-spawning call site must be explicitly allowlisted.

    This is the arguments-agnostic backstop. R1–R3 read a spawn call's string
    literals, so ``cmd = "run_" + "server.py"; subprocess.run([...cmd...])`` — or any
    command held in a variable — slips past them (demonstrated by the auditor of
    TEST-INFRA-ROOT-SCRIPTS-1). R5 does not inspect arguments at all: an unlisted
    ``subprocess.*`` / ``os.system`` / ``os.popen`` / ``os.spawn*`` call is red.
    """
    scanned, unparseable, sites = spawn_sites()

    assert not unparseable, (
        "掃描器無法解析以下檔案（不得靜默跳過）:\n"
        + "\n".join(f"  {p}: {e}" for p, e in unparseable)
    )
    assert len(scanned) >= MIN_SCANNED_FILES, (
        f"掃描器只掃到 {len(scanned)} 個檔 (< {MIN_SCANNED_FILES})；"
        "掃描範圍可能已損壞（負例型護欄不得靜默放行）"
    )

    with capsys.disabled():
        print(
            f"\n[SPAWN-GUARD-R5] scanned={len(scanned)} spawn_sites={len(sites)} "
            f"allowlisted={len(SUBPROCESS_ALLOWLIST)}"
        )

    found = {(s.path, s.lineno) for s in sites}
    unexpected = found - set(SUBPROCESS_ALLOWLIST)
    assert not unexpected, (
        f"偵測到 {len(unexpected)} 處未列管的行程衍生呼叫"
        "（R5：不看參數內容，未列管一律紅）:\n"
        + "\n".join(
            f"  {s.path}:{s.lineno}  [{s.kind}]  {s.detail}"
            for s in sites
            if (s.path, s.lineno) in unexpected
        )
    )

    # A rule that matches nothing is a dead rule: it silently widens the allowlist
    # (a line shifted, a test was deleted) and would let a future offender reuse it.
    stale = sorted(set(SUBPROCESS_ALLOWLIST) - found)
    assert not stale, (
        "R5 allowlist 出現死規則（該 (檔案, 行號) 上已經沒有行程衍生呼叫）:\n"
        + "\n".join(f"  {p}:{ln}" for p, ln in stale)
    )

    assert len(SUBPROCESS_ALLOWLIST) == EXPECTED_SUBPROCESS_ALLOWLIST_SIZE, (
        f"subprocess allowlist 大小 {len(SUBPROCESS_ALLOWLIST)} != 鎖定的 "
        f"{EXPECTED_SUBPROCESS_ALLOWLIST_SIZE}（放寬白名單必須是刻意行為）"
    )


def test_r5_scanner_flags_spawns_that_r1_to_r3_cannot_see():
    """R5's teeth: the exact bypasses R1–R3 are blind to must still be detected."""
    path = "tests/synthetic_r5.py"

    # 1. variable indirection + split token: no banned literal anywhere in the file.
    bypass = (
        "import subprocess\n"
        "cmd = 'run_' + 'server' + '.py'\n"
        "def go():\n"
        "    return subprocess.run(['python', cmd])\n"
    )
    sites = scan_spawn_sites(bypass, path)
    assert sites, "R5 漏掉『變數中介／拆分 token』的行程衍生——護欄已失效"
    assert sites[0].kind == "subprocess.run"

    # 2. an aliased module import must not hide the site.
    aliased = "import subprocess as sp\nsp.Popen(['node', 'x.js'])\n"
    assert [s.kind for s in scan_spawn_sites(aliased, path)] == ["subprocess.Popen"]

    # 3. a from-import of the entry point itself must not hide the site.
    from_imported = "from os import system as sh\nsh('echo hi')\n"
    assert [s.kind for s in scan_spawn_sites(from_imported, path)] == ["os.system"]

    # 4. own-handle process management is not a spawn call (no false red).
    assert not scan_spawn_sites("proc.kill()\nproc.terminate()\n", path)


# ───────────────────────────────────────────────────────────
# Teeth: a neutered classifier must not pass quietly
# ───────────────────────────────────────────────────────────

#: (snippet, label) — each MUST produce at least one hit.
_BAD_SNIPPETS: Tuple[Tuple[str, str], ...] = (
    (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, 'scripts/run_server.py'])\n",
        "production service spawned at module level",
    ),
    (
        "import subprocess\n"
        "def start():\n"
        "    return subprocess.Popen(['scripts/run_server.py'])\n",
        "production service spawned from a non-test helper",
    ),
    (
        "import subprocess\n"
        "def test_bad():\n"
        "    subprocess.run(['python', 'scripts/run_server.py'])\n",
        "production service spawned from a test function",
    ),
    (
        "import os\nos.system('python scripts/run_server.py &')\n",
        "production service spawned through os.system",
    ),
    ("import subprocess\nsubprocess.run(['pkill', '-f', 'python'])\n", "pkill"),
    ("import subprocess\nsubprocess.run(['killall', 'python'])\n", "killall"),
    (
        "import subprocess\nsubprocess.run(['taskkill', '/IM', 'python.exe', '/F'])\n",
        "taskkill by image name",
    ),
    (
        "import subprocess\nsubprocess.run(['taskkill', '/F', '/FI', 'IMAGENAME eq python.exe'])\n",
        "taskkill by image-name filter",
    ),
    (
        "import subprocess\n"
        "subprocess.run(['powershell', '-Command', 'Stop-Process', '-Name', 'python'])\n",
        "PowerShell Stop-Process by name",
    ),
    (
        "import subprocess\nsubprocess.run(['powershell', '-Command', 'Stop-Service', 'SoulOS'])\n",
        "PowerShell Stop-Service by name",
    ),
)

#: (snippet, label) — each MUST produce zero hits.
_GOOD_SNIPPETS: Tuple[Tuple[str, str], ...] = (
    (
        "import subprocess\n"
        "def _kill_tree(pid):\n"
        "    subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'])\n",
        "PID-scoped taskkill of a pid we own",
    ),
    ("proc.kill()\n", "own handle kill()"),
    ("proc.terminate()\nproc.wait(timeout=10)\n", "own handle terminate()+wait()"),
    ("import pathlib\np = pathlib.Path('scripts') / 'run_server.py'\nsrc = p.read_text()\n",
     "reading the production module source (no spawn)"),
)


def _bad_address_snippet() -> str:
    """A synthetic source carrying a pinned address, assembled so that *this* file
    contains no such literal (the guard must not be an exception to itself)."""
    return "WS = '" + "ws://127.0.0.1" + ":" + "8000" + "/ws'\n"


def _bad_port_snippet() -> str:
    return "PORT_" + "PINNED = " + "8000" + "\n"


@pytest.mark.parametrize("src,label", _BAD_SNIPPETS, ids=[lbl for _, lbl in _BAD_SNIPPETS])
def test_scanner_flags_known_bad_sources(src, label):
    """The classifier must flag every known-bad shape (guards against neutering)."""
    result = scan_source(src, "tests/synthetic_bad.py")
    assert result.spawn_hits or result.kill_hits, (
        f"掃描器漏掉了已知的危險樣本（{label}）——護欄已失效"
    )


def test_scanner_flags_pinned_address_and_port():
    """The address/port rules must catch their own known-bad shapes."""
    addr = scan_source(_bad_address_snippet(), "tests/synthetic_addr.py")
    assert addr.address_hits, "掃描器漏掉了硬寫服務位址樣本——護欄已失效"

    port = scan_source(_bad_port_snippet(), "tests/synthetic_port.py")
    assert port.address_hits, "掃描器漏掉了硬寫 PORT=8000 樣本——護欄已失效"


@pytest.mark.parametrize("src,label", _GOOD_SNIPPETS, ids=[lbl for _, lbl in _GOOD_SNIPPETS])
def test_scanner_allows_legitimate_sources(src, label):
    """The classifier must not red on legitimate own-handle / read-only code."""
    result = scan_source(src, "tests/synthetic_good.py")
    assert not (result.spawn_hits or result.kill_hits or result.address_hits), (
        f"掃描器誤判合法樣本（{label}）: "
        f"{[h.reason for h in result.spawn_hits + result.kill_hits + result.address_hits]}"
    )


def test_scanner_reads_docstrings_as_prose_not_code():
    """Prose in a docstring must not be read as a pinned address (no false reds)."""
    src = '"""Docstring mentioning a legacy literal 127.0.0.1' + ":" + "8000" + ' only."""\nX = 1\n'
    result = scan_source(src, "tests/synthetic_doc.py")
    assert not result.address_hits, "docstring 內的敘述文字不應被當成硬寫位址"


def test_classifier_rule_tables_are_intact():
    """Explicit guard for the rule tables: emptying them must be a visible failure."""
    assert set(KILL_TOKENS) == {"pkill", "killall", "stop-process", "stop-service"}
    assert PRODUCTION_MODULE_TOKEN == "run_server"
    assert "Popen" in SPAWN_ATTRS["subprocess"] and "run" in SPAWN_ATTRS["subprocess"]
    assert "system" in SPAWN_ATTRS["os"] and "popen" in SPAWN_ATTRS["os"]
    assert ADDRESS_RE.search("http://localhost" + ":" + "8000/health") is not None
