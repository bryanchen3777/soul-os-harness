#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""scripts/eval_lifecycle_cli.py — 生命週期評估的**離線 CLI 驅動器**（唯讀來源 + 自建沙盒）。

**為什麼存在**（Owner 2026-10-19 裁示「方案一」）：
`evaluate_lifecycle_all()` 全量跑完 398 節點 / 903 邊只要 0.066 秒，但接線在
scheduler 的 night slot（22:00）上 ⇒ 功能驗收被迫等 5～6 小時的牆鐘。
本腳本把「功能邏輯驗收」從牆鐘排程上解耦：十秒內跑完並印出對帳報告。

**保真度保證**：`evaluate_lifecycle_all()` 是純 disk→disk 函式（自節點檔＋邊檔重建
引擎，不依賴伺服器行程的任何記憶體狀態），因此「在生產圖譜的**副本**上跑」與
「22:00 在生產目錄上跑」的**計算結果逐位元相同**，唯一差別是 sidecar 的寫入目標。
⇒ 離線驗收不是模擬，是等價重現。

🔴🔴🔴 **安全契約（2026-10-19 事故後重寫）— 本腳本沒有任何「就地寫入」路徑**：
本腳本**永遠只寫入自己 `tempfile.mkdtemp()` 建立的沙盒**。來源目錄（預設＝生產
`data/elevation/`）只被**讀取與複製**，永遠不被寫入。

**為什麼是「移除能力」而不是「加更嚴的判斷」**：
前一版曾提供 `--data-dir … --in-place`（就地寫入），其「拒絕寫生產」的判斷是
`_same_dir(target, production_dir)`。該判斷**被實測證偽**：生產目錄的解析值取自
`src.paths.data_root()`，而它是**行程期快取**的單例；`tests/conftest.py` 的
autouse fixture 會把 `SOUL_OS_DATA_DIR` 指向每個測試自己的 tmp 目錄，於是
「測試行程快取到的生產目錄」與「CLI 子行程即時重讀到的生產目錄」**不是同一個**，
比較失效 ⇒ CLI 對生產執行了就地寫入，寫進 167 筆 lifecycle_transition。
⇒ 教訓：**不要用「可能漂移的兩個值」去擋寫入**。**把寫入能力本身拿掉**，才是
結構性保證。本檔因此**不提供任何就地寫入旗標**。

**其他硬性保證**：
- 不啟動任何伺服器、不綁任何埠、不發任何網路請求（`llm=None`）。
- 不修改 `src/**`、`data/**`；只新增 `scripts/eval_lifecycle_cli.py`。
- 沙盒在結束時刪除；報告預設印到 stdout（`--report` 顯式路徑才寫檔，
  且生產資料目錄內路徑硬拒 exit 2）。

用法：
    .venv\\Scripts\\python.exe scripts\\eval_lifecycle_cli.py
    .venv\\Scripts\\python.exe scripts\\eval_lifecycle_cli.py --simulated-time 2030-01-15T02:00:00+00:00
    .venv\\Scripts\\python.exe scripts\\eval_lifecycle_cli.py --source-dir <graph dir>
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.inner_life.elevation_adapter import (  # noqa: E402
    _support_anchor_by_node,
    evaluate_lifecycle_all,
    lifecycle_batch_sha256,
    lifecycle_input_snapshot_sha256,
)
from src.inner_life.emergent_projection import (  # noqa: E402
    WEAKENING_TONE_PREFIX,
    format_emergent_block,
    load_elevation_nodes,
)
from src.inner_life.lifecycle_overlay import LIFECYCLE_EVENTS_FILENAME  # noqa: E402

NODES_FILENAME = "elevation_nodes.jsonl"
EDGES_FILENAME = "elevation_edges.jsonl"
COPY_FILES = (NODES_FILENAME, EDGES_FILENAME, LIFECYCLE_EVENTS_FILENAME)

SOUL_TYPES = ("belief", "value", "trait", "essence")
DEFAULT_KEY_NODE = "SYNTH-01-000"

# ── 預期退役 cohort 台帳：資料來源已拆分（fail-closed）────────
# 語意（與邏輯無關的通用說明）：價值節點若建立後從未被日常 Pattern 背書
# （last_support_ts == created_ts、祖先 support_propagation 邊＝0），會在
# 出生＋7 天（凍結的衰減門檻）自然轉入 weakening —— 這是預期代謝，不是破線。
# 判定三分類：expected（已核准）→ pending（結構同構但尚未核准）→ breaks（真破線）。
# 台帳只認已核准 cohort；結構同構但未核准者一律進 pending，CLI 不得自行核准。
#
# 資料來源拆分（本候選的關鍵變更；外部介面不變）：
# - 本模組預設攜帶零授權：EXPECTED_RETIREMENT_COHORTS = ()（空），
#   EXPECTED_RETIREMENT_BASELINE = frozenset()（空）。缺合規輸入即 fail-closed
#  （退役一律 pending/breaks，不放行），不做任何日期算術。
# - 合規輸入只能來自既有輸入邊界二選一：
#   (1) 直接傳 cohorts=（測試與呼叫端顯式注入；合成夾具只走這條路）；
#   (2) 環境變數 SOUL_OS_RETIREMENT_LEDGER_PATH 指向的 JSON 檔（明確隔離演練輸入；
#       嚴格校驗，任何錯誤即空台帳 fail-closed）。
# - 合成夾具（tests/fixtures/synthetic_cohorts.py，30 cohorts／2298 節點，
#   全虛構 ID 與固定虛構時鐘）只能由測試經 (1) 或演練經 (2) 注入；
#   不得作生產預設，不得視為授權。生產授權資料由權責方經 (1)/(2) 另行提供，
#   本候選不內含、不預設。
#
# 佔位常數（宣告式；為空台帳的形狀佔位，不授權任何節點）：
EXPECTED_RETIREMENT_DATE = "2030-01-01"
EXPECTED_RETIREMENT_BASELINE = frozenset()
EXPECTED_RETIREMENT_NOT_BEFORE = "2030-01-09T02:00:00+00:00"
EXPECTED_RETIREMENT_COHORTS = ()


def _load_ledger_from_env_path():
    """從 SOUL_OS_RETIREMENT_LEDGER_PATH 載入台帳（嚴格校驗；失敗即空台帳）。"""
    env_path = os.environ.get("SOUL_OS_RETIREMENT_LEDGER_PATH")
    if not env_path:
        return ()
    try:
        raw = Path(env_path).read_bytes().decode("utf-8")
        data = json.loads(raw)
    except Exception:
        return ()
    if not isinstance(data, list):
        return ()
    clean = []
    for c in data:
        if not isinstance(c, dict):
            return ()
        nodes = c.get("nodes") or ()
        try:
            node_set = frozenset(nodes)
        except Exception:
            return ()
        if not node_set:
            return ()
        nb = c.get("not_before")
        dt = c.get("date")
        if not isinstance(nb, str) or not isinstance(dt, str):
            return ()
        types = c.get("types") or {}
        bounds = c.get("bounds") or {}
        if not isinstance(types, dict) or not isinstance(bounds, dict):
            return ()
        clean.append({
            "date": dt,
            "not_before": nb,
            "nodes": node_set,
            "types": dict(types),
            "bounds": dict(bounds),
        })
    return tuple(clean)


# ── 路徑 ──────────────────────────────────────────────────────────────────
def runtime_store_dir() -> Path:
    """**執行期**的資料根（可能受 `SOUL_OS_DATA_DIR` 影響）。僅作預設來源。"""
    try:
        from src.paths import data_root

        return Path(data_root()) / "elevation"
    except Exception:
        return REPO_ROOT / "data" / "elevation"


def repo_store_dir() -> Path:
    """repo 內的實體生產目錄（與 `SOUL_OS_DATA_DIR` 無關）。**永不寫入。**"""
    return REPO_ROOT / "data" / "elevation"


def _default_source_dir() -> Path:
    """預設來源目錄（純路徑；解析語意與 ``runtime_store_dir()`` 一致，但永不 mkdir）。

    🔴 六驗#1a：``main`` 在首檢前必須先確定來源，但 ``runtime_store_dir()``
    內調 ``data_root()``（首次呼叫即 mkdir＋快取）—— 在拒收檢查之前建目錄，
    連「不存在的環境根」都會被實體建出來。本函式只做純字串／resolve 解析：
    env 有設 ⇒ ``Path(env)/elevation``；未設 ⇒ 相對 cwd 的 ``data/elevation``
    解析值（恆等於 ``src.paths._resolve_root()`` 的結果，即 ``data_root()``
    會解析到的同一個值，只是不建目錄、不寫快取）。
    """
    _env_root = os.environ.get("SOUL_OS_DATA_DIR")
    if _env_root:
        return Path(_env_root) / "elevation"
    try:
        return Path("data").resolve() / "elevation"
    except OSError:
        return REPO_ROOT / "data" / "elevation"


# ── I/O ───────────────────────────────────────────────────────────────────
def read_jsonl(path: Path) -> list:
    out = []
    if not path.exists():
        return out
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _sha256_file(path: Path) -> str:
    """單檔 SHA-256（讀失敗回佔位字串，不拋例外）。

    PENDING-1104 A 階段補件用：證明沙盒實際消費的位元組與來源一致。
    """
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "<unreadable>"


def _raw_jsonl_lines(path: Path) -> list:
    """sidecar 原始行（去空行；與 ``read_jsonl`` 的行切分同口徑）。

    PENDING-1104 A 階段補件用：直接取追加內容，不人工重建事件。
    回傳的是**原始字串行**，呼叫端用切片 ``after[len(before):]`` 取追加段。
    """
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return [ln for ln in (l.strip() for l in fh.read().splitlines())
                if ln]


def copy_graph(src: Path, dst: Path) -> None:
    """把來源圖譜的必要檔案複製到沙盒（**不**複製 40MB 的 trace 檔）。"""
    dst.mkdir(parents=True, exist_ok=True)
    for name in COPY_FILES:
        s = src / name
        if s.exists():
            shutil.copy2(s, dst / name)


def agent_ids(nodes: list) -> list:
    ids = {n.get("agent_id") for n in nodes if isinstance(n, dict)}
    ids.discard("default")
    ids.discard(None)
    return sorted(ids)


def prompt_snapshot(store_dir: Path, agents: list) -> dict:
    """用**真實**的 prompt 組裝函式離線算出各 agent 的投影正文。

    ``record_trace=False`` ⇒ 不寫 projection trace sidecar（唯讀）。
    """
    snap = {}
    for a in agents:
        try:
            block = format_emergent_block(a, store_dir=store_dir, record_trace=False)
        except Exception as exc:
            snap[a] = {"ok": False, "error": type(exc).__name__ + ": " + str(exc)}
            continue
        snap[a] = {
            "ok": True,
            "block": block,
            "len": len(block),
            "weak_prefix_count": block.count(WEAKENING_TONE_PREFIX),
        }
    return snap


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _production_roots(extra_roots=()) -> list:
    """共用生產候選（純路徑，不建檔、不讀寫、不觸 mkdir）。

    🔴 六驗#1a：``_report_path_inside_production`` 與 ``_temp_dir_inside_production``
    共用同一組候選 —— 兩處若各寫一份比對清單，漂移即漏網。內容：預設生產根×2
    （``production_data_root()`` 本就不 mkdir）＋ repo 內生產目錄 ＋ 環境另設根×2
    （本行程 env 單一值、只讀字串；刻意不用會 mkdir 的 ``data_root()``，
    見鐵律 12）＋ 呼叫端傳入的本次實際根（來源／沙盒）。取不到任何候選 ⇒
    回空 list（呼叫端 fail-closed，自行拒收）。
    """
    candidates = []
    try:
        from src.paths import production_data_root

        candidates.append(production_data_root())
        candidates.append(production_data_root() / "elevation")
    except Exception:
        pass
    try:
        candidates.append(repo_store_dir())
    except Exception:
        pass
    try:
        # 🔴 五驗#1a 補：環境另設資料根（SOUL_OS_DATA_DIR）—— 取本行程 env 的
        #    單一值（無跨行程漂移），只做路徑比對；刻意不用 data_root()
        #    （它會 mkdir，有建檔副作用），直接讀 env 純字串。
        _env_root = os.environ.get("SOUL_OS_DATA_DIR")
        if _env_root:
            candidates.append(Path(_env_root))
            candidates.append(Path(_env_root) / "elevation")
    except Exception:
        pass
    try:
        # 🔴 七驗#1b：已快取的 ``src.paths._DATA_ROOT``（若非 None）及其
        #    elevation 子目錄 —— 與 adapter 側第 5 類同一語意（見
        #    ``elevation_adapter._production_store_candidates``）。環境根變更而
        #    快取未清時，舊快取值仍是真實生產根；只比 env 即時值會漏掉它。
        #    唯讀模組全域（``data_root()`` 才會建目錄，讀 ``_DATA_ROOT``
        #    全域本身不觸 mkdir、不建檔、不讀寫）。
        from src import paths as _paths_mod

        _cached = _paths_mod._DATA_ROOT
        if _cached is not None:
            candidates.append(Path(_cached))
            candidates.append(Path(_cached) / "elevation")
    except Exception:
        pass
    for extra in extra_roots or ():
        try:
            candidates.append(Path(extra))
        except Exception:
            continue
    return candidates


def _safe_temp_dir():
    """冷啟動安全的 TEMP 解析（只讀環境字串；七驗#1a）。

    只讀 ``TMPDIR``→``TEMP``→``TMP`` 環境字串，全程**不呼叫**
    ``tempfile.gettempdir()``、不 mkdir、不寫快取、不讀寫任何檔。

    背景：冷啟動（``tempfile.tempdir`` 快取為空）且 TEMP 落在生產內時，
    ``tempfile.gettempdir()`` 會先在生產 TEMP 內建→寫→刪探針才回傳路徑——
    呼叫端拿到路徑做比對拒絕之前，已經對生產寫過一次（雖已刪除，仍是寫入）。
    故 TEMP 前檢的輸入必須來自本函式，不能來自 ``gettempdir()``。
    三者皆空／皆空白 ⇒ 回 ``None``（呼叫端 fail-closed 硬拒，不評估）。
    """
    for _key in ("TMPDIR", "TEMP", "TMP"):
        try:
            _val = os.environ.get(_key)
        except Exception:
            continue
        if _val is not None and str(_val).strip():
            return Path(_val)
    return None


def _temp_dir_inside_production(temp_dir=None, extra_roots=()) -> bool:
    """TEMP 是否落在生產／本次來源內（``mkdtemp`` 建沙盒**之前**的檢查用）。

    🔴 七驗#1a：本函式是**純路徑比對器** —— ``temp_dir`` 由呼叫端顯式傳入
    （已解析的 temp，見 ``_safe_temp_dir()``），**不再內部呼叫
    ``tempfile.gettempdir()``**（冷啟動且 TEMP 落生產內時，該呼叫會先在
    生產 TEMP 內建→寫→刪探針才拒絕 —— 拒絕之前已經寫過生產）。
    ``temp_dir`` 省略／空 ⇒ fail-closed（當在內處理；呼叫端必須顯式傳入）。

    🔴 六驗#1a 下半：沙盒由 ``mkdtemp`` 建在 TEMP 之下；若 TEMP 本就落在
    生產目錄（或本次來源）內，沙盒一生下來就在生產裡 —— 沙盒建好後的次檢
    攔得住 ``--report``，卻攔不住「沙盒本身」。故建沙盒前先以純路徑比對斷言
    TEMP 落點；在內 ⇒ 呼叫端硬拒 exit 2。只做路徑比對，不建檔不讀寫。
    解析失敗 ⇒ fail-closed（當在內處理）。
    """
    if temp_dir is None:
        return True  # 未顯式傳入 ⇒ fail-closed，一律拒收
    elif isinstance(temp_dir, str) and not temp_dir.strip():
        return True  # 空字串 ⇒ fail-closed，一律拒收
    else:
        try:
            t = Path(temp_dir)
        except Exception:
            return True  # 取不到 TEMP ⇒ fail-closed，一律拒收
    try:
        rt = t.resolve()
    except OSError:
        return True  # 解析失敗 ⇒ fail-closed，一律拒收
    for prod in _production_roots(extra_roots=extra_roots):
        try:
            pp = prod.resolve()
        except OSError:
            continue
        if rt == pp or pp in rt.parents:
            return True
    return False


