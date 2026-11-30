# -*- coding: utf-8 -*-
"""tests/test_eval_lifecycle_cli.py — `scripts/eval_lifecycle_cli.py` 的守衛測試。

背景（Owner 2026-10-19 裁示「方案一」）：生命週期評估原本只能等 scheduler 的
night slot（22:00）才會跑，功能驗收被迫等 5～6 小時牆鐘。CLI 驅動器把
「功能邏輯驗收」從牆鐘上解耦（398 節點 / 903 邊全量評估實測 0.027～0.083 秒）。

🔴 本檔守的是**兩條紅線**：

1. **CLI 結構上不可能寫入生產資料。**
   前一版曾提供 `--data-dir … --in-place`（就地寫入），其「拒絕寫生產」的判斷
   `_same_dir(target, production_dir)` **被實測證偽**：生產目錄的解析值取自
   `src.paths.data_root()`，而它是**行程期快取**的單例；`tests/conftest.py` 的
   autouse fixture 會把 `SOUL_OS_DATA_DIR` 指向每個測試自己的 tmp 目錄，於是
   「測試行程快取到的生產目錄」與「CLI 子行程即時重讀到的生產目錄」不是同一個，
   比較失效 ⇒ CLI 對生產執行了就地寫入（2026-10-19 18:11 實測：167 筆
   lifecycle_transition 被寫進生產 sidecar）。
   ⇒ **修法不是補判斷，是移除寫入能力**：本 CLI 現在**沒有任何就地寫入旗標**，
   唯一寫入目標是它自己 `tempfile.mkdtemp()` 建立的沙盒。

2. **CLI 的四項判定不是空轉**——構造出惡意事件餵進純函式 `assess()`，
   它必須報 FAIL，否則「PASS」沒有任何意義。

ℹ️ **本檔刻意不使用子行程**：CLI 的 `main()` 可在同一直行程內直接呼叫（更快、
無子行程開銷），且避免在 `tests/**` 內產生 `subprocess.*` 呼叫點 ——
`tests/infra/test_no_production_spawn_guard.py` 的 R5 規則要求每個 spawn 呼叫點
都要被 `(file, line)` 白名單明確列出，而本測試**不需要**那個白名單條目。
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import logging
import os
import sys
import pathlib
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests" / "fixtures"))
import synthetic_cohorts as SYN


def setUpModule():
    """測試會話輸入：合成台帳經明確環境變數注入（測試輸入，非生產預設）。

    生產模組預設為空台帳（fail-closed）；本檔所有依賴預設台帳的呼叫
    與 CLI 子行程，皆經此變數取得合成台帳。函式層級寫入（非模組層級），
    符合 G-A（僅禁模組／類別主體層級寫入）。
    """
    os.environ.setdefault("SOUL_OS_RETIREMENT_LEDGER_PATH",
                          str(REPO_ROOT / "tests" / "fixtures" / "synthetic_ledger.json"))
# 🔴 變異實驗的載入點覆寫（**僅允許**指向 %TEMP% 下的副本）。
#
# 為什麼需要這個鉤子（2026-10-23 主大腦實測）：
#   變異 harness 若「in-place 改 repo 檔 → 測試 → 位元還原」，還原步驟**可能失敗**
#   （實測：`OSError: [Errno 22] Invalid argument`）⇒ repo 檔會**殘留在變異狀態**
#   （一個可被誤 commit 的損壞工作樹）。⇒ harness 改為：
#   「複製到 %TEMP% → 改**副本** → 用本變數載入副本」，
#   repo 檔全程不必被寫入 ⇒ **沒有東西需要還原，也沒有東西會還原失敗**。
#
# 🔴 安全邊界：覆寫路徑必須在 %TEMP% 之下 ⇒ CI／生產永遠載入 repo 的真檔，
#    這個鉤子無法被用來把守衛測試指向 repo 外的任意程式。
_CLI_OVERRIDE = os.environ.get("SOUL_OS_EVAL_CLI_PATH")
if _CLI_OVERRIDE:
    _override_path = pathlib.Path(_CLI_OVERRIDE).resolve()
    _temp_root = pathlib.Path(tempfile.gettempdir()).resolve()
    if _temp_root not in _override_path.parents:
        raise RuntimeError(
            "SOUL_OS_EVAL_CLI_PATH 只能指向 TEMP 根目錄下的副本（收到：" + str(_override_path) + "）")
    CLI_PATH = _override_path
else:
    CLI_PATH = REPO_ROOT / "scripts" / "eval_lifecycle_cli.py"
PROD_DIR = REPO_ROOT / "data" / "elevation"          # repo 內的實體生產目錄
PROD_SIDECAR = PROD_DIR / "elevation_lifecycle_events.jsonl"

# 🔴 生產 sidecar 的基準在**模組匯入時**（= 任何測試執行之前）擷取。
# 若守衛自己寫了生產，這個基準會在寫入「之前」就固定下來 ⇒ 差異會被偵測到。
# （前一版守衛在「測試方法內」才擷取基準，於是同一場測試內的寫入偵測不到。）
PROD_SIDECAR_SHA_BEFORE = (
    hashlib.sha256(PROD_SIDECAR.read_bytes()).hexdigest()
    if PROD_SIDECAR.exists() else "<missing>"
)

_ISO = "%Y-%m-%dT%H:%M:%S+00:00"


def _sha(path: pathlib.Path) -> str:
    if not path.exists():
        return "<missing>"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_cli():
    """以檔案路徑載入 CLI 模組（scripts/ 不是 package）。"""
    spec = importlib.util.spec_from_file_location("eval_lifecycle_cli_under_test", CLI_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CLI = _load_cli()


# 🔴 合成 fixture 的時間錨點（2026-10-22 22:3x 實測事故修正）
#
# 真實事故（**時間炸彈**）：測試把 `--simulated-time` 寫死 `2026-10-23T02:00:00Z`，
# 而合成節點的時間戳用「真實 now − 10 天」⇒ 引擎弱化門檻是 **10 整日**
# （`_days_between` 取整日）⇒ 真實時鐘一旦越過 22:00 EDT，elapsed 掉到 9.98 天
# ⇒ 取整 9 < 10 ⇒ 不轉弱 ⇒ 守衛「必紅」。實測：22:00 EDT 前綠、22:00 EDT 後紅
# （全庫回歸 `2 failed / 7152 passed`）。
#
# 修正：合成 fixture 的時間戳**一律由評估時鐘推導**，不得用真實 now。
_SIMULATED_CLOCK = datetime(2030, 2, 9, 2, 0, 0, tzinfo=timezone.utc)
# 合成節點「多久沒被支持」。取 30 天（遠大於引擎 10 天門檻）⇒ 對評估時鐘的
# 微小漂移免疫，不會再卡在門檻邊界（整日取整會讓 9.99 天掉到 9）。
_SYNTHETIC_STALE_DAYS = 30.0


def _iso(days_ago: float, ref=None) -> str:
    base = ref if ref is not None else datetime.now(timezone.utc)
    return (base - timedelta(days=days_ago)).strftime(_ISO)


def _synthetic_graph(root: pathlib.Path, ref=None) -> pathlib.Path:
    """建立一個**合成**來源圖譜：1 顆長期沒人支持的 pattern ⇒ 應轉 weakening。

    合成（而非複製生產）才能讓「來源是否被寫入」成為可判定的觀察量。

    🔴 `ref` = **評估時鐘**（`--simulated-time` 對應的 instant）。時間戳一律由它推導，
    **不得**用真實 now —— 否則守衛會變成時間炸彈（見 `_SIMULATED_CLOCK` 註解）。
    `ref=None` 時退回真實 now（僅供「不帶 `--simulated-time`」的測試使用）。
    """
    store = root / "synthetic_graph"
    store.mkdir(parents=True, exist_ok=True)
    node = {
        "node_id": uuid.uuid4().hex,
        "node_type": "pattern",
        "content": "很久沒被支持過的規律",
        "agent_id": "agent_x",
        "candidate_node_type": "value",
        "confidence": 0.5,
        "stability": 0.0,
        "valence": "neutral",
        "created_ts": _iso(_SYNTHETIC_STALE_DAYS, ref),
        "last_support_ts": _iso(_SYNTHETIC_STALE_DAYS, ref),
        "lineage_depth": 0,
        "lineage_path": [],
        "parent_node_id": None,
        "provenance_ref": None,
        "lifecycle_state": "active",
        "superseded_by": None,
    }
    (store / "elevation_nodes.jsonl").write_text(
        json.dumps(node, ensure_ascii=False) + "\n", encoding="utf-8")
    (store / "elevation_edges.jsonl").write_text("", encoding="utf-8")
    return store


def _run_cli(*args):
    """在**同一行程**內呼叫 CLI 的 `main()`，回傳 (returncode, stdout, stderr)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = CLI.main(list(args))
    return rc, out.getvalue(), err.getvalue()