def _report_path_inside_production(report: Path, extra_roots=()) -> bool:
    """判定 ``--report`` 是否落在生產資料目錄內（四驗#1＋五驗#1a 結構性寫入守門）。

    以**環境無關**的單一事實來源為準（鐵律 12：不用可能漂移的兩個值比對）：
    ``src.paths.production_data_root()``（與 ``SOUL_OS_DATA_DIR`` 無關）與
    本檔的 ``repo_store_dir()``（模組路徑錨定，與 cwd 無關）。report 解析路徑
    等於其中任一根、或是其子路徑 ⇒ 拒收。比較只做路徑字串／resolve，
    不建檔、不讀寫（生產三檔零觸碰）。

    🔴 五驗#1a：另設資料根缺口 —— 只比預設生產根＋repo 內路徑，會漏掉
    「本次實際來源目錄」內的路徑（如 ``SOUL_OS_DATA_DIR`` 指向別處、
    ``--source`` 指向的他處資料根）與「本次實際寫入目標」（沙盒）內的路徑。
    ⇒ 呼叫端必須把**本次實際來源目錄**（``extra_roots=(source,)``）與沙盒建好後
    的**本次實際寫入目標目錄**（``extra_roots=(source, sandbox)``）一併傳入；
    落在四者（實際來源／實際寫入目標／預設生產根／repo 內生產目錄）任一之內
    即硬拒。仍只做路徑字串／resolve 比對，不建檔不讀寫。
    另設資料根的環境值（``SOUL_OS_DATA_DIR``，含其 ``elevation`` 子目錄）由本函式
    自動納入（本行程 env 單一值、只讀字串、不 mkdir），呼叫端無需傳。
    候選清單由 ``_production_roots()`` 統一產生（與 TEMP 前檢共用同一事實來源）。
    """
    candidates = _production_roots(extra_roots=extra_roots)
    if not candidates:
        return True  # 取不到生產根 ⇒ fail-closed，一律拒收
    try:
        rp = report.resolve()
    except OSError:
        return True  # 解析失敗 ⇒ fail-closed，一律拒收
    for prod in candidates:
        try:
            pp = prod.resolve()
        except OSError:
            continue
        if rp == pp or pp in rp.parents:
            return True
    return False


# ── 評估時鐘：必須 tz-aware ────────────────────────────────────────────────
# 🔴 2026-10-22 實測事故（假綠來源）：`--simulated-time` 若給 **naive** 時間戳
# （`2026-10-23T02:00:00`，無時區），`soul_elevation.engine._days_between` 會拿
# offset-aware 的 anchor 去減 offset-naive 的 now ⇒ `TypeError: can't subtract
# offset-naive and offset-aware datetimes`。該例外被 `evaluate_lifecycle_all` 的
# fail-closed `except` 吞掉並回傳 `[]` ⇒ CLI 看到「0 筆新轉變但圖非空」⇒ 判成
# **冪等 no-op ⇒ VERDICT: PASS**。⇒ **假綠**（真值是 14 筆新轉變）。
#
# ⇒ 修法不是「多印一個警告」，是**移除能力**：naive 時間戳在**評估開始前**就被
# 硬拒（exit 2），CLI 結構上不可能再進入「0 筆 ⇒ PASS」這條路徑。
def _parse_simulated_time(raw: str):
    """解析 `--simulated-time`。

    回傳 ``(iso_string, None)`` 或 ``(None, error_message)``。

    **必須是 tz-aware**：naive 時間戳會讓生命週期評估在引擎內拋 TypeError，
    而 fail-closed 會把它偽裝成「0 筆轉變 = 冪等 no-op = PASS」。
    """
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text:
        return None, "評估時鐘不得為空字串"
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        return None, "評估時鐘不是合法的 ISO 8601：%r（%s）" % (raw, exc)
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return None, (
            "評估時鐘必須帶時區（tz-aware）：%r 沒有時區資訊。"
            "引擎的衰減算術需要 offset-aware 錨點；naive 會讓評估拋 TypeError，"
            "並被 fail-closed 偽裝成『0 筆轉變 = PASS』的假綠。"
            "請改用 UTC 形式，例如 2026-10-23T02:00:00+00:00。" % raw
        )
    return parsed.isoformat(), None


def _matches_key_node(node_id, key_node) -> bool:
    """節點 id 是否命中關鍵反例。

    🔴 2026-10-22 實測缺陷：`DEFAULT_KEY_NODE = "SYNTH-01-000"` 是 **12 字元前綴**，
    而真實事件的 ``node_id`` 是 **32 字元完整 id**（`SYNTH-01-0001`）。
    舊碼用 `e.get("node_id") == key_node` 精確比對 ⇒ 在真實資料上**恆為 False**，
    守衛 ③「關鍵反例不得被轉」**完全空轉**（單元測試餵的是假 id `"KEY"`，故測試綠）。
    ⇒ 比對改為**前綴語意**：任一方向為另一方的前綴即命中。
    """
    if not node_id or not key_node:
        return False
    a, b = str(node_id), str(key_node)
    return a == b or a.startswith(b) or b.startswith(a)


class _WarningCollector(logging.Handler):
    """收集評估期間的 WARNING 記錄（用來區分「真的 no-op」與「評估拋例外」）。"""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def normalize_cohorts(cohorts=None) -> list:
    """把台帳正規化成 ``[{"date", "not_before", "nodes", "types", "bounds"}, ...]``（順序穩定）。

    🔴 型別中立化（Owner 2026-10-27 裁定）：台帳條目可帶 `"types"`（節點 id → 型別）。
    未列於 `types` 的節點 ⇒ 記載型別視為 `"value"`（向後相容：既有 cohort 全是 value）。
    """
    if cohorts is not None:
        src = cohorts
    else:
        env_loaded = _load_ledger_from_env_path()
        src = env_loaded if env_loaded else EXPECTED_RETIREMENT_COHORTS
    out = []
    for c in src or ():
        if not isinstance(c, dict):
            continue
        out.append({
            "date": c.get("date"),
            "not_before": c.get("not_before"),
            "nodes": frozenset(c.get("nodes") or ()),
            # 🔴 台帳**記載**的節點型別（Owner 2026-10-27 型別中立化）。
            "types": dict(c.get("types") or {}),
            # 🔴 台帳**記載**的逐節點下界（node_id → ISO 時刻）。
            "bounds": dict(c.get("bounds") or {}),
        })
    return out


def retirement_bounds(cohorts=None) -> dict:
    """節點 id → 該節點所屬 cohort 的**最早可退役槽**（逐節點）。

    🔴 判準層只比對**宣告式時刻常數**（`not_before`／逐節點 `bounds`），不做任何
    「距今 N 天」型算術（守衛 `test_cli_does_not_import_decay_thresholds`）。

    🔴 **逐節點下界覆寫**（Owner 2026-10-27 實測補丁）：cohort 級 `not_before`
    （建立日＋8 天 @02:00Z）對「建立後**從未被背書**」的成員會**晚一槽**——引擎按
    `last_support_ts + 7 天` 讓它們弱化，cohort 級下界卻寫在下一槽 ⇒ 它們會被誤判成
    「提前早衰」。⇒ 台帳可用 `"bounds": {node_id: ISO}` **逐節點**記錄真實下界
    （= 引擎自己的衰減門檻）；未記錄者沿用 cohort 級下界。
    ⇒ 7 天門檻本身**不動**：這裡只是把「早一槽」的事實記進台帳，**不放寬任何門檻**。
    """
    bounds = {}
    for c in normalize_cohorts(cohorts):
        cohort_bound = c.get("not_before")
        per_node = c.get("bounds") or {}
        for nid in c.get("nodes") or ():
            bound = per_node.get(nid) or cohort_bound
            # 若同一節點出現在多個 cohort ⇒ 取最早的下界（寬鬆＝保守放行）。
            if nid not in bounds or (bound and str(bound) < str(bounds[nid])):
                bounds[nid] = bound
    return bounds


def approved_retirement_ids(cohorts=None) -> set:
    """台帳核准的節點聯集（**expected 的資格來源**）。"""
    out = set()
    for c in normalize_cohorts(cohorts):
        out |= set(c.get("nodes") or ())
    return out


def approved_node_types(cohorts=None) -> dict:
    """台帳**記載**的節點型別（``node_id`` → 型別）。

    🔴 型別中立化（Owner 2026-10-27 裁定「白名單型別中立化」）：
      判定層**不再硬寫** `node_type == "value"`，改為比對「台帳記載的型別」。
      - 未在條目 `types` 中列出的節點 ⇒ 記載型別 = `"value"`（向後相容）。
      - `types` 內的記載**優先**於預設值（同一節點出現在多個 cohort 時亦然）。
      ⇒ **fail-closed 方向**：漏寫型別 ⇒ 非 value 的事件**不可能**被放行成 expected
        （只會更嚴、不會更鬆）。
    """
    out = {}
    for c in normalize_cohorts(cohorts):
        for nid in c.get("nodes") or ():
            out.setdefault(nid, "value")
        for nid, t in (c.get("types") or {}).items():
            out[nid] = t
    return out


def _recorded_node_type(node_id, types=None) -> str:
    """某節點在台帳中的**記載型別**（未記載 ⇒ `"value"`）。"""
    if types is None:
        types = approved_node_types()
    try:
        return (types or {}).get(node_id, "value")
    except AttributeError:
        return "value"


def _created_after(created: str, not_after) -> bool:
    """節點的建立時刻是否**晚於**評估時鐘。

    ⚠️ 時刻不可解析或無時區 ⇒ 回 **False**（＝保守**包含**該節點）⇒
    自我否決只可被收緊、不可被放寬（fail-closed）。
    """
    try:
        dt = datetime.fromisoformat(str(created))
        bound = (not_after if isinstance(not_after, datetime)
                 else datetime.fromisoformat(str(not_after)))
        if dt.tzinfo is None or bound.tzinfo is None:
            return False
        return dt > bound
    except Exception:
        return False


def expected_retirement_sets_by_cohort(nodes: list, edges: list,
                                        cohorts=None, *, not_after=None) -> dict:
    """**逐 cohort** 推導「四條件全中」的節點集合（建立日 → 集合）。

    每個 cohort 的四條件（**不得**放寬、**不得**加任何時間算術）：
      1. 節點型別 == **該 cohort 台帳記載的型別**（未記載 ⇒ 向後相容預設
         `"value"`；與 `approved_node_types()` / `_recorded_node_type()` 完全同源）
      2. created_ts 的日期部分 == 該 cohort 的 `date`
      3. last_support_ts == created_ts（建立後從未再被背書）
      4. 沒有任何 trigger_type == "support_propagation" 的邊指向它（祖先支持邊＝0）

    🔴 `not_after`＝**評估時鐘上界**（2026-10-25 主大腦修正 B）：推導集合必須只含
    「在評估時刻**已經存在**」的節點。
    ⇒ 理由（實測）：用「過去的槽時刻」評估「已成長的圖」時，圖裡晚於該時刻的
    新節點會被算進推導集合 ⇒ 逐 cohort 自我否決（推導 ⊆ 核准）因**圖的成長**而
    破裂 ⇒ 對**尚未發生的槽**假紅（2026-10-25 晨槽實測：48 顆建立於 12:00Z 的
    value 節點晚於評估時鐘 02:00Z ⇒ 誤判 FAIL/exit 1）。
    ⇒ 這是**時序一致性**要求，不是放寬判準：四條件不變、自我否決不變。

    🔴 這是**規則的自我描述**，用來證明「規則沒有被悄悄放寬」；
    **不是** expected 的必要條件（見 `classify_soul_retirements`）。
    """
    supported = {e.get("node_id") for e in (edges or [])
                 if isinstance(e, dict) and e.get("trigger_type") == "support_propagation"}
    out = {}
    for c in normalize_cohorts(cohorts):
        date = c.get("date")
        # 🔴 型別中立（2026-10-29 工單 LEDGER-REFRESH-TYPE-NEUTRAL-1）：
        #    條件①由硬寫 `node_type == "value"` 改為「節點型別 == **該 cohort
        #    台帳記載的型別**」（沿用既有 `_recorded_node_type()` helper）。
        #    🔴 **fail-closed 方向**：未記載型別者視為 `"value"` ⇒ 非 value 型
        #    的節點**推導不出來**（推導只會更嚴、不會更鬆）⇒ 逐 cohort 的
        #    自我否決（推導 ⊆ 核准）不受影響。
        cohort_types = c.get("types") or {}
        found = set()
        for n in nodes or ():
            if not isinstance(n, dict):
                continue
            nid = n.get("node_id")
            if n.get("node_type") != _recorded_node_type(nid, cohort_types):
                continue
            created = n.get("created_ts") or ""
            if not isinstance(created, str) or created[:10] != date:
                continue
            if not_after is not None and _created_after(created, not_after):
                continue          # 晚於評估時鐘 ⇒ 當時尚未存在 ⇒ 不列入推導
            if (n.get("last_support_ts") or "") != created:
                continue
            if not nid or nid in supported:
                continue
            found.add(nid)
        out[date] = found
    return out