class TestAssessIsNotVacuous(unittest.TestCase):
    """守衛 2：判定邏輯必須會喊 FAIL。"""

    def test_clean_pattern_only_passes(self):
        """乾淨情境（pattern→weakening、無靈魂誤傷、prompt 無變）⇒ 無失敗項。"""
        events = [
            {"node_id": "n%d" % i, "node_type": "pattern", "lifecycle_state": "weakening"}
            for i in range(167)
        ]
        fails = CLI.assess(new_events=events, prompt_diffs=[], key_node="KEY",
                           weak_before=0, weak_after=0, graph_nodes=399)
        self.assertEqual(fails, [], "乾淨情境不該有失敗項：%s" % fails)

    def test_no_transition_on_empty_graph_is_a_failure(self):
        """0 筆轉變 **且圖為空** ⇒ 評估根本沒圖可算 ⇒ 必須報 FAIL。"""
        fails = CLI.assess(new_events=[], prompt_diffs=[], key_node="KEY",
                           weak_before=0, weak_after=0, graph_nodes=0)
        self.assertTrue(fails, "空圖 + 0 筆轉變必須報 FAIL")
        self.assertTrue(any("沒有任何轉變" in f for f in fails), fails)

    def test_no_transition_on_non_empty_graph_is_a_no_op_not_a_failure(self):
        """0 筆轉變但**圖非空** ⇒ 該轉的都轉過了（冪等 no-op）⇒ **不是失敗**。

        本機實例：167 顆 pattern 已是 weakening，重跑不會再降一級 ⇒
        今晚 22:00 的預期結果就是 0 筆。若把這判成 FAIL，會是**誤判**。
        """
        fails = CLI.assess(new_events=[], prompt_diffs=[], key_node="KEY",
                           weak_before=0, weak_after=0, graph_nodes=399)
        self.assertEqual(fails, [], "非空圖 + 0 筆轉變是冪等 no-op，不該報失敗：%s" % fails)

    def test_soul_type_transition_is_flagged(self):
        """塞一筆 value 類型的轉變 ⇒ 必須報「靈魂結構誤傷」。"""
        fails = CLI.assess(
            new_events=[{"node_id": "v1", "node_type": "value", "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node="KEY", weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("靈魂結構誤傷" in f for f in fails), fails)

    def test_non_pattern_transition_is_flagged(self):
        """任何非 pattern 類型的轉變 ⇒ 必須報。"""
        fails = CLI.assess(
            new_events=[{"node_id": "b1", "node_type": "belief", "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node="KEY", weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("非 pattern" in f for f in fails), fails)

    def test_dormant_target_is_flagged(self):
        """轉變目標含 dormant ⇒ 必須報。"""
        fails = CLI.assess(
            new_events=[{"node_id": "p1", "node_type": "pattern", "lifecycle_state": "dormant"}],
            prompt_diffs=[], key_node="KEY", weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("dormant" in f for f in fails), fails)

    def test_key_node_transition_is_flagged(self):
        """關鍵反例節點被轉變 ⇒ 必須報。"""
        fails = CLI.assess(
            new_events=[{"node_id": "KEY", "node_type": "pattern", "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node="KEY", weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("關鍵反例" in f for f in fails), fails)

    def test_prompt_change_is_flagged(self):
        """Prompt 正文改變 ⇒ 必須報。"""
        fails = CLI.assess(
            new_events=[{"node_id": "p1", "node_type": "pattern", "lifecycle_state": "weakening"}],
            prompt_diffs=[{"agent": "agent_akane"}], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("Prompt" in f for f in fails), fails)

    def test_weak_prefix_delta_is_flagged(self):
        """弱化包裝計數變動 ⇒ 必須報。"""
        fails = CLI.assess(
            new_events=[{"node_id": "p1", "node_type": "pattern", "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node="KEY", weak_before=0, weak_after=3, graph_nodes=399)
        self.assertTrue(any("弱化包裝" in f for f in fails), fails)


# ── 預期退役集合的合成圖（Owner 2026-10-23 裁定「改判準」）──────────────
#
# 🔴 核准基線的 10 顆 id **寫死於此**（不引用 CLI 的常數）⇒ 可反向釘死
#    `EXPECTED_RETIREMENT_BASELINE` 常數本身有沒有被改動。
_RETIREMENT_BASELINE_IDS = SYN.SYNTHETIC_BASELINE_IDS
# 三顆「近似不合規」節點：各自**只缺一個條件**，且 id **不在**核准基線內
# ⇒ 只要有人把某個條件移除，它們就會被誤抓進退役集合 ⇒ 守衛必須轉紅。
_NEAR_MISS_DATE = "f" * 32        # 條件 2：建立日不同
_NEAR_MISS_SUPPORT = "e" * 32     # 條件 3：last_support 較晚
_NEAR_MISS_EDGE = "d" * 32        # 條件 4：有 support_propagation 邊指向
_NOT_VALUE = "c" * 32             # 條件 1：node_type 不是 value
#: 退役窗**內**的轉變時刻（10/24 22:00 EDT ＝ 2026-10-25T02:00:00Z 起）。
#: 🔴 合成事件**必須**帶 ts：判準層對「時刻不可解析」採 fail-closed（不放行），
#:    沒有 ts 的 fixture 會讓「白名單／型別」類變異走不到被改的那個條件 ⇒ 守衛失守。
_RETIREMENT_TS = SYN.SYNTHETIC_RETIREMENT_TS


def _value_node(node_id, created_ts, last_support_ts=None, node_type="value"):
    return {
        "node_id": node_id,
        "node_type": node_type,
        "agent_id": "agent_test",
        "created_ts": created_ts,
        "last_support_ts": last_support_ts or created_ts,
        "stability": 0.3,
        "lifecycle_state": "active",
    }


def _retirement_graph(all_compliant=False):
    """合成圖：10 顆四條件全合規 ＋ 3 顆近似不合規（各缺一個條件）。

    `all_compliant=True` ⇒ 把 3 顆近似節點都補成合規 ⇒ 推導結果**必然超出**
    核准基線 ⇒ 必須被 `baseline_violation()`（執行期自我否決）抓到。
    """
    created = SYN.SYNTHETIC_CREATED_01
    nodes = [_value_node(nid, created) for nid in _RETIREMENT_BASELINE_IDS]
    edges = []
    nodes.append(_value_node(_NEAR_MISS_DATE, "2029-12-31T08:00:00+00:00"))
    nodes.append(_value_node(_NEAR_MISS_SUPPORT, created,
                              last_support_ts="2030-01-03T08:00:00+00:00"))
    nodes.append(_value_node(_NEAR_MISS_EDGE, created))
    edges.append({"node_id": _NEAR_MISS_EDGE, "trigger_type": "support_propagation"})
    if all_compliant:
        nodes[10]["created_ts"] = created
        nodes[11]["last_support_ts"] = created
        edges[:] = []
    # 條件全對但 node_type 不是 value ⇒ 永遠不得被推導出來
    nodes.append(_value_node(_NOT_VALUE, created, node_type="belief"))
    return nodes, edges


class TestExpectedMetabolism(unittest.TestCase):
    """Owner 2026-10-23 裁定「改判準」：區分「預期生命週期代謝」與「意外破線」。

    放行必須**有界**：只有「核准基線 10 顆 ＋ 四條件全滿足 ＋ 轉入 weakening」
    才算預期代謝；任何超出 ⇒ 破線（一票否決）。
    """

    def test_retirement_set_derivation_is_exact(self):
        """四條件推導：合成圖（10 顆合規 ＋ 3 顆近似不合規）⇒ **恰好**那 10 顆。"""
        nodes, edges = _retirement_graph()
        derived = CLI.expected_retirement_set(nodes, edges)
        self.assertEqual(
            derived, set(_RETIREMENT_BASELINE_IDS),
            "推導結果必須恰好等於核准的 10 顆（近似不合規的 3 顆不得被誤抓）：%s"
            % sorted(derived))
        self.assertEqual(
            set(SYN.SYNTHETIC_BASELINE_IDS), set(_RETIREMENT_BASELINE_IDS),
            "CLI 的核准基線常數被改動了（基線是 Owner 指定的集合，不可動）")

    def test_retirement_set_never_exceeds_baseline(self):
        """推導結果不得超出核准基線；一旦超出，執行期自我否決必須抓到。"""
        nodes, edges = _retirement_graph()
        derived = CLI.expected_retirement_set(nodes, edges)
        self.assertTrue(
            derived <= set(SYN.SYNTHETIC_BASELINE_IDS),
            "推導結果必須 ⊆ 核准基線：%s" % sorted(derived))
        self.assertEqual(
            CLI.baseline_violation(derived), [],
            "正常推導結果不得觸發基線自我否決")
        # 把 3 顆近似節點都補成合規 ⇒ 推導結果必然超出基線 ⇒ 必須被自我否決抓到
        nodes2, edges2 = _retirement_graph(all_compliant=True)
        derived2 = CLI.expected_retirement_set(nodes2, edges2)
        self.assertFalse(
            derived2 <= set(SYN.SYNTHETIC_BASELINE_IDS),
            "這個圖刻意讓規則超出基線，測試資料有問題")
        self.assertTrue(
            CLI.baseline_violation(derived2),
            "超出核准基線（＝規則被放寬）必須被 baseline_violation 擋下：%s"
            % sorted(derived2))

    def test_whitelisted_value_weakening_is_expected_not_failure(self):
        """白名單 value 轉入 weakening ⇒ 預期代謝 ⇒ assess() 不得回任何失敗項。"""
        wid = _RETIREMENT_BASELINE_IDS[0]
        fails = CLI.assess(
            new_events=[{"node_id": wid, "node_type": "value",
                         "lifecycle_state": "weakening",
                         "ts": SYN.SYNTHETIC_ONSLOT_TS}],
            prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=frozenset({wid}))
        self.assertEqual(fails, [], "白名單 value 的弱化是預期代謝，不是破線：%s" % fails)

    def test_non_whitelisted_value_weakening_fails(self):
        """**非**白名單的 value 弱化 ⇒ 必須報「靈魂結構誤傷」。"""
        fails = CLI.assess(
            new_events=[{"node_id": "a" * 32, "node_type": "value",
                         "lifecycle_state": "weakening", "ts": _RETIREMENT_TS}],
            prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=frozenset(_RETIREMENT_BASELINE_IDS))
        self.assertTrue(any("靈魂結構誤傷" in f for f in fails),
                        "非白名單的 value 弱化必須報破線：%s" % fails)

    def test_trait_or_essence_change_fails(self):
        """trait / essence 異動 ⇒ 必須報破線（即使傳入 expected_retirement）。"""
        fails = CLI.assess(
            new_events=[{"node_id": "t" * 32, "node_type": "trait",
                         "lifecycle_state": "weakening", "ts": _RETIREMENT_TS},
                        {"node_id": "s" * 32, "node_type": "essence",
                         "lifecycle_state": "weakening", "ts": _RETIREMENT_TS}],
            prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399,
            expected_retirement=frozenset(_RETIREMENT_BASELINE_IDS))
        self.assertTrue(any("靈魂結構誤傷" in f for f in fails),
                        "trait/essence 異動必須報破線：%s" % fails)

    def test_key_node_in_retirement_set_is_not_a_break(self):
        """關鍵反例若在預期退役集合內且轉入 weakening ⇒ 不報「關鍵反例」。"""
        wid = SYN.SYNTHETIC_KEY_FULL_ID
        fails = CLI.assess(
            new_events=[{"node_id": wid, "node_type": "value",
                         "lifecycle_state": "weakening",
                         "ts": SYN.SYNTHETIC_ONSLOT_TS}],
            prompt_diffs=[], key_node=SYN.SYNTHETIC_KEY_PREFIX,
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=frozenset({wid}))
        self.assertFalse(any("關鍵反例" in f for f in fails),
                         "預期退役集合內的關鍵反例不得報破線：%s" % fails)
        self.assertEqual(fails, [], "預期代謝不該有任何失敗項：%s" % fails)

    def test_key_node_outside_retirement_set_still_fails(self):
        """同一顆 id，若**未**列入預期退役集合 ⇒ 必須報「關鍵反例」。"""
        wid = SYN.SYNTHETIC_KEY_FULL_ID
        fails = CLI.assess(
            new_events=[{"node_id": wid, "node_type": "value",
                         "lifecycle_state": "weakening", "ts": _RETIREMENT_TS}],
            prompt_diffs=[], key_node=SYN.SYNTHETIC_KEY_PREFIX,
            weak_before=0, weak_after=1, graph_nodes=399)
        self.assertTrue(any("關鍵反例" in f for f in fails),
                        "未列入預期退役集合的關鍵反例必須報破線：%s" % fails)

    def test_dormant_target_in_retirement_set_still_fails(self):
        """白名單 id 轉入 dormant ⇒ 仍算破線（退役＝弱化，不是休眠/取代）。"""
        wid = _RETIREMENT_BASELINE_IDS[0]
        fails = CLI.assess(
            new_events=[{"node_id": wid, "node_type": "value",
                         "lifecycle_state": "dormant", "ts": _RETIREMENT_TS}],
            prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399,
            expected_retirement=frozenset({wid}))
        self.assertTrue(any("轉變目標含" in f for f in fails),
                        "白名單內的 dormant 仍必須報破線：%s" % fails)

    # ── 退役窗（時間下界）：Owner 2026-10-23 裁示核准 ────────────────────
    #   「僅當該節點落在推導出的退役白名單集合內、且轉變狀態嚴格為 weakening
    #    時方得免除報警；**若其在 10/24 槽前提前異動**，或轉入 dormant 與
    #    superseded，CLI 仍必須堅決熔斷報警。」

    def test_retirement_before_approved_slot_is_a_break(self):
        """🔴 提前早衰：白名單 value 在核准退役槽**之前**轉入 weakening ⇒ 必須報破線。"""
        wid = _RETIREMENT_BASELINE_IDS[0]
        early = {"node_id": wid, "node_type": "value", "lifecycle_state": "weakening",
                 "ts": SYN.SYNTHETIC_EARLY_TS}   # 10/23 22:00 槽（早於 10/24 槽）
        self.assertFalse(
            CLI.is_expected_metabolism(early, frozenset({wid})),
            "早於核准退役槽的弱化不得被歸類為預期代謝")
        fails = CLI.assess(
            new_events=[early], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=frozenset({wid}))
        self.assertTrue(any("靈魂結構誤傷" in f for f in fails),
                        "提前早衰必須報破線：%s" % fails)

    def test_retirement_at_or_after_approved_slot_is_expected(self):
        """退役窗之內（10/24 22:00 EDT ＝ 2026-10-25T02:00:00Z 起）的弱化 ⇒ 預期代謝。"""
        wid = _RETIREMENT_BASELINE_IDS[0]
        onslot = {"node_id": wid, "node_type": "value", "lifecycle_state": "weakening",
                  "ts": SYN.SYNTHETIC_ONSLOT_TS}   # 10/24 22:00 槽
        self.assertTrue(CLI.is_expected_metabolism(onslot, frozenset({wid})),
                        "核准退役槽的弱化必須被視為預期代謝")
        fails = CLI.assess(
            new_events=[onslot], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=frozenset({wid}))
        self.assertEqual(fails, [], "退役窗內的弱化是預期代謝，不是破線：%s" % fails)

    def test_dormant_is_never_expected_even_after_approved_slot(self):
        """dormant／superseded 即使在集合內且在退役窗之後 ⇒ 仍不是預期代謝。"""
        wid = _RETIREMENT_BASELINE_IDS[0]
        for state in ("dormant", "superseded"):
            ev = {"node_id": wid, "node_type": "value", "lifecycle_state": state,
                  "ts": SYN.SYNTHETIC_ONSLOT_TS}
            self.assertFalse(CLI.is_expected_metabolism(ev, frozenset({wid})),
                             "%s 不得被視為預期代謝" % state)
            fails = CLI.assess(
                new_events=[ev], prompt_diffs=[], key_node="KEY",
                weak_before=0, weak_after=0, graph_nodes=399,
                expected_retirement=frozenset({wid}))
            self.assertTrue(any("轉變目標含" in f for f in fails),
                            "%s 必須報破線：%s" % (state, fails))

    def test_select_expected_hits_agrees_with_predicate(self):
        """main() 的「本次命中」與 predicate 必須同源（不得各自實作條件）。"""
        wid = _RETIREMENT_BASELINE_IDS[0]
        early = {"node_id": wid, "node_type": "value", "lifecycle_state": "weakening",
                 "ts": SYN.SYNTHETIC_EARLY_TS}
        onslot = {"node_id": wid, "node_type": "value", "lifecycle_state": "weakening",
                  "ts": SYN.SYNTHETIC_ONSLOT_TS}
        pat = {"node_id": "p" * 32, "node_type": "pattern", "lifecycle_state": "weakening",
               "ts": SYN.SYNTHETIC_ONSLOT_TS}
        events = [early, onslot, pat]
        ids = frozenset({wid})
        hits = CLI.select_expected_hits(events, ids)
        self.assertEqual([e["ts"] for e in hits], [onslot["ts"]],
                         "只允許退役窗之後的弱化命中：%s" % [e["ts"] for e in hits])
        for e in events:
            self.assertEqual(e in hits, CLI.is_expected_metabolism(e, ids),
                             "select_expected_hits 與 predicate 對 %s 的判定不一致" % e["ts"])

    def test_retirement_window_constant_is_declared(self):
        """核准退役窗是 Owner 宣告值，不得被悄悄改動或移除。"""
        self.assertEqual(
            SYN.SYNTHETIC_NOT_BEFORE_01, "2030-01-09T02:00:00+00:00",
            "核准退役窗（10/24 22:00 EDT ＝ 2026-10-25T02:00:00Z）不得被改動")

    def test_production_default_carries_no_authorization(self):
        """生產預設零授權：模組內建台帳為空（fail-closed），授權只來自顯式注入。"""
        self.assertEqual(CLI.EXPECTED_RETIREMENT_COHORTS, ())
        self.assertEqual(CLI.EXPECTED_RETIREMENT_BASELINE, frozenset())
        import os as _os
        had = _os.environ.pop("SOUL_OS_RETIREMENT_LEDGER_PATH", None)
        try:
            self.assertEqual(CLI.normalize_cohorts(None), [])
            self.assertEqual(CLI.approved_retirement_ids(), set())
        finally:
            if had is not None:
                _os.environ["SOUL_OS_RETIREMENT_LEDGER_PATH"] = had

    def test_weak_prefix_delta_must_equal_expected_count(self):
        """預期退役 1 筆但弱化包裝增量是 2 ⇒ 必須報「弱化包裝計數」。"""
        wid = _RETIREMENT_BASELINE_IDS[0]
        fails = CLI.assess(
            new_events=[{"node_id": wid, "node_type": "value",
                         "lifecycle_state": "weakening", "ts": _RETIREMENT_TS}],
            prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=2, graph_nodes=399,
            expected_retirement=frozenset({wid}))
        self.assertTrue(any("弱化包裝" in f for f in fails),
                        "增量 2 ≠ 預期退役 1 筆 ⇒ 必須報：%s" % fails)

    def test_weak_prefix_delta_zero_with_no_expected_is_ok(self):
        """0 預期退役、weak 0 → 0 ⇒ 無失敗項。"""
        fails = CLI.assess(
            new_events=[{"node_id": "p" * 32, "node_type": "pattern",
                         "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399)
        self.assertEqual(fails, [], "無預期退役且無增量 ⇒ 不該有失敗項：%s" % fails)

    def test_baseline_violation_is_self_checking(self):
        """推導集合含一顆不在基線的 id ⇒ `baseline_violation()` 必須報非空。"""
        extra = "9" * 32
        self.assertNotIn(extra, SYN.SYNTHETIC_BASELINE_IDS)
        fails = CLI.baseline_violation({extra})
        self.assertTrue(fails, "超出核准基線（＝規則被放寬）必須被自我否決抓到")
        self.assertTrue(any("基線" in f for f in fails), fails)
        self.assertEqual(CLI.baseline_violation(set(SYN.SYNTHETIC_BASELINE_IDS)), [],
                         "核准基線本身不得被自我否決")

    def test_cli_does_not_import_decay_thresholds(self):
        """🔴 衰減門檻凍結：判準層不得引入時間門檻算術或另一個 repo 的模組。

        若有人日後「順手」把衰減門檻複製一份進判準層（例如「距今超過 N 天
        就算預期退役」），本守衛必須立刻轉紅。
        """
        src = CLI_PATH.read_text(encoding="utf-8")
        tree = ast.parse(src)
        offenders = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    low = a.name.lower()
                    if "timedelta" in low or "soul_elevation" in low:
                        offenders.append(("import", a.name, node.lineno))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if "soul_elevation" in mod.lower():
                    offenders.append(("from-import", mod, node.lineno))
                for a in node.names:
                    if "timedelta" in a.name.lower():
                        offenders.append(("from-import", "%s.%s" % (mod, a.name),
                                          node.lineno))
            elif isinstance(node, ast.Name):
                if "timedelta" in node.id.lower():
                    offenders.append(("name", node.id, node.lineno))
            elif isinstance(node, ast.Attribute):
                if node.attr.lower() in ("days", "timedelta"):
                    offenders.append(("attribute", node.attr, node.lineno))
        self.assertEqual(offenders, [],
                         "判準層不得含時間門檻算術／另一個 repo 的衰減門檻：%s" % offenders)

    def test_prompt_diff_carveout_is_bounded(self):
        """🔴 ④ 的放行邊界：只有「**完全由預期代謝解釋**」的投影差異才放行。

        2026-10-23 實測：弱化節點的投影會把 `X` 渲染成 `我隐约觉得「X」`
        ⇒ 只要有 value 轉入 weakening，該 agent 的正文就必然逐位元不同。
        ⇒ 放行必須**窄**：命中數、弱化前綴增量、去裝飾後的正文三者都要對上。
        """
        prefix = CLI.WEAKENING_TONE_PREFIX
        before = "「A」\nB"
        after = "「A」\n%s「B」" % prefix
        diff = {"agent": "agent_x", "before_len": len(before),
                "after_len": len(after), "before_weak": 0, "after_weak": 1}
        # 完全由預期代謝解釋 ⇒ 放行
        self.assertTrue(CLI.prompt_diff_is_expected(diff, 1, before, after),
                        "只差弱化裝飾的投影差異必須被視為可解釋")
        # 命中數 0 ⇒ 不放行（沒有預期代謝卻有正文差異 ⇒ 破線）
        self.assertFalse(CLI.prompt_diff_is_expected(diff, 0, before, after),
                         "無預期代謝的正文差異不得放行")
        # 弱化前綴增量對不上命中數 ⇒ 不放行
        self.assertFalse(CLI.prompt_diff_is_expected(diff, 2, before, after),
                         "前綴增量與命中數不符不得放行")
        # 正文被改動（非弱化裝飾）⇒ 不放行
        self.assertFalse(CLI.prompt_diff_is_expected(
            diff, 1, before, "「A」\n%s「C」" % prefix),
            "正文被改動不得放行")
        # assess()：可解釋者不報、不可解釋者報
        events = [{"node_id": "p" * 32, "node_type": "pattern",
                   "lifecycle_state": "weakening"}]
        fails_ok = CLI.assess(
            new_events=events,
            prompt_diffs=[dict(diff, explained_by_expected_metabolism=True)],
            key_node="KEY", weak_before=0, weak_after=0, graph_nodes=399)
        self.assertEqual(fails_ok, [], "可解釋的投影差異不該報破線：%s" % fails_ok)
        fails_bad = CLI.assess(
            new_events=events,
            prompt_diffs=[dict(diff, explained_by_expected_metabolism=False)],
            key_node="KEY", weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("Prompt" in f for f in fails_bad),
                        "不可解釋的投影差異必須報破線：%s" % fails_bad)

    def test_no_src_module_imports_scripts_package(self):
        """變異 in-place 才安全的前提：`src/**` 內不得 import `scripts/`。"""
        hits = []
        src_root = REPO_ROOT / "src"
        for p in sorted(src_root.rglob("*.py")):
            try:
                tree = ast.parse(p.read_text(encoding="utf-8"))
            except (OSError, SyntaxError) as exc:
                hits.append((str(p), "unreadable: %s" % exc))
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        if a.name == "scripts" or a.name.startswith("scripts."):
                            hits.append((str(p), node.lineno, a.name))
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "scripts" or mod.startswith("scripts."):
                        hits.append((str(p), node.lineno, mod))
        self.assertEqual(hits, [],
                         "src/** 不得 import scripts/（變異 in-place 才安全）：%s" % hits)


class TestCliHasNoInPlaceWritePath(unittest.TestCase):
    """守衛 1a：CLI 不再提供任何就地寫入旗標（能力被移除，不是被條件擋住）。"""

    def test_in_place_flag_is_rejected(self):
        """`--in-place` 必須被 argparse 拒絕（SystemExit 2）。"""
        with self.assertRaises(SystemExit) as ctx:
            _run_cli("--in-place")
        self.assertEqual(ctx.exception.code, 2, "argparse 對未知旗標應以 2 退出")

    def test_data_dir_flag_is_rejected(self):
        """`--data-dir` 必須被 argparse 拒絕（該參數已改名為唯讀的 --source-dir）。"""
        with self.assertRaises(SystemExit) as ctx:
            _run_cli("--data-dir", str(PROD_DIR))
        self.assertEqual(ctx.exception.code, 2)

    def test_cli_source_flag_is_read_only(self):
        """`--source-dir` 只被讀取與複製：來源目錄必須位元組不動。"""
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            before = {p.name: _sha(p) for p in src.iterdir()}
            rc, out, err = _run_cli("--source-dir", str(src))
            after = {p.name: _sha(p) for p in src.iterdir()}
            self.assertEqual(before, after, "來源目錄不得被寫入")
            self.assertFalse(
                (src / "elevation_lifecycle_events.jsonl").exists(),
                "來源目錄不得出現 sidecar（= 有人寫進去了）",
            )
            self.assertEqual(rc, 0, out[-500:] + err[-500:])


class TestCliWritesOnlyToOwnSandbox(unittest.TestCase):
    """守衛 1b：唯一寫入目標是自建沙盒；生產與來源都不得被動到。"""

    def test_sandbox_only_write_and_production_untouched(self):
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            prod_before = _sha(PROD_SIDECAR)
            src_before = {p.name: _sha(p) for p in src.iterdir()}

            rc, out, err = _run_cli("--source-dir", str(src), "--json")
            self.assertEqual(rc, 0, out[-500:] + err[-500:])
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])

            # 唯一寫入目標在 temp 之下
            sandbox = pathlib.Path(data["sandbox_dir"])
            self.assertEqual(data["mode"], "sandbox-only")
            self.assertTrue(
                str(sandbox.resolve()).lower().startswith(
                    str(pathlib.Path(tempfile.gettempdir()).resolve()).lower()),
                "沙盒必須位於 temp 之下：%s" % sandbox)

            # 評估確實有跑（合成圖譜的 10 天 pattern 應轉 weakening）
            self.assertEqual(data["transitions"], 1, "合成圖譜應產生 1 筆轉變")
            self.assertEqual(data["sidecar_after"] - data["sidecar_before"], 1)
            self.assertGreater(data["elapsed_seconds"], 0.0)
            self.assertEqual(data["verdict"], "PASS", str(data.get("failures")))

            # 來源與生產都不得被動到
            self.assertEqual({p.name: _sha(p) for p in src.iterdir()}, src_before)
            self.assertEqual(_sha(PROD_SIDECAR), prod_before, "生產 sidecar 不得被改動")

    def test_production_sidecar_matches_module_import_baseline(self):
        """跨測試的生產基準檢查：模組匯入後生產 sidecar 不得被本 CLI 改動。"""
        self.assertEqual(
            _sha(PROD_SIDECAR), PROD_SIDECAR_SHA_BEFORE,
            "生產 sidecar 相對於『模組匯入時』的基準已被改動 —— 有東西寫進生產了",
        )

    def test_sandbox_is_cleaned_up(self):
        """沙盒必須在結束時刪除（不留殘留狀態）。"""
        before = set(pathlib.Path(tempfile.gettempdir()).glob("lifecycle_cli_sandbox_*"))
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            _run_cli("--source-dir", str(src))
        after = set(pathlib.Path(tempfile.gettempdir()).glob("lifecycle_cli_sandbox_*"))
        self.assertEqual(after - before, set(), "沙盒殘留：%s" % (after - before))


class TestNoServerNoNetwork(unittest.TestCase):
    """守衛 3：CLI 不啟伺服器、不發網路請求。"""

    def test_cli_imports_no_server_or_network_modules(self):
        src = CLI_PATH.read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module.split(".")[0])
        forbidden = {"subprocess", "socket", "requests", "httpx", "urllib",
                     "uvicorn", "fastapi", "asyncio", "multiprocessing"}
        hit = imported & forbidden
        self.assertFalse(hit, "CLI 不得 import 伺服器／網路模組：%s" % hit)

    def test_cli_never_calls_run_server(self):
        src = CLI_PATH.read_text(encoding="utf-8")
        self.assertNotIn("run_server", src, "CLI 不得啟動 server")
        self.assertNotIn("server_ops", src, "CLI 不得呼叫重啟腳本")

    def test_cli_has_no_write_outside_its_own_sandbox(self):
        """原始碼層面：CLI 的寫入點應只有報告檔一處。"""
        src = CLI_PATH.read_text(encoding="utf-8")
        tree = ast.parse(src)
        writes = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = getattr(fn, "attr", None) or getattr(fn, "id", None)
                if name in ("write_text", "open"):
                    mode = None
                    if name == "open" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                        mode = node.args[1].value
                    if name == "write_text" or (mode and "w" in mode and "r" not in mode):
                        writes.append((node.lineno, name, mode))
        self.assertLessEqual(len(writes), 1,
                             "CLI 的寫入點應只有報告檔一處：%s" % writes)


class TestSimulatedTimeMustBeTzAware(unittest.TestCase):
    """🔴 守衛 4（2026-10-22）：naive 評估時鐘必須被**硬拒**，不得進入假綠路徑。

    實測事故（2026-10-22 11:30 EDT 值守複核）：
    `--simulated-time 2026-10-23T02:00:00`（naive）⇒ 引擎 `_days_between` 拿
    offset-aware anchor 減 offset-naive now ⇒ `TypeError` ⇒ 被
    `evaluate_lifecycle_all` 的 fail-closed `except` 吞掉回 `[]` ⇒ CLI 判
    「0 筆新轉變但圖非空 = 冪等 no-op」⇒ **VERDICT: PASS（假綠）**。
    對照組（同一張生產圖譜）：naive ⇒ 225→225／PASS；`Z` ⇒ 225→239／FAIL。
    """

    def test_naive_clock_is_refused_with_nonzero_exit(self):
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            rc, out, err = _run_cli("--source-dir", str(src),
                                   "--simulated-time", "2030-02-09T02:00:00")
            self.assertEqual(rc, 2, "naive 時鐘必須以 2 退出：%s / %s" % (out[-400:], err[-400:]))
            self.assertIn("tz-aware", err)
            self.assertIn("時區", err)

    def test_refused_run_produces_no_verdict_at_all(self):
        """**關鍵**：被拒絕的執行不得輸出任何 VERDICT —— 寧可沒有結果，也不要假綠。"""
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            rc, out, err = _run_cli("--source-dir", str(src),
                                   "--simulated-time", "2030-02-09T02:00:00")
            self.assertNotIn("VERDICT", out, "被拒絕的執行不得產生 VERDICT：%s" % out[-400:])
            self.assertEqual(rc, 2)

    def test_tz_aware_clock_is_accepted(self):
        """帶時區的時鐘（含 `Z` 形式）必須照常評估。"""
        for raw in (SYN.SYNTHETIC_LEDGER_CLOCK, "2030-02-10T02:00:00Z"):
            with self.subTest(raw=raw):
                with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
                    src = _synthetic_graph(pathlib.Path(td), ref=_SIMULATED_CLOCK)
                    rc, out, err = _run_cli("--source-dir", str(src),
                                           "--simulated-time", raw, "--json")
                    self.assertEqual(rc, 0, out[-400:] + err[-400:])
                    data = json.loads(out[out.index("{"):out.rindex("}") + 1])
                    self.assertEqual(data["verdict"], "PASS", str(data.get("failures")))
                    self.assertEqual(data["transitions"], 1)

    def test_fixture_is_anchored_to_evaluation_clock_not_wall_clock(self):
        """🔴 時間炸彈守衛（2026-10-22 22:00 EDT 實測事故）：合成 fixture 的時間戳
        必須由**評估時鐘**推導，不得貼近真實 now。

        真實事故：fixture 用「真實 now − 10 天」而評估時鐘寫死 `2026-10-23T02:00:00Z`
        ⇒ 真實時鐘越過評估時鐘後 elapsed 掉到 9.98 天（整日取整 9 < 10 門檻）
        ⇒ 守衛從「綠」變成「必紅」。本測試把錨點契約釘死。
        """
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td), ref=_SIMULATED_CLOCK)
            node = json.loads(
                (src / "elevation_nodes.jsonl").read_text(encoding="utf-8").strip()
            )
            expected = _iso(_SYNTHETIC_STALE_DAYS, _SIMULATED_CLOCK)
            self.assertEqual(node["last_support_ts"], expected)
            self.assertEqual(node["created_ts"], expected)
            real_now = datetime.now(timezone.utc)
            # 🔴 用 fromisoformat 解析（`strptime` 會把 `_ISO` 裡的 "+00:00" 當**字面量**
            # 而不掛 tzinfo ⇒ 與 aware 相減會 TypeError —— 與 2026-10-22 11:30 那起
            # 引擎事故同型，勿退回去用 strptime）。
            parsed = datetime.fromisoformat(node["last_support_ts"])
            self.assertIsNotNone(parsed.tzinfo, "合成節點的時間戳必須帶時區")
            gap = abs((parsed - real_now).total_seconds())
            self.assertGreater(gap, 86400.0,
                               "合成節點時間戳貼近真實 now ⇒ 又是時間炸彈：%s" % node["last_support_ts"])

    def test_transition_is_stable_across_evaluation_clocks(self):
        """同一張 fixture 在多個評估時鐘下都必須轉 1 筆 ⇒ 結果不受真實時鐘綁定。"""
        for raw in ("2030-02-09T02:00:00Z", "2030-02-10T02:00:00Z", "2030-02-11T02:00:00Z"):
            with self.subTest(raw=raw):
                with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
                    src = _synthetic_graph(pathlib.Path(td), ref=_SIMULATED_CLOCK)
                    rc, out, err = _run_cli("--source-dir", str(src),
                                           "--simulated-time", raw, "--json")
                    self.assertEqual(rc, 0, out[-400:] + err[-400:])
                    data = json.loads(out[out.index("{"):out.rindex("}") + 1])
                    self.assertEqual(data["transitions"], 1, str(data))

    def test_garbage_clock_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            rc, out, err = _run_cli("--source-dir", str(src),
                                   "--simulated-time", "not-a-timestamp")
            self.assertEqual(rc, 2, out[-300:] + err[-300:])
            self.assertIn("ISO 8601", err)


class TestKeyNodePrefixMatching(unittest.TestCase):
    """🔴 守衛 5（2026-10-22）：關鍵反例比對必須是**前綴語意**。

    實測缺陷：`DEFAULT_KEY_NODE = SYN.SYNTHETIC_KEY_PREFIX` 是 **12 字元前綴**，真實事件的
    `node_id` 是 **32 字元完整 id**（`6a92c906b245458cb0c4c64ea214f2eb`）。舊碼用
    `==` 精確比對 ⇒ 守衛 ③ 在真實資料上**恆為 False（完全空轉）**。
    舊單元測試餵的是假 id `"KEY"`（精確比對成立）⇒ 測試綠但守衛空轉。

    端到端實證（拿生產圖譜跑 `2026-10-25T02:00:00Z`）：關鍵反例**真的會被轉**
    1 次 —— 舊守衛報 0（漏報真紅燈），修完後報 1（正確觸發 ③）。
    """

    REAL_FULL_ID = SYN.SYNTHETIC_KEY_FULL_ID
    REAL_PREFIX = SYN.SYNTHETIC_KEY_PREFIX

    def test_full_32char_id_is_matched_by_12char_prefix(self):
        fails = CLI.assess(
            new_events=[{"node_id": self.REAL_FULL_ID, "node_type": "pattern",
                         "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node=self.REAL_PREFIX,
            weak_before=0, weak_after=0, graph_nodes=708)
        self.assertTrue(any("關鍵反例" in f for f in fails),
                        "完整 id 必須被前綴命中（舊碼會漏）: %s" % fails)

    def test_exact_id_still_matches(self):
        fails = CLI.assess(
            new_events=[{"node_id": "KEY", "node_type": "pattern",
                         "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("關鍵反例" in f for f in fails), fails)

    def test_unrelated_node_does_not_match(self):
        fails = CLI.assess(
            new_events=[{"node_id": SYN.SYNTHETIC_OUTSIDER_ID,
                         "node_type": "pattern", "lifecycle_state": "weakening"}],
            prompt_diffs=[], key_node=self.REAL_PREFIX,
            weak_before=0, weak_after=0, graph_nodes=708)
        self.assertFalse(any("關鍵反例" in f for f in fails),
                         "無關節點不得誤判為關鍵反例: %s" % fails)

    def test_cli_result_counts_key_node_transitions_by_prefix(self):
        """端到端：CLI 的 `key_node_transitions` 必須用前綴比對計算。"""
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            node_id = json.loads(
                (src / "elevation_nodes.jsonl").read_text(encoding="utf-8").strip()
            )["node_id"]
            prefix = node_id[:12]
            rc, out, err = _run_cli("--source-dir", str(src), "--key-node", prefix,
                                   "--json")
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertEqual(data["key_node_transitions"], 1,
                             "前綴比對必須數到那筆轉變：%s" % data)
            self.assertTrue(any("關鍵反例" in f for f in data["failures"]), data)


class TestEvaluationExceptionIsVisible(unittest.TestCase):
    """🔴 守衛 6（2026-10-22）：**「評估失敗」不得被偽裝成「冪等 no-op」**。

    `evaluate_lifecycle_all` 是 fail-closed 的（`except Exception` → warning → 回 `[]`），
    與「真的 0 筆轉變」在回傳值上**長得一模一樣**。⇒ CLI 必須從日誌把例外撈出來，
    否則會出現「CLI 報 PASS，實際上根本没評估」。
    """

    def _run_with_failing_evaluation(self, td):
        src = _synthetic_graph(pathlib.Path(td))
        original = CLI.evaluate_lifecycle_all

        def _fake_fail(store_dir=None, now_ts=None):
            logger = logging.getLogger("soul_os.inner_life.elevation_adapter")
            try:
                raise TypeError("can't subtract offset-naive and offset-aware datetimes")
            except Exception as exc:
                logger.warning(
                    "evaluate_lifecycle_all failed (不影響主路徑): %s: %s",
                    type(exc).__name__, exc, exc_info=True)
            return []

        CLI.evaluate_lifecycle_all = _fake_fail
        try:
            return _run_cli("--source-dir", str(src), "--json")
        finally:
            CLI.evaluate_lifecycle_all = original

    def test_eval_exception_makes_verdict_fail(self):
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            rc, out, err = self._run_with_failing_evaluation(td)
            self.assertNotEqual(rc, 0, "評估拋例外時不得回 0")
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertEqual(data["verdict"], "FAIL", str(data))
            self.assertTrue(data["eval_error"], "eval_error 必須非空")
            self.assertTrue(any("拋例外" in f for f in data["failures"]), data["failures"])

    def test_eval_exception_disables_no_op_note(self):
        """例外發生時不得標成「冪等 no-op」——那是假綠的說辭。"""
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            rc, out, err = self._run_with_failing_evaluation(td)
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertFalse(data["no_op_note"], data)

    def test_undelivered_transitions_are_flagged(self):
        """🔴 評估回傳了轉變、但 sidecar 沒增加 ⇒ 轉變沒落地 ⇒ 必須 FAIL。

        這是「0 筆新轉變」的**第三種成因**：`evaluate_lifecycle_all` 回傳了 events，
        但 `_append_jsonl` 寫入失敗（adapter 只發 warning，不回 0）⇒ sidecar 增量 0
        ⇒ 舊邏輯會判成「冪等 no-op = PASS」。
        """
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            original = CLI.evaluate_lifecycle_all

            def _fake_return_events_but_write_nothing(store_dir=None, now_ts=None):
                return [{"node_id": "x" * 32, "node_type": "pattern",
                         "lifecycle_state": "weakening"}]

            CLI.evaluate_lifecycle_all = _fake_return_events_but_write_nothing
            try:
                rc, out, err = _run_cli("--source-dir", str(src), "--json")
            finally:
                CLI.evaluate_lifecycle_all = original
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertEqual(data["undelivered_transitions"], 1, data)
            self.assertNotEqual(rc, 0, "轉變沒落地時不得回 0")
            self.assertEqual(data["verdict"], "FAIL", str(data))
            self.assertTrue(any("未落地" in f for f in data["failures"]), data["failures"])
            self.assertFalse(data["no_op_note"], data)


class TestNamingHygiene(unittest.TestCase):
    """CLI 放在 scripts/，不得被 pytest 當成測試檔收集。"""

    def test_cli_filename_is_not_collected_by_pytest(self):
        self.assertFalse(CLI_PATH.name.startswith("test_"),
                         "scripts/ 下的腳本不得以 test_ 開頭（會被 pytest 收集）")
        self.assertFalse(CLI_PATH.name.startswith("manual_"),
                         "manual_ 前綴另有語意（原本的 test_*.py 改名而來），勿混用")


# ── 預期退役 cohort 台帳 ＋ 三分類判定（Owner 2026-10-25）──────────────────
#
# 🔴 **為什麼需要「台帳」而不是單一 cohort**：
# 生產圖譜裡「建立後從未被背書的 value」**每天都在產生新 cohort**
# （10/11: 10 顆、10/18: 10 顆、10/19: 10 顆、10/20: 1 顆、10/21: 19 顆、
# 10/22: 38 顆、10/23: 46 顆、10/24: 58 顆、10/25: 10 顆）
# ⇒ 單一 cohort 白名單是一台**結構性的假紅產生器**（每個 night slot 都會再炸
# 一次，而它其實是 Owner 親自宣告過的「預期代謝」）。
#
# 🔴 **三分類**（Owner 2026-10-23 裁定「改判準」的延伸）：
#   expected（已核准）→ pending（結構同構但**未核准**）→ breaks（真破線）
# ⚠️ pending **不是**「任何未被核准的 value 弱化」——那會架空一票否決；
#    pending 必須滿足**窄版四條件同構**（見 `_is_pending_retirement`）。

#: 合成 fixture 的評估時鐘（固定 ⇒ 不受真實時鐘漂移影響）。
_LEDGER_CLOCK = SYN.SYNTHETIC_LEDGER_CLOCK
#: 一個**不在台帳內**的建立日（台帳涵蓋 2030-01-01 與 2030-01-02～01-09）。
_PENDING_CREATED = SYN.SYNTHETIC_PENDING_CREATED
#: 台帳**有**的建立日，但節點不在核准清單內（⇒ 觸發逐 cohort 自我否決）。
_ROGUE_LEDGER_DATE = SYN.SYNTHETIC_ROGUE_DATE


def _synthetic_value_graph(root: pathlib.Path, created_ts: str,
                           last_support_ts: str = None,
                           node_id: str = None,
                           content: str = "清晨的第一口空氣") -> pathlib.Path:
    """合成圖：1 顆 **value** 節點（建立後從未被背書）⇒ 會在評估時鐘前轉 weakening。

    `last_support_ts` 給另一個值 ⇒ 節點「曾被背書過」⇒ 結構**不同構**
    ⇒ 依判準必須是 **breaks**（不是 pending）。
    """
    store = root / "synthetic_value_graph"
    store.mkdir(parents=True, exist_ok=True)
    node = {
        "node_id": node_id or uuid.uuid4().hex,
        "node_type": "value",
        "content": content,
        "agent_id": "agent_ledger",
        "candidate_node_type": None,
        "confidence": 0.5,
        "stability": 0.3,
        "valence": "neutral",
        "created_ts": created_ts,
        "last_support_ts": last_support_ts or created_ts,
        "lineage_depth": 0,
        "lineage_path": [],
        "parent_node_id": None,
        "provenance_ref": None,
        "lifecycle_state": "active",
        "superseded_by": None,
    }
    (store / "elevation_nodes.jsonl").write_text(
        json.dumps(node, ensure_ascii=False) + "\n", encoding="utf-8")
    (store / "elevation_edges.jsonl").write_text("", encoding="utf-8")
    return store


class TestRetirementCohortLedger(unittest.TestCase):
    """守衛：預期退役 cohort 台帳的**結構**與**自我否決**。"""

    def test_ledger_structure_is_valid(self):
        """(a) 每個 cohort 都有 date / nodes / not_before；date 唯一；節點非空；
        `not_before` 必須帶時區；同一節點不得跨 cohort 重複。"""
        cohorts = SYN.SYNTHETIC_COHORTS
        self.assertTrue(cohorts, "台帳不得為空")
        dates = []
        seen_nodes = set()
        for c in cohorts:
            for key in ("date", "nodes", "not_before"):
                self.assertIn(key, c, "cohort 缺少 %s：%s" % (key, c))
            date = c["date"]
            dates.append(date)
            self.assertTrue(c["nodes"], "cohort %s 的 nodes 不得為空" % date)
            # not_before 必須帶時區（判準層只比對宣告式時刻常數）
            parsed = datetime.fromisoformat(str(c["not_before"]))
            self.assertIsNotNone(parsed.tzinfo,
                                 "cohort %s 的 not_before 必須帶時區：%s"
                                 % (date, c["not_before"]))
            # 節點不得跨 cohort 重複（否則「逐節點的時間下界」會有歧義）
            overlap = seen_nodes & set(c["nodes"])
            self.assertEqual(overlap, set(),
                             "節點不得同時出現在多個 cohort：%s" % sorted(overlap))
            seen_nodes |= set(c["nodes"])
        self.assertEqual(len(dates), len(set(dates)),
                         "cohort 的 date 必須唯一：%s" % dates)

    def test_ledger_covers_the_measured_cohorts(self):
        """台帳必須涵蓋主大腦實測到的 9 批 cohort（10/11 ＋ 10/18～10/25）。

        ⚠️ 只檢查「⊇」（允許日後追加新 cohort），不檢查「＝」。
        """
        dates = {c["date"] for c in SYN.SYNTHETIC_COHORTS}
        measured = {"2030-01-01", "2030-01-02", "2030-01-03", "2030-01-04",
                    "2030-01-05", "2030-01-06", "2030-01-07", "2030-01-08",
                    "2030-01-09"}
        self.assertTrue(measured <= dates,
                        "台帳缺少實測到的 cohort：%s" % sorted(measured - dates))

    def test_ledger_self_negation_catches_per_cohort_overflow(self):
        """(b) 逐 cohort 的自我否決：某 cohort 的推導集合超出**該 cohort** 的
        核准清單 ⇒ `baseline_violation()` 必須非空。

        🔴 這個 fixture 是**刻意**挑的：違規節點在**聯集**層面是合法的
        （它被核准在另一個 cohort 底下）⇒ 只有「逐 cohort」檢查抓得到。
        ⇒ 若有人把逐 cohort 檢查改成聯集檢查，本守衛必須轉紅。
        """
        node_id = "a" * 32
        nodes = [_value_node(node_id, SYN.SYNTHETIC_CREATED_02)]
        edges = []
        custom = (
            {"date": "2030-01-01", "not_before": SYN.SYNTHETIC_NOT_BEFORE_01,
             "nodes": frozenset({node_id})},      # 核准在 10-11 這批底下
            {"date": "2030-01-02", "not_before": SYN.SYNTHETIC_CLOCK_02,
             "nodes": frozenset()},               # 但推導落在 10-18 這批
        )
        derived = CLI.expected_retirement_sets_by_cohort(nodes, edges, cohorts=custom)
        self.assertEqual(derived.get("2030-01-02"), {node_id},
                         "推導必須落在 2030-01-02 這批（測試資料有問題）")
        self.assertEqual(derived.get("2030-01-01"), set(),
                         "2030-01-01 這批不該推導出任何節點")
        fails = CLI.baseline_violation(derived, cohorts=custom)
        self.assertTrue(fails, "推導超出該 cohort 的核准清單 ⇒ 必須被自我否決抓到")
        self.assertTrue(any("2030-01-02" in f for f in fails), fails)
        # 聯集語意抓不到這個違規 ⇒ 證明「逐 cohort 檢查」不可被聯集檢查取代。
        self.assertEqual(CLI.baseline_violation({node_id}, cohorts=custom), [],
                         "聯集語意抓不到逐 cohort 的違規（這正是必須逐 cohort 檢查的原因）")

    def test_ledger_self_negation_makes_the_cli_fail(self):
        """(b, 端到端) 一顆「落在台帳建立日、卻不在核准清單內」的合規 value
        ⇒ 逐 cohort 自我否決 ⇒ `VERDICT: FAIL` ＋ exit 1。"""
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_value_graph(
                pathlib.Path(td), "%sT08:00:00+00:00" % _ROGUE_LEDGER_DATE)
            rc, out, err = _run_cli("--source-dir", str(src),
                                    "--simulated-time", _LEDGER_CLOCK, "--json")
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertEqual(data["verdict"], "FAIL", str(data))
            self.assertEqual(rc, 1, out[-500:] + err[-500:])
            self.assertTrue(any("基線" in f for f in data["failures"]),
                            "必須報「推導超出核准基線」：%s" % data["failures"])


class TestThreeWayRetirementClassification(unittest.TestCase):
    """守衛：expected / pending / breaks 三分類。"""

    def _approved_node(self, cohort_date="2030-01-02"):
        """取台帳裡某個 cohort 的**第一顆**核准節點（不手抄 id）。"""
        for c in SYN.SYNTHETIC_COHORTS:
            if c["date"] == cohort_date:
                return sorted(c["nodes"])[0]
        raise AssertionError("台帳沒有 cohort %s" % cohort_date)

    def test_approved_cohort_value_retirement_is_expected(self):
        """(c) 已核准 cohort（2030-01-02）內的 value 轉變 ⇒ **expected**
        （不是 pending、不是 break、不是失敗）。"""
        wid = self._approved_node("2030-01-02")
        nodes = [_value_node(wid, SYN.SYNTHETIC_CREATED_02)]
        edges = []
        event = {"node_id": wid, "node_type": "value", "lifecycle_state": "weakening",
                 "ts": SYN.SYNTHETIC_CLOCK_02}
        expected, pending, breaks = CLI.classify_soul_retirements(
            [event], nodes, edges)
        self.assertEqual(expected, [event],
                         "已核准 cohort 的 value 弱化必須是 expected：%s" % expected)
        self.assertEqual(pending, [], "已核准的不得被算成 pending")
        self.assertEqual(breaks, [], "已核准的不得被算成破線")
        fails = CLI.assess(
            new_events=[event], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=CLI.approved_retirement_ids(),
            elevation_nodes=nodes, elevation_edges=edges)
        self.assertEqual(list(fails), [], "已核准 cohort 的退役不得報任何失敗項：%s"
                         % list(fails))

    def test_unapproved_isomorphic_retirement_is_pending_with_exit_3(self):
        """(d) 台帳**沒有的** cohort 的同構 value 轉變 ⇒ **pending**
        ⇒ `VERDICT: PENDING_COHORT` ＋ exit code **3**（不是 0、不是 1）。"""
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_value_graph(pathlib.Path(td), _PENDING_CREATED)
            rc, out, err = _run_cli("--source-dir", str(src),
                                    "--simulated-time", _LEDGER_CLOCK, "--json")
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertEqual(data["verdict"], "PENDING_COHORT", str(data))
            self.assertEqual(rc, 3, "未核准的退役批次必須以 3 退出：%s / %s"
                             % (out[-800:], err[-400:]))
            self.assertEqual(data["failures"], [],
                             "pending 不得被混進破線清單：%s" % data["failures"])
            self.assertEqual(data["pending_retirements_count"], 1, str(data))
            self.assertEqual(data["pending_cohorts"][0]["date"], "2030-02-01",
                             str(data["pending_cohorts"]))
            self.assertEqual(data["pending_cohorts"][0]["count"], 1, str(data))

    def test_non_isomorphic_retirement_is_a_break_with_exit_1(self):
        """(e) **非同構**的 value 轉變（曾被背書過 ⇒ `last_support_ts !=
        created_ts`）⇒ **breaks** ⇒ `VERDICT: FAIL` ＋ exit 1。

        🔴 這是刻意的嚴格性：pending 的判準是**窄版四條件同構**；
        「被背書過才退役」的成員若未獲核准 ⇒ 一票否決（FAIL），不是 pending。
        """
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_value_graph(
                pathlib.Path(td), _PENDING_CREATED,
                last_support_ts="2030-01-01T08:00:00+00:00")
            rc, out, err = _run_cli("--source-dir", str(src),
                                    "--simulated-time", _LEDGER_CLOCK, "--json")
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertEqual(data["verdict"], "FAIL", str(data))
            self.assertEqual(rc, 1, "非同構的 value 弱化必須以 1 退出：%s / %s"
                             % (out[-800:], err[-400:]))
            self.assertTrue(any("靈魂結構誤傷" in f for f in data["failures"]),
                            "非同構的 value 弱化必須報靈魂結構誤傷：%s" % data["failures"])
            self.assertEqual(data["pending_retirements_count"], 0, str(data))

    def test_dormant_or_superseded_target_is_always_a_break(self):
        """(f) dormant／superseded 目標 ⇒ 一律 breaks（即使節點在核准清單內）。"""
        wid = self._approved_node("2030-01-02")
        nodes = [_value_node(wid, SYN.SYNTHETIC_CREATED_02)]
        edges = []
        for state in ("dormant", "superseded"):
            event = {"node_id": wid, "node_type": "value",
                     "lifecycle_state": state,
                     "ts": SYN.SYNTHETIC_CLOCK_02}
            expected, pending, breaks = CLI.classify_soul_retirements(
                [event], nodes, edges)
            self.assertEqual(expected, [], "%s 不得被視為 expected" % state)
            self.assertEqual(pending, [], "%s 不得被視為 pending" % state)
            self.assertEqual(breaks, [event], "%s 必須是破線" % state)
            fails = CLI.assess(
                new_events=[event], prompt_diffs=[], key_node="KEY",
                weak_before=0, weak_after=0, graph_nodes=399,
                expected_retirement=CLI.approved_retirement_ids(),
                elevation_nodes=nodes, elevation_edges=edges)
            self.assertTrue(any("轉變目標含" in f for f in fails),
                            "%s 必須報破線：%s" % (state, list(fails)))

    def test_ledger_value_dormancy_is_deducted_not_a_break(self):
        """台帳核准 value 的 weakening→dormant ⇒ 扣除（不計 bad_target／不計
        靈魂誤傷，記入 ledger_value_dormancies）；台帳外 value dormant ⇒
        仍計 bad_target（雙向）。"""
        wid = self._approved_node("2030-01-02")
        created = SYN.SYNTHETIC_CREATED_02
        clock = "2030-02-09T02:00:00+00:00"  # 距回退錨點 30.75 天 ≥ 既有門檻
        src = dict(_value_node(wid, created), lifecycle_state="weakening")
        event = {"node_id": wid, "node_type": "value",
                 "lifecycle_state": "dormant",
                 "lifecycle_state_before": "weakening",
                 "reason": "no_new_support_evidence",
                 "ts": clock, "agent_id": "agent_test"}
        result = CLI.assess(
            new_events=[event], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399,
            expected_retirement=CLI.approved_retirement_ids(),
            elevation_nodes=[src], elevation_edges=[],
            source_lifecycle_nodes=[src], evaluation_time=clock)
        self.assertEqual(list(result), [],
                         "台帳核准 value 休眠不得報任何失敗項：%s" % list(result))
        self.assertEqual(list(result.ledger_value_dormancies), [wid])
        # 反向：台帳外 value 的同形 dormant ⇒ 仍是破線
        outsider = "f" * 32
        self.assertNotIn(outsider, CLI.approved_retirement_ids())
        osrc = dict(_value_node(outsider, created),
                    lifecycle_state="weakening")
        oevent = dict(event, node_id=outsider)
        oresult = CLI.assess(
            new_events=[oevent], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399,
            expected_retirement=CLI.approved_retirement_ids(),
            elevation_nodes=[osrc], elevation_edges=[],
            source_lifecycle_nodes=[osrc], evaluation_time=clock)
        self.assertTrue(any("轉變目標含" in f for f in oresult),
                        "台帳外 value dormant 必須報破線：%s" % list(oresult))
        self.assertEqual(list(oresult.ledger_value_dormancies), [])

    def test_retirement_before_cohort_not_before_is_a_break(self):
        """(g) 提前早衰：已核准 cohort 的 value 在**該 cohort 的 `not_before`
        之前**轉變 ⇒ breaks（既有守衛只覆蓋 10/11 那批）。"""
        wid = self._approved_node("2030-01-02")
        nodes = [_value_node(wid, SYN.SYNTHETIC_CREATED_02)]
        edges = []
        early = {"node_id": wid, "node_type": "value", "lifecycle_state": "weakening",
                 "ts": SYN.SYNTHETIC_ONSLOT_TS}   # 早於 10-18 的退役槽
        self.assertFalse(
            CLI.is_expected_metabolism(early, frozenset({wid})),
            "早於該 cohort 核准退役槽的弱化不得被歸類為預期代謝")
        expected, pending, breaks = CLI.classify_soul_retirements(
            [early], nodes, edges)
        self.assertEqual(expected, [], "提前早衰不得算成 expected")
        self.assertEqual(pending, [], "提前早衰不得算成 pending")
        self.assertEqual(breaks, [early], "提前早衰必須是破線")
        fails = CLI.assess(
            new_events=[early], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=CLI.approved_retirement_ids(),
            elevation_nodes=nodes, elevation_edges=edges)
        self.assertTrue(any("靈魂結構誤傷" in f for f in fails),
                        "提前早衰必須報破線：%s" % list(fails))

    def test_pending_state_prints_cohorts_and_approval_hint(self):
        """(h) pending 狀態下，stdout 與報告檔都必須含 `pending_cohorts`
        與可執行的核准指示（CLI **不得**自行核准）。"""
        with tempfile.TemporaryDirectory(prefix="cli_guard_") as td:
            src = _synthetic_value_graph(pathlib.Path(td), _PENDING_CREATED)
            report = pathlib.Path(td) / "report.md"
            rc, out, err = _run_cli("--source-dir", str(src),
                                    "--simulated-time", _LEDGER_CLOCK,
                                    "--report", str(report))
            self.assertEqual(rc, 3, out[-800:] + err[-400:])
            self.assertIn("pending_cohorts", out,
                          "stdout 必須列出 pending_cohorts：%s" % out[-800:])
            self.assertIn("EXPECTED_RETIREMENT_COHORTS", out,
                          "stdout 必須指出核准位置：%s" % out[-800:])
            body = report.read_text(encoding="utf-8")
            self.assertIn("pending_cohorts", body,
                          "報告檔必須列出 pending_cohorts")
            self.assertIn("核准指示", body, "報告檔必須含核准指示")
            self.assertIn("EXPECTED_RETIREMENT_COHORTS", body,
                          "報告檔必須指出核准位置")

    def test_assess_result_exposes_pending_retirements(self):
        """`assess()` 的結果必須攜帶 pending 清單（且仍是 list ⇒ 既有守衛相容）。"""
        wid = self._approved_node("2030-01-02")
        nodes = [_value_node(wid, SYN.SYNTHETIC_CREATED_02),
                 _value_node("b" * 32, _PENDING_CREATED)]
        edges = []
        event = {"node_id": "b" * 32, "node_type": "value",
                 "lifecycle_state": "weakening",
                 "ts": SYN.SYNTHETIC_CLOCK_02}
        result = CLI.assess(
            new_events=[event], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=CLI.approved_retirement_ids(),
            elevation_nodes=nodes, elevation_edges=edges)
        self.assertIsInstance(result, list, "assess() 必須仍回傳 list（既有守衛相容）")
        self.assertEqual([e["node_id"] for e in result.pending_retirements],
                         ["b" * 32])
        self.assertEqual(list(result), [], "pending 不得報失敗項：%s" % list(result))

    def test_classification_is_exclusive_and_covers_pattern(self):
        """三分類必須**互斥**；`pattern` 轉變不屬於任何一類（正常演化）。"""
        wid = self._approved_node("2030-01-02")
        nodes = [_value_node(wid, SYN.SYNTHETIC_CREATED_02),
                 _value_node("b" * 32, _PENDING_CREATED)]
        edges = []
        approved = {"node_id": wid, "node_type": "value",
                    "lifecycle_state": "weakening",
                    "ts": SYN.SYNTHETIC_CLOCK_02}
        pending_ev = {"node_id": "b" * 32, "node_type": "value",
                      "lifecycle_state": "weakening",
                      "ts": SYN.SYNTHETIC_CLOCK_02}
        breaking = {"node_id": "c" * 32, "node_type": "trait",
                    "lifecycle_state": "weakening",
                    "ts": SYN.SYNTHETIC_CLOCK_02}
        pattern_ev = {"node_id": "d" * 32, "node_type": "pattern",
                      "lifecycle_state": "weakening",
                      "ts": SYN.SYNTHETIC_CLOCK_02}
        expected, pending, breaks = CLI.classify_soul_retirements(
            [approved, pending_ev, breaking, pattern_ev], nodes, edges)
        self.assertEqual([e["node_id"] for e in expected], [wid])
        self.assertEqual([e["node_id"] for e in pending], ["b" * 32])
        self.assertEqual([e["node_id"] for e in breaks], ["c" * 32])
        self.assertEqual(len(expected) + len(pending) + len(breaks), 3,
                         "pattern 轉變不屬於任何一類（正常演化）")


class TestLedgerDormancyTypeNeutral(unittest.TestCase):
    """台帳休眠豁免的型別中立（LIFECYCLE-CLI-LEDGER-DORMANCY-TYPE-NEUTRAL-1）。

    與 `is_expected_metabolism` 同源：比對台帳記載型別（未記載 ⇒ `"value"`）；
    僅 `"value"`／`"belief"`／`"trait"` 可扣；`"essence"`（永不衰老）、
    `"pattern"`（走獨立 RULE-2）、未列舉型別一律不扣（fail-closed）。
    全部合成（`SYNTH-*`／`2030-*`，零真實 ID／時間戳）。
    放行測試一律 weak 0→0；否定測試一律 weak 0→1（四失敗家族：
    靈魂結構誤傷／出現非 pattern／轉變含 dormant-superseded／弱化包裝計數）
    ＋空扣除，合稱五條防線。
    """

    _C04 = SYN.SYNTHETIC_COHORTS[4]
    _BELIEF_NIDS = sorted(n for n, t in _C04["types"].items() if t == "belief")
    _TRAIT_NIDS = sorted(n for n, t in _C04["types"].items() if t == "trait")
    BELIEF_NID = _BELIEF_NIDS[0]
    TRAIT_NID = _TRAIT_NIDS[0]
    BELIEF_CREATED = "2030-01-05T08:00:00+00:00"
    BELIEF_CLOCK = SYN.SYNTHETIC_LEDGER_CLOCK
    VALUE_NID = SYN.SYNTHETIC_BASELINE_IDS[0]
    VALUE_CREATED = SYN.SYNTHETIC_CREATED_01
    VALUE_CLOCK = "2030-02-09T02:00:00+00:00"

    def _node(self, nid, ntype, created, state="weakening", content=None):
        node = {"node_id": nid, "node_type": ntype, "agent_id": "agent_synth",
                "created_ts": created, "last_support_ts": created,
                "stability": 0.3, "lifecycle_state": state}
        if content is not None:
            node["content"] = content
        return node

    def _dorm(self, nid, ntype, created, clock, before="weakening",
              state="dormant"):
        ev = {"node_id": nid, "node_type": ntype, "lifecycle_state": state,
              "reason": "no_new_support_evidence",
              "ts": clock, "agent_id": "agent_synth"}
        if before is not None:
            ev["lifecycle_state_before"] = before
        return ev

    def _five_guards(self, result):
        self.assertTrue(list(result), "必須 FAIL（有失敗項）")
        self.assertEqual(list(result.ledger_value_dormancies), [],
                         "不得扣除：%s" % (list(result.ledger_value_dormancies),))
        for needle in ("靈魂結構誤傷", "出現非 pattern", "轉變目標含", "弱化包裝計數"):
            self.assertTrue(any(needle in f for f in result),
                            "缺失敗家族「%s」：%s" % (needle, list(result)))

    def _assess(self, events, nodes, weak_before=0, weak_after=0, clock=None,
               cohorts=None, expected=None):
        return CLI.assess(
            new_events=events, prompt_diffs=[], key_node="KEY",
            weak_before=weak_before, weak_after=weak_after, graph_nodes=399,
            expected_retirement=(CLI.approved_retirement_ids(cohorts=cohorts)
                                  if expected is None else expected),
            elevation_nodes=nodes, elevation_edges=[],
            source_lifecycle_nodes=nodes,
            evaluation_time=clock or self.BELIEF_CLOCK,
            cohorts=cohorts)

    def test_t1_recorded_belief_dormancy_is_deducted(self):
        """T1：台帳明記 belief 的 weakening→dormant（滿 30 天）⇒ 全綠＋精確 carve-out。"""
        nid, created, clock = self.BELIEF_NID, self.BELIEF_CREATED, self.BELIEF_CLOCK
        src = self._node(nid, "belief", created, content="合成信念甲")
        ev = self._dorm(nid, "belief", created, clock)
        self.assertTrue(CLI._is_ledger_value_dormancy(
            ev, None, [src], [], clock), "台帳 belief 滿 30 天必須直接判定 True")
        result = self._assess([ev], [src], clock=clock)
        self.assertEqual(list(result), [], "台帳 belief 休眠不得報任何失敗項：%s" % list(result))
        self.assertEqual(list(result.ledger_value_dormancies), [nid])
        self.assertEqual(
            CLI.ledger_dormancy_projection_items([nid], [src], [src]),
            {"agent_synth": ["- [belief] 合成信念甲"]})
        self.assertEqual(CLI._ledger_dormancy_weak_credit([nid], [src]), 1)
        header, stay = "本期浮現\n", "- [belief] 留下的信念\n"
        before = header + stay + "- [belief] 我隐约觉得「合成信念甲」\n"
        after = header + stay
        self.assertTrue(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            {"before_weak": 1, "after_weak": 0}, 0, ["- [belief] 合成信念甲"],
            before, after), "belief 休眠 carve-out 必須放行")

    def test_t2_recorded_trait_dormancy_is_deducted(self):
        """T2：台帳明記 trait 的 weakening→dormant（滿 30 天）⇒ 全綠。"""
        nid, created, clock = self.TRAIT_NID, self.BELIEF_CREATED, self.BELIEF_CLOCK
        src = self._node(nid, "trait", created, content="合成特質甲")
        ev = self._dorm(nid, "trait", created, clock)
        self.assertTrue(CLI._is_ledger_value_dormancy(
            ev, None, [src], [], clock), "台帳 trait 滿 30 天必須直接判定 True")
        result = self._assess([ev], [src], clock=clock)
        self.assertEqual(list(result), [], "台帳 trait 休眠不得報任何失敗項：%s" % list(result))
        self.assertEqual(list(result.ledger_value_dormancies), [nid])
        self.assertEqual(
            CLI.ledger_dormancy_projection_items([nid], [src], [src]),
            {"agent_synth": ["- [trait] 合成特質甲"]})
        header, stay = "本期浮現\n", "- [trait] 留下的特質\n"
        before = header + stay + "- [trait] 我隐约觉得「合成特質甲」\n"
        after = header + stay
        self.assertTrue(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            {"before_weak": 1, "after_weak": 0}, 0, ["- [trait] 合成特質甲"],
            before, after), "trait 休眠 carve-out 必須放行")

    def test_t3_type_mismatch_is_a_break(self):
        """T3：記載 value 卻來 belief（及反向）⇒ FAIL，五條防線全觸發。"""
        src = self._node(self.VALUE_NID, "belief", self.VALUE_CREATED)
        ev = self._dorm(self.VALUE_NID, "belief", self.VALUE_CREATED,
                        self.VALUE_CLOCK)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev, None, [src], [], self.VALUE_CLOCK), "型別不符不得扣除")
        self._five_guards(self._assess([ev], [src], weak_before=0, weak_after=1,
                                       clock=self.VALUE_CLOCK))
        nid, created, clock = self.BELIEF_NID, self.BELIEF_CREATED, self.BELIEF_CLOCK
        src2 = self._node(nid, "value", created)
        ev2 = self._dorm(nid, "value", created, clock)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev2, None, [src2], [], clock), "反向型別不符亦不得扣除")
        self._five_guards(self._assess([ev2], [src2], weak_before=0,
                                       weak_after=1, clock=clock))

    def test_t4_unapproved_belief_is_a_break(self):
        """T4：未入帳 belief 滿 30 天 weakening→dormant ⇒ FAIL（fail-closed 不放寬）。"""
        nid = "SYNTH-UNAPPROVED-0001"
        self.assertNotIn(nid, CLI.approved_retirement_ids())
        created, clock = "2030-02-01T08:00:00+00:00", "2030-03-10T02:00:00+00:00"
        src = self._node(nid, "belief", created)
        ev = self._dorm(nid, "belief", created, clock)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev, None, [src], [], clock), "未入帳不得扣除")
        self._five_guards(self._assess([ev], [src], weak_before=0, weak_after=1,
                                       clock=clock))

    def test_t5_never_exempt_shapes_all_fail(self):
        """T5：superseded／跳級／未滿 30 天／同批重複／essence ⇒ 一律 FAIL。"""
        nid, created = self.BELIEF_NID, self.BELIEF_CREATED
        # (a) superseded 永不扣
        src = self._node(nid, "belief", created)
        ev = self._dorm(nid, "belief", created, self.BELIEF_CLOCK,
                        state="superseded")
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev, None, [src], [], self.BELIEF_CLOCK))
        r = self._assess([ev], [src], weak_before=0, weak_after=1,
                         clock=self.BELIEF_CLOCK)
        self.assertTrue(list(r), "superseded 必須 FAIL")
        self.assertEqual(list(r.ledger_value_dormancies), [])
        self.assertTrue(any("superseded" in f for f in r), list(r))
        # (b) 跳級 active→dormant（來源非 weakening）
        src_b = self._node(nid, "belief", created, state="active")
        ev_b = self._dorm(nid, "belief", created, self.BELIEF_CLOCK, before=None)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev_b, None, [src_b], [], self.BELIEF_CLOCK))
        r_b = self._assess([ev_b], [src_b], weak_before=0, weak_after=1,
                           clock=self.BELIEF_CLOCK)
        self.assertTrue(list(r_b), "跳級必須 FAIL")
        self.assertEqual(list(r_b.ledger_value_dormancies), [])
        # (c) 未滿 30 天
        early = "2030-01-25T02:00:00+00:00"
        ev_c = self._dorm(nid, "belief", created, early)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev_c, None, [src], [], early))
        r_c = self._assess([ev_c], [src], weak_before=0, weak_after=1,
                           clock=early)
        self.assertTrue(list(r_c), "未滿門檻必須 FAIL")
        self.assertEqual(list(r_c.ledger_value_dormancies), [])
        # (d) 同批重複（sibling_count=2）
        ev_d = self._dorm(nid, "belief", created, self.BELIEF_CLOCK)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev_d, None, [src], [], self.BELIEF_CLOCK, sibling_count=2))
        r_d = self._assess([ev_d, dict(ev_d)], [src], weak_before=0,
                           weak_after=1, clock=self.BELIEF_CLOCK)
        self.assertTrue(list(r_d), "同批重複必須 FAIL")
        self.assertEqual(list(r_d.ledger_value_dormancies), [])
        # (e) essence 永不衰老（即使型別完全相符也必須 FAIL）
        vnode = self._node(self.VALUE_NID, "essence", self.VALUE_CREATED)
        vev = self._dorm(self.VALUE_NID, "essence", self.VALUE_CREATED,
                         self.VALUE_CLOCK)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            vev, None, [vnode], [], self.VALUE_CLOCK))
        r_e = self._assess([vev], [vnode], weak_before=0, weak_after=1,
                           clock=self.VALUE_CLOCK)
        self.assertTrue(list(r_e), "essence 必須 FAIL")
        self.assertEqual(list(r_e.ledger_value_dormancies), [])

    def test_t5f_recorded_essence_is_never_deducted(self):
        """T5 補充：即使台帳明記 essence，允許清單仍拒絕（fail-closed）。"""
        eid = "SYNTH-ESSENCE-0001"
        created, clock = "2030-02-01T08:00:00+00:00", "2030-03-12T02:00:00+00:00"
        custom = ({"date": "2030-03-01", "not_before": "2030-03-09T02:00:00+00:00",
                   "nodes": frozenset({eid}), "types": {eid: "essence"},
                   "bounds": {eid: "2030-03-08T08:00:00+00:00"}},)
        self.assertIn(eid, CLI.approved_retirement_ids(cohorts=custom))
        src = self._node(eid, "essence", created)
        ev = self._dorm(eid, "essence", created, clock)
        self.assertFalse(CLI._is_ledger_value_dormancy(
            ev, custom, [src], [], clock), "essence 即使入帳亦不得扣除")
        result = CLI.assess(
            new_events=[ev], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=1, graph_nodes=399,
            expected_retirement=CLI.approved_retirement_ids(cohorts=custom),
            elevation_nodes=[src], elevation_edges=[],
            source_lifecycle_nodes=[src], evaluation_time=clock,
            cohorts=custom)
        self.assertTrue(list(result), "essence 入帳仍須 FAIL")
        self.assertEqual(list(result.ledger_value_dormancies), [])

    def test_t6_recorded_value_still_deducted(self):
        """T6：台帳 value（未列 types，預設 value）滿 30 天 ⇒ 照舊全綠。"""
        nid, created, clock = (self.VALUE_NID, self.VALUE_CREATED,
                               self.VALUE_CLOCK)
        src = self._node(nid, "value", created, content="合成價值甲")
        ev = self._dorm(nid, "value", created, clock)
        self.assertTrue(CLI._is_ledger_value_dormancy(
            ev, None, [src], [], clock), "台帳 value 滿 30 天必須直接判定 True")
        result = self._assess([ev], [src], clock=clock)
        self.assertEqual(list(result), [], "台帳 value 休眠不得報任何失敗項：%s" % list(result))
        self.assertEqual(list(result.ledger_value_dormancies), [nid])
        self.assertEqual(
            CLI.ledger_dormancy_projection_items([nid], [src], [src]),
            {"agent_synth": ["- [value] 合成價值甲"]})
        header, stay = "本期浮現\n", "- [value] 留下的價值\n"
        before = header + stay + "- [value] 我隐约觉得「合成價值甲」\n"
        after = header + stay
        self.assertEqual(CLI._ledger_dormancy_weak_credit([nid], [src]), 1)
        self.assertTrue(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            {"before_weak": 1, "after_weak": 0}, 0, ["- [value] 合成價值甲"],
            before, after), "value 休眠 carve-out 必須放行")


class TestDormancyProjectionCarveout(unittest.TestCase):
    """守衛：EVAL-CLI-DORMANCY-PROJECTION-CARVEOUT —— 台帳核准休眠退出投影的精確 carve-out。

    背景（本槽實測）：台帳核准 value 的 `weakening → dormant` 會讓該節點
    **退出投影**（dormant 不投影）⇒ 該 agent 的投影正文少一整項、弱化字首
    淨減少 1；舊判準只認「去裝飾後逐位元相同」⇒ 10 個 agent 假紅。
    新判準 `prompt_diff_is_expected_with_dormancy_carveout` 只放行同時滿足
    「刪除恰等於 canonical、弱化增量恰等於 hit-K、無新增、無 superseded」
    的差異；任一不合 ⇒ 仍然是破線（fail-closed）。
    """

    _HEADER = "本期浮現\n"
    _STAY = "- [value] 留下的信念"
    _GONE_TEXT = "休眠退出的信念"
    _WEAK_GONE = "- [value] 我隐约觉得「休眠退出的信念」"
    _CANONICAL_GONE = "- [value] 休眠退出的信念"

    def _blocks(self):
        before = "%s%s\n%s\n" % (self._HEADER, self._STAY, self._WEAK_GONE)
        after = "%s%s\n" % (self._HEADER, self._STAY)
        return before, after

    def test_exact_carveout_passes(self):
        """整項刪除 == canonical 且弱化增量 == hit-K ⇒ 放行（真 carve-out）。"""
        before, after = self._blocks()
        diff = {"before_weak": 1, "after_weak": 0}
        self.assertTrue(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            diff, 0, [self._CANONICAL_GONE], before, after),
            "刪除恰等於 canonical、增量 -1 == 0-1，必須放行")

    def test_weak_delta_mismatch_is_break(self):
        """弱化增量對不上 hit-K ⇒ 仍然是破線（數字有一點不對就擋）。"""
        before, after = self._blocks()
        diff = {"before_weak": 1, "after_weak": 1}
        self.assertFalse(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            diff, 0, [self._CANONICAL_GONE], before, after),
            "增量 0 != 0-1，必須是破線")

    def test_added_entry_is_break(self):
        """after 多出非台帳條目 ⇒ 破線（台帳外差異永不豁免）。"""
        before, after = self._blocks()
        after = after + "- [value] 台帳外的東西\n"
        diff = {"before_weak": 1, "after_weak": 0}
        self.assertFalse(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            diff, 0, [self._CANONICAL_GONE], before, after),
            "有新增條目，必須是破線")

    def test_extra_deletion_is_break(self):
        """多刪了 canonical 之外的條目 ⇒ 破線（只能少恰好那幾項）。"""
        before, after = self._blocks()
        after = "%s\n" % self._HEADER.rstrip("\n")
        diff = {"before_weak": 1, "after_weak": 0}
        self.assertFalse(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            diff, 0, [self._CANONICAL_GONE], before, after),
            "刪除超出 canonical，必須是破線")

    def test_superseded_never_exempt(self):
        """同 agent 有 superseded ⇒ 永不豁免（即使條目恰好吻合）。"""
        before, after = self._blocks()
        diff = {"before_weak": 1, "after_weak": 0}
        self.assertFalse(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            diff, 0, [self._CANONICAL_GONE], before, after,
            has_superseded=True),
            "superseded 永不豁免，必須是破線")

    def test_zero_dormancy_degenerates_to_legacy(self):
        """K == 0 時退化為舊語意：僅弱化裝飾差異且增量 == hit ⇒ 放行；
        增量不合 ⇒ 仍然是破線（雙向）。"""
        before = "%s- [value] 某信念\n" % self._HEADER
        after = "%s- [value] 我隐约觉得「某信念」\n" % self._HEADER
        diff = {"before_weak": 0, "after_weak": 1}
        self.assertTrue(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            diff, 1, [], before, after),
            "K==0 且僅弱化裝飾差異，必須放行（舊語意）")
        bad_diff = {"before_weak": 0, "after_weak": 0}
        self.assertFalse(CLI.prompt_diff_is_expected_with_dormancy_carveout(
            bad_diff, 1, [], before, after),
            "增量對不上 hit，必須是破線")

    def test_canonical_items_grouped_by_agent(self):
        """`ledger_dormancy_projection_items` 按 agent 分組回傳 canonical；
        兩處都查無的節點不列入（fail-closed，呼叫端比對必不合）。"""
        overlay = [{"node_id": "a" * 32, "node_type": "value",
                    "agent_id": "agent_x", "content": "  休眠內容A\n第二行  ",
                    "lifecycle_state": "weakening"},
                   {"node_id": "b" * 32, "node_type": "value",
                    "agent_id": "agent_y", "content": "休眠內容B",
                    "lifecycle_state": "weakening"}]
        got = CLI.ledger_dormancy_projection_items(
            ["a" * 32, "b" * 32, "c" * 32], overlay, [])
        self.assertEqual(got["agent_x"], ["- [value] 休眠內容A\n第二行"],
                         "content 取 strip 後形態、內部換行保留")
        self.assertEqual(got["agent_y"], ["- [value] 休眠內容B"])
        self.assertNotIn("c" * 32, str(got), "查無節點不得列入")

    def test_weak_credit_counts_only_weakening_before(self):
        """K 只計休眠前為 weakening 者（逐筆複核來源 overlay）。"""
        overlay = [{"node_id": "a" * 32, "lifecycle_state": "weakening"},
                   {"node_id": "b" * 32, "lifecycle_state": "active"}]
        self.assertEqual(
            CLI._ledger_dormancy_weak_credit(["a" * 32, "b" * 32], overlay), 1,
            "只有休眠前 weakening 的才帶走一個字首")
        self.assertEqual(CLI._ledger_dormancy_weak_credit([], overlay), 0)

    def test_assess_weak_allowance_subtracts_credit(self):
        """`assess` 的弱化允許增量 ＝ expected＋pending−K（雙向）。"""
        ok_result = CLI.assess(
            new_events=[], prompt_diffs=[], key_node="KEY",
            weak_before=5, weak_after=4, graph_nodes=10,
            ledger_dormancy_weak_credit=1)
        self.assertEqual(list(ok_result), [],
                         "增量 -1 == 0+0-1，不得報失敗項：%s" % list(ok_result))
        bad_result = CLI.assess(
            new_events=[], prompt_diffs=[], key_node="KEY",
            weak_before=5, weak_after=5, graph_nodes=10,
            ledger_dormancy_weak_credit=1)
        self.assertTrue(any("弱化包裝" in f for f in bad_result),
                        "增量 0 != 0+0-1，必須報弱化包裝：%s" % list(bad_result))