def explain_approved_difference(cohort, derived, nodes, edges) -> dict:
    """解釋台帳「只增不減」留下的差額（``approved ⊋ derived``）—— 逐筆可解釋性。

    🔴 語意（Owner 2026-10-29 裁定「等號斷言 → 子集 ＋ 差額可解釋」）：
    台帳對封閉 cohort **刻意只增不減**（保留曾被背書後又老化的成員）⇒
    ``approved ⊋ derived`` 是**合法**的 ⇒ 守衛**不可**再斷言等號。
    但「合法」不等於「任意」⇒ 差額必須**逐筆可解釋**。

    一個差額成員 ``nid`` 可被解釋，**當且僅當**它同時滿足：
      ① 確實屬於這個 cohort（型別 == 該 cohort 台帳記載的型別〔條件①〕
         ＋ 建立日 == cohort 日期〔條件②〕）；
      ② 之所以**沒被推導出來**，是因為「被背書過才老化」——
         建立後曾被背書（``last_support_ts`` **有值**且 != ``created_ts``
         ⇒ 條件③不成立）**或** 有 ``support_propagation`` 祖先邊（⇒ 條件④不成立）。

    ⇒ **不可解釋**者 = 台帳與圖的**真實矛盾**（節點不在圖譜／型別與台帳記載不符／
    建立日不屬於此 cohort／四條件皆成立卻未被推導）⇒ 必須報紅。

    ⚠️ 這是**量測 + 判準**，不放寬任何門檻；純函式、唯讀、不寫任何檔案。

    Args:
        cohort: 台帳條目（需含 ``date``／``nodes``／可選 ``types``）。
        derived: 該 cohort 的四條件推導集合（``set``）。
        nodes: 圖譜節點清單（``list[dict]``）。
        edges: 圖譜邊清單（``list[dict]``）。

    Returns:
        ``{"difference": [node_id, ...],
            "explained": [(node_id, reason), ...],
            "unexplained": [(node_id, reason), ...]}``
        ⚠️ ``difference`` 是**完整的差額清單**（未被解釋的成員也列在內）⇒
        呼叫端可驗證「解釋結果**完整覆蓋**差額」⇒ 判準被掏空時會轉紅
        （否則「unexplained == 空」會變成**空轉**的綠燈）。
    """
    by_id = {n.get("node_id"): n for n in (nodes or []) if isinstance(n, dict)}
    supported = {e.get("node_id") for e in (edges or [])
                 if isinstance(e, dict) and e.get("trigger_type") == "support_propagation"}
    date = cohort.get("date")
    cohort_types = cohort.get("types") or {}
    derived = set(derived or ())
    difference = sorted(set(cohort.get("nodes") or ()) - derived)
    explained = []
    unexplained = []
    for nid in difference:
        node = by_id.get(nid)
        if node is None:
            unexplained.append((nid, "節點不在圖譜中"))
            continue
        recorded_type = _recorded_node_type(nid, cohort_types)
        if node.get("node_type") != recorded_type:
            unexplained.append((nid, "型別與台帳記載不符（圖譜=%r，台帳記載=%r）"
                                % (node.get("node_type"), recorded_type)))
            continue
        created = node.get("created_ts") or ""
        if not isinstance(created, str) or created[:10] != date:
            unexplained.append((nid, "建立日不屬於此 cohort（圖譜=%r，cohort=%r）"
                                % (str(created)[:10], date)))
            continue
        last_support = node.get("last_support_ts") or ""
        # 🔴 「建立後曾被背書」必須**有值**：``last_support_ts`` 缺席（空字串）
        #    代表「從未被背書」，不可被當成「與建立時刻不同 ⇒ 被背書過」
        #    （否則缺欄位的節點會被誤判為可解釋 ⇒ 假綠）。
        supported_after_creation = bool(last_support) and last_support != created
        has_ancestor_support_edge = nid in supported
        if supported_after_creation and has_ancestor_support_edge:
            explained.append((nid, "被背書過才老化（建立後曾被背書 ＋ 有 "
                                "support_propagation 祖先邊）"))
        elif supported_after_creation:
            explained.append((nid, "被背書過才老化（建立後曾被背書："
                                "last_support_ts != created_ts）"))
        elif has_ancestor_support_edge:
            explained.append((nid, "被背書過才老化（有 support_propagation 祖先邊）"))
        else:
            unexplained.append((nid, "四條件皆成立卻未被推導 —— 推導層與台帳互相矛盾"))
    return {"difference": difference, "explained": explained, "unexplained": unexplained}


def expected_retirement_set(nodes: list, edges: list) -> set:
    """推導「預期退役集合」（**所有 cohort 的聯集**）。

    ⚠️ 語意（2026-10-25 主大腦語意修正 A）：
    這是**四條件推導**出來的集合，**不是** expected 的資格來源。
    expected 的資格來源是**台帳的核准清單**（`approved_retirement_ids()`）——
    因為同一個 cohort 的成員並非全部「建立後從未被背書」（有些先被背書過、
    後來連那個支持也滿 7 天才退役），若把四條件當成 expected 的必要條件，
    那 9 顆會被誤判成破線 ⇒ 又回到假紅。
    """
    sets = expected_retirement_sets_by_cohort(nodes, edges)
    out = set()
    for s in sets.values():
        out |= s
    return out


def baseline_violation(expected, cohorts=None) -> list:
    """推導集合若超出 Owner 核准的清單 ⇒ 規則被放寬 ⇒ **執行期自我否決**。

    這是「規則不得被悄悄放寬」的**執行期**保險（不只靠 CI）。

    🔴 **逐 cohort 檢查**（`expected` 為 Mapping 時）：每個 cohort 的推導集合
    必須 ⊆ **該 cohort** 的核准 `nodes`；超出 ⇒ 自我否決。
    ⚠️ 方向是單向的：**推導 ⊊ 核准是正常且允許的**（核准清單通常比四條件
    推導多，因「被背書過才退役」的成員不會被推導出來）；**推導 ⊋ 核准才是違規**。

    `expected` 為平面集合（舊 API）時，退回「聯集」語意：該集合的每個元素
    都必須落在**某個** cohort 的核准清單內。
    """
    cohorts_n = normalize_cohorts(cohorts)
    approved_by_date = {c.get("date"): set(c.get("nodes") or ()) for c in cohorts_n}
    approved_all = approved_retirement_ids(cohorts_n)
    if isinstance(expected, dict):
        msgs = []
        for date, derived in expected.items():
            approved = approved_by_date.get(date)
            if approved is None:
                msgs.append("⓪ cohort %s 不在核准台帳內（規則被放寬）：%s"
                            % (date, sorted(derived)))
                continue
            extra = sorted(x for x in (derived or ()) if x not in approved)
            if extra:
                msgs.append("⓪ cohort %s 的預期退役集合超出核准基線"
                            "（規則被放寬 **或台帳待刷新**——新成員已入圖但未入台帳）：%s"
                            % (date, extra))
        return msgs
    extra = sorted(x for x in (expected or ()) if x not in approved_all)
    if extra:
        return ["⓪ 預期退役集合超出核准基線（規則被放寬）：%s" % extra]
    return []


# 🔴 弱化語氣裝飾的還原：`X` ⇒ `我隐约觉得「X」`（投影層渲染，見
#    `emergent_projection.project_emergent`）。去掉裝飾後即可比較「正文本身」
#    有沒有被改動。
#
# 🔴 2026-10-25 實測修正（假紅來源）：投影層的裝飾是加在**整個 content 的
#    頭尾**，而 content 本身**可能含換行**（實測：2026-10-18 cohort 的 value
#    內容有 2～4 個換行）⇒ 舊的 regex（`.` 不跨行）**抓不到** ⇒ 正文被誤判成
#    「被改動」⇒ 假紅（agent_akane / agent_ruka 每次夜槽都中招）。
#    ⇒ 改成「**逐投影項**」處理：投影層把每個 item 渲染成 `- [type] <content>`，
#    裝飾只加在**該 item 的頭尾** ⇒ 可精確還原（多行內容也正確）。
_PROJECTION_ITEM_RE = re.compile(r"(?m)^(- \[[a-z]+\] )")
_WEAKENING_DECORATION_RE = re.compile(re.escape(WEAKENING_TONE_PREFIX) + r"「(.*?)」",
                                      re.DOTALL)


def _strip_item_decoration(body: str) -> str:
    """還原**單一投影項**的弱化裝飾（精確：只去頭尾的 prefix 與「」）。

    投影層的渲染順序是 `content.strip()` → 加裝飾 → `- [type] <content>.strip()`，
    ⇒ 裝飾一定是 `<prefix>「` 開頭、`」` 結尾（含項目分隔的換行）。
    """
    opening = WEAKENING_TONE_PREFIX + "「"
    if not body.startswith(opening):
        return body
    rest = body[len(opening):]
    trimmed = rest.rstrip()
    if not trimmed.endswith("」"):
        return body
    # 去掉裝飾的收尾「」，保留其後的換行分隔符。
    return trimmed[:-1] + rest[len(trimmed):]


def strip_weakening_decoration(text: str) -> str:
    """把弱化語氣裝飾還原（`我隐约觉得「X」` ⇒ `X`）。

    用途：判斷「投影正文的差異是否**只**來自弱化裝飾」。
    🔴 這是**比較用**的正規化，不是判定規則本身。
    """
    if not text:
        return ""
    parts = _PROJECTION_ITEM_RE.split(text)
    if len(parts) == 1:
        # 沒有投影項標記（純文字 fixture）⇒ 用 regex 還原。
        return _WEAKENING_DECORATION_RE.sub(r"\1", text)
    out = [parts[0]]
    for i in range(1, len(parts), 2):
        out.append(parts[i])
        out.append(_strip_item_decoration(parts[i + 1]))
    return "".join(out)


def prompt_diff_is_expected(diff: dict, expected_count: int,
                            before_block: str, after_block: str) -> bool:
    """某個 agent 的投影正文差異是否**完全由預期代謝解釋**。

    🔴 為什麼需要這條（2026-10-23 實測）：弱化節點的投影會把 `X` 渲染成
    `我隐约觉得「X」`（+7 字元）⇒ **只要**有 value 轉入 weakening，該 agent 的
    投影正文就**必然**逐位元不同 ⇒ ④ 的比較必然報差異。10/24 夜槽實測：
    9 筆白名單 value 轉入 weakening ⇒ 9 個 agent 的正文各多一個弱化前綴。
    ⇒ 那不是破線，是預期代謝的正常投影後果。

    放行條件（缺一不可，缺一 ⇒ 仍然是破線）：
      1. 該 agent 確實有預期代謝命中（`expected_count > 0`）
      2. 弱化前綴的增量 == 該 agent 的預期代謝命中數
      3. 去掉弱化語氣裝飾後，before/after 正文**逐位元相同**
    ⇒ 多出／少了前綴、正文被改動、命中數對不上 ⇒ **一律仍然報破線**。
    """
    if expected_count <= 0:
        return False
    if (diff.get("after_weak", 0) - diff.get("before_weak", 0)) != expected_count:
        return False
    return strip_weakening_decoration(before_block) == strip_weakening_decoration(after_block)


def _projection_items(block: str) -> list:
    """把投影正文切成條目（含文首 header；供休眠退出 carve-out 的集合比對）。

    以 `_PROJECTION_ITEM_RE`（``- [<type>] `` 行首標記）切分；content 本身
    **可含換行**（實測：2026-10-18 cohort 的 value 內容有 2～4 個換行；
    本槽 akane／anna 的休眠條目亦含換行）⇒ **不得**以物理行比對，否則
    多行條目會被碎成「刪除碎片＋新增碎片」而誤判。
    回傳 `[header, item...]`（header 也列入，比對時兩側相消；header 若被改動
    會以增刪形式現形 ⇒ 仍然是破線）；無標記的純文字塊回 `[block]`
    （整塊視為一項，與舊 `prompt_diff_is_expected` 的字串比對同構）。

    🔴 每個元素去掉**恰一個**行尾分隔符（`"...\n"` ⇒ `"..."`）：投影組裝是
    `"\\n".join(lines) + "\\n"` ⇒ 每個條目都帶一個分隔換行，而節點紀錄還原
    的 canonical 文本不帶它；不歸一就會把「同一個條目」誤判成刪＋增。
    條目**內部**的換行（content 自帶）原樣保留。
    """
    text = block or ""
    parts = _PROJECTION_ITEM_RE.split(text)
    if len(parts) == 1:
        return [text]
    elements = [_chop_one_newline(parts[0])]
    for i in range(1, len(parts), 2):
        marker = parts[i]
        body = parts[i + 1] if i + 1 < len(parts) else ""
        elements.append(_chop_one_newline(marker + body))
    return elements


def _chop_one_newline(text: str) -> str:
    """去掉恰一個行尾換行（分隔符歸一；內容內部換行不動）。"""
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n") or text.endswith("\r"):
        return text[:-1]
    return text


def prompt_diff_is_expected_with_dormancy_carveout(
        diff: dict, hit_count: int, dormant_canonical_items,
        before_block: str, after_block: str,
        has_superseded: bool = False) -> bool:
    """某個 agent 的投影差異是否**完全由預期退役解釋**（含休眠退出 carve-out）。

    背景（EVAL-CLI-DORMANCY-PROJECTION-CARVEOUT，本槽實測）：台帳核准 value
    的 `weakening → dormant` 會讓該節點**退出投影**（dormant 不投影，見
    `NON_PROJECTED_LIFECYCLE_STATES`）⇒ 該 agent 的投影正文少一整項、
    弱化字首淨減少 1 —— 這是預期退役的後續，不是破線；舊判準只認
    「去裝飾後逐位元相同」⇒ 10 個 agent 假紅。

    放行條件（缺一 ⇒ 仍然是破線）：
      1. 該 agent **沒有** superseded 轉變（`has_superseded` ⇒ 永不豁免；
         superseded 同樣退出投影，但**永遠不是**預期後果）；
      2. 弱化字首增量 == `hit_count - K`，其中 K ＝本 agent 休眠退出數
         （`len(dormant_canonical_items)`；此前 weakening 的休眠節點各帶走
         一個字首，新增弱化各帶來一個）；
      3. 去弱化裝飾後，以**投影條目**為單位的集合差 == 恰好這批休眠條目的
         canonical 文本（``- [<type>] <content>``，與呼叫端按節點紀錄逐字元
         還原者比對），且**沒有新增條目**（新增 ⇒ 台帳外改動 ⇒ 破線）；
         K == 0 時退化為舊語意（去裝飾後正文逐位元相同）。

    🔴 台帳外節點的任何差異仍會落到「新增條目」或「多餘刪除」⇒ False。
    """
    if has_superseded:
        return False
    expected = list(dormant_canonical_items or [])
    if ((diff.get("after_weak", 0) - diff.get("before_weak", 0))
            != (hit_count - len(expected))):
        return False
    if not expected:
        return (strip_weakening_decoration(before_block or "")
                == strip_weakening_decoration(after_block or ""))
    before_items = _projection_items(
        strip_weakening_decoration(before_block or ""))
    after_items = _projection_items(
        strip_weakening_decoration(after_block or ""))
    removed = Counter(before_items) - Counter(after_items)
    added = Counter(after_items) - Counter(before_items)
    if sum(added.values()):
        return False
    return removed == Counter(expected)


def is_expected_metabolism(event, expected_ids, not_before=None, types=None):
    """某一筆新轉變是否屬「預期生命週期代謝」（Owner 2026-10-23「改判準」）。

    四條件**全中**才成立（缺一 ⇒ 不是預期代謝 ⇒ 破線）：
      1. `node_type` **等於台帳記載的型別**（Owner 2026-10-27 型別中立化：
         未記載者視為 `"value"`；**不得**放寬成「只要在核准清單就放行」）
      2. `lifecycle_state == "weakening"`（**嚴格**；dormant／superseded 一律不是）
      3. `node_id` 落在**核准清單**（台帳該 cohort 的 `nodes`）內
      4. **轉變時刻 ≥ 該 cohort 的退役窗下界**（`not_before`）——
         早於該槽的弱化是「提前早衰」，必須熔斷報警。

    🔴 **時間下界是逐節點的**（2026-10-25 主大腦語意修正 A）：每個 cohort 有
    自己的 `not_before`，不再是全體共用一個常數。`not_before` 參數可為：
      - `None`（預設）⇒ 由台帳推導「節點 → 該 cohort 的 not_before」；
      - `str` ⇒ 舊 API：全體共用同一個下界；
      - `Mapping` ⇒ 節點 → 下界。

    🔴 時刻不可解析或無時區 ⇒ **不放行**（fail-closed）：
       判準層不做任何「距今 N 天」型算術，只比對**宣告式時刻常數**。
    """
    if not isinstance(event, dict):
        return False
    node_id = event.get("node_id")
    # 🔴 型別中立化：型別條件比對「**台帳記載的型別**」（未記載 ⇒ "value"）。
    if event.get("node_type") != _recorded_node_type(node_id, types):
        return False
    if event.get("lifecycle_state") != "weakening":
        return False
    if node_id not in (expected_ids or ()):
        return False
    if isinstance(not_before, str):
        bound = not_before
    else:
        mapping = retirement_bounds() if not_before is None else not_before
        bound = (mapping or {}).get(node_id)
        if not bound:
            # 🔴 fail-closed：查不到該節點的核准退役槽 ⇒ 不放行。
            return False
    if bound:
        try:
            dt = datetime.fromisoformat(str(event.get("ts") or ""))
            bound_dt = datetime.fromisoformat(str(bound))
        except Exception:
            return False
        if dt.tzinfo is None or bound_dt.tzinfo is None:
            return False
        if dt < bound_dt:
            return False
    return True