class TestEvaluationClockConsistency(unittest.TestCase):
    """**時序一致性**（2026-10-25 主大腦修正 B）：推導集合必須只含
    「在評估時刻**已經存在**」的節點。

    理由（實測，非推測）：用「過去的槽時刻」評估「已成長的圖」時，圖裡晚於
    該時刻的新節點會被算進推導集合 ⇒ 逐 cohort 自我否決（「推導 ⊆ 核准」）
    因**圖的成長**而破裂 ⇒ 對**尚未發生的槽**假紅。2026-10-25 晨槽實測：
    48 顆建立於 `2026-10-25T12:00Z` 的 value 節點晚於評估時鐘 `02:00Z`
    ⇒ 自我否決誤判 ⇒ `VERDICT: FAIL` / exit 1（四條件、四條件推導、自我否決
    本身**都沒有**被放寬）。

    ⚠️ 時序過濾只作用於**推導集合**（規則的自我描述）；
    **不是** expected 的資格來源（那仍是台帳核准清單）。
    """

    CLOSED_COHORT = SYN.SYNTHETIC_CLOSED_DATE   # 建立日已過 ⇒ 成員集合不再變動 ⇒ 穩定不變量

    def _cohort(self, date=None):
        date = date or self.CLOSED_COHORT
        for c in SYN.SYNTHETIC_COHORTS:
            if c["date"] == date:
                return c
        raise AssertionError("台帳沒有 cohort %s" % date)

    def _prod_jsonl(self, name):
        path = pathlib.Path(PROD_DIR) / name
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
        return out

    def test_nodes_created_after_the_clock_are_not_derived(self):
        wid = "a" * 32
        nodes = [_value_node(wid, "2030-01-09T12:00:06+00:00")]
        derived = CLI.expected_retirement_sets_by_cohort(
            nodes, [], cohorts=[self._cohort()], not_after="2030-01-09T12:00:00+00:00")
        self.assertNotIn(wid, derived[self.CLOSED_COHORT],
                         "晚於評估時鐘建立的節點不得進入推導集合（時序一致性）")

    def test_nodes_created_at_or_before_the_clock_are_derived(self):
        wid = "b" * 32
        nodes = [_value_node(wid, "2030-01-09T11:59:59+00:00")]
        derived = CLI.expected_retirement_sets_by_cohort(
            nodes, [], cohorts=[self._cohort()], not_after="2030-01-09T12:00:00+00:00")
        self.assertIn(wid, derived[self.CLOSED_COHORT])

    def test_no_clock_means_no_filter(self):
        wid = "c" * 32
        nodes = [_value_node(wid, "2030-01-09T12:00:06+00:00")]
        derived = CLI.expected_retirement_sets_by_cohort(
            nodes, [], cohorts=[self._cohort()])
        self.assertIn(wid, derived[self.CLOSED_COHORT],
                      "未給時鐘時不得過濾（舊 API 相容）")

    def test_clock_comparison_is_fail_closed(self):
        """時鐘比較本身必須 fail-closed：不可解析／無時區 ⇒ 一律視為「不晚於」。

        ⇒ 自我否決只可收緊不可放寬（時刻無法判定的節點必須留在推導集合裡）。"""
        clock = "2030-01-09T12:00:00+00:00"
        self.assertTrue(CLI._created_after("2030-01-09T12:00:06+00:00", clock),
                        "明確晚於時鐘者必須判為 True")
        self.assertFalse(CLI._created_after("2030-01-09T11:59:59+00:00", clock))
        self.assertFalse(CLI._created_after("not-a-timestamp", clock),
                         "時刻不可解析 ⇒ 保守視為不晚於")
        self.assertFalse(CLI._created_after("2030-01-09T12:00:00", clock),
                         "無時區的建立時刻不得被判為晚於時鐘")

    def test_closed_cohort_is_fully_reconciled_with_the_graph(self):
        """已封閉的 cohort：四條件推導集合必須是核准清單的**子集**，且差額**可解釋**。

        該 cohort 的建立日已過 ⇒ 不會再有成員加入 ⇒ 這是穩定不變量。
        （2026-10-25 的 48 顆是晨槽 08:00 EDT 新建的，台帳已於同日刷新。）

        🔴 判準（Owner 2026-10-29 裁定「等號斷言 → 子集 ＋ 差額可解釋」）：
        台帳對封閉 cohort **刻意只增不減**（保留曾被背書後又老化的成員）⇒
        ``approved ⊋ derived`` 是**合法**的生命週期代謝 ⇒ 物理等號斷言會把它
        誤判為假紅。
        ⇒ 改為**單向包含**（``derived ⊆ approved``；方向＝自我否決，規則**不得
        被放寬**）＋ **差額逐筆可解釋**（不可解釋 ⇒ 台帳與圖真實矛盾 ⇒ 報紅）。
        ⚠️ 這是**改判準、不是放寬判準**：等號的**嚴格方向**（推導不得超出核准）
        由 ① 與 ③ 兩條斷言守住；「合法代謝」與「真實矛盾」的**分界**由 ② 守住。
        """
        prod_nodes = self._prod_jsonl("elevation_nodes.jsonl")
        prod_edges = self._prod_jsonl("elevation_edges.jsonl")
        if not prod_nodes:
            self.skipTest("生產圖譜不可讀（CI 環境）")
        derived = CLI.expected_retirement_sets_by_cohort(
            prod_nodes, prod_edges, cohorts=[self._cohort()])[self.CLOSED_COHORT]
        approved = set(self._cohort()["nodes"])
        derived_set = set(derived)

        # ① 推導 ⊆ 核准（自我否決方向：規則**不得**被放寬）。
        self.assertTrue(derived_set.issubset(approved),
                        "cohort %s 的四條件推導集合必須是核准清單的**子集**"
                        "（自我否決方向：推導不得超出核准）" % self.CLOSED_COHORT)
        # ② 差額必須**逐筆可解釋**（台帳刻意只增不減的合法代謝 vs 真實矛盾）。
        #    判準的單一份實作在 CLI（CLI 與守衛共用同一份程式碼）。
        explanation = CLI.explain_approved_difference(
            self._cohort(), derived_set, prod_nodes, prod_edges)
        self.assertEqual(explanation["unexplained"], [],
                         "cohort %s 的核准清單多於推導集合的差額有**無法解釋**的成員：%s"
                         % (self.CLOSED_COHORT, explanation["unexplained"]))
        # ②b 反空轉：解釋結果必須**完整覆蓋**整個差額（不得有成員被漏算）。
        #     否則「unexplained == 空」會因為判準被掏空而**假綠**。
        difference = approved - derived_set
        accounted = ({nid for nid, _ in explanation["explained"]}
                     | {nid for nid, _ in explanation["unexplained"]})
        self.assertEqual(accounted, difference,
                         "cohort %s 的差額必須被**完整**解釋（漏算成員：%s）"
                         % (self.CLOSED_COHORT, sorted(difference - accounted)))
        self.assertEqual(set(explanation["difference"]), difference,
                         "差額清單本身必須與實測差額一致")
        # ③ 自我否決（既有斷言，保留）：推導不得超出核准。
        self.assertEqual(CLI.baseline_violation(
            {self.CLOSED_COHORT: derived_set},
            cohorts=[self._cohort()]), [],
            "已封閉 cohort 不得觸發自我否決（台帳與圖必須已對帳）")