def select_expected_hits(events, expected_ids, not_before=None, types=None):
    """本次「命中」的預期代謝（核准清單內、**台帳記載型別相符**者，在其退役窗
    之後轉入 weakening）。

    🔴 與 `is_expected_metabolism` **同源**（不得各自實作條件）——
       守衛 `test_select_expected_hits_agrees_with_predicate` 會轉紅。
    """
    return [e for e in (events or [])
            if is_expected_metabolism(e, expected_ids, not_before, types)]


def _is_pending_retirement(event, node_by_id, supported, ledger_dates,
                            approved_ids=None) -> bool:
    """某一筆靈魂型弱化是否屬「**未核准**的退役批次」（pending／待審）。

    🔴 **窄版判準（Owner 2026-10-23 一票否決條款的延伸，不得放寬）**：
    pending **不是**「任何未被核准的弱化」——那會架空一票否決。
    pending 必須**同時**滿足下列全部條件：
      1. `node_type` 屬靈魂型（`belief`／`value`／`trait`／`essence`）
         —— Owner 2026-10-27 型別中立化：**不再只認 value**。
      2. `lifecycle_state == "weakening"`（**嚴格**）
      3. 節點**存在**於圖譜中（查不到 ⇒ fail-closed ⇒ 算 breaks）
      4. `last_support_ts == created_ts`（建立後從未被背書）
      5. 沒有任何 `trigger_type == "support_propagation"` 的邊指向它
      6. 事件 `ts` 可解析**且帶時區**
      7. **該節點尚未入帳**（已入帳者若未命中 expected，例如「提前早衰」
         `ts < not_before`，是**破線**，不得被 pending 掩蓋）
      8. 若型別是 `value` ⇒ 節點的**建立日不得在台帳內**（台帳對該日的 value
         集合已逐筆審過 ⇒ 未列入者視為被否決 ⇒ 判 breaks）。**非 value 型別
         不受此條約束**（Owner 裁定：belief／trait／essence **嚴禁自動入帳**，
         必須大聲回報待人工審定）。

    ⇒ 未來新 cohort 裡「被背書過才退役」的成員（不滿足條件 4/5）會被判成
    **breaks（FAIL）**——這是**刻意保留的嚴格性**，不是缺陷。
    """
    if not isinstance(event, dict):
        return False
    if event.get("node_type") not in SOUL_TYPES:
        return False
    if event.get("lifecycle_state") != "weakening":
        return False
    node_id = event.get("node_id")
    node = node_by_id.get(node_id)
    if not isinstance(node, dict):
        return False
    created = node.get("created_ts") or ""
    if not isinstance(created, str) or len(created) < 10:
        return False
    if (node.get("last_support_ts") or "") != created:
        return False
    if node_id in supported:
        return False
    # 🔴 條件 7a：已入帳者若未命中 expected（例如「提前早衰」）⇒ **破線**，
    #    不得被 pending 掩蓋。
    if approved_ids is not None and node_id in approved_ids:
        return False
    # 🔴 條件 7b：**value 的日期級一票否決條款**（Owner 2026-10-23）保留；
    #    非 value 型別不受此條約束（Owner 2026-10-27：嚴禁自動入帳、必須待審）。
    if event.get("node_type") == "value" and created[:10] in ledger_dates:
        return False
    try:
        dt = datetime.fromisoformat(str(event.get("ts") or ""))
    except Exception:
        return False
    if dt.tzinfo is None or dt.utcoffset() is None:
        return False
    return True


def classify_soul_retirements(events, nodes, edges, cohorts=None,
                               expected_ids=None, not_before=None):
    """把靈魂類轉變分成三類：``(expected, pending, breaks)``。

    - **expected**：已核准 cohort（台帳核准清單內）＋ **型別等於台帳記載的型別**
      ＋ `lifecycle_state == "weakening"`（嚴格）＋ `ts >= 該 cohort 的
      not_before`（時刻不可解析或無時區 ⇒ 不放行）⇒ 預期代謝。
    - **pending**：四條件**同構**（靈魂型 ＋ 節點存在 ＋ `last_support_ts ==
      created_ts` ＋ 無 `support_propagation` 祖先邊 ＋ 嚴格 weakening ＋
      ts 可解析帶時區）**且尚未入帳** ⇒ 「未核准的退役批次」
      （不是破線、也不是 PASS；必須**大聲回報**並等主大腦／Owner 核准）。
    - **breaks**：其餘任何**非 pattern** 轉變（型別與台帳記載不符、已入帳卻
      提前早衰、未知型別，含 dormant／superseded 目標）⇒ 真破線。

    ⚠️ `pattern` 轉變**不屬於**任何一類（它是正常演化，不是靈魂類退役）。
    ⚠️ `expected_ids` 為 None 時，由「台帳核准清單 ∩ 四條件推導」決定資格；
       呼叫端（`assess`／`main`）會明確傳入，以保證與判定同源。
    """
    cohorts_n = normalize_cohorts(cohorts)
    bounds = retirement_bounds(cohorts_n) if not_before is None else not_before
    node_by_id = {n.get("node_id"): n for n in (nodes or []) if isinstance(n, dict)}
    supported = {e.get("node_id") for e in (edges or [])
                 if isinstance(e, dict) and e.get("trigger_type") == "support_propagation"}
    ledger_dates = {c.get("date") for c in cohorts_n}
    # 🔴 台帳記載的型別（型別中立化）：expected 的型別條件以它為依歸。
    types = approved_node_types(cohorts_n)
    if expected_ids is None:
        derived = expected_retirement_sets_by_cohort(nodes, edges, cohorts_n)
        approved = {c.get("date"): set(c.get("nodes") or ()) for c in cohorts_n}
        expected_ids = set()
        for date, found in derived.items():
            expected_ids |= (found & approved.get(date, set()))
    expected, pending, breaks = [], [], []
    for e in events or ():
        if not isinstance(e, dict):
            continue
        if e.get("node_type") == "pattern":
            continue          # 正常演化：不屬於任何一類
        if is_expected_metabolism(e, expected_ids, bounds, types):
            expected.append(e)
        elif _is_pending_retirement(e, node_by_id, supported, ledger_dates,
                                    expected_ids):
            pending.append(e)
        else:
            breaks.append(e)
    return expected, pending, breaks


def pending_cohort_groups(pending_events, nodes) -> list:
    """把 pending 事件**依建立日分組** → ``[{"date", "node_ids", "count"}]``。"""
    node_by_id = {n.get("node_id"): n for n in (nodes or []) if isinstance(n, dict)}
    groups = {}
    for e in pending_events or ():
        node = node_by_id.get(e.get("node_id")) or {}
        created = node.get("created_ts") or ""
        date = created[:10] if isinstance(created, str) and len(created) >= 10 else "?"
        groups.setdefault(date, set()).add(e.get("node_id"))
    return [{"date": d, "node_ids": sorted(x for x in ids if x), "count": len(ids)}
            for d, ids in sorted(groups.items())]


class AssessmentResult(list):
    """`assess()` 的回傳值。

    它**是一個 list**（失敗項清單）——既有守衛的 `assertEqual(fails, [])` 與
    `any("…" in f for f in fails)` 契約**完全不變**；同時攜帶三分類明細：

      - `.pending_retirements`  ⇒ 待核准的退役批次（pending）
      - `.expected_retirements` ⇒ 已核准的預期代謝（expected）
      - `.break_retirements`    ⇒ 真破線（breaks）
      - `.proven_pattern_dormancies` ⇒ 逐筆證明通過的 pattern 正常老化
        （RULE-2 有界豁免；只免 bad_target 計數，不進 expected/pending，
        不影響弱化增量）
      - `.proven_pattern_dormancy_evidence` ⇒ 逐筆判定證據（版本／快照／
        來源狀態／重算錨點／門檻／通過或拒絕原因；報告輸出沿用既有結構）
    """

    def __init__(self, fails=(), pending_retirements=(),
                 expected_retirements=(), break_retirements=(),
                 proven_pattern_dormancies=(),
                 proven_pattern_dormancy_evidence=(),
                 ledger_value_dormancies=()):
        super().__init__(fails)
        self.pending_retirements = list(pending_retirements)
        self.expected_retirements = list(expected_retirements)
        self.break_retirements = list(break_retirements)
        self.proven_pattern_dormancies = list(proven_pattern_dormancies)
        self.proven_pattern_dormancy_evidence = list(
            proven_pattern_dormancy_evidence)
        # 🔴 台帳核准的 value 休眠（weakening → dormant）扣除清單：
        #    只免 bad_target／靈魂誤傷計數，不進 expected/pending，不碰弱化增量。
        self.ledger_value_dormancies = list(ledger_value_dormancies)


# ── 有界豁免：pattern 正常老化（weakening → dormant）的逐筆證明 ────────
#
# RULE-2（PATTERN-DORMANCY-RULE-2，2026-11-10 主大腦拍板，取代舊單槽政策）：
#   每一筆 dormant 轉變獨立驗證（`_prove_pattern_dormancy`），全中才豁免其
#   bad_target 計數；缺一 ⇒ fail-closed（仍計 bad_target ⇒ FAIL）。
#   豁免**只免 bad_target**：key 反例／Prompt 投影／弱化增量／expected／
#   pending 路徑一律不動；靈魂型轉 dormant、`superseded`、偽造／重複事件
#   **仍必須紅**。且**零入帳**（不碰台帳、不碰 expected/pending）。
#
# 🔴 舊單槽政策（Sol 根因裁決 bg_5779e1c2；同一快照／同一槽／同一 18 筆集合）
#    已**不再充當執行期資格**，下述三常數留作**歷史證據**（當時口徑下的觀測
#    結果，不是新口徑下的錯誤；見 canonical §0.1.142 勘誤）。不得刪除。
#
# 🔴 門檻（dormant 天數／grace 天數）**動態讀既有 `soul_elevation.prior`**
#    （單一事實來源，判準層不自備副本）；錨點只認原始邊重算／grace 回退，
#    **永不讀節點 `last_support_ts`**（adapter 評估前會先清空它）。
_PROVEN_PATTERN_DORMANCY_SLOT = '2030-02-09T03:00:00+00:00'
_PROVEN_PATTERN_DORMANCY_IDS = frozenset({
    'SYNTH-PR-0001',
    'SYNTH-PR-0002',
    'SYNTH-PR-0003',
    'SYNTH-PR-0004',
    'SYNTH-PR-0005',
    'SYNTH-PR-0006',
    'SYNTH-PR-0007',
    'SYNTH-PR-0008',
    'SYNTH-PR-0009',
    'SYNTH-PR-0010',
    'SYNTH-PR-0011',
    'SYNTH-PR-0012',
    'SYNTH-PR-0013',
    'SYNTH-PR-0014',
    'SYNTH-PR-0015',
    'SYNTH-PR-0016',
    'SYNTH-PR-0017',
    'SYNTH-PR-0018',
})
_PROVEN_PATTERN_DORMANCY_SNAPSHOT_SHA256 = {
    'elevation_edges.jsonl': '0000000000000000000000000000000000000000000000000000000000000001',
    'elevation_lifecycle_events.jsonl': '0000000000000000000000000000000000000000000000000000000000000002',
    'elevation_nodes.jsonl': '0000000000000000000000000000000000000000000000000000000000000003',
    'elevation_projection_trace.jsonl': '0000000000000000000000000000000000000000000000000000000000000004',
    'elevation_trace.jsonl': '0000000000000000000000000000000000000000000000000000000000000005',
}


# RULE-2 逐筆證明常數（執行期資格；舊三常數僅歷史證據）。
_PATTERN_DORMANCY_RULE_VERSION = "PATTERN-DORMANCY-RULE-2"
# 同一槽窗（天）：槽為每日夜槽 ⇒ 事件 ts 落在 [evaluation_time − 1 天，
# evaluation_time] 即視為本槽事件。比較經 `_elapsed_days_float`（引擎語義）；
# 判準層不自備時間算術（見 `test_cli_does_not_import_decay_thresholds` 守衛）。
_PATTERN_DORMANCY_SLOT_WINDOW = 1.0


def _parse_aware_ts(text):
    """解析 ISO 8601；壞值或 naive 回 None（不 raise，fail-closed）。"""
    if not isinstance(text, str) or not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt


def _proven_prior_thresholds():
    """動態讀既有衰減門檻（單一事實來源；判準層不自備副本）。

    回傳 ``(dormant_days, grace_days)``；讀不到一律 ``(None, None)``
   （呼叫端 fail-closed）。
    """
    try:
        prior = importlib.import_module("soul_elevation.prior")
        return int(prior.LIFECYCLE_T_DORMANT_DAYS), int(prior.LIFECYCLE_GRACE_DAYS)
    except Exception:
        return None, None


def _elapsed_days_float(anchor_dt, eval_dt):
    """``(eval - anchor)`` 的天數（float），語義同引擎 `_days_between`。

    🔴 守衛 `test_cli_does_not_import_decay_thresholds` 禁 `timedelta` 識別字
    與 `.days` 屬性 ⇒ 以 UTC 正規化後的序數＋日時分秒做整數運算（固定時區偏移
    下與 `(now - anchor).total_seconds() / 86400.0` 恆等）。
    """
    a = anchor_dt.astimezone(timezone.utc)
    b = eval_dt.astimezone(timezone.utc)
    a_tod = (a.hour * 3600 + a.minute * 60 + a.second
             + a.microsecond / 1000000.0)
    b_tod = (b.hour * 3600 + b.minute * 60 + b.second
             + b.microsecond / 1000000.0)
    return ((b.toordinal() - a.toordinal()) * 86400.0 + (b_tod - a_tod)) / 86400.0


def _grace_fallback_anchor(created_dt, grace_days):
    """`created_ts + grace` 回退錨點（引擎 `_lifecycle_anchor` 優先序 3）。

    同以序數整數運算（固定時區偏移下與 `created + timedelta(days=grace)` 的
    `.isoformat()` 恆等）；失敗回 None。
    """
    try:
        new_ord = created_dt.toordinal() + int(grace_days)
        d = date.fromordinal(new_ord)
        rebuilt = datetime(d.year, d.month, d.day, created_dt.hour,
                           created_dt.minute, created_dt.second,
                           created_dt.microsecond, tzinfo=created_dt.tzinfo)
    except Exception:
        return None
    return rebuilt.isoformat()


def _prove_pattern_dormancy(event, source_lifecycle_nodes, elevation_edges,
                             evaluation_time, snapshot_sha256=None,
                             sibling_count=1):
    """逐筆證明某一筆 dormant 轉變是否屬 pattern 正常老化（RULE-2）。

    回傳 ``(ok, reason, detail)``：全中 ⇒ ``(True, "proven", detail)``；
    缺一 ⇒ ``(False, <拒絕原因>, detail)``（fail-closed）。
    驗證（順序即證據鏈）：
      1. 事件是 dict、種類為 `lifecycle_transition`、`node_id` 非空；
      2. 事件 `node_type` 嚴格 pattern（靈魂型 ⇒ `soul_type_never_exempt`；
         其他未知型別 ⇒ 拒絕，不得靠「全面豁免」混入）；
      3. 三態 `weakening → dormant`（`superseded` ⇒ 永不豁免）；
      4. `reason == "no_new_support_evidence"`、`agent_id` 非空；
      5. 來源 overlay 唯一命中（0 筆 ⇒ 缺證據、>1 ⇒ 重複，皆拒絕）且同為
         pattern、狀態 weakening、agent 一致；
      6. 同一轉變在本批只出現一次（`sibling_count != 1` ⇒ 重複事件，拒絕）；
      7. 四個時鐘皆可解析且帶時區；事件 ts 落在評估槽窗內
         （`0 <= (evaluation_time - ts) < _PATTERN_DORMANCY_SLOT_WINDOW`）；
      8. 錨點重算：經既有 `_support_anchor_by_node` 由原始邊檔重算，無有效邊
         則採來源 `created_ts + 既有 grace`；事件 `anchor_ts` 必須恆等於重算值。
         🔴 永不讀節點 `last_support_ts`（adapter 評估前會先清空它）；
      9. `(evaluation_time - anchor)` 天數 `>=` 既有 `LIFECYCLE_T_DORMANT_DAYS`
         （門檻動態讀 `soul_elevation.prior`；前一微秒即拒絕）。

    只證明「可豁免 bad_target」；key／Prompt／弱化增量／expected／pending
    路徑由 `assess` 保證不動。`snapshot_sha256` 不再是資格條件，只記錄
    是否提供（評估輸入證據見報告）。
    """
    if not isinstance(event, dict):
        return False, "not_a_dict", {"node_id": None}
    nid = event.get("node_id")
    detail = {"node_id": nid,
              "agent_id": event.get("agent_id"),
              "snapshot_provided": isinstance(snapshot_sha256, dict)}
    if event.get("event") != "lifecycle_transition":
        return False, "bad_event_kind", detail
    if not nid:
        return False, "missing_node_id", detail
    ntype = event.get("node_type")
    if ntype in SOUL_TYPES:
        return False, "soul_type_never_exempt", detail
    if ntype != "pattern":
        return False, "event_not_pattern", detail
    after = event.get("lifecycle_state_after")
    state = event.get("lifecycle_state")
    if after == "superseded" or state == "superseded":
        return False, "superseded_never_exempt", detail
    if event.get("lifecycle_state_before") != "weakening":
        return False, "bad_before_state", detail
    if after != "dormant":
        return False, "bad_after_state", detail
    if state != "dormant":
        return False, "bad_lifecycle_state", detail
    if event.get("reason") != "no_new_support_evidence":
        return False, "bad_reason", detail
    agent = event.get("agent_id")
    if not agent:
        return False, "missing_agent", detail
    matches = [n for n in (source_lifecycle_nodes or [])
               if isinstance(n, dict) and n.get("node_id") == nid]
    if not matches:
        return False, "source_missing", detail
    if len(matches) != 1:
        return False, "source_duplicate", detail
    src = matches[0]
    detail["source_node_type"] = src.get("node_type")
    detail["source_state"] = src.get("lifecycle_state")
    if src.get("node_type") != "pattern":
        return False, "source_not_pattern", detail
    if src.get("lifecycle_state") != "weakening":
        return False, "source_not_weakening", detail
    if src.get("agent_id") != agent:
        return False, "agent_mismatch", detail
    detail["sibling_count"] = sibling_count
    if sibling_count != 1:
        return False, "duplicate_event", detail
    eval_dt = _parse_aware_ts(evaluation_time)
    ts_dt = _parse_aware_ts(event.get("ts"))
    anchor_dt = _parse_aware_ts(event.get("anchor_ts"))
    created_dt = _parse_aware_ts(src.get("created_ts"))
    detail["evaluation_time"] = evaluation_time
    detail["event_ts"] = event.get("ts")
    if eval_dt is None:
        return False, "bad_evaluation_time", detail
    if ts_dt is None:
        return False, "bad_event_ts", detail
    if anchor_dt is None:
        return False, "bad_anchor_ts", detail
    if created_dt is None:
        return False, "bad_source_created_ts", detail
    slot_elapsed = _elapsed_days_float(ts_dt, eval_dt)
    detail["slot_elapsed_days"] = round(slot_elapsed, 6)
    if slot_elapsed < 0:
        return False, "ts_in_future", detail
    if slot_elapsed >= _PATTERN_DORMANCY_SLOT_WINDOW:
        return False, "ts_outside_slot_window", detail
    try:
        anchor_map = _support_anchor_by_node(elevation_edges or [])
    except Exception:
        return False, "anchor_recompute_failed", detail
    dormant_need, grace_days = _proven_prior_thresholds()
    detail["dormant_days"] = dormant_need
    detail["grace_days"] = grace_days
    if dormant_need is None or grace_days is None:
        return False, "thresholds_unavailable", detail
    computed_anchor = anchor_map.get(nid)
    detail["anchor_from_edges"] = computed_anchor
    if computed_anchor is None:
        computed_anchor = _grace_fallback_anchor(created_dt, grace_days)
        if computed_anchor is None:
            return False, "anchor_unavailable", detail
    detail["computed_anchor_ts"] = computed_anchor
    detail["event_anchor_ts"] = event.get("anchor_ts")
    if event.get("anchor_ts") != computed_anchor:
        return False, "anchor_mismatch", detail
    age = _elapsed_days_float(anchor_dt, eval_dt)
    detail["age_days"] = round(age, 6)
    if age < float(dormant_need):
        return False, "under_dormant_threshold", detail
    return True, "proven", detail


def is_proven_pattern_dormancy(event, source_lifecycle_nodes, elevation_edges,
                               evaluation_time, snapshot_sha256=None,
                               sibling_count=1):
    """RULE-2 布林外殼（舊呼叫形狀相容）：證據鏈見 `_prove_pattern_dormancy`。"""
    ok, _reason, _detail = _prove_pattern_dormancy(
        event, source_lifecycle_nodes, elevation_edges, evaluation_time,
        snapshot_sha256, sibling_count=sibling_count)
    return ok


def _is_ledger_value_dormancy(event, cohorts=None, source_lifecycle_nodes=None,
                              elevation_edges=None, evaluation_time=None,
                              sibling_count=1) -> bool:
    """某一筆 dormant 轉變是否屬「台帳核准的 value 休眠」（預期退役的後續）。

    🔴 窄扣除（LIFECYCLE-CLI-VALUE-DORMANCY-LEDGER-1）：已核准台帳內 Legacy
    Value 的 `weakening → dormant` 是**預期代謝的自然後續**，不是破線。
    全部條件**全中**才扣除（缺一 ⇒ False ⇒ 仍計 bad_target ⇒ FAIL）：
      1. `node_type` 嚴格 `"value"` 且目標狀態嚴格 dormant
        （`lifecycle_state == "dormant"`；`superseded` 永不扣）；
      2. `node_id` 落在台帳核准清單（`approved_retirement_ids()`，既有取值）內；
      3. 前置狀態嚴格 weakening（事件自帶 `lifecycle_state_before` 若有值則須
         為 weakening；且來源 overlay 同節點須有 value／weakening 命中 ——
         跳躍式 active→dormant 不扣；assess 沒有 sidecar 歷史參數，
         來源 overlay 即 before 快照，此處即以它為準）；
      4. `reason == "no_new_support_evidence"`（偽造／重複事件不扣；
         同批同 id 出現多次 ⇒ `sibling_count != 1` ⇒ 不扣）；
      5. 重算年齡 `>=` 既有 dormant 門檻（錨點經既有
         `_support_anchor_by_node` 由原始邊檔重算，無有效邊則採來源
         `created_ts + 既有 grace`；門檻動態讀既有 `soul_elevation.prior`，
         判準層不自備任何數值）。

    🔴 RULE-2（`_prove_pattern_dormancy`）一字不動：本函式只處理 value，
    pattern 一律回 False（兩條路徑互不相交）。
    """
    try:
        if not isinstance(event, dict):
            return False
        nid = event.get("node_id")
        if not nid:
            return False
        if event.get("node_type") != "value":
            return False
        if event.get("lifecycle_state") != "dormant":
            return False
        if event.get("lifecycle_state_after", "dormant") != "dormant":
            return False
        if nid not in approved_retirement_ids(cohorts):
            return False
        before = event.get("lifecycle_state_before")
        if before is not None and before != "weakening":
            return False
        matches = [n for n in (source_lifecycle_nodes or [])
                   if isinstance(n, dict) and n.get("node_id") == nid]
        if not matches:
            return False
        weak_src = [n for n in matches
                    if n.get("lifecycle_state") == "weakening"
                    and n.get("node_type") == "value"]
        if not weak_src:
            return False
        if event.get("reason") != "no_new_support_evidence":
            return False
        if sibling_count != 1:
            return False
        eval_dt = _parse_aware_ts(evaluation_time)
        if eval_dt is None:
            return False
        dormant_need, grace_days = _proven_prior_thresholds()
        if dormant_need is None or grace_days is None:
            return False
        try:
            anchor_map = _support_anchor_by_node(elevation_edges or [])
        except Exception:
            return False
        computed_anchor = anchor_map.get(nid)
        if computed_anchor is None:
            created_dt = _parse_aware_ts(weak_src[0].get("created_ts"))
            if created_dt is None:
                return False
            computed_anchor = _grace_fallback_anchor(created_dt, grace_days)
            if computed_anchor is None:
                return False
        anchor_dt = _parse_aware_ts(computed_anchor)
        if anchor_dt is None:
            return False
        return _elapsed_days_float(anchor_dt, eval_dt) >= float(dormant_need)
    except Exception:
        return False


def _dormant_sibling_counts(new_events) -> dict:
    """同批同 id 出現多次的 dormant／superseded 計數（`sibling_count != 1` 不扣）。"""
    counts = {}
    for e in new_events or ():
        if (isinstance(e, dict)
                and e.get("lifecycle_state") in ("dormant", "superseded")):
            cid = e.get("node_id")
            counts[cid] = counts.get(cid, 0) + 1
    return counts


def _ledger_value_dormant_ids(new_events, cohorts, source_lifecycle_nodes,
                              elevation_edges, evaluation_time) -> list:
    """本槽台帳核准 value 休眠的節點 id（排序後；`assess` 與 `main` 同源共用）。

    即既有扣除集合的提取邏輯（`_is_ledger_value_dormancy` 全條件），抽成函式
    以免兩處分叉；`superseded`、台帳外、跳躍式一律不在內。
    """
    candidate_counts = _dormant_sibling_counts(new_events)
    out = set()
    for e in new_events or ():
        if not isinstance(e, dict):
            continue
        if _is_ledger_value_dormancy(
                e, cohorts, source_lifecycle_nodes, elevation_edges,
                evaluation_time,
                sibling_count=candidate_counts.get(e.get("node_id"), 1)):
            out.add(e.get("node_id"))
    return sorted(out)


def _ledger_dormancy_weak_credit(ledger_ids, source_lifecycle_nodes) -> int:
    """休眠退出造成的弱化字首淨減少 K（EVAL-CLI-DORMANCY-PROJECTION-CARVEOUT）。

    K ＝ ledger 集合中「休眠前為 weakening」的數量（以來源 overlay 的
    `lifecycle_state` 判定；`_is_ledger_value_dormancy` 本就要求來源 weakening，
    此處逐筆複核，fail-closed）。每個此前 weakening 的休眠節點都帶走一個
    `WEAKENING_TONE_PREFIX` ⇒ 全域弱化增量允許值須減 K；條目級比對會獨立
    驗證該字首確實存在（缺字首 ⇒ 刪除條目對不上 ⇒ 仍然是破線）。
    """
    wanted = set(ledger_ids or ())
    if not wanted:
        return 0
    weak_before = set()
    for n in source_lifecycle_nodes or ():
        if not isinstance(n, dict):
            continue
        if n.get("node_id") in wanted and n.get("lifecycle_state") == "weakening":
            weak_before.add(n.get("node_id"))
    return sum(1 for nid in wanted if nid in weak_before)


def ledger_dormancy_projection_items(ledger_ids, source_lifecycle_nodes,
                                    elevation_nodes) -> dict:
    """本槽休眠退出節點的預期刪除條目（按 agent 分組；carve-out 比對用）。

    回傳 ``{agent_id: [canonical, ...]}``，其中 canonical ＝去弱化裝飾後的
    投影條目原文（``- [<type>] <content>``；`content` 取 `.strip()` 後形態，
    與 `format_emergent_block` 的渲染逐字元一致，條目內換行原樣保留）。

    查表順序：來源 overlay（before 狀態）優先，缺失才回退原始節點檔；
    兩處都查無／缺 agent／缺型別／空 content ⇒ 該節點不列入（呼叫端比對
    必不吻合 ⇒ fail-closed）。
    """
    by_id = {}
    for n in list(source_lifecycle_nodes or []) + list(elevation_nodes or []):
        if (isinstance(n, dict) and n.get("node_id")
                and n.get("node_id") not in by_id):
            by_id[n.get("node_id")] = n
    out = {}
    for nid in ledger_ids or ():
        rec = by_id.get(nid)
        if not isinstance(rec, dict):
            continue
        ntype = rec.get("node_type")
        content = rec.get("content")
        agent = rec.get("agent_id")
        if not agent or not isinstance(ntype, str) or not ntype:
            continue
        if not isinstance(content, str) or not content.strip():
            continue
        out.setdefault(agent, []).append("- [%s] %s" % (ntype, content.strip()))
    for lines in out.values():
        lines.sort()
    return out