if __name__ == "__main__":
    unittest.main()

# ═════════════════════════════════════════════════════════════════════════════
# Owner 2026-10-27 裁定「白名單型別中立化」＋人工審核入帳＋逐節點下界
#   （工單：logs/FEAT-LIFECYCLE-CLI-TYPE-NEUTRAL-WORK-ORDER.md）
# ═════════════════════════════════════════════════════════════════════════════
#
# 裁定的三個支點（守衛 T1～T11 逐條釘死）：
#   1. 判定層**不再硬寫** `node_type == "value"` ⇒ 改以「**台帳記載的型別**」為依歸。
#   2. belief／trait／essence **嚴禁自動入帳** ⇒ 未入帳者一律 **pending（待審）**，
#      由 Engineering Brain 與 Owner 人工審核核准後**補丁**入帳。
#   3. 逐節點下界（`bounds`）= 引擎自己的衰減門檻（last_support_ts + 7 天）
#      ⇒ 台帳不可能與引擎矛盾；**7 天門檻本身一字不改**。
#
#: 本票人工審核核准入帳的 4 顆 trait（cohort 2026-10-20）。
_TRAIT_IDS = SYN.SYNTHETIC_TRAIT_IDS
#: 本票補丁的 9 顆 value（cohort 2026-10-21；建立後**從未被背書**⇒ 真實退役槽早一槽）。
_BOUND_VALUE_IDS = SYN.SYNTHETIC_BOUND_VALUE_IDS


class TestTypeNeutralLedger(unittest.TestCase):
    """T1～T11：型別中立化 + 人工審核入帳 + 逐節點下界（Owner 2026-10-27 裁定）。"""

    # ── T1：台帳結構（types / bounds 的鍵值合法性）──────────────────────
    def test_t1_ledger_types_and_bounds_are_well_formed(self):
        """`types` 的鍵 ⊆ 同 cohort 的 `nodes`、值 ∈ 靈魂型；
        `bounds` 的鍵 ⊆ 同 cohort 的 `nodes`、值必須帶時區。"""
        for c in SYN.SYNTHETIC_COHORTS:
            nodes = set(c.get("nodes") or ())
            for nid, t in (c.get("types") or {}).items():
                self.assertIn(nid, nodes,
                              "types 的鍵必須是同 cohort 的節點：%s" % nid)
                self.assertIn(t, CLI.SOUL_TYPES, "未知的記載型別：%s" % t)
            for nid, b in (c.get("bounds") or {}).items():
                self.assertIn(nid, nodes,
                              "bounds 的鍵必須是同 cohort 的節點：%s" % nid)
                dt = datetime.fromisoformat(str(b))
                self.assertIsNotNone(dt.tzinfo, "逐節點下界必須帶時區：%s" % b)

    # ── T2：型別中立（記載為 trait 的節點，其 trait 弱化 ⇒ expected）────
    def test_t2_trait_recorded_in_ledger_is_expected(self):
        """台帳記載為 trait ⇒ trait 弱化是**預期代謝**，不得再被當破線。"""
        nid = _TRAIT_IDS[0]
        ev = {"node_id": nid, "node_type": "trait",
              "lifecycle_state": "weakening", "ts": "2030-01-12T02:00:28Z"}
        self.assertTrue(CLI.is_expected_metabolism(ev, {nid}, None),
                        "台帳記載為 trait 的節點，trait 弱化應為 expected")

    # ── T3：型別不符不得放行（fail-closed）──────────────────────────────
    def test_t3_type_mismatch_is_not_expected(self):
        """台帳記載 trait 的節點，若事件型別是 value ⇒ **不得**放行。"""
        nid = _TRAIT_IDS[0]
        ev = {"node_id": nid, "node_type": "value",
              "lifecycle_state": "weakening", "ts": "2030-01-12T02:00:28Z"}
        self.assertFalse(CLI.is_expected_metabolism(ev, {nid}, None),
                         "台帳記載 trait 的節點，value 事件不得被放行（fail-closed）")

    # ── T4：非 value 未入帳 ⇒ pending（**不是** breaks）──────────────────
    def test_t4_unapproved_non_value_is_pending_not_break(self):
        """belief／trait／essence 嚴禁自動入帳 ⇒ 未入帳者一律 pending（待審）。"""
        nid = "9" * 32
        created = "2030-01-05T02:00:10+00:00"
        nodes = [_value_node(nid, created, node_type="trait")]
        ev = {"node_id": nid, "node_type": "trait",
              "lifecycle_state": "weakening", "ts": "2030-01-12T02:00:28Z"}
        exp, pend, brk = CLI.classify_soul_retirements([ev], nodes, [])
        self.assertEqual([e["node_id"] for e in pend], [nid],
                         "未入帳的 trait 弱化必須是 pending（待審）")
        self.assertEqual(brk, [], "未入帳的 trait 弱化不得算破線：%s" % brk)
        self.assertEqual(exp, [], "未入帳的 trait 弱化不得算 expected：%s" % exp)

    # ── T5：value 的一票否決條款必須保留 ───────────────────────────────
    def test_t5_value_from_reviewed_date_stays_a_break(self):
        """value 弱化且其**建立日已在台帳內** ⇒ 仍是 **breaks**（不得被 pending 架空）。"""
        nid = "8" * 32
        created = "2030-01-03T02:00:10+00:00"      # 台帳涵蓋的建立日
        nodes = [_value_node(nid, created)]
        ev = {"node_id": nid, "node_type": "value",
              "lifecycle_state": "weakening", "ts": "2030-01-11T02:00:28Z"}
        exp, pend, brk = CLI.classify_soul_retirements([ev], nodes, [])
        self.assertEqual([e["node_id"] for e in brk], [nid],
                         "value 且建立日已在台帳內 ⇒ 必須是破線（一票否決條款）")
        self.assertEqual(pend, [], "value 的一票否決條款不得被 pending 架空")
        self.assertEqual(exp, [], "未入帳的 value 不得算 expected")

    # ── T6：非 value 不得被自動推導進核准集合 ──────────────────────────
    def test_t6_non_value_is_never_auto_derived(self):
        """四條件推導**只推導 value** ⇒ belief／trait／essence 只能人工入帳。"""
        trait_id = "7" * 32
        nodes = [_value_node(trait_id, SYN.SYNTHETIC_CREATED_02, node_type="trait"),
                 _value_node("6" * 32, SYN.SYNTHETIC_CREATED_02)]
        for date, found in CLI.expected_retirement_sets_by_cohort(nodes, []).items():
            self.assertNotIn(trait_id, found,
                             "四條件推導不得推導出非 value（%s）：%s" % (date, found))

    # ── T7：型別不得開小灶（trait 與 value 共用同一 cohort 級下界）──────
    def test_t7_no_type_specific_not_before(self):
        """型別**不得**影響下界：同一 cohort 內 trait 與 value 的下界走**同一條規則**。

        🔴 2026-10-27 主大腦修正：台帳下界改為「**引擎自己的衰減門檻**」
        （錨點＝支持邊的 max(valid_from_ts)／last_support_ts／created+grace，
        下界＝錨點＋7 天）⇒ trait 與 value 都用同一條規則 ⇒ 型別不開小灶。
        兩層驗證：
          ① **合成**：同 cohort 內一顆 trait 與一顆 value（同一 not_before）
             ⇒ 兩者的下界必須**完全相同**；
          ② **結構**：判準層的下界選擇**不得**引用 `node_type`
             （若引用，型別就會影響下界）。
        """
        nid_trait = "2" * 32
        nid_value = "1" * 32
        cohort = [{"date": "2030-01-05",
                   "not_before": "2030-01-13T02:00:00+00:00",
                   "nodes": frozenset({nid_trait, nid_value}),
                   "types": {nid_trait: "trait"}}]
        bounds = CLI.retirement_bounds(cohort)
        self.assertEqual(str(bounds.get(nid_trait)), str(bounds.get(nid_value)),
                         "同 cohort 內 trait 與 value 的下界必須相同（型別不得開小灶）")
        tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "retirement_bounds":
                used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                self.assertNotIn("node_type", used,
                                 "下界選擇不得依型別分支（retirement_bounds 不得引用 node_type）")

    # ── T8：pending 必須**大聲回報** ──────────────────────────────────
    def test_t8_pending_is_loudly_reported(self):
        """(a) 待審事件必須逐節點出現在 `pending_cohort_groups`；
        (b) CLI 的三態必須把 pending 映射到 **exit 3** 且報告含 `pending_cohorts`。"""
        nid = "5" * 32
        created = "2030-01-05T02:00:10+00:00"
        nodes = [_value_node(nid, created, node_type="trait")]
        ev = {"node_id": nid, "node_type": "trait",
              "lifecycle_state": "weakening", "ts": "2030-01-12T02:00:28Z"}
        _exp, pend, _brk = CLI.classify_soul_retirements([ev], nodes, [])
        groups = CLI.pending_cohort_groups(pend, nodes)
        self.assertTrue(any(nid in g["node_ids"] for g in groups),
                        "待審事件必須逐節點出現在 pending_cohort_groups：%s" % groups)
        src = CLI_PATH.read_text(encoding="utf-8")
        self.assertIn("pending_cohorts", src, "報告必須含 pending_cohorts（可稽核）")
        self.assertIn("PENDING_COHORT", src, "三態必須含 PENDING_COHORT")
        tree = ast.parse(src)
        main_fn = next(n for n in tree.body
                       if isinstance(n, ast.FunctionDef) and n.name == "main")
        seg = ast.get_source_segment(src, main_fn) or ""
        self.assertIn("elif pending_retirements:", seg,
                      "pending 必須獨立成態（exit 3），不得靜默算成 PASS 或破線")

    # ── T9：本票交付物守衛（4 顆 trait 入帳 ＋ 9 顆逐節點下界）───────────
    def test_t9_four_traits_and_nine_bounds_are_enrolled(self):
        """4 顆 trait 必須**逐節點**入帳且記載型別為 trait；9 顆 value 必須有逐節點下界。"""
        types = {}
        bounds = {}
        enrolled = set()
        for c in SYN.SYNTHETIC_COHORTS:
            enrolled |= set(c.get("nodes") or ())
            for nid, t in (c.get("types") or {}).items():
                types[nid] = t
            for nid, b in (c.get("bounds") or {}).items():
                bounds[nid] = b
        for nid in _TRAIT_IDS:
            self.assertIn(nid, enrolled,
                          "%s 必須在台帳的 nodes 內（＝已入帳）" % nid)
            self.assertEqual(types.get(nid), "trait",
                             "%s 必須已入帳且記載型別為 trait" % nid)
        for nid in _BOUND_VALUE_IDS:
            self.assertIn(nid, bounds, "%s 必須有逐節點下界" % nid)
        # 🔴 筆數**不釘死**（台帳的逐節點下界會隨引擎錨點演進而增補；
        #    釘死筆數只會製造無謂的紅燈）⇒ 改驗「每筆下界都合法且帶時區」。
        for nid, b in bounds.items():
            dt = datetime.fromisoformat(str(b))
            self.assertIsNotNone(dt.tzinfo, "逐節點下界必須帶時區：%s" % b)
            self.assertIn(nid, enrolled, "逐節點下界的鍵必須是已入帳的節點：%s" % nid)

    # ── T10：門檻凍結（判準層不得做「距今 N 天」型算術）────────────────
    def test_t10_judgment_layer_has_no_decay_arithmetic(self):
        """判準層只比對**宣告式時刻常數** ⇒ 不得出現 timedelta 算術。"""
        tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
        targets = ("is_expected_metabolism", "_is_pending_retirement",
                   "retirement_bounds", "approved_node_types",
                   "expected_retirement_sets_by_cohort")
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in targets:
                used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                self.assertNotIn("timedelta", used,
                                 "%s 不得做「距今 N 天」型算術（門檻凍結）" % node.name)

    # ── T11：逐節點下界必須生效，且**保留提前早衰的牙** ───────────────
    def test_t11_per_node_bound_is_honored_and_keeps_teeth(self):
        """(a) `retirement_bounds` 必須採用逐節點下界（優先於 cohort 級）；
        (b) 早於下界 1 秒的轉變**不得**放行（提前早衰仍會熔斷）。"""
        nid = "4" * 32
        cohort = [{"date": "2030-01-05",
                   "not_before": "2030-01-13T02:00:00+00:00",
                   "nodes": frozenset({nid}),
                   "bounds": {nid: "2030-01-12T02:00:10.000001+00:00"}}]
        bounds = CLI.retirement_bounds(cohort)
        self.assertEqual(str(bounds.get(nid)), "2030-01-12T02:00:10.000001+00:00",
                         "逐節點下界必須優先於 cohort 級 not_before")
        ev = {"node_id": nid, "node_type": "value",
              "lifecycle_state": "weakening", "ts": "2030-01-12T02:00:10.000000Z"}
        self.assertFalse(CLI.is_expected_metabolism(ev, {nid}, bounds),
                         "早於下界 1 秒 ⇒ 提前早衰 ⇒ 不得放行")
        ev2 = dict(ev, ts="2030-01-12T02:00:10.000001Z")
        self.assertTrue(CLI.is_expected_metabolism(ev2, {nid}, bounds),
                        "恰好等於下界 ⇒ 可放行")
    # ── T12：pending 的四條件同構（**無** support_propagation 祖先邊）────
    def test_t12_support_propagation_edge_blocks_pending(self):
        """有 support_propagation 祖先邊 ⇒ 形狀不符 ⇒ **不得**算 pending。

        🔴 這條守衛是補上來的**盲點**：2026-10-27 主大腦跑變異實驗時發現，
        「移除 pending 的 support 邊條件」**沒有任何守衛轉紅**（既有守衛只覆蓋
        推導路徑，沒覆蓋 pending 路徑）⇒ 該條件先前是無牙的。
        """
        nid = "3" * 32
        created = "2030-01-05T02:00:10+00:00"
        nodes = [_value_node(nid, created, node_type="trait")]
        edges = [{"node_id": nid, "trigger_type": "support_propagation"}]
        ev = {"node_id": nid, "node_type": "trait",
              "lifecycle_state": "weakening", "ts": "2030-01-12T02:00:28Z"}
        _exp, pend, brk = CLI.classify_soul_retirements([ev], nodes, edges)
        self.assertEqual(pend, [], "有 support_propagation 祖先邊 ⇒ 不得算 pending")
        self.assertEqual([e["node_id"] for e in brk], [nid],
                         "形狀不符 ⇒ 應為破線：%s" % brk)


# ── 有界豁免：已證明的 pattern 正常老化（Sol 根因裁決 bg_5779e1c2）─────
#
# 🔴 下列 18 ID／槽／快照 SHA **寫死於此**（不引用 CLI 的常數）⇒ 可反向釘死
#    `_PROVEN_PATTERN_DORMANCY_*` 常數本身有沒有被改動。
_PROVEN_IDS_18 = SYN.SYNTHETIC_PROVEN_IDS_18
_PROVEN_SLOT = SYN.SYNTHETIC_PROVEN_SLOT
_PROVEN_SNAPSHOT_SHA = dict(SYN.SYNTHETIC_PROVEN_SNAPSHOT_SHA)
#: 合成邊錨點：距核准槽 31 天（固定虛構時鐘）。
_PROVEN_ANCHOR = SYN.SYNTHETIC_PROVEN_ANCHOR


def _proven_overlay_node(nid, agent="agent_synth",
                         created=SYN.SYNTHETIC_PROVEN_ANCHOR,
                         state="weakening", ntype="pattern"):
    return {
        "node_id": nid,
        "node_type": ntype,
        "agent_id": agent,
        "created_ts": created,
        "last_support_ts": created,
        "lifecycle_state": state,
    }


def _proven_event(nid, agent="agent_synth", anchor=_PROVEN_ANCHOR,
                  ts=_PROVEN_SLOT, ntype="pattern", before="weakening",
                  after="dormant", state="dormant",
                  reason="no_new_support_evidence"):
    return {
        "node_id": nid,
        "node_type": ntype,
        "event": "lifecycle_transition",
        "lifecycle_state": state,
        "lifecycle_state_before": before,
        "lifecycle_state_after": after,
        "anchor_ts": anchor,
        "ts": ts,
        "reason": reason,
        "agent_id": agent,
    }


def _proven_full_set(**kw):
    """18 筆全合法：事件＋overlay 節點＋支持邊（錨點＝邊重算值）。"""
    agent = kw.get("agent", "agent_akane")
    anchor = kw.get("anchor", _PROVEN_ANCHOR)
    nodes = [_proven_overlay_node(nid, agent=agent) for nid in _PROVEN_IDS_18]
    edges = [{"node_id": nid, "valid_from_ts": anchor} for nid in _PROVEN_IDS_18]
    events = [_proven_event(nid, agent=agent, anchor=anchor)
              for nid in _PROVEN_IDS_18]
    return events, nodes, edges


def _proven_assess(events, nodes, edges, **kw):
    params = dict(new_events=events, prompt_diffs=[], key_node="KEY",
                  weak_before=0, weak_after=0, graph_nodes=399,
                  source_lifecycle_nodes=nodes, elevation_edges=edges,
                  evaluation_time=_PROVEN_SLOT,
                  snapshot_sha256=dict(_PROVEN_SNAPSHOT_SHA))
    params.update(kw)
    return CLI.assess(**params)


def _arb_ids(n, seed="rule2"):
    """與 18 筆樣本不相交的任意 32-hex id（避免前綴碰撞）。"""
    return ["cc%030x" % (int(hashlib.sha256(
        ("%s-%d" % (seed, i)).encode()).hexdigest(), 16) % (16 ** 30))
        for i in range(n)]


def _proven_set(ids, slot=_PROVEN_SLOT, agent="agent_synth",
                anchor=_PROVEN_ANCHOR):
    """任意 id／任意槽／任意筆數的合法 pattern dormant 全集構造器。"""
    nodes = [_proven_overlay_node(i, agent=agent, created=anchor)
             for i in ids]
    edges = [{"node_id": i, "valid_from_ts": anchor} for i in ids]
    events = [_proven_event(i, agent=agent, anchor=anchor, ts=slot)
              for i in ids]
    return events, nodes, edges


def _proven_assess_at(events, nodes, edges, slot, **kw):
    kw.setdefault("evaluation_time", slot)
    return _proven_assess(events, nodes, edges, **kw)