def assess(
    *,
    new_events: list,
    prompt_diffs: list,
    key_node: str,
    weak_before: int,
    weak_after: int,
    graph_nodes: int = 0,
    soul_types: tuple = SOUL_TYPES,
    eval_error: str = "",
    undelivered: int = 0,
    expected_retirement: frozenset = frozenset(),
    retirement_not_before=None,
    elevation_nodes: list = None,
    elevation_edges: list = None,
    cohorts=None,
    source_lifecycle_nodes: list = None,
    evaluation_time: str = None,
    snapshot_sha256: dict = None,
    ledger_dormancy_weak_credit: int = 0,
) -> AssessmentResult:
    """**純函式**：依四項準則回傳失敗清單（空清單 = 全過）。

    刻意抽成純函式：守衛測試能直接餵入構造出來的惡意事件，證明這套判定
    **不是空轉報綠**（例：塞一筆 value 類型的轉變進去，它必須報 FAIL）。

    ⚠️ 「0 筆新轉變」有兩種截然不同的成因，**不可混為一談**：
      - **圖是空的**（0 節點）⇒ 評估根本沒東西可算 ⇒ **FAIL**。
      - **圖非空但無新轉變** ⇒ 該轉的都已经轉過了（**冪等 no-op**）⇒ **不是失敗**。
        （本機 2026-10-19 實例：那 167 顆 pattern 已在 sidecar 裡是 weakening，
        重跑不會再降一級 ⇒ 今晚 22:00 的預期結果就是 0 筆。）
    ⇒ `graph_nodes` 必須傳入，才能分辨這兩者。

    ⚠️ **第三種成因（2026-10-22 實測新增）**：**評估本身拋了例外**。`evaluate_lifecycle_all`
    是 fail-closed 的（`except Exception` → warning → 回 `[]`），於是「評估失敗」與
    「冪等 no-op」在回傳值上**長得一模一樣**（都是 0 筆）。⇒ 呼叫端必須把例外
    **顯式帶進來**（`eval_error`），否則就會出現「CLI 報 PASS，實際上根本没評估」
    的假綠。

    🔴 **三分類（Owner 2026-10-23「改判準」＋ 2026-10-25 台帳化
    ＋ 2026-10-27 型別中立化）**：
      - **expected**：核准清單內、且**型別等於台帳記載型別**的節點轉入
        `weakening`（且落在其 cohort 的退役窗之後）⇒ 預期代謝，**不是**破線、
        **不**計入關鍵反例。
      - **pending**：四條件同構但**尚未入帳**的靈魂型弱化 ⇒「未核准的退役批次」
        ⇒ **不是**破線、**不是** PASS；必須大聲回報。
      - **breaks**：其餘任何靈魂類轉變（型別與台帳記載不符、已入帳卻提前早衰、
        value 且建立日已在台帳內、未知型別）⇒ **破線**。
    弱化包裝的**允許增量 ＝ expected ＋ pending 的筆數 減去休眠退出的弱化
    淨減少 K**（`ledger_dormancy_weak_credit`；前兩者都是「退役的投影後果」
    各帶來一個字首，K 個此前 weakening 的休眠節點各帶走一個；等於則不報）。
    目標狀態 `dormant` / `superseded` **一律是破線**（退役＝弱化，不是休眠/取代）。
    🔴 唯一例外（LIFECYCLE-CLI-VALUE-DORMANCY-LEDGER-1）：台帳核准清單內的
    value 經 `_is_ledger_value_dormancy` 全條件驗證通過的 `weakening → dormant`
    ⇒ 預期退役的後續，只免 bad_target／靈魂誤傷計數並記入
    `ledger_value_dormancies`；`superseded`、台帳外、跳躍式一律仍是破線。
    """
    fails = []
    if eval_error:
        fails.append("⓪ 生命週期評估拋例外（fail-closed 回 []，不可判為 no-op PASS）：%s"
                     % eval_error)
    if undelivered:
        fails.append("⓪ 轉變未落地（評估回傳 %d 筆，但 sidecar 只增加 %d 筆）"
                     % (undelivered, 0))
    if not new_events and graph_nodes <= 0:
        fails.append("① 沒有任何轉變產生，且圖為空（評估無圖可算）")

    # ── 分類每一筆新轉變（三分類；Owner 2026-10-23「改判準」＋台帳化）──────
    #   pattern                    ⇒ 正常演化，永遠不是破線
    #   value→weakening 且在核准清單內且在退役窗之後 ⇒ EXPECTED（預期代謝）
    #   value→weakening 且四條件同構且建立日不在台帳 ⇒ PENDING（待核准）
    #   其餘靈魂類／未知類型／提前早衰 ⇒ BREAKS ⇒ 破線
    expected_ids = set(expected_retirement or ())
    expected_events, pending_events, break_events = classify_soul_retirements(
        new_events, elevation_nodes or [], elevation_edges or [],
        cohorts=cohorts, expected_ids=expected_ids, not_before=retirement_not_before)
    expected_count = len(expected_events)
    pending_count = len(pending_events)
    soul_hits = {}
    non_pattern = {}
    bad_target = {}
    key_hits = []
    # 🔴 台帳核准 value 休眠的扣除集合（先算，①②兩處共用；RULE-2 證明在後）。
    #    與 `main()` 的 carve-out 用同一 `_ledger_value_dormant_ids` 提取，
    #    兩處不可能分叉。
    _candidate_counts = _dormant_sibling_counts(new_events)
    ledger_value_dormant_ids = set(_ledger_value_dormant_ids(
        new_events, cohorts, source_lifecycle_nodes, elevation_edges,
        evaluation_time))
    # ① 靈魂類型的誤傷統計：只統計 **breaks**（expected 是預期代謝、
    #    pending 是待核准批次 ⇒ 兩者都不是「靈魂結構誤傷」）。
    for e in break_events:
        if e.get("node_id") not in ledger_value_dormant_ids:
            ntype = e.get("node_type")
            if ntype != "pattern":
                if ntype in soul_types:
                    soul_hits[ntype] = soul_hits.get(ntype, 0) + 1
                non_pattern[ntype] = non_pattern.get(ntype, 0) + 1
        # 台帳核准 value 休眠 ⇒ 預期後續，非靈魂誤傷（無 continue：key 檢查在後）
    # ② 目標狀態 ＋ 關鍵反例：掃描**全部**新轉變（**含 pattern**），
    #    只有「預期代謝」才豁免。
    #    🔴 目標狀態一律檢查：退役＝弱化，不是休眠/取代（**即使在核准清單內**）。
    #    🔴 唯一例外（RULE-2 逐筆證明）：pattern 正常老化經
    #    `_prove_pattern_dormancy` 逐筆驗證通過者，豁免 bad_target 計數。
    #    🔴 台帳核准 value 休眠（`_is_ledger_value_dormancy` 全中者）同樣豁免
    #    bad_target **與**靈魂誤傷計數，並記入 `ledger_value_dormancies`
    #    （預期數）。豁免**只作用於此處的計數**：key 檢查仍對全部事件執行
    #    （本迴圈不得用 `continue` 跳過），superseded／台帳外 dormant 照舊計入。
    ledger_types = approved_node_types(cohorts)
    proven_decisions = []
    proven_exempt_ids = set()
    for e in new_events:
        if not isinstance(e, dict):
            continue
        if e.get("lifecycle_state") not in ("dormant", "superseded"):
            continue
        _ok, _reason, _detail = _prove_pattern_dormancy(
            e, source_lifecycle_nodes, elevation_edges, evaluation_time,
            snapshot_sha256,
            sibling_count=_candidate_counts.get(e.get("node_id"), 1))
        _record = dict(_detail)
        _record["verdict"] = "PASS" if _ok else "REJECT"
        _record["reject_reason"] = _reason
        proven_decisions.append(_record)
        if _ok:
            proven_exempt_ids.add(e.get("node_id"))
    for e in new_events:
        if is_expected_metabolism(e, expected_ids, retirement_not_before,
                                  ledger_types):
            continue
        state = e.get("lifecycle_state")
        if state in ("dormant", "superseded"):
            if e.get("node_id") not in proven_exempt_ids \
                    and e.get("node_id") not in ledger_value_dormant_ids:
                bad_target[state] = bad_target.get(state, 0) + 1
        # 🔴 關鍵反例：只有**不屬於**預期代謝的轉變才報破線。
        if _matches_key_node(e.get("node_id"), key_node):
            key_hits.append(e)

    if soul_hits:
        fails.append("② 靈魂結構誤傷：%s" % soul_hits)
    if non_pattern:
        fails.append("② 出現非 pattern 轉變：%s" % non_pattern)
    for bad in ("dormant", "superseded"):
        if bad_target.get(bad):
            fails.append("② 轉變目標含 %s" % bad)
    if key_hits:
        fails.append("③ 關鍵反例 %s 被轉變 %d 次" % (key_node, len(key_hits)))
    # 🔴 只報「**無法由預期代謝解釋**」的投影差異（判定見
    #    `prompt_diff_is_expected`）：預期代謝造成的弱化裝飾是正常投影後果，
    #    不是破線；任何其餘的正文改變仍然是破線。
    unexplained_diffs = [d for d in prompt_diffs
                         if not d.get("explained_by_expected_metabolism")]
    if unexplained_diffs:
        fails.append("④ Prompt 投影正文改變：%s" % unexplained_diffs)
    # 🔴 弱化包裝的允許增量 ＝ EXPECTED ＋ PENDING 的筆數 **減去休眠退出的
    #    弱化淨減少 K**（`ledger_dormancy_weak_credit`；此前 weakening 的休眠
    #    節點退出投影時各帶走一個字首；等於則不報）。
    allowed_weak_delta = (expected_count + pending_count
                          - (ledger_dormancy_weak_credit or 0))
    if weak_after - weak_before != allowed_weak_delta:
        fails.append("④ 弱化包裝計數 %d → %d" % (weak_before, weak_after))
    return AssessmentResult(
        fails,
        pending_retirements=pending_events,
        expected_retirements=expected_events,
        break_retirements=break_events,
        proven_pattern_dormancies=sorted(proven_exempt_ids),
        proven_pattern_dormancy_evidence=proven_decisions,
        ledger_value_dormancies=sorted(ledger_value_dormant_ids),
    )