class TestProvenPatternDormancyRule2(unittest.TestCase):
    """RULE-2 逐筆證明的正測＋逐條件負測（缺一即 False／破線）。

    舊單槽／快照／18 筆全集閘門已被取代：任意 id、跨槽、不同合法筆數皆可
    豁免；快照只做證據指紋，不再是資格。
    """

    def test_proven_constants_are_nailed(self):
        """CLI 常數必須恆等於本檔寫死的 manifest 值（防常數被改）。"""
        self.assertEqual(CLI._PROVEN_PATTERN_DORMANCY_SLOT, _PROVEN_SLOT)
        self.assertEqual(set(CLI._PROVEN_PATTERN_DORMANCY_IDS), set(_PROVEN_IDS_18))
        self.assertEqual(dict(CLI._PROVEN_PATTERN_DORMANCY_SNAPSHOT_SHA256),
                         dict(_PROVEN_SNAPSHOT_SHA))

    def test_full_18_exactly_passes(self):
        """全 18 筆合法 ⇒ `fails == []` 且 proven 列出 18 ID。"""
        events, nodes, edges = _proven_full_set()
        result = _proven_assess(events, nodes, edges)
        self.assertEqual(list(result), [],
                         "全合法 18 筆必須零失敗：%s" % list(result))
        self.assertEqual(sorted(result.proven_pattern_dormancies),
                         sorted(_PROVEN_IDS_18))

    def test_single_valid_shape_is_exempt(self):
        """單筆合法形狀 ⇒ helper True **且** assess 直接豁免（無集合閘）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertTrue(
            CLI.is_proven_pattern_dormancy(
                ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertEqual(list(result), [],
                         "單筆合法必須零失敗：%s" % list(result))
        self.assertEqual(list(result.proven_pattern_dormancies), [nid])

    def test_arbitrary_ids_and_counts_pass(self):
        """任意 id／不同合法筆數（5 筆）⇒ 全部豁免。"""
        ids = _arb_ids(5)
        events, nodes, edges = _proven_set(ids)
        result = _proven_assess(events, nodes, edges)
        self.assertEqual(list(result), [],
                         "任意 5 筆合法必須零失敗：%s" % list(result))
        self.assertEqual(sorted(result.proven_pattern_dormancies),
                         sorted(ids))

    def test_cross_slot_proves(self):
        """換槽 ⇒ 照樣逐筆證明（槽窗跟著評估時鐘走）。"""
        slot2 = "2030-02-11T03:00:00+00:00"
        ids = _arb_ids(3, seed="slot11")
        events, nodes, edges = _proven_set(ids, slot=slot2)
        self.assertTrue(all(
            CLI.is_proven_pattern_dormancy(
                ev, nodes, edges, slot2, dict(_PROVEN_SNAPSHOT_SHA))
            for ev in events))
        result = _proven_assess_at(events, nodes, edges, slot2)
        self.assertEqual(list(result), [],
                         "跨槽合法必須零失敗：%s" % list(result))
        self.assertEqual(sorted(result.proven_pattern_dormancies),
                         sorted(ids))

    def test_grace_fallback_path_is_helper_true(self):
        """無有效邊 ⇒ 回退 `created + 既有 grace`；恰 30 天 ⇒ helper True。"""
        nid = _PROVEN_IDS_18[1]
        created = "2030-01-06T03:00:00+00:00"
        anchor = "2030-01-09T03:00:00+00:00"  # created + 3 天 grace
        ev = _proven_event(nid, anchor=anchor)
        nodes = [_proven_overlay_node(nid, created=created)]
        self.assertTrue(
            CLI.is_proven_pattern_dormancy(
                ev, nodes, [], _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)),
            "回退錨點恰 30 天 ⇒ 必須 True")

    def test_29_days_is_rejected(self):
        """29 天（門檻下 1 天）⇒ False＋破線。"""
        nid = _PROVEN_IDS_18[0]
        anchor = "2030-01-10T03:00:01+00:00"  # 距槽不足 30 天（29.999 天）
        ev = _proven_event(nid, anchor=anchor)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": anchor}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))

    def test_missing_source_nodes_is_rejected(self):
        """缺 before 節點（舊呼叫形狀）⇒ False＋破線。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, None, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = CLI.assess(
            new_events=[ev], prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399)
        self.assertTrue(any("dormant" in f for f in result), list(result))

    def test_active_source_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        nodes = [_proven_overlay_node(nid, state="active")]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        self.assertTrue(any("dormant" in f
                            for f in _proven_assess([ev], nodes, edges)))

    def test_unknown_id_with_valid_shape_is_accepted(self):
        """id 不在舊 18 集內、但形狀合法 ⇒ 照樣豁免（取消固定全集閘）。"""
        ev = _proven_event("0" * 32)
        nodes = [_proven_overlay_node("0" * 32)]
        edges = [{"node_id": "0" * 32, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertTrue(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertEqual(list(result), [],
                         "合法形狀與 id 無關：%s" % list(result))

    def test_duplicate_overlay_id_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        nodes = [_proven_overlay_node(nid), _proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_wrong_event_type_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ntype="value")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))

    def test_wrong_overlay_type_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        nodes = [_proven_overlay_node(nid, ntype="value")]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_naive_event_ts_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ts="2030-02-09T03:00:00")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_bad_anchor_ts_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, anchor="not-a-time")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_event_clock_small_skew_is_accepted(self):
        """`event.ts` 比評估時鐘早 1 秒 ⇒ 仍在槽窗內 ⇒ 豁免。
        （晚於評估時鐘即未來事件 ⇒ 拒絕，見下測。）"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ts="2030-02-09T02:59:59+00:00")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertTrue(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertEqual(list(result), [],
                         "槽窗內時鐘偏移必須豁免：%s" % list(result))

    def test_event_ts_outside_slot_window_is_rejected(self):
        """`event.ts` 早於槽窗（評估時鐘前 25 小時）⇒ 拒絕＋破線。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ts="2030-01-23T02:00:00+00:00")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))

    def test_event_ts_in_future_is_rejected(self):
        """`event.ts` 晚於評估時鐘（未來事件）⇒ 拒絕。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ts="2030-02-09T04:00:00+00:00")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_event_ts_exactly_at_slot_window_edge_is_rejected(self):
        """`event.ts` 恰早於評估時鐘 1.0 天（窗邊界）⇒ 拒絕（`>=` 窗即出窗）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ts="2030-01-23T03:00:00+00:00")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))

    def test_event_ts_one_microsecond_inside_window_is_accepted(self):
        """窗內 1µs（差 1 天少 1µs）⇒ 仍在窗內 ⇒ 豁免（邊界對照組）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ts="2030-02-08T03:00:00.000001+00:00")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertTrue(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_event_ts_one_microsecond_in_future_is_rejected(self):
        """評估時鐘後 1µs（未來事件）⇒ 拒絕（fail-closed 對照組）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ts="2030-02-09T03:00:00.000001+00:00")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_age_one_microsecond_under_threshold_is_rejected(self):
        """年齡差門檻 1µs（錨點晚 1µs ⇒ age = 門檻 − 1µs）⇒ 拒絕＋破線。"""
        import soul_elevation.prior as _prior
        need = int(_prior.LIFECYCLE_T_DORMANT_DAYS)
        nid = _PROVEN_IDS_18[0]
        eval_dt = datetime.fromisoformat(_PROVEN_SLOT)
        anchor_dt = eval_dt - timedelta(days=need) + timedelta(microseconds=1)
        anchor = anchor_dt.isoformat()
        ev = _proven_event(nid, anchor=anchor)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": anchor}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))

    def test_age_exactly_at_threshold_is_accepted(self):
        """年齡恰等於門檻（`>=`）⇒ 豁免（上測的對照組；錨點經邊重算）。"""
        import soul_elevation.prior as _prior
        need = int(_prior.LIFECYCLE_T_DORMANT_DAYS)
        nid = _PROVEN_IDS_18[0]
        eval_dt = datetime.fromisoformat(_PROVEN_SLOT)
        anchor = (eval_dt - timedelta(days=need)).isoformat()
        ev = _proven_event(nid, anchor=anchor)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": anchor}]
        self.assertTrue(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_duplicate_event_in_same_batch_is_rejected(self):
        """同批同 id 出現 2 次 ⇒ 同批重複 ⇒ 兩筆皆拒絕（皆計 bad_target）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA),
            sibling_count=2))
        result = _proven_assess([ev, dict(ev)], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))
        self.assertEqual(list(result.proven_pattern_dormancies), [])

    def test_bad_event_kind_is_rejected(self):
        """`event` 欄位非 lifecycle_transition ⇒ 拒絕。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        ev["event"] = "other_kind"
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_missing_node_id_is_rejected(self):
        """空 node_id ⇒ 拒絕（fail-closed）。"""
        ev = _proven_event("")
        nodes = [_proven_overlay_node(_PROVEN_IDS_18[0])]
        edges = [{"node_id": _PROVEN_IDS_18[0],
                  "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_bad_source_created_ts_is_rejected(self):
        """來源節點 created_ts 壞值 ⇒ grace 回退無從計算 ⇒ 拒絕。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, anchor="2030-01-09T03:00:00+00:00")
        nodes = [_proven_overlay_node(nid, created="not-a-time")]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, [], _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_proven_exemption_reason_strings_are_stable(self):
        """拒絕原因字串穩定：逐條件拒絕回傳預期的 reason（證據鏈可反證）。"""
        nid = _PROVEN_IDS_18[0]
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        cases = [
            (dict(_proven_event(nid, ntype="value")), "soul_type_never_exempt"),
            (dict(_proven_event(nid, after="superseded",
                                state="superseded")),
             "superseded_never_exempt"),
            (dict(_proven_event(nid, reason="other_reason")), "bad_reason"),
            (dict(_proven_event(nid, before="active")), "bad_before_state"),
        ]
        for ev, want in cases:
            _ok, reason, _detail = CLI._prove_pattern_dormancy(
                ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA))
            self.assertFalse(_ok, "必須拒絕：%s" % want)
            self.assertEqual(reason, want, "reason 必須穩定：%s" % want)

    def test_proven_with_weak_delta_mismatch_still_fails(self):
        """豁免只免 bad_target：弱化增量對不上 ⇒ 仍報 ④（污染路徑不動）。"""
        events, nodes, edges = _proven_full_set()
        result = _proven_assess(events, nodes, edges,
                                weak_before=0, weak_after=1)
        self.assertTrue(any("弱化包裝" in f for f in result), list(result))
        self.assertEqual(sorted(result.proven_pattern_dormancies),
                         sorted(_PROVEN_IDS_18))

    def test_bad_evaluation_time_is_rejected(self):
        """評估時鐘缺失／naive ⇒ 拒絕（fail-closed）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, None, dict(_PROVEN_SNAPSHOT_SHA)))
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, "2030-02-09T03:00:00",
            dict(_PROVEN_SNAPSHOT_SHA)))

    def test_forged_anchor_is_rejected(self):
        """有新支持邊而沿用舊錨點 ⇒ 重算不等 ⇒ False（不用自報錨點當證據）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, anchor=_PROVEN_ANCHOR)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": "2030-01-04T02:00:00+00:00"}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_wrong_reason_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, reason="other_reason")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_agent_mismatch_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, agent="agent_synth")
        nodes = [_proven_overlay_node(nid, agent="agent_miku")]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_empty_agent_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, agent="")
        nodes = [_proven_overlay_node(nid, agent="")]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_before_active_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, before="active")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_lifecycle_state_mismatch_is_rejected(self):
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, state="weakening")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))

    def test_cross_slot_shape_is_accepted(self):
        """換槽＋事件 ts 跟著換 ⇒ 照樣豁免（槽窗跟著評估時鐘走）。"""
        nid = _PROVEN_IDS_18[0]
        other = "2030-02-10T03:00:00+00:00"
        ev = _proven_event(nid, ts=other)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertTrue(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, other, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess_at([ev], nodes, edges, other)
        self.assertEqual(list(result), [],
                         "跨槽合法必須豁免：%s" % list(result))

    def test_snapshot_mismatch_is_recorded_not_gating(self):
        """換快照 ⇒ 只做證據指紋，不再是資格（仍豁免，但證據載明提供與否）。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid)
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        bad = dict(_PROVEN_SNAPSHOT_SHA)
        bad["elevation_nodes.jsonl"] = "0" * 64
        self.assertTrue(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, bad))
        result = _proven_assess([ev], nodes, edges, snapshot_sha256=bad)
        self.assertEqual(list(result), [],
                         "快照不符不得再擋豁免：%s" % list(result))

    def test_partial_set_each_proven_individually(self):
        """RULE-2：缺 1 筆（17/18）⇒ 剩餘 17 筆各自逐筆證明 ⇒ 零失敗。

        舊單槽全集閘（缺一即全報）已被取代；部分合法不再連坐。
        """
        events, nodes, edges = _proven_full_set()
        result = _proven_assess(events[:-1], nodes, edges)
        self.assertEqual(list(result), [],
                         "17 筆各自合法必須零失敗：%s" % list(result))
        self.assertEqual(sorted(result.proven_pattern_dormancies),
                         sorted(_PROVEN_IDS_18[:-1]))

    def test_extra_valid_event_also_proven(self):
        """RULE-2：多 1 筆合法形狀的第 19 筆 ⇒ 19 筆全豁免（無全集上限）。"""
        events, nodes, edges = _proven_full_set()
        stray = _proven_event("f" * 32)
        nodes = list(nodes) + [_proven_overlay_node("f" * 32)]
        edges = list(edges) + [{"node_id": "f" * 32,
                                "valid_from_ts": _PROVEN_ANCHOR}]
        result = _proven_assess(events + [stray], nodes, edges)
        self.assertEqual(list(result), [],
                         "第 19 筆合法形狀亦須豁免：%s" % list(result))
        self.assertEqual(len(result.proven_pattern_dormancies), 19)

    def test_extra_invalid_event_still_fails_while_rest_exempt(self):
        """RULE-2：18 筆合法＋1 筆靈魂型 ⇒ 僅第 19 筆破線，其餘仍豁免。"""
        events, nodes, edges = _proven_full_set()
        bad = _proven_event("e" * 32, ntype="value")
        nodes = list(nodes) + [_proven_overlay_node("e" * 32, ntype="value")]
        edges = list(edges) + [{"node_id": "e" * 32,
                                "valid_from_ts": _PROVEN_ANCHOR}]
        result = _proven_assess(events + [bad], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))
        self.assertEqual(sorted(result.proven_pattern_dormancies),
                         sorted(_PROVEN_IDS_18))

    def test_superseded_is_never_exempt(self):
        """pattern superseded（其餘形狀合法）⇒ 仍是破線。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, after="superseded", state="superseded")
        nodes = [_proven_overlay_node(nid)]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertTrue(any("superseded" in f for f in result), list(result))

    def test_soul_type_dormant_is_never_exempt(self):
        """value dormant（其餘形狀合法）⇒ 仍是破線。"""
        nid = _PROVEN_IDS_18[0]
        ev = _proven_event(nid, ntype="value")
        nodes = [_proven_overlay_node(nid, ntype="value")]
        edges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        self.assertFalse(CLI.is_proven_pattern_dormancy(
            ev, nodes, edges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA)))
        result = _proven_assess([ev], nodes, edges)
        self.assertTrue(any("dormant" in f for f in result), list(result))

    def test_proven_hit_on_key_node_still_fails(self):
        """豁免只免 bad_target：命中關鍵反例仍報 ③。"""
        events, nodes, edges = _proven_full_set()
        result = _proven_assess(events, nodes, edges,
                                key_node=_PROVEN_IDS_18[0])
        self.assertTrue(any("關鍵反例" in f for f in result), list(result))
        self.assertEqual(sorted(result.proven_pattern_dormancies),
                         sorted(_PROVEN_IDS_18))

    def test_proven_with_prompt_change_still_fails(self):
        """豁免只免 bad_target：Prompt 正文改變仍報 ④。"""
        events, nodes, edges = _proven_full_set()
        diff = {"agent": "agent_akane", "error": "boom"}
        result = _proven_assess(events, nodes, edges, prompt_diffs=[diff])
        self.assertTrue(any("Prompt" in f for f in result), list(result))


class TestProvenExemptionGuards(unittest.TestCase):
    """RULE-2 豁免的結構守衛：唯一證明路徑、無跳過、作用域封閉。"""

    def _fn(self, name):
        src = CLI_PATH.read_text(encoding="utf-8")
        tree = ast.parse(src)
        found = [n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == name]
        self.assertEqual(len(found), 1, "%s 必須恰有一處定義" % name)
        return src, tree, found[0]

    def test_prover_and_wrapper_shapes(self):
        """`_prove_pattern_dormancy`（三元組）＋布林外殼各恰一處定義。"""
        self._fn("_prove_pattern_dormancy")
        self._fn("is_proven_pattern_dormancy")

    def test_prover_call_sites_are_unique_and_inside_assess(self):
        """全檔 `_prove_pattern_dormancy` 調用恰兩處：assess 內＋布林外殼內；
        classify／main 不得出現（豁免只作用於 assess 的 bad_target 計數）。"""
        src, tree, _ = self._fn("_prove_pattern_dormancy")
        refs = [n for n in ast.walk(tree)
                if isinstance(n, ast.Name)
                and n.id == "_prove_pattern_dormancy"]
        # 1 處 def 本身不計（FunctionDef.name 非 Name 節點）⇒ 應恰為 2 處調用
        self.assertEqual(len(refs), 2, "證明器必須恰有兩處調用：%s" % len(refs))
        for fname in ("classify_soul_retirements", "main"):
            fn = next(n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef) and n.name == fname)
            inner = {x.id for x in ast.walk(fn)
                     if isinstance(x, ast.Name)}
            self.assertNotIn("_prove_pattern_dormancy", inner,
                             "證明器不得在 %s 內出現" % fname)
            self.assertNotIn("is_proven_pattern_dormancy", inner,
                             "布林外殼不得在 %s 內出現" % fname)
        assess_fn = next(n for n in ast.walk(tree)
                         if isinstance(n, ast.FunctionDef) and n.name == "assess")
        inner = [x for x in ast.walk(assess_fn)
                 if isinstance(x, ast.Name)
                 and x.id == "_prove_pattern_dormancy"]
        self.assertEqual(len(inner), 1, "assess 內必須恰有一處證明調用")
        wrapper = next(n for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef)
                       and n.name == "is_proven_pattern_dormancy")
        w_inner = [x for x in ast.walk(wrapper)
                   if isinstance(x, ast.Name)
                   and x.id == "_prove_pattern_dormancy"]
        self.assertEqual(len(w_inner), 1, "布林外殼必須調用證明器（不得自備邏輯）")
        assess_inner = {x.id for x in ast.walk(assess_fn)
                        if isinstance(x, ast.Name)}
        self.assertNotIn("is_proven_pattern_dormancy", assess_inner,
                         "assess 必須直調證明器（含 sibling_count／證據鏈），"
                         "不得走布林外殼")

    def test_proven_path_has_no_soul_bypass_continue(self):
        """`assess` 內的 `continue` 只屬於兩處：預期代謝分支，或候選預篩
        （非 dict／非 dormant-superseded 的逐筆預檢）；豁免判定後不得用
        `continue` 跳過 key 檢查（key 迴圈與證明迴圈分離即為證）。"""
        src, tree, _ = self._fn("_prove_pattern_dormancy")

        class _Parent(ast.NodeVisitor):
            def __init__(self):
                self.parent = {}

            def generic_visit(self, node):
                for child in ast.iter_child_nodes(node):
                    self.parent[child] = node
                    self.generic_visit(child)

        tracker = _Parent()
        tracker.visit(tree)
        assess_fn = next(n for n in ast.walk(tree)
                         if isinstance(n, ast.FunctionDef) and n.name == "assess")
        continues = [n for n in ast.walk(assess_fn)
                     if isinstance(n, ast.Continue)]
        self.assertTrue(continues, "assess 應含預期的既有 continue")
        for cont in continues:
            node = cont
            ok = False
            while node in tracker.parent:
                node = tracker.parent[node]
                if isinstance(node, ast.If):
                    seg = ast.get_source_segment(src, node.test) or ""
                    if ("is_expected_metabolism" in seg
                            or "lifecycle_state" in seg
                            or "isinstance" in seg):
                        ok = True
                        break
            self.assertTrue(
                ok, "assess 內的 continue 必須只屬於預期代謝或候選預篩 "
                    "(L%d)：豁免後不得跳過 key 檢查" % cont.lineno)


class TestProvenMutationBidirectional(unittest.TestCase):
    """TEMP 副本上的雙向變異＋守衛移除反向變異（repo 檔全程不寫入，以 SHA 對帳）。

    RULE-2 證明器回傳三元組 ⇒ 變異錨點改為 `_prove_pattern_dormancy` 函式段。
    """

    def _load_temp_copy(self, text):
        mod_name = "eval_cli_mutant_%s" % uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix="cli_mut_") as td:
            p = pathlib.Path(td) / "eval_lifecycle_cli.py"
            p.write_text(text, encoding="utf-8")
            spec = importlib.util.spec_from_file_location(mod_name, p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

    def test_mutations_cut_both_ways(self):
        """M1（證明器首道檢查恆 True）⇒ 缺證據裸 dormant 被放行
        （既有 `test_dormant_target_is_flagged` 會轉紅，有牙）；
        M2（證明器末端恆 False）⇒ 全合法 18 筆報 dormant（新正測會轉紅，有牙）；
        M3（移除靈魂型永不豁免檢查）⇒ value dormant 被放行
        （`test_soul_type_dormant_is_never_exempt` 會轉紅，有牙）．"""
        sha_before = hashlib.sha256(CLI_PATH.read_bytes()).hexdigest()
        text = CLI_PATH.read_text(encoding="utf-8")
        tree = ast.parse(text)
        prover = next(n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef)
                      and n.name == "_prove_pattern_dormancy")
        seg = ast.get_source_segment(text, prover)
        self.assertTrue(seg, "取不到證明器原始碼段")

        # M1：首道檢查改為無條件通過（函式頂即回 True ⇒ 任何事件皆豁免）。
        m1_src = ("    if not isinstance(event, dict):\n"
                  '        return False, "not_a_dict", {"node_id": None}')
        self.assertEqual(text.count(m1_src), 1, "M1 錨點必須唯一")
        m1 = text.replace(
            m1_src,
            ("    if True:  # MUTANT-M1\n"
             '        return True, "proven", {"node_id": None}'),
            1)
        mod1 = self._load_temp_copy(m1)
        bare = [{"node_id": "p1", "node_type": "pattern",
                 "lifecycle_state": "dormant"}]
        fails_m1 = mod1.assess(
            new_events=bare, prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399)
        self.assertEqual(list(fails_m1), [],
                         "M1 下裸 dormant 被放行 ⇒ 既有守衛會轉紅（有牙）")

        # M2：末端改為無條件拒絕。
        m2_src = '    return True, "proven", detail'
        self.assertEqual(seg.count(m2_src), 1,
                         "證明器末端 return True 必須唯一")
        m2 = text.replace(
            m2_src,
            '    return False, "mutant_always_reject", detail  # MUTANT-M2',
            1)
        mod2 = self._load_temp_copy(m2)
        events, nodes, edges = _proven_full_set()
        fails_m2 = mod2.assess(
            new_events=events, prompt_diffs=[], key_node="KEY",
            weak_before=0, weak_after=0, graph_nodes=399,
            source_lifecycle_nodes=nodes, elevation_edges=edges,
            evaluation_time=_PROVEN_SLOT,
            snapshot_sha256=dict(_PROVEN_SNAPSHOT_SHA))
        self.assertTrue(any("dormant" in f for f in fails_m2),
                         "M2 下全合法 18 筆仍報 dormant ⇒ 新正測會轉紅（有牙）")

        # M3：移除事件端 pattern 嚴格檢查（靈魂型永不豁免＋非 pattern 拒絕
        # 兩道）；value 事件配 pattern 來源即被放行 ⇒ 靈魂守衛測試會轉紅。
        m3_src = ('    if ntype in SOUL_TYPES:\n'
                  '        return False, "soul_type_never_exempt", detail\n'
                  '    if ntype != "pattern":\n'
                  '        return False, "event_not_pattern", detail')
        self.assertIn(m3_src, seg, "M3 錨點未命中")
        m3 = text.replace(
            m3_src,
            '    pass  # MUTANT-M3: pattern-strictness removed',
            1)
        mod3 = self._load_temp_copy(m3)
        nid = _PROVEN_IDS_18[0]
        sev = _proven_event(nid, ntype="value")
        snodes = [_proven_overlay_node(nid)]  # 來源仍為 pattern／weakening
        sedges = [{"node_id": nid, "valid_from_ts": _PROVEN_ANCHOR}]
        ok3, _reason3, _detail3 = mod3._prove_pattern_dormancy(
            sev, snodes, sedges, _PROVEN_SLOT, dict(_PROVEN_SNAPSHOT_SHA))
        self.assertTrue(ok3,
                        "M3 下 value dormant 被放行 ⇒ 靈魂守衛測試會轉紅（有牙）")

        sha_after = hashlib.sha256(CLI_PATH.read_bytes()).hexdigest()
        self.assertEqual(sha_before, sha_after,
                         "變異全程不得寫入 repo（前後 SHA 必須一致）")


class TestE635LedgerBoundary(unittest.TestCase):
    """e635 單節點台帳增補的邊界守衛（Sol 授權 bg_43614208／工單 e635）。

    🔴 全部走**合成台帳**（`SYN.SYNTHETIC_COHORTS`／`retirement_bounds()`），
    不自建 cohort ⇒ 台帳被改壞（刪 ID／改型別／改下界）會直接轉紅。
    形狀沿用 `TestTypeNeutralLedger`（`is_expected_metabolism` 純函式＋行內呼叫，
    無子行程、無網路、無伺服器）。
    """

    NID = SYN.SYNTHETIC_E635_NID
    BOUND = SYN.SYNTHETIC_E635_BOUND
    SLOT = SYN.SYNTHETIC_E635_SLOT

    def _expected_ids_and_types(self):
        ids = set()
        types = {}
        for c in SYN.SYNTHETIC_COHORTS:
            ids |= set(c.get("nodes") or ())
            for nid, t in (c.get("types") or {}).items():
                types[nid] = t
        return ids, types

    def _ev(self, **kw):
        ev = {"node_id": self.NID, "node_type": "belief",
              "lifecycle_state": "weakening", "ts": self.SLOT}
        ev.update(kw)
        return ev

    def test_e635_enrolled_exactly_as_authorized(self):
        """授權五欄精確一致：date／not_before／types／bounds／nodes 並集（無覆蓋）。"""
        hits = [c for c in SYN.SYNTHETIC_COHORTS
                if c.get("date") == "2030-01-16"
                and c.get("not_before") == "2030-01-24T02:00:00+00:00"]
        self.assertEqual(len(hits), 1, "2030-01-16 合成條目必須恰好一筆")
        c = hits[0]
        self.assertEqual(dict(c.get("types") or {}), {self.NID: "belief"},
                         "types 必須恰為單筆 belief（不得連帶其他型別）")
        self.assertEqual((c.get("bounds") or {}).get(self.NID), self.BOUND,
                         "逐節點下界必須精確等於授權值")
        self.assertIn(self.NID, set(c.get("nodes") or ()),
                      "nodes 必須以並集增補 N（不得以單元素集合覆蓋）")
        self.assertEqual(len(c.get("nodes") or ()), 112,
                         "原 111 筆＋N＝112（其餘不得連帶入帳）")
        self.assertEqual(len(c.get("bounds") or ()), 112,
                         "bounds 必須與 nodes 同步為 112 筆")

    def test_e635_positive_hit_at_approved_slot(self):
        """正向命中：N 在核准槽 ⇒ expected（走合成台帳推導的下界）。"""
        ids, types = self._expected_ids_and_types()
        self.assertIn(self.NID, ids, "N 必須在台帳核准清單內")
        self.assertTrue(
            CLI.is_expected_metabolism(self._ev(), ids, None, types),
            "N 在核准槽以 belief 弱化 ⇒ 必須命中 expected")

    def test_e635_one_microsecond_before_bound_is_rejected(self):
        """下界前一微秒拒絕：bounds[N]−1µs ⇒ 不得 expected（提前早衰熔斷）。"""
        ids, types = self._expected_ids_and_types()
        bound_dt = datetime.fromisoformat(self.BOUND)
        early = (bound_dt - timedelta(microseconds=1)).isoformat()
        self.assertFalse(
            CLI.is_expected_metabolism(self._ev(ts=early), ids, None, types),
            "早於下界 1µs ⇒ 不得放行（fail-closed）")
        self.assertTrue(
            CLI.is_expected_metabolism(self._ev(ts=self.BOUND), ids, None, types),
            "恰好等於下界 ⇒ 可放行（對照組）")

    def test_e635_wrong_type_is_rejected(self):
        """錯型別拒絕：台帳記載 belief，value 事件 ⇒ 不得命中。"""
        ids, types = self._expected_ids_and_types()
        self.assertFalse(
            CLI.is_expected_metabolism(self._ev(node_type="value"), ids, None, types),
            "型別不符 ⇒ 不得放行（fail-closed）")

    def test_e635_wrong_state_is_rejected(self):
        """錯狀態拒絕：只有 weakening 是預期代謝，dormant ⇒ 不得命中。"""
        ids, types = self._expected_ids_and_types()
        self.assertFalse(
            CLI.is_expected_metabolism(
                self._ev(lifecycle_state="dormant"), ids, None, types),
            "狀態非 weakening ⇒ 不得放行")

    def test_e635_unapproved_id_is_rejected(self):
        """非核准 ID 拒絕：不在台帳核准清單 ⇒ 不得命中。"""
        ids, types = self._expected_ids_and_types()
        ghost = "0" * 32
        self.assertNotIn(ghost, ids, "對照 ID 必須確實不在台帳內")
        self.assertFalse(
            CLI.is_expected_metabolism(self._ev(node_id=ghost), ids, None, types),
            "非核准 ID ⇒ 不得放行（fail-closed）")

    def test_e635_membership_check_is_decisive(self):
        """成員檢查獨立有牙：即使下界映射含該 ID，非核准 ID 仍不得命中。

        🔴 背景：生產路徑（`not_before=None` 派生）下，「成員檢查」與
        「查無下界 fail-closed」互為掩護——單拆任一條都不可觀測。
        本測試把下界因素固定（顯式映射含 ghost），讓成員檢查成為唯一關卡
        ⇒ 移除成員檢查的變異（M5）必轉紅。
        """
        ids, types = self._expected_ids_and_types()
        ghost = "0" * 32
        self.assertNotIn(ghost, ids, "對照 ID 必須確實不在台帳內")
        bounds = dict(CLI.retirement_bounds())
        bounds[ghost] = self.SLOT  # 下界不再是阻擋因素
        ev = {"node_id": ghost, "node_type": "value",  # 未記載 ⇒ 預設 value
              "lifecycle_state": "weakening", "ts": self.SLOT}
        self.assertFalse(
            CLI.is_expected_metabolism(ev, ids, bounds, types),
            "非核准 ID 即使有下界 ⇒ 仍不得放行（成員檢查獨立把關）")


class Test1105LedgerBoundary(unittest.TestCase):
    """2030-01-22 cohort 入帳的邊界守衛（合成 93 ID：89 value＋4 belief）。

    🔴 全部走**合成台帳**（`SYN.SYNTHETIC_COHORTS`／`retirement_bounds()`），
    不自建 cohort ⇒ 台帳被改壞（漏 ID／錯型別／改下界）會直接轉紅。
    形狀沿用 `TestE635LedgerBoundary`（`is_expected_metabolism` 純函式＋行內呼叫，
    無子行程、無網路、無伺服器）。
    """

    VALUE_NID = SYN.SYNTHETIC_1105_VALUE_NID
    VALUE_BOUND = SYN.SYNTHETIC_1105_VALUE_BOUND
    BELIEF_NID = SYN.SYNTHETIC_1105_BELIEF_NID
    BELIEF_BOUND = SYN.SYNTHETIC_1105_BELIEF_BOUND
    SLOT = SYN.SYNTHETIC_1105_SLOT

    BELIEF_TYPES = dict(SYN.SYNTHETIC_1105_BELIEF_TYPES)

    def _expected_ids_and_types(self):
        ids = set()
        types = {}
        for c in SYN.SYNTHETIC_COHORTS:
            ids |= set(c.get("nodes") or ())
            for nid, t in (c.get("types") or {}).items():
                types[nid] = t
        return ids, types

    def _ev(self, nid, node_type, **kw):
        ev = {"node_id": nid, "node_type": node_type,
              "lifecycle_state": "weakening", "ts": self.SLOT}
        ev.update(kw)
        return ev

    def test_1105_enrolled_exactly_as_authorized(self):
        """授權形狀精確一致：date／not_before／types／bounds／nodes（93 筆）。"""
        hits = [c for c in SYN.SYNTHETIC_COHORTS
                if c.get("date") == "2030-01-22"]
        self.assertEqual(len(hits), 1, "2030-01-22 合成條目必須恰好一筆")
        c = hits[0]
        self.assertEqual(c.get("not_before"), self.SLOT)
        self.assertEqual(dict(c.get("types") or {}), self.BELIEF_TYPES,
                         "types 必須恰為 4 筆 belief（不得多記、不得少記）")
        self.assertEqual(len(set(c.get("nodes") or ())), 93)
        self.assertEqual(set(c.get("bounds") or ()),
                         set(c.get("nodes") or ()),
                         "逐節點下界必須全覆蓋 93 節點")
        self.assertEqual((c.get("bounds") or {}).get(self.VALUE_NID),
                         self.VALUE_BOUND)
        self.assertEqual((c.get("bounds") or {}).get(self.BELIEF_NID),
                         self.BELIEF_BOUND)

    def test_1105_value_positive_hit_at_approved_slot(self):
        """正向命中（value）：N 在核准槽以 value 弱化 ⇒ expected（對照組綠）。"""
        ids, types = self._expected_ids_and_types()
        self.assertIn(self.VALUE_NID, ids)
        self.assertTrue(
            CLI.is_expected_metabolism(
                self._ev(self.VALUE_NID, "value"), ids, None, types),
            "value N 在核准槽弱化 ⇒ 必須命中 expected")

    def test_1105_belief_positive_hit_at_approved_slot(self):
        """正向命中（belief）：N 在核准槽以 belief 弱化 ⇒ expected（對照組綠）。"""
        ids, types = self._expected_ids_and_types()
        self.assertIn(self.BELIEF_NID, ids)
        self.assertTrue(
            CLI.is_expected_metabolism(
                self._ev(self.BELIEF_NID, "belief"), ids, None, types),
            "belief N 在核准槽弱化 ⇒ 必須命中 expected")

    def test_1105_dropped_id_is_rejected(self):
        """M-漏ID：核准清單少一筆 ⇒ 該筆弱化不得命中（有牙）。"""
        ids, types = self._expected_ids_and_types()
        pruned = set(ids) - {self.VALUE_NID}
        self.assertNotIn(self.VALUE_NID, pruned)
        self.assertFalse(
            CLI.is_expected_metabolism(
                self._ev(self.VALUE_NID, "value"), pruned, None, types),
            "漏 ID ⇒ 不得放行（fail-closed）")

    def test_1105_wrong_type_is_rejected(self):
        """M-錯型：台帳記載 belief，value 事件 ⇒ 不得命中；反之亦然。"""
        ids, types = self._expected_ids_and_types()
        self.assertFalse(
            CLI.is_expected_metabolism(
                self._ev(self.BELIEF_NID, "value"), ids, None, types),
            "belief 記為 value 事件 ⇒ 不得放行")
        self.assertFalse(
            CLI.is_expected_metabolism(
                self._ev(self.VALUE_NID, "belief"), ids, None, types),
            "value 記為 belief 事件 ⇒ 不得放行")

    def test_1105_one_microsecond_before_bound_is_rejected(self):
        """M-提前：bounds[N]−1µs ⇒ 不得 expected（提前早衰熔斷）。"""
        ids, types = self._expected_ids_and_types()
        bound_dt = datetime.fromisoformat(self.VALUE_BOUND)
        early = (bound_dt - timedelta(microseconds=1)).isoformat()
        self.assertFalse(
            CLI.is_expected_metabolism(
                self._ev(self.VALUE_NID, "value", ts=early),
                ids, None, types),
            "早於下界 1µs ⇒ 不得放行（fail-closed）")
        self.assertTrue(
            CLI.is_expected_metabolism(
                self._ev(self.VALUE_NID, "value", ts=self.VALUE_BOUND),
                ids, None, types),
            "恰好等於下界 ⇒ 可放行（對照組）")

    def test_1105_dormant_is_rejected(self):
        """M-dormant：只有 weakening 是預期代謝，dormant ⇒ 不得命中。"""
        ids, types = self._expected_ids_and_types()
        self.assertFalse(
            CLI.is_expected_metabolism(
                self._ev(self.VALUE_NID, "value", lifecycle_state="dormant"),
                ids, None, types),
            "狀態非 weakening ⇒ 不得放行")
        self.assertFalse(
            CLI.is_expected_metabolism(
                self._ev(self.BELIEF_NID, "belief",
                         lifecycle_state="dormant"),
                ids, None, types),
            "belief 以 dormant ⇒ 亦不得放行")


class TestPending1104EvidenceBinding(unittest.TestCase):
    """PENDING-1104 同源綁定：證據欄位的 AST＋功能＋雙向變異守衛。

    A 階段只加欄位、不動台帳；B 階段增長即 2030-01-19 cohort 的 90 ID
    （核准數 1302→1392，舊集合零刪除）。
    2030-01-22 cohort（93 ID：89 value＋4 belief）後，
    核准數 1392→1485，舊集合零刪除。
    2030-01-23 cohort（90 ID：89 value＋1 belief）後，
    核准數 1485→1575，舊集合零刪除。
    全部隔離沙盒／TEMP 副本；repo 檔全程不寫入。
    """

    # PENDING-1104 A 新增的 --json 證據鍵（少任一即破線）。
    REQUIRED_EVIDENCE_KEYS = (
        "source_snapshot_sha256",
        "sandbox_consumed_sha256",
        "sidecar_before_sha256",
        "sidecar_after_sha256",
        "sidecar_appended_jsonl",
        "sidecar_appended_sha256",
        "sidecar_appended_events",
        "sidecar_append_consistent",
        "cli_sha256",
        "adapter_info",
        "engine_info",
    )

    def _parse_cli_json(self, out):
        return json.loads(out[out.index("{"):out.rindex("}") + 1])

    def _load_temp_copy(self, text):
        mod_name = "eval_cli_mutant_%s" % uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix="cli_mut1104_") as td:
            p = pathlib.Path(td) / "eval_lifecycle_cli.py"
            p.write_text(text, encoding="utf-8")
            spec = importlib.util.spec_from_file_location(mod_name, p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

    def _run_mod(self, mod, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mod.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    # ── AST ──
    def test_evidence_keys_present_in_source_ast(self):
        """AST：新證據輔助函式與 result 鍵必須存在（刪任一即轉紅）。"""
        src = CLI_PATH.read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn_names = {n.name for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef)}
        self.assertIn("_sha256_file", fn_names)
        self.assertIn("_raw_jsonl_lines", fn_names)
        for key in self.REQUIRED_EVIDENCE_KEYS:
            self.assertIn('"%s"' % key, src, "缺少證據鍵：%s" % key)

    def test_ledger_count_now_2298_after_1120_cohort(self):
        """台帳凍結（2030-01-23 入帳＋後續 7 批純新增）：核准數 1575 → 2298。

        差值 723 = 2030-01-25(92)＋01-27(95)＋01-29(93)＋01-24(124)＋
        01-26(124)＋01-28(96)＋01-30(99)；新 7 批皆純 value（types 空）、
        逐節點下界全覆蓋、與舊集合及 01-23 cohort 零重疊。舊集合不變由
        夾具完整性保證（30 cohorts 全唯一、無重疊、總數 2298；合成候選
        不含生產資料）；舊斷言（c04／c05／c08 形狀、rest==1485、零重疊）
        保持強度，新 7 批只在下方獨立區塊斷言。
        """
        self.assertEqual(len(CLI.approved_retirement_ids()), 2298)
        self.assertEqual(SYN.SYNTHETIC_NOT_BEFORE_01,
                         "2030-01-09T02:00:00+00:00")
        cohorts04 = [c for c in SYN.SYNTHETIC_COHORTS
                     if c["date"] == "2030-01-19"]
        self.assertEqual(len(cohorts04), 1, "2030-01-19 合成 cohort 必須恰有一筆")
        c04 = cohorts04[0]
        self.assertEqual(c04["not_before"], "2030-01-27T03:00:00+00:00")
        self.assertEqual(len(set(c04["nodes"])), 90)
        self.assertEqual(c04["types"],
                         {SYN.SYNTHETIC_1104_BELIEF_NID: "belief"})
        self.assertEqual(set(c04["bounds"]), set(c04["nodes"]),
                         "逐節點下界必須全覆蓋 90 節點")
        cohorts = [c for c in SYN.SYNTHETIC_COHORTS
                   if c["date"] == "2030-01-22"]
        self.assertEqual(len(cohorts), 1, "2030-01-22 合成 cohort 必須恰有一筆")
        c = cohorts[0]
        self.assertEqual(c["not_before"], SYN.SYNTHETIC_1105_SLOT)
        self.assertEqual(len(set(c["nodes"])), 93)
        self.assertEqual(c["types"], dict(SYN.SYNTHETIC_1105_BELIEF_TYPES))
        self.assertEqual(set(c["bounds"]), set(c["nodes"]),
                         "逐節點下界必須全覆蓋 93 節點")
        cohorts08 = [c for c in SYN.SYNTHETIC_COHORTS
                     if c["date"] == "2030-01-23"]
        self.assertEqual(len(cohorts08), 1, "2030-01-23 合成 cohort 必須恰有一筆")
        c08 = cohorts08[0]
        self.assertEqual(c08["not_before"], "2030-01-31T22:00:00+00:00")
        self.assertEqual(len(set(c08["nodes"])), 90)
        self.assertEqual(c08["types"],
                         {SYN.SYNTHETIC_1108_BELIEF_NID: "belief"})
        self.assertEqual(set(c08["bounds"]), set(c08["nodes"]),
                         "逐節點下界必須全覆蓋 90 節點")
        rest = set()
        new_nodes = set()
        # 2030-01-23 之後入帳的 7 批純新增（差值 723 的來源；舊 rest 計算排除之）。
        new_dates = {"2030-01-25", "2030-01-27", "2030-01-29", "2030-01-24",
                     "2030-01-26", "2030-01-28", "2030-01-30"}
        for other in SYN.SYNTHETIC_COHORTS:
            if other["date"] != "2030-01-23":
                if other["date"] in new_dates:
                    new_nodes |= set(other["nodes"])
                else:
                    rest |= set(other["nodes"])
        self.assertEqual(len(rest), 1485, "舊集合必須原樣保留 1485 筆")
        self.assertEqual(set(c08["nodes"]) & rest, set(),
                         "新 90 ID 不得與舊集合重疊")
        # ── 7 批純新增獨立斷言（舊斷言一字未動）──
        self.assertEqual(len(new_nodes), 723, "7 批新 cohort 合計必須恰為 723 筆")
        self.assertEqual(new_nodes & rest, set(), "新 723 ID 不得與舊集合重疊")
        self.assertEqual(new_nodes & set(c08["nodes"]), set(),
                         "新 723 ID 不得與 01-23 cohort 重疊")
        expected_new = {"2030-01-25": ("2030-02-02T03:00:00+00:00", 92),
                        "2030-01-27": ("2030-02-04T03:00:00+00:00", 95),
                        "2030-01-29": ("2030-02-06T03:00:00+00:00", 93),
                        "2030-01-24": ("2030-02-01T03:00:00+00:00", 124),
                        "2030-01-26": ("2030-02-03T03:00:00+00:00", 124),
                        "2030-01-28": ("2030-02-05T03:00:00+00:00", 96),
                        "2030-01-30": ("2030-02-07T03:00:00+00:00", 99)}
        for date, (not_before, count) in expected_new.items():
            matched = [c for c in SYN.SYNTHETIC_COHORTS
                       if c["date"] == date]
            self.assertEqual(len(matched), 1, "%s cohort 必須恰有一筆" % date)
            cnew = matched[0]
            self.assertEqual(cnew["not_before"], not_before)
            self.assertEqual(len(set(cnew["nodes"])), count)
            self.assertEqual(cnew.get("types", {}), {},
                             "%s 必須純 value（types 缺席或空）" % date)
            self.assertEqual(set(cnew["bounds"]), set(cnew["nodes"]),
                             "逐節點下界必須全覆蓋 %s" % date)

    # ── 功能（合成圖譜，全隔離）──
    def test_synthetic_run_evidence_is_consistent(self):
        """合成圖譜 --json：消費指紋＝來源、同次追加自洽（誤拒合法證據即紅）。"""
        with tempfile.TemporaryDirectory(prefix="cli_ev1104_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            src_sha = {p.name: _sha(p) for p in src.iterdir()}
            rc, out, err = _run_cli("--source-dir", str(src), "--json")
            self.assertEqual(rc, 0, out[-500:] + err[-500:])
            data = self._parse_cli_json(out)
            for key in self.REQUIRED_EVIDENCE_KEYS:
                self.assertIn(key, data, "缺少證據鍵：%s" % key)
            # 來源五檔指紋齊全
            self.assertEqual(set(data["source_snapshot_sha256"]),
                             {"elevation_nodes.jsonl", "elevation_edges.jsonl",
                              "elevation_lifecycle_events.jsonl",
                              "elevation_projection_trace.jsonl",
                              "elevation_trace.jsonl"})
            # 沙盒實際消費三檔＝來源位元組（複製前後一致；合成來源缺檔即跳過）
            for name in ("elevation_nodes.jsonl", "elevation_edges.jsonl",
                         "elevation_lifecycle_events.jsonl"):
                if name not in src_sha:
                    continue
                self.assertEqual(data["sandbox_consumed_sha256"][name],
                                 src_sha[name], "消費指紋漂移：%s" % name)
            # 同次追加：原始行解析後逐筆等於事件陣列（直接取，不重建）
            appended_raw = data["sidecar_appended_jsonl"]
            appended_ev = data["sidecar_appended_events"]
            self.assertEqual(len(appended_raw), len(appended_ev))
            self.assertEqual(len(appended_raw), data["transitions"])
            for ln, ev in zip(appended_raw, appended_ev):
                self.assertEqual(json.loads(ln), ev)
            self.assertTrue(data["sidecar_append_consistent"])
            # 追加 SHA 可重算
            expect_sha = hashlib.sha256(
                "\n".join(appended_raw).encode("utf-8")).hexdigest()
            self.assertEqual(data["sidecar_appended_sha256"], expect_sha)

    # ── 雙向變異（TEMP 副本；repo SHA 前後一致）──
    def test_mutation_dropped_event_is_flagged(self):
        """M-漏事件：追加少一行 ⇒ consistent 必須 False（有牙）；對照組 True。"""
        sha_before = hashlib.sha256(CLI_PATH.read_bytes()).hexdigest()
        text = CLI_PATH.read_text(encoding="utf-8")
        anchor = "sidecar_appended_raw = sidecar_after_raw[len(sidecar_before_raw):]"
        self.assertEqual(text.count(anchor), 1, "M-漏事件錨點必須唯一")
        mutant = text.replace(
            anchor, anchor + "\n        sidecar_appended_raw = "
                             "sidecar_appended_raw[:-1]  # MUTANT-1104-LEAK",
            1)
        for mod, want, label in ((self._load_temp_copy(text), True, "對照"),
                                 (self._load_temp_copy(mutant), False, "變異")):
            with tempfile.TemporaryDirectory(prefix="cli_mutrun_") as td:
                src = _synthetic_graph(pathlib.Path(td))
                rc, out, err = self._run_mod(mod, "--source-dir", str(src),
                                             "--json")
                self.assertEqual(rc, 0, label + out[-500:] + err[-500:])
                data = self._parse_cli_json(out)
                self.assertEqual(data["sidecar_append_consistent"], want,
                                 "%s組 consistent 應為 %s" % (label, want))
        sha_after = hashlib.sha256(CLI_PATH.read_bytes()).hexdigest()
        self.assertEqual(sha_before, sha_after, "變異全程不得寫入 repo")

    def test_mutation_corrupt_consumed_sha_is_visible(self):
        """M-換SHA：消費指紋被竄改 ⇒ 與來源不一致必須可見；對照組一致。"""
        sha_before = hashlib.sha256(CLI_PATH.read_bytes()).hexdigest()
        text = CLI_PATH.read_text(encoding="utf-8")
        anchor = "sandbox_consumed_sha256 = {"
        self.assertEqual(text.count(anchor), 1, "M-換SHA錨點必須唯一")
        mutant = text.replace(
            anchor,
            'sandbox_consumed_sha256 = {"elevation_nodes.jsonl": "0" * 64,\n'
            '            "elevation_edges.jsonl": "0" * 64,\n'
            '            "elevation_lifecycle_events.jsonl": "0" * 64}  # MUTANT-1104-SHA\n'
            '        _consumed_mutant_placeholder = {',
            1)
        with tempfile.TemporaryDirectory(prefix="cli_mutrun_") as td:
            src = _synthetic_graph(pathlib.Path(td))
            src_sha = {p.name: _sha(p) for p in src.iterdir()}
            rc, out, _ = self._run_mod(
                self._load_temp_copy(mutant), "--source-dir", str(src), "--json")
            self.assertEqual(rc, 0)
            data = self._parse_cli_json(out)
            mismatch = [n for n in src_sha
                        if data["sandbox_consumed_sha256"].get(n) != src_sha[n]]
            self.assertTrue(mismatch, "竄改後必須可見不一致（有牙）")
        sha_after = hashlib.sha256(CLI_PATH.read_bytes()).hexdigest()
        self.assertEqual(sha_before, sha_after, "變異全程不得寫入 repo")

    # ── 邊界謂詞雙向（真實引擎＋合成沙盒，全隔離）──
    def _probe_weakened(self, anchor_iso, probe_iso):
        """合成 value 節點（錨點＝anchor_iso，仍有效邊 1 條），probe 時刻是否轉 weakening。"""
        from src.inner_life.elevation_adapter import evaluate_lifecycle_all
        nid = uuid.uuid4().hex
        node = {
            "node_id": nid, "node_type": "value", "content": "邊界謂詞合成命題",
            "agent_id": "agent_probe", "candidate_node_type": None,
            "confidence": 0.5, "stability": 0.0, "valence": "neutral",
            "created_ts": anchor_iso, "last_support_ts": anchor_iso,
            "lineage_depth": 0, "lineage_path": "",
            "parent_node_id": None, "provenance_ref": None,
            "lifecycle_state": "active", "superseded_by": None,
        }
        edge = {
            "edge_id": uuid.uuid4().hex, "node_id": nid,
            "source_type": "inner_life_event", "source_id": uuid.uuid4().hex,
            "agent_id": "agent_probe", "weight": 1.0,
            "valid_from_ts": anchor_iso, "valid_until_ts": None,
            "inner_life_event_id": None, "trigger_type": "diary:night",
        }
        with tempfile.TemporaryDirectory(prefix="probe1104_") as td:
            sb = pathlib.Path(td)
            (sb / "elevation_nodes.jsonl").write_text(
                json.dumps(node, ensure_ascii=False) + "\n", encoding="utf-8")
            (sb / "elevation_edges.jsonl").write_text(
                json.dumps(edge, ensure_ascii=False) + "\n", encoding="utf-8")
            (sb / "elevation_lifecycle_events.jsonl").write_text(
                "", encoding="utf-8")
            evaluate_lifecycle_all(store_dir=sb, now_ts=probe_iso)
            events = [json.loads(l) for l in
                      (sb / "elevation_lifecycle_events.jsonl")
                      .read_text(encoding="utf-8").splitlines() if l.strip()]
            return any(e.get("node_id") == nid
                       and e.get("lifecycle_state_before") == "active"
                       and e.get("lifecycle_state_after") == "weakening"
                       for e in events)

    def test_boundary_predicate_cuts_both_ways(self):
        """下界謂詞雙向：bound−1µs 不轉（錯下界主張被證偽须紅）；
        bound／+1µs 轉（合法證據被誤拒亦紅，還原綠）。"""
        anchor = "2030-05-01T00:00:00+00:00"
        bound = "2030-05-08T00:00:00+00:00"  # anchor＋7天（推導）
        bound_dt = datetime.fromisoformat(bound)
        before = (bound_dt - timedelta(microseconds=1)).isoformat()
        after = (bound_dt + timedelta(microseconds=1)).isoformat()
        self.assertFalse(self._probe_weakened(anchor, before),
                         "下界前 1µs 不得轉 weakening（比較語義 >=）")
        self.assertTrue(self._probe_weakened(anchor, bound),
                        "下界恰好 ⇒ 必須轉（誤拒合法證據即紅）")
        self.assertTrue(self._probe_weakened(anchor, after),
                        "下界後 1µs ⇒ 必須轉")
        # 錯下界（提前一日）在其主張時刻必不轉 ⇒ 該主張被證偽（紅）。
        tampered = (bound_dt - timedelta(days=1)).isoformat()
        self.assertFalse(self._probe_weakened(anchor, tampered),
                         "錯下界（提前一日）在其主張時刻不轉 ⇒ 主張被證偽")