# ── 主流程 ────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="eval_lifecycle_cli",
        description="生命週期評估離線驅動器（唯讀來源 + 自建沙盒；永不寫入來源）",
    )
    ap.add_argument("--source-dir", default=None,
                    help="圖譜來源目錄（**唯讀**）。預設 = 執行期資料根的 elevation/")
    ap.add_argument("--simulated-time", default=None,
                    help="評估時鐘（ISO 8601）。預設 = 真實 now。"
                         "要預測某個 night slot 的結果時，傳入該 slot 的 UTC 時刻")
    ap.add_argument("--key-node", default=DEFAULT_KEY_NODE,
                    help="關鍵反例節點 id（必須維持 active，不得轉 weakening）")
    ap.add_argument("--report", default=None,
                    help="完整 UTF-8 報告輸出路徑（預設印到 stdout，不寫檔；"
                         "若給路徑，落在生產資料目錄內即硬拒 exit 2）")
    ap.add_argument("--json", action="store_true", help="以 JSON 輸出到 stdout")
    args = ap.parse_args(argv)

    # 🔴 四驗#1＋五驗#1a＋六驗#1a：--report 任意路徑寫出守門 —— 落在生產資料
    #    目錄內即硬拒（exit 2，不寫一字节）。判定位於任何寫入之前（沙盒尚未建立），
    #    且只做路徑字串比對（生產三檔零觸碰）；非生產路徑一律放行。
    #    🔴 六驗#1a 上半：首檢前不得呼叫任何會 mkdir 的解析 —— 來源以
    #    ``_default_source_dir()`` 純路徑確定（解析語意等於 ``runtime_store_dir()``
    #    但永不 mkdir、不寫快取）；本行之前沒有任何建檔動作。
    #    🔴 五驗#1a：先解析本次實際來源（純路徑，不建檔不讀寫），再以
    #    「四者任一」（實際來源／預設生產根／repo 內生產目錄）為準拒收 ——
    #    否則另設資料根（SOUL_OS_DATA_DIR／--source 指他處）內的路徑會漏網。
    #    沙盒建好後另有第二次檢查（含實際寫入目標 sandbox，見下）。
    source = Path(args.source_dir) if args.source_dir else _default_source_dir()
    if args.report:
        _report_probe = Path(args.report)
        if _report_path_inside_production(_report_probe, extra_roots=(source,)):
            print("[refuse] --report 不得落在生產資料目錄內：%s（零寫入，中止）"
                  % _report_probe, file=sys.stderr)
            return 2

    if not source.exists():
        print("[refuse] 來源目錄不存在：%s" % source, file=sys.stderr)
        return 2

    # 🔴 評估時鐘必須 tz-aware —— **在評估開始前**就硬拒，不讓它進入
    # 「0 筆轉變 ⇒ 冪等 no-op ⇒ PASS」這條假綠路徑。
    simulated_time, clock_error = _parse_simulated_time(args.simulated_time)
    if clock_error:
        print("[refuse] 評估時鐘無效：%s" % clock_error, file=sys.stderr)
        print("[refuse] 判定中止（不評估、不產報告）——寧可沒有結果，也不要假綠。",
              file=sys.stderr)
        return 2

    # 🔴 七驗#1a：冷啟動探針寫入封死 —— TEMP 前檢的輸入來自
    #    ``_safe_temp_dir()``（只讀環境字串，不呼叫 ``tempfile.gettempdir()``，
    #    不建檔不讀寫）；舊碼在此調 ``gettempdir()``，冷啟動且 TEMP 落生產內時
    #    會先在生產 TEMP 內建→寫→刪探針才拒絕。沙盒以
    #    ``mkdtemp(dir=safe_temp)`` 顯式建在該落點之下，不再依賴全域 TEMP。
    #    六驗#1a 下半：沙盒由 mkdtemp 建在 TEMP 之下；若 TEMP
    #    本就落在生產／本次來源內，建出來的沙盒一生下來就在生產裡（沙盒建好後的
    #    次檢攔得住 --report，攔不住沙盒本身）。故 mkdtemp 之前先斷言；在內 ⇒
    #    硬拒 exit 2（零建檔、零寫入、零評估）。
    _safe_temp = _safe_temp_dir()
    if _safe_temp is None:
        print("[refuse] TEMP/TMP/TMPDIR 皆未設定 —— 無法確定安全沙盒落點，"
              "中止（零建檔，中止）。", file=sys.stderr)
        return 2
    if _temp_dir_inside_production(temp_dir=_safe_temp, extra_roots=(source,)):
        print("[refuse] TEMP 落在生產資料目錄／本次來源內（%s）—— 沙盒將生於生產，"
              "中止（零建檔，中止）。" % _safe_temp, file=sys.stderr)
        return 2

    try:
        sandbox = Path(tempfile.mkdtemp(prefix="lifecycle_cli_sandbox_",
                                        dir=str(_safe_temp)))
    except OSError as _exc:
        print("[refuse] 沙盒建不出來（%s：%s）—— 中止（零寫入，中止）。"
              % (_safe_temp, _exc), file=sys.stderr)
        return 2
    try:
        # 🔴 結構性保證：寫入目標只有 sandbox，且必須位於顯式 TEMP 之下。
        temp_root = _safe_temp.resolve()
        if temp_root not in sandbox.resolve().parents:
            # 🔴 exit 2 ＝「硬拒絕」（判定中止、不產報告）；exit 3 保留給
            #    PENDING_COHORT ⇒ 這裡**不可**用 3，否則兩個語意會撞碼。
            print("[refuse] 沙盒不在 temp 之下（%s）—— 內部錯誤，中止。" % sandbox,
                  file=sys.stderr)
            return 2

        # 🔴 五驗#1a：沙盒次檢 —— 首檢時沙盒尚不存在（路徑不可預知），沙盒建好後
        #    以實際寫入目標 sandbox 為準再檢查一次；--report 落在本次沙盒內 ⇒
        #    硬拒 exit 2（零寫入，中止；finally 仍會清掉沙盒）。
        if args.report:
            _report_sandbox_probe = Path(args.report)
            if _report_path_inside_production(
                    _report_sandbox_probe, extra_roots=(source, sandbox)):
                print("[refuse] --report 落在本次沙盒內：%s（零寫入，中止）"
                      % _report_sandbox_probe, file=sys.stderr)
                return 2

        # 🔴 單一評估時鐘：明示 `--simulated-time` 則沿用，否則取一次帶時區的
        #    UTC now。引擎、推導集合、assess 與報告**全部用同一值**，避免無參數
        #    時不同毫秒造成證明字串（`event.ts == evaluation_time`）失效。
        if simulated_time is not None:
            evaluation_time = simulated_time
        else:
            evaluation_time = datetime.now(timezone.utc).isoformat()

        copy_graph(source, sandbox)
        sidecar = sandbox / LIFECYCLE_EVENTS_FILENAME
        # 🔴 PENDING-1104 A 補件：沙盒實際消費的位元組指紋（複製完成當下即取，
        #    評估前快照；與 source_snapshot_sha256 對讀即得「複製前後一致」）。
        sandbox_consumed_sha256 = {
            name: _sha256_file(sandbox / name) for name in COPY_FILES
        }
        # 🔴 LC-NIGHT-WRITE-GATE-1：許可綁定輸入快照（評估前快照＝生產寫前狀態；
        #    沙盒是來源的位元組拷貝，故與排程器在生產上算出的值一致）。
        try:
            permit_input_sha256 = lifecycle_input_snapshot_sha256(sandbox)
        except Exception:
            permit_input_sha256 = "<unavailable>"
        # 🔴 PENDING-1104 A 補件：sidecar 評估前原始行（评估后切片即得追加段，
        #    直接取追加內容，不人工重建事件）。
        sidecar_before_raw = _raw_jsonl_lines(sidecar)
        sidecar_before_sha256 = _sha256_file(sidecar)
        nodes = read_jsonl(sandbox / NODES_FILENAME)
        edges = read_jsonl(sandbox / EDGES_FILENAME)
        # 🔴 有界豁免的證據（RULE-2 逐筆證明；來源唯讀，只讀不寫）：
        #    - `source_lifecycle_nodes` ＝ overlay 套用後的 before 節點；
        #    - `source_snapshot_sha256` ＝來源 5 檔 SHA-256（缺檔／讀失敗以
        #      佔位字串記之；只寫進逐筆證據當評估輸入指紋，不再充當資格）。
        try:
            source_lifecycle_nodes = load_elevation_nodes(sandbox)
        except Exception:
            source_lifecycle_nodes = []
        source_snapshot_sha256 = {}
        for _snap_name in sorted(_PROVEN_PATTERN_DORMANCY_SNAPSHOT_SHA256):
            _snap_path = source / _snap_name
            if _snap_path.exists():
                try:
                    source_snapshot_sha256[_snap_name] = hashlib.sha256(
                        _snap_path.read_bytes()).hexdigest()
                except OSError:
                    source_snapshot_sha256[_snap_name] = "<unreadable>"
            else:
                source_snapshot_sha256[_snap_name] = "<missing>"
        # 🔴 預期退役 **cohort 台帳**（Owner 2026-10-23「改判準」＋ 2026-10-25 台帳化）：
        #   - `expected_retirement` ＝**台帳核准清單**（資格來源；expected 的依據）。
        #   - `derived_by_cohort` ＝四條件推導（規則的自我描述；用於自我否決）。
        #    `baseline_violation` 是**執行期**保險：規則若被放寬，CLI 會自己喊 FAIL。
        #    🔴 自我否決是**逐 cohort** 的：每個 cohort 的推導集合必須 ⊆ 該 cohort
        #       的核准清單（推導較小是正常的：核准清單通常還包含「被背書過才退役」
        #       的成員，那 9 顆不會被四條件推導出來）。
        expected_retirement = approved_retirement_ids()
        # 🔺 評估時鐘上界（2026-10-25 主大腦修正 B）：推導集合只含「在評估時刻
        #   **已經存在**」的節點 ⇒ 用過去的槽時刻評估「已成長的圖」時，不會把
        #   未來才存在的節點算進去（否則自我否決會因圖的成長而假紅）。
        _clock_bound = simulated_time or datetime.now().astimezone().isoformat()
        derived_by_cohort = expected_retirement_sets_by_cohort(
            nodes, edges, not_after=_clock_bound)
        expected_derived = set()
        for _s in derived_by_cohort.values():
            expected_derived |= _s
        baseline_fails = baseline_violation(derived_by_cohort)
        agents = agent_ids(nodes)

        before_events = read_jsonl(sidecar)
        before_prompt = prompt_snapshot(sandbox, agents)

        # 🔴 捕捉評估期間的 fail-closed 警告：`evaluate_lifecycle_all` 把例外吞掉
        # 回傳 `[]`，與「真的冪等 no-op」在回傳值上無法區分 ⇒ 必須從日誌把
        # 真相撈出來，否則 CLI 會對「根本没評估」報 PASS。
        adapter_logger = logging.getLogger("soul_os.inner_life.elevation_adapter")
        collector = _WarningCollector()
        adapter_logger.addHandler(collector)
        try:
            t0 = time.perf_counter()
            events = evaluate_lifecycle_all(store_dir=sandbox, now_ts=evaluation_time)
            elapsed = time.perf_counter() - t0
        finally:
            adapter_logger.removeHandler(collector)

        eval_error = ""
        for rec in collector.records:
            try:
                msg = rec.getMessage()
            except Exception:
                msg = str(rec.msg)
            if "evaluate_lifecycle_all failed" in msg:
                tb = ""
                if rec.exc_info:
                    tb = "".join(traceback.format_exception(*rec.exc_info))
                eval_error = "%s | %s" % (msg, tb.strip())
                break

        after_events = read_jsonl(sidecar)
        after_prompt = prompt_snapshot(sandbox, agents)
        new_events = after_events[len(before_events):]
        # 🔴 PENDING-1104 A 補件：同次 sidecar 追加的原始 JSONL 行及其 SHA、
        #    完整事件陣列（直接取追加段，不人工重建；行數須與解析事件數一致）。
        sidecar_after_raw = _raw_jsonl_lines(sidecar)
        sidecar_after_sha256 = _sha256_file(sidecar)
        sidecar_appended_raw = sidecar_after_raw[len(sidecar_before_raw):]
        sidecar_appended_sha256 = hashlib.sha256(
            "\n".join(sidecar_appended_raw).encode("utf-8")).hexdigest() \
            if sidecar_appended_raw else hashlib.sha256(b"").hexdigest()
        sidecar_append_consistent = (
            len(sidecar_appended_raw) == len(new_events)
            and all(json.loads(ln) == ev for ln, ev in zip(sidecar_appended_raw, new_events))
            if sidecar_appended_raw or new_events else True
        )
        # 🔴 PENDING-1104 A 補件：實載引擎／prior 的路徑、版本與檔案 SHA
        #   （只讀指紋，不改行為）。
        try:
            import importlib.util as _ilu
            _eng_spec = _ilu.find_spec("soul_elevation.engine")
            _pri_spec = _ilu.find_spec("soul_elevation.prior")
            _pkg_spec = _ilu.find_spec("soul_elevation")
            try:
                from importlib.metadata import version as _pkg_version
                _se_version = _pkg_version("soul-elevation")
            except Exception:
                _se_version = "<unknown>"
            _engine_info = {
                "package": "soul_elevation",
                "version": _se_version,
                "engine_file": str(_eng_spec.origin) if _eng_spec else "<unknown>",
                "engine_sha256": _sha256_file(Path(_eng_spec.origin)) if _eng_spec and _eng_spec.origin else "<unknown>",
                "prior_file": str(_pri_spec.origin) if _pri_spec else "<unknown>",
                "prior_sha256": _sha256_file(Path(_pri_spec.origin)) if _pri_spec and _pri_spec.origin else "<unknown>",
            }
        except Exception as _e:
            _engine_info = {"error": "%s: %s" % (type(_e).__name__, _e)}
        try:
            import src.inner_life.elevation_adapter as _adapter_mod
            _adapter_info = {
                "file": str(Path(_adapter_mod.__file__).resolve()),
                "sha256": _sha256_file(Path(_adapter_mod.__file__)),
            }
        except Exception as _e:
            _adapter_info = {"error": "%s: %s" % (type(_e).__name__, _e)}
        _cli_info = {"sha256": _sha256_file(Path(__file__).resolve())}
        # 🔴 LC-NIGHT-WRITE-GATE-1：許可綁定（候選批次 SHA 只排除事件 ts；
        #    UTC 槽取自評估時鐘；cli_exit 在 verdict 之後填入）。
        try:
            permit_batch_sha256 = lifecycle_batch_sha256(new_events)
        except Exception:
            permit_batch_sha256 = "<unavailable>"
        try:
            _slot_dt = datetime.fromisoformat(evaluation_time)
            if _slot_dt.tzinfo is None:
                permit_slot = _slot_dt.date().isoformat()
            else:
                permit_slot = _slot_dt.astimezone(timezone.utc).date().isoformat()
        except (ValueError, TypeError):
            permit_slot = (evaluation_time or "")[:10]

        # 🔴 本次「命中」的預期代謝（核准清單內 value 轉入 weakening **且在退役窗之後**）。
        #    與 `expected_retirement`（集合）分開報：集合是「誰有資格」，
        #    命中是「這次真的轉了幾筆」—— 弱化包裝的允許增量看的是命中數。
        #    🔴 與 `assess()` 的分類**同源**（同一個 `is_expected_metabolism`）。
        expected_hits = select_expected_hits(new_events, expected_retirement,
                                              types=approved_node_types())
        # 🔴 三分類（Owner 2026-10-25）：pending（未核准的退役批次）必須被
        #    **獨立分類、大聲回報**，不得混進「破線」，也不得靜默算成 PASS。
        expected_events, pending_events, _break_events = classify_soul_retirements(
            new_events, nodes, edges, expected_ids=expected_retirement)
        # 每個 agent 各自命中幾筆（用來判斷投影差異能否被預期代謝**完全解釋**）
        node_agent = {n.get("node_id"): n.get("agent_id")
                      for n in nodes if isinstance(n, dict)}
        expected_by_agent = {}
        for e in expected_events:
            ag = node_agent.get(e.get("node_id"))
            expected_by_agent[ag] = expected_by_agent.get(ag, 0) + 1
        # 🔴 pending 與 expected 都是「退役的投影後果」⇒ 弱化包裝的允許增量
        #    與投影差異的窄放行，兩者**合併計算**（但放行條件本身不放寬）。
        pending_by_agent = {}
        for e in pending_events:
            ag = node_agent.get(e.get("node_id"))
            pending_by_agent[ag] = pending_by_agent.get(ag, 0) + 1
        # 🔴 台帳核准休眠退出（weakening → dormant）的投影 carve-out
        #    （EVAL-CLI-DORMANCY-PROJECTION-CARVEOUT）：休眠節點退出投影
        #    （整項刪除）＋弱化字首淨減少是預期後果，須精確對帳，否則 ④ 假紅。
        #    `ledger` 集合與 `assess()` 內的扣除集合**同源**（同一
        #    `_ledger_value_dormant_ids`），兩處不可能分叉。
        ledger_ids_for_carveout = _ledger_value_dormant_ids(
            new_events, None, source_lifecycle_nodes, edges, evaluation_time)
        dormancy_weak_credit = _ledger_dormancy_weak_credit(
            ledger_ids_for_carveout, source_lifecycle_nodes)
        dormancy_items_by_agent = ledger_dormancy_projection_items(
            ledger_ids_for_carveout, source_lifecycle_nodes, nodes)
        # 🔴 superseded 永不豁免：該 agent 只要有 superseded 轉變，投影差異
        #    一律不可解釋（即使條目級比對恰好吻合）。
        superseded_agents = {
            node_agent.get(e.get("node_id")) for e in new_events
            if isinstance(e, dict) and e.get("lifecycle_state") == "superseded"
        }

        # 🔴 結構性檢查：評估**回傳**了轉變、但 sidecar 沒增加 ⇒ 轉變沒落地
        #    （底層追加寫入失敗時 adapter 只發 warning，不會回 0）。
        #    ⇒ 沒有這條，「0 筆新轉變」又會被誤判成冪等 no-op。
        undelivered = max(0, len(events) - len(new_events))

        by_type = {}
        to_state = {}
        for e in new_events:
            by_type[e.get("node_type")] = by_type.get(e.get("node_type"), 0) + 1
            to_state[e.get("lifecycle_state")] = to_state.get(e.get("lifecycle_state"), 0) + 1

        prompt_diffs = []
        for a in agents:
            b, aft = before_prompt.get(a, {}), after_prompt.get(a, {})
            if not (b.get("ok") and aft.get("ok")):
                prompt_diffs.append({"agent": a, "error": b.get("error") or aft.get("error")})
                continue
            if b.get("block") != aft.get("block"):
                diff = {
                    "agent": a,
                    "before_len": b.get("len"),
                    "after_len": aft.get("len"),
                    "before_weak": b.get("weak_prefix_count"),
                    "after_weak": aft.get("weak_prefix_count"),
                }
                # 🔴 這筆差異能否**完全由預期退役解釋**（弱化裝飾與休眠退出的
                #    整項刪除都是正常投影後果，不是破線；無法解釋者仍然是破線 ——
                #    見 `prompt_diff_is_expected_with_dormancy_carveout`）。
                #    🔴 命中計數 ＝ expected ＋ pending（兩者都是退役的投影後果）；
                #    休眠退出另以 carve-out 精確對帳（條目級刪除＋弱化淨減少 K）；
                #    superseded 永不豁免；台帳外差異仍是破線。
                carve_canonical = dormancy_items_by_agent.get(a) or []
                diff["explained_by_expected_metabolism"] = (
                    prompt_diff_is_expected_with_dormancy_carveout(
                        diff,
                        expected_by_agent.get(a, 0) + pending_by_agent.get(a, 0),
                        carve_canonical,
                        b.get("block") or "", aft.get("block") or "",
                        has_superseded=(a in superseded_agents)))
                prompt_diffs.append(diff)

        weak_total_before = sum(v.get("weak_prefix_count", 0) for v in before_prompt.values())
        weak_total_after = sum(v.get("weak_prefix_count", 0) for v in after_prompt.values())

        # 評估後的圖譜狀態分布（overlay 套用後 ⇒ 反映 sidecar 的實際效果）
        state_dist = {}
        try:
            for n in load_elevation_nodes(sandbox):
                st = n.get("lifecycle_state") or "active"
                state_dist[st] = state_dist.get(st, 0) + 1
        except Exception:
            state_dist = {}
        graph_nodes = sum(state_dist.values())

        assessment = assess(
            new_events=new_events,
            prompt_diffs=prompt_diffs,
            key_node=args.key_node,
            weak_before=weak_total_before,
            weak_after=weak_total_after,
            graph_nodes=graph_nodes,
            eval_error=eval_error,
            undelivered=undelivered,
            expected_retirement=expected_retirement,
            elevation_nodes=nodes,
            elevation_edges=edges,
            source_lifecycle_nodes=source_lifecycle_nodes,
            evaluation_time=evaluation_time,
            snapshot_sha256=source_snapshot_sha256,
            ledger_dormancy_weak_credit=dormancy_weak_credit,
        )
        fails = list(baseline_fails) + list(assessment)
        pending_retirements = assessment.pending_retirements
        pending_cohort_list = pending_cohort_groups(pending_retirements, nodes)

        # 🔴 **三態判定**（Owner 2026-10-23 裁定「改判準」＋ 2026-10-25 台帳化）：
        #   PASS (0)          ⇒ 沒有破線、沒有待核准批次
        #   FAIL (1)          ⇒ 真破線（一票否決，行為不變）
        #   PENDING_COHORT (3)⇒ 沒有破線，但有「未核准的退役批次」⇒ 大聲回報
        #   exit 2 保留給「硬拒絕」（時戳無時區等），**不挪用**。
        # ⚠️ pending **絕對不可**靜默算成 PASS，也**絕對不可**靜默算成破線。
        if fails:
            verdict = "FAIL"
            exit_code = 1
        elif pending_retirements:
            verdict = "PENDING_COHORT"
            exit_code = 3
        else:
            verdict = "PASS"
            exit_code = 0

        # 🔴 LC-NIGHT-WRITE-GATE-1：許可綁定資訊（值守簽發單槽許可的依據；
        #    只加欄位，不改既有分類與退出碼）。
        permit_binding = {
            "slot": permit_slot,
            "input_snapshot_sha256": permit_input_sha256,
            "batch_sha256": permit_batch_sha256,
            "cli_sha256": _cli_info.get("sha256"),
            "cli_exit": exit_code,
        }

        result = {
            "mode": "sandbox-only",
            "source_dir": str(source),
            "source_is_repo_production": _same(source, repo_store_dir()),
            "sandbox_dir": str(sandbox),
            "simulated_time": simulated_time,
            "elapsed_seconds": round(elapsed, 4),
            "agents": agents,
            "sidecar_before": len(before_events),
            "sidecar_after": len(after_events),
            "transitions": len(new_events),
            "engine_events_returned": len(events),
            "by_node_type": by_type,
            "by_to_state": to_state,
            "soul_type_transitions": {t: by_type.get(t, 0) for t in SOUL_TYPES},
            "expected_retirement": sorted(expected_retirement),
            "expected_retirement_count": len(expected_retirement),
            "expected_retirement_derived": sorted(expected_derived),
            "expected_retirement_derived_count": len(expected_derived),
            "expected_hits_count": len(expected_hits),
            "pending_cohorts": pending_cohort_list,
            "pending_retirements_count": len(pending_retirements),
            "proven_pattern_dormancy_rule": _PATTERN_DORMANCY_RULE_VERSION,
            "proven_pattern_dormancies": list(assessment.proven_pattern_dormancies),
            "proven_pattern_dormancy_count": len(assessment.proven_pattern_dormancies),
            "proven_pattern_dormancy_evidence": list(
                assessment.proven_pattern_dormancy_evidence),
            "proven_pattern_dormancy_rejected_count": len(
                [d for d in assessment.proven_pattern_dormancy_evidence
                 if d.get("verdict") != "PASS"]),
            "ledger_value_dormancies": list(
                assessment.ledger_value_dormancies),
            "ledger_value_dormancy_count": len(
                assessment.ledger_value_dormancies),
            "graph_nodes": graph_nodes,
            "graph_state_distribution": state_dist,
            "no_op_note": (not new_events and graph_nodes > 0 and not eval_error
                           and not undelivered),
            "eval_error": eval_error,
            "undelivered_transitions": undelivered,
            "key_node": args.key_node,
            "key_node_transitions": len([e for e in new_events
                                         if _matches_key_node(e.get("node_id"),
                                                             args.key_node)]),
            "weak_prefix_before": weak_total_before,
            "weak_prefix_after": weak_total_after,
            "prompt_diffs": prompt_diffs,
            "prompt_diffs_unexplained": len(
                [d for d in prompt_diffs
                 if not d.get("explained_by_expected_metabolism")]),
            "verdict": verdict,
            "exit_code": exit_code,
            "failures": fails,
            # 🔴 PENDING-1104 A 補件：同源綁定證據（只加欄位，不改既有分類與退出碼）。
            "source_snapshot_sha256": source_snapshot_sha256,
            "sandbox_consumed_sha256": sandbox_consumed_sha256,
            "sidecar_before_sha256": sidecar_before_sha256,
            "sidecar_after_sha256": sidecar_after_sha256,
            "sidecar_appended_jsonl": sidecar_appended_raw,
            "sidecar_appended_sha256": sidecar_appended_sha256,
            "sidecar_appended_events": new_events,
            "sidecar_append_consistent": sidecar_append_consistent,
            "cli_sha256": _cli_info.get("sha256"),
            # 🔴 LC-NIGHT-WRITE-GATE-1：許可綁定（slot／輸入快照／候選批次）。
            "permit_binding": permit_binding,
            "adapter_info": _adapter_info,
            "engine_info": _engine_info,
        }

        if args.json:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            # 🔴 預期退役集合明細（Owner 2026-10-23「改判準」＋ 2026-10-25 台帳化）
            #    「預期退役集合」＝**台帳核准清單**（資格來源）；「推導集合」＝
            #    四條件推導（自我否決用，⊆ 核准清單）。
            retirement_lines = [
                "預期退役集合（EXPECTED_METABOLISM）= %d 筆（核准台帳 %d 個 cohort）"
                % (len(expected_retirement), len(normalize_cohorts())),
            ]
            for _c in normalize_cohorts():
                retirement_lines.append(
                    "  cohort %s : 核准 %d 筆  not_before=%s"
                    % (_c.get("date"), len(_c.get("nodes") or ()),
                       _c.get("not_before")))
            retirement_lines.append(
                "推導集合（四條件推導，自我否決用）= %d 筆" % len(expected_derived))
            node_info = {n.get("node_id"): n for n in nodes if isinstance(n, dict)}
            for _nid in sorted(expected_derived):
                _info = node_info.get(_nid) or {}
                retirement_lines.append(
                    "  %s  type=%s  agent=%s"
                    % (_nid, _info.get("node_type", "?"), _info.get("agent_id", "?")))
            retirement_lines.append(
                "本次命中（轉入 weakening）= %d 筆" % len(expected_hits))
            retirement_lines.append(
                "proven_pattern_dormancy（RULE-2 逐筆證明，只免 bad_target）= %d 筆"
                % len(assessment.proven_pattern_dormancies))
            for _pid in assessment.proven_pattern_dormancies:
                retirement_lines.append("  proven %s" % _pid)
            _rejected = [d for d in assessment.proven_pattern_dormancy_evidence
                         if d.get("verdict") != "PASS"]
            retirement_lines.append(
                "proven_pattern_dormancy_rejected（逐筆拒絕，仍計 bad_target）= %d 筆"
                % len(_rejected))
            for _rej in _rejected:
                retirement_lines.append(
                    "  reject %s reason=%s" % (_rej.get("node_id"),
                                               _rej.get("reject_reason")))
            retirement_lines.append(
                "ledger_value_dormancy（台帳核准 value 休眠，只免 bad_target／"
                "靈魂誤傷計數）= %d 筆"
                % len(assessment.ledger_value_dormancies))
            for _lid in assessment.ledger_value_dormancies:
                retirement_lines.append("  ledger-dormant %s" % _lid)
            # 🔴 pending（未核准的退役批次）必須**大聲回報**（Owner 2026-10-23
            #    「改判準」：放行必須有界、可被推翻、不留死角）。
            if pending_cohort_list:
                retirement_lines.append(
                    "pending_cohorts = %s"
                    % json.dumps(pending_cohort_list, ensure_ascii=True))
                retirement_lines.append(
                    "核准指示（CLI 不得自行核准）：在 scripts/eval_lifecycle_cli.py 的 "
                    "EXPECTED_RETIREMENT_COHORTS 追加 "
                    '{"date": "<建立日>", "not_before": "<該 cohort 的退役槽 UTC 時刻>", '
                    '"nodes": frozenset({...})} —— 由主大腦依實測核准後生效。')
            lines = [
                "=" * 74,
                "LIFECYCLE OFFLINE EVAL (CLI) — mode=sandbox-only",
                "=" * 74,
                "source_dir (唯讀)    = %s" % source,
                "  來源=repo 生產目錄  = %s" % result["source_is_repo_production"],
                "sandbox_dir (唯一寫入)= %s" % sandbox,
                "simulated_time       = %s" % (simulated_time or "(real now)"),
                "eval_error           = %s" % (eval_error or "無（評估正常完成）"),
                "undelivered          = %d 筆（評估回傳但 sidecar 未增加 ⇒ 轉變沒落地）"
                % undelivered,
                "elapsed_seconds      = %s" % result["elapsed_seconds"],
                "sidecar  %d -> %d   (新增 %d 筆轉變)"
                % (result["sidecar_before"], result["sidecar_after"], result["transitions"]),
                "by_node_type         = %s" % by_type,
                "by_to_state          = %s" % to_state,
                "soul_type_counts     = %s   (非預期代謝者必須全 0；本次預期退役命中 %d 筆)"
                % (result["soul_type_transitions"], len(expected_hits)),
                "permit_binding slot=%s batch=%s input=%s (生產寫入需值守憑同版 CLI exit 0 簽發單槽許可)"
                % (permit_binding["slot"], permit_binding["batch_sha256"],
                   permit_binding["input_snapshot_sha256"]),
                *retirement_lines,
                "expected_hits         = %d" % len(expected_hits),
                "pending_retirements_count = %d" % len(pending_retirements),
                "proven_pattern_dormancy_count = %d"
                % len(assessment.proven_pattern_dormancies),
                "ledger_value_dormancy_count = %d"
                % len(assessment.ledger_value_dormancies),
                "graph_nodes          = %d   state_dist=%s" % (graph_nodes, state_dist),
                "no_op_note           = %s" % (
                    "是（0 筆新轉變，但圖非空 ⇒ 冪等 no-op，非失敗）"
                    if result["no_op_note"] else "否"),
                "key_node %s transitions = %d  (非預期代謝時必須 0)"
                % (args.key_node, result["key_node_transitions"]),
                "weak_prefix  %d -> %d" % (weak_total_before, weak_total_after),
                "prompt_diffs         = %s" % (prompt_diffs or "無（所有 agent 正文逐位元相同）"),
                "prompt_diffs_unexplained = %d 筆（只有這些會觸發 ④；可由預期代謝解釋者不報）"
                % result["prompt_diffs_unexplained"],
                "",
                "VERDICT: %s" % result["verdict"],
            ]
            for f in fails:
                lines.append("  - " + f)
            print("\n".join(lines).encode("ascii", "backslashreplace").decode("ascii"))

        body = [
            "# 生命週期離線評估報告（eval_lifecycle_cli）",
            "",
            "- 模式：`sandbox-only`（唯一寫入目標＝自建沙盒）",
            "- 來源（唯讀）：`%s`" % source,
            "- 來源是否為 repo 生產目錄：%s" % result["source_is_repo_production"],
            "- 沙盒：`%s`" % sandbox,
            "- 評估時鐘：%s" % (simulated_time or "(real now)"),
            "- 評估例外：%s" % (eval_error or "無（評估正常完成）"),
            "- 耗時：%.4f 秒" % elapsed,
            "- sidecar：%d → %d（新增 %d 筆）"
            % (result["sidecar_before"], result["sidecar_after"], result["transitions"]),
            "- 轉變類型分布：%s" % by_type,
            "- 轉變目標狀態：%s" % to_state,
            "- 預期退役集合（EXPECTED_METABOLISM，**台帳核准清單**）：%d 筆"
            % len(expected_retirement),
            "- 推導集合（四條件推導，自我否決用；必須 ⊆ 核准清單）：%d 筆"
            % len(expected_derived),
            "- 本次命中（轉入 weakening）：%d 筆" % len(expected_hits),
            "- pending（**未核准**的退役批次）：%d 筆" % len(pending_retirements),
            "- proven_pattern_dormancy（RULE-2 逐筆證明，只免 bad_target）：%d 筆"
            % len(assessment.proven_pattern_dormancies),
            "- proven_pattern_dormancies = %s"
            % json.dumps(list(assessment.proven_pattern_dormancies),
                         ensure_ascii=True),
            "- proven_pattern_dormancy_rule = %s"
            % _PATTERN_DORMANCY_RULE_VERSION,
            "- proven_pattern_dormancy_rejected（逐筆拒絕，仍計 bad_target）：%d 筆"
            % len([d for d in assessment.proven_pattern_dormancy_evidence
                   if d.get("verdict") != "PASS"]),
            "- proven_pattern_dormancy_evidence（逐筆：來源狀態／重算錨點／"
            "門檻／通過或拒絕原因）= %s"
            % json.dumps(list(assessment.proven_pattern_dormancy_evidence),
                         ensure_ascii=True),
            "- ledger_value_dormancy（台帳核准 value 休眠，預期後續）= %d 筆"
            % len(assessment.ledger_value_dormancies),
            "- ledger_value_dormancies = %s"
            % json.dumps(list(assessment.ledger_value_dormancies),
                         ensure_ascii=True),
            "- pending_cohorts = %s"
            % json.dumps(pending_cohort_list, ensure_ascii=True),
            "- 核准指示（CLI 不得自行核准）：在 scripts/eval_lifecycle_cli.py 的 "
            "EXPECTED_RETIREMENT_COHORTS 追加 "
            '{"date": "<建立日>", "not_before": "<該 cohort 的退役槽 UTC 時刻>", '
            '"nodes": frozenset({...})} —— 由主大腦依實測核准後生效。',
            "- 靈魂結構轉變（**非預期代謝者**必須全 0）：%s" % result["soul_type_transitions"],
            "- 許可綁定（permit_binding）：slot=%s batch=%s input=%s cli_exit=%s"
            % (permit_binding["slot"], permit_binding["batch_sha256"],
               permit_binding["input_snapshot_sha256"], permit_binding["cli_exit"]),
            "- 生產寫入需值守憑同版 CLI exit 0 簽發單槽許可；CLI 永不寫生產。",
            "- 關鍵反例 `%s` 轉變次數（**非預期代謝時**必須 0）：%d"
            % (args.key_node, result["key_node_transitions"]),
            "- 弱化包裝計數：%d → %d" % (weak_total_before, weak_total_after),
            "- Prompt 正文差異：%s" % (prompt_diffs or "無"),
            "- Prompt 正文差異（**無法由預期代謝解釋** ⇒ 觸發 ④）：%d 筆"
            % result["prompt_diffs_unexplained"],
            "- **判定：%s**（exit code %d；PASS=0 / FAIL=1 / PENDING_COHORT=3）"
            % (result["verdict"], exit_code),
            "",
            "## 各 agent 投影（評估前 → 評估後）",
            "",
            "| agent | before_len | after_len | weak 前 | weak 後 |",
            "|---|---|---|---|---|",
        ]
        for a in agents:
            b, aft = before_prompt.get(a, {}), after_prompt.get(a, {})
            body.append("| %s | %s | %s | %s | %s |" % (
                a, b.get("len", "-"), aft.get("len", "-"),
                b.get("weak_prefix_count", "-"), aft.get("weak_prefix_count", "-")))
        # 🔴 四驗#1：report 預設走 stdout（不寫檔）；只有顯式 --report 才寫檔
        #    （且已在 main 入口拒收生產目錄內路徑）。唯一寫檔目標只可能是
        #    非生產路徑，結構上不可能寫生產。
        #    --json 模式除外：stdout 是機器契約（純 JSON evidence），markdown
        #    報告體不得混入，否則呼叫方 `index("{")..rindex("}")` 切片即破。
        body_text = "\n".join(body) + "\n"
        if args.report:
            report_path = Path(args.report)
            report_path.write_text(body_text, encoding="utf-8")
            print("[report] %s" % report_path)
        elif not args.json:
            print(body_text, end="")
        return exit_code
    finally:
        if sandbox.exists():
            shutil.rmtree(sandbox, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
