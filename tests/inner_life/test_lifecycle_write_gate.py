"""LC-NIGHT-WRITE-GATE-1 守衛：夜間老化「寫前核准」閘（寫前核准，預設不寫）。

本檔守的是**寫入閘門**，不是評估邏輯（評估邏輯仍由
``test_soul_bug_010b_lifecycle_eval.py`` 守，兩檔分工不重疊）：

  T1 R1 隔離重放：有候選、無許可 ⇒ 零追加（adapter 層）
  T2 R3 隔離重放：belief 候選在內、有候選、無許可 ⇒ 零追加（adapter 層）
  T3 R2 排程路徑：無許可 ⇒ 零追加**且仍報「待核准」**（scheduler 層）
  T4 合格對照：許可三項綁定全符 ⇒ 整批只寫一次
  T5 過窗：昨日 slot 的許可 ⇒ 零寫入
  T6 重啟：已寫過後重啟（新實例＋同一許可）⇒ 零新追加
  T7 快照漂移：簽發後輸入被改動 ⇒ 零寫入
  T8 移除閘門型變異：執行期硬攔（絕無觸達生產的路徑；tmp 收斂＋探針證偽；
     第三輪修訂起探針掛實際提交點 ``_append_jsonl_atomic_locked``，
     舊包裝 ``_append_jsonl_atomic`` 在排程路徑已無呼叫）
  T9 AST 守衛：scheduler 只走閘控路徑／CLI 只出證據不寫／許可載入只讀
  T10 黑名單：工單禁用字串在三檔中零命中
  T11 校驗器三態／格式：reason 口徑＋空批次
  T12 退出碼嚴驗：布林 false／true、字串 "0" 皆不得當 exit 0
  T13 原子提交：提交失敗 ⇒ 原檔位元組不變、無暫存殘留、如實報
  T14 候選零落盤：生成候選不碰 trace（禁寫探針）、不建 sidecar
  T15 寫前重驗：生成後輸入漂移＋陳舊許可 ⇒ 零寫入（TOCTOU 封死）
  T16 重驗後交錯寫入：重驗通過後、提交前插入證據邊 ⇒ 舊批拒收
  T16b 持鎖探針：重驗＋提交臨界區＋生成全程持同一把互斥（移除即轉紅）
  T17 讀錯保史：讀原檔失敗（非缺檔）⇒ 失敗、原檔位元組不變、無暫存殘留
  T18 生成失敗獨立錯誤：失敗≠no-op≠冪等（日誌＋回傳＋可重試三者區分）
  T19 單一寫入進程白名單（選項 a）：src 內舊直寫零呼叫者＋提交點呼叫者
      白名單＋sidecar 檔名引用白名單（多一條寫者即轉紅）
  T19b legacy 直寫永不預設寫生產：scripts 內每個呼叫點必傳 store_dir
  T20 節點讀錯走失敗路徑：獨立錯誤＋不耗冪等鍵＋下一 tick 可重試
  T21 --report 生產硬拒：生產內路徑 exit 2＋零寫入；沙盒路徑放行
      （五驗#1a：T21b 另設資料根拒收、T21c 預設來源分支、T21d 沙盒次檢；
      七驗#1b：T21e 陳舊快取根拒收 —— CLI 與 adapter 共用同一拒收清單）
  T22 生產三檔寫入點白名單：src＋scripts 全庫 AST，多一處寫者即轉紅
      （五驗：T22b 運行時位元組碼探針雙斷言；六驗：Attribute-open 也看
      args[0:2] mode —— 舊碼一律只看 args[1:2]，會把 Path.open("w") 誤判讀者
      而漏網；七驗：mode 口徑追加 wb／ab（位置參數與關鍵字兩種寫法）＋
      寫桶校準非空自證；
      open 寫模式歸 T22，非 open 寫原語歸 T22b 前半，
      open 讀寫區分＋落點驗證＋CLI 報告 VERDICT 行歸 T22b 後半）
  T23 ENOTDIR 讀錯走失敗路徑：父級被檔案擋住⇒失敗＋不耗鍵＋可重試
      （五驗：T23a 真缺檔走正常空路 noop_empty，恢復後新實例同槽可寫）
  T24 舊直寫入口結構性拒寫生產：store_dir 省略或落生產內⇒raise（五驗#1b；
      六驗#1b：加第 5 類候選 —— 行程已快取 _DATA_ROOT 及其 elevation 子目錄；
      環境根變更未清快取時舊根仍拒收）
  T25 CLI 首檢前零建檔＋TEMP 前檢（六驗#1a）：ghost 環境根省略 --source ⇒
      exit 2 且環境根未被建出（首檢前無 mkdir）；TEMP 釘入生產內 ⇒ mkdtemp
      前 exit 2＋位元組不變
  T25b CLI 冷啟動子行程（七驗#1a 後半）：全新子行程（tempfile.tempdir 快取
      恆為空，不預填）＋ TEMP 釘入生產內 ⇒ exit 2＋生產樹位元組／目錄 mtime
      不變＋零探針殘留；行程內另以 gettempdir 硬攔證明新碼全程不調用它
      （回退變異即轉紅）；八驗：拒收返回後 tempdir 快取與進入前同一對象
  T25c mkdtemp dir 釘抗毒化快取（八驗#變異到端）：tempdir 快取被毒化指向生產內
      ＋環境 TEMP 正常 ⇒ 沙盒仍落環境 TEMP、生產樹零變化；mkdtemp 包裝器斷言
      dir 釘確實傳入（拿掉即 Mut1b 轉紅）
  T26 快取生產根拒收（六驗#1b）：環境根變更未清快取時，舊 _DATA_ROOT 及其
      elevation 子目錄仍被舊入口硬拒；顯式沙盒不受影響

⚠️ 每一條都對應一次變異實驗（轉紅即證明守衛有牙），見本票報告 §變異。
反空轉：凡斷言「零寫入」處，必先斷言「確實有候選」（沒有候選的零寫入
是空轉，不是閘門）。

紅線：本檔不得啟動伺服器、不得綁 :8000/:8765/:8766/:8767、不得對生產發
真實請求、不得殺任何行程；所有 store／許可一律 ``tmp_path``，不碰
``data/**``（生產根只做**路徑字串比對**，絕不建檔、絕不讀寫）。
"""
from __future__ import annotations

import ast
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.inner_life import elevation_adapter as adapter
from src.inner_life.elevation_adapter import (
    EDGES_FILENAME,
    ELEVATION_DIR_NAME,
    NODES_FILENAME,
    append_lifecycle_batch_gated,
    generate_lifecycle_candidates,
    lifecycle_batch_sha256,
    lifecycle_input_snapshot_sha256,
    load_lifecycle_write_permit,
    validate_lifecycle_write_permit,
)
from src.inner_life.lifecycle_overlay import (
    LIFECYCLE_EVENTS_FILENAME,
    load_lifecycle_events,
)

_ISO = "%Y-%m-%dT%H:%M:%S+00:00"


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(_ISO)


def _node(
    agent: str,
    content: str,
    node_type: str = "pattern",
    *,
    node_id: str | None = None,
    created_days_ago: float = 0.0,
) -> dict:
    nid = node_id or uuid.uuid4().hex
    return {
        "node_id": nid,
        "node_type": node_type,
        "content": content,
        "agent_id": agent,
        "candidate_node_type": "value" if node_type == "pattern" else None,
        "confidence": 0.5,
        "stability": 0.0,
        "valence": "neutral",
        "created_ts": _iso(created_days_ago),
        "last_support_ts": _iso(created_days_ago),
        "lineage_depth": 0,
        "lineage_path": [],
        "parent_node_id": None,
        "provenance_ref": None,
        "lifecycle_state": "active",
        "superseded_by": None,
    }


def _edge(agent: str, node_id: str, src: str, *, days_ago: float = 0.0) -> dict:
    return {
        "edge_id": uuid.uuid4().hex,
        "node_id": node_id,
        "source_type": "inner_life_event",
        "source_id": src,
        "agent_id": agent,
        "weight": 1.0,
        "inner_life_event_id": src,
        "trigger_type": "diary:night",
        "valid_from_ts": _iso(days_ago),
        "valid_until_ts": None,
    }


def _write(store_dir: Path, nodes, edges) -> None:
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / NODES_FILENAME).write_text(
        "\n".join(json.dumps(n, ensure_ascii=False) for n in nodes) + "\n",
        encoding="utf-8",
    )
    (store_dir / EDGES_FILENAME).write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in edges) + "\n",
        encoding="utf-8",
    )


def _events(store_dir: Path):
    return load_lifecycle_events(store_dir)


def _night_dt() -> datetime:
    """落在 night 觸發窗（22:00 ±60s）內的本地時刻（naive，沿用排程慣例）。"""
    return datetime.now().replace(hour=22, minute=0, second=10, microsecond=0)


def _night_utc_iso(dt: datetime | None = None) -> str:
    base = dt or _night_dt()
    return base.astimezone(timezone.utc).isoformat()


def _setup_prod_store(monkeypatch, tmp_path, nodes, edges):
    """生產形狀的隔離 store：SOUL_OS_DATA_DIR → tmp，許可目錄 → tmp。

    回傳 ``(store, permits_dir)``；排程器以 ``store_dir=None`` 走預設生產解析。
    """
    from src.paths import reset_data_root

    data = tmp_path / "data"
    store = data / "elevation"
    _write(store, nodes, edges)
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(data))
    reset_data_root()
    permits = tmp_path / "permits"
    permits.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(adapter.LIFECYCLE_WRITE_PERMIT_DIR_ENV, str(permits))
    return store, permits


def _issue_permit(permits_dir: Path, *, slot, input_sha, batch_sha,
                  cli_sha=None, cli_exit=0) -> dict:
    permit = {
        "slot": slot,
        "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha,
        "cli_exit": cli_exit,
        "cli_sha256": cli_sha or hashlib.sha256(b"test-cli-same-version").hexdigest(),
        "issued_by": "test-duty",
        "issued_at": "2030-02-10T00:00:00+00:00",
    }
    (permits_dir / ("permit_%s.json" % slot)).write_text(
        json.dumps(permit, ensure_ascii=False), encoding="utf-8"
    )
    return permit


# ══ T1／T2 隔離重放：有候選、無許可 ⇒ 零追加 ════════════════════════


def test_t1_r1_replay_zero_append_without_permit(tmp_path):
    """T1（R1 形狀）：有候選、無許可 ⇒ 零追加。"""
    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1, f"重放必須先有候選，否則零寫入是空轉：{events}"

    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=events, permit=None,
        slot=slot, input_snapshot_sha256=input_sha,
    )
    assert (ok, reason) == (False, "missing_permit")
    assert _events(store) == [], "無許可卻寫入了 sidecar"
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists()


def test_t2_r3_replay_zero_append_belief_without_permit(tmp_path):
    """T2（R3 形狀：含 belief 候選）：有候選、無許可 ⇒ 零追加。"""
    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    b = _node("agent_anna", "很久沒被支持的信念", node_type="belief",
              created_days_ago=33.0)
    _write(store, [p, b], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) >= 2, f"重放必須先有候選：{events}"
    assert any(e.get("node_type") == "belief" for e in events), (
        "R3 形狀必須含 belief 候選"
    )

    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=events, permit=None,
        slot=slot, input_snapshot_sha256=input_sha,
    )
    assert (ok, reason) == (False, "missing_permit")
    assert _events(store) == [], "無許可卻寫入了 sidecar"


# ══ T3 排程路徑：零追加且仍報「待核准」 ═════════════════════════════


@pytest.mark.asyncio
async def test_t3_scheduler_zero_append_and_reports_pending(
    tmp_path, monkeypatch, caplog
):
    """T3（R2 形狀）：排程路徑無許可 ⇒ 零追加，且日誌仍報「待核准」。"""
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    sched = sched_mod.SoulScheduler()
    with caplog.at_level("WARNING"):
        await sched._fire_lifecycle_eval(_night_dt())

    assert _events(store) == [], "排程路徑無許可卻寫入了生產 sidecar"
    assert "待核准" in caplog.text, "無許可的零寫入必須大聲報待核准，不可靜默"


# ══ T4 合格對照：整批只寫一次 ══════════════════════════════════════


@pytest.mark.asyncio
async def test_t4_qualified_permit_appends_whole_batch_once(
    tmp_path, monkeypatch
):
    """T4：許可三項綁定全符 ⇒ 整批寫入且只寫一次。"""
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    # 值守視角：用與排程同一 UTC 槽、但不同毫秒（+30s）的時鐘預演——
    # 批次雜湊只排除 ts，故兩者必須相等（M3 變異的靶心）。
    duty_now = _night_utc_iso()[:19] + "+00:00"
    duty_dt = datetime.fromisoformat(duty_now) + timedelta(seconds=30)
    duty_iso = duty_dt.astimezone(timezone.utc).isoformat()
    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store, now_ts=duty_iso
    )
    assert len(events) == 1
    assert slot == _night_dt().astimezone(timezone.utc).date().isoformat()
    _issue_permit(permits, slot=slot, input_sha=input_sha, batch_sha=batch_sha)

    sched = sched_mod.SoulScheduler()
    await sched._fire_lifecycle_eval(_night_dt())

    stored = _events(store)
    assert len(stored) == 1, f"合格許可必須整批寫入：{stored}"
    assert stored[0]["node_id"] == p["node_id"]

    # 同一實例重入（30s tick 同窗）：冪等鍵擋住 ⇒ 不多寫。
    await sched._fire_lifecycle_eval(_night_dt())
    assert len(_events(store)) == 1


# ══ T5 過窗／T6 重啟／T7 快照漂移 ═══════════════════════════════════


@pytest.mark.asyncio
async def test_t5_expired_permit_zero_write(tmp_path, monkeypatch, caplog):
    """T5：昨日 slot 的許可今天用 ⇒ 過窗，零寫入。"""
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    slot = _night_dt().astimezone(timezone.utc).date().isoformat()
    yesterday = (
        _night_dt().astimezone(timezone.utc).date() - timedelta(days=1)
    ).isoformat()
    events, batch_sha, input_sha, _ = generate_lifecycle_candidates(
        store_dir=store, now_ts=_night_utc_iso()
    )
    assert len(events) == 1
    _permit = _issue_permit(permits, slot=yesterday, input_sha=input_sha, batch_sha=batch_sha)
    # 過窗形狀：檔名掛今天槽、內容 slot 寫昨天 ⇒ 校驗走 slot_mismatch
    #（若只留昨天檔名，載入直接缺件走 missing_permit，測不到過窗分支）。
    (permits / ("permit_%s.json" % slot)).write_text(
        json.dumps(_permit, ensure_ascii=False), encoding="utf-8",
    )

    sched = sched_mod.SoulScheduler()
    with caplog.at_level("WARNING"):
        await sched._fire_lifecycle_eval(_night_dt())

    assert _events(store) == [], "過窗許可必須零寫入"
    assert "slot_mismatch" in caplog.text


@pytest.mark.asyncio
async def test_t6_restart_does_not_double_append(tmp_path, monkeypatch):
    """T6：已寫過後重啟（新實例＋同一許可）⇒ 零新追加。"""
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store, now_ts=_night_utc_iso()
    )
    assert len(events) == 1
    _issue_permit(permits, slot=slot, input_sha=input_sha, batch_sha=batch_sha)

    first = sched_mod.SoulScheduler()
    await first._fire_lifecycle_eval(_night_dt())
    assert len(_events(store)) == 1

    # 模擬重啟：新實例（冪等鍵清空），同一許可仍在。
    second = sched_mod.SoulScheduler()
    await second._fire_lifecycle_eval(_night_dt())
    assert len(_events(store)) == 1, "重啟後不得重複寫入（狀態已轉＋批次不符）"


@pytest.mark.asyncio
async def test_t7_snapshot_drift_zero_write(tmp_path, monkeypatch, caplog):
    """T7：簽發後輸入被改動（快照漂移）⇒ 零寫入。"""
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store, now_ts=_night_utc_iso()
    )
    assert len(events) == 1
    _issue_permit(permits, slot=slot, input_sha=input_sha, batch_sha=batch_sha)

    # 簽發後生產輸入又被改動：追加一條「無關節點」的邊（只改快照雜湊，
    # 不碰候選本身；若直接給候選節點加邊會把它治癒、事件歸零成空轉）。
    with open(store / EDGES_FILENAME, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_edge("agent_other", "unrelated-node-x", "late")) + "\n")

    sched = sched_mod.SoulScheduler()
    with caplog.at_level("WARNING"):
        await sched._fire_lifecycle_eval(_night_dt())

    assert _events(store) == [], "快照漂移必須零寫入"
    assert "input_snapshot_mismatch" in caplog.text


# ══ T8 移除閘門型變異：執行期硬攔 ══════════════════════════════════


@pytest.mark.asyncio
async def test_t8_gate_removal_mutation_is_hard_blocked(tmp_path, monkeypatch):
    """T8：模擬「閘門被移除」（校驗器被強制放行）時，仍絕無觸達生產的路徑。

    第三輪修訂（主腦三驗缺陷 #1 選項 a）：探針從舊包裝
    ``adapter._append_jsonl_atomic`` 移到**實際提交點**
    ``adapter._append_jsonl_atomic_locked``（排程唯一生產寫入的真正落點）；
    同時斷言排程路徑全程**不再經過舊包裝**（舊包裝被換成必 raise，排程照
    常寫入成功 ⇒ 舊包裝已無生產呼叫；若未來有人把排程接回舊包裝，本測試
    即轉紅）。

    - 變異只在 tmp 內生效：硬攔包裝器（掛在實際提交點上）凡目標
      落在真實生產根下即 raise；
    - 探針證明硬攔真的咬得住（直接打生產路徑必 raise）；
    - 變異在 tmp 內確實會寫（證明這是一次「真移除」，不是空轉）。
    全程不建、不讀、不寫生產 ``data/**``（只做路徑字串比對）。
    """
    import src.paths as paths_mod
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    production_root = paths_mod.production_data_root()
    real_locked = adapter._append_jsonl_atomic_locked

    def _hard_blocked_locked(path, records):
        if production_root in Path(str(path)).resolve().parents:
            raise AssertionError("mutation hit production path: %s" % path)
        return real_locked(path, records)

    monkeypatch.setattr(adapter, "_append_jsonl_atomic_locked", _hard_blocked_locked)
    # 舊包裝已無生產呼叫：排程路徑若再經過它，直接炸（轉紅）。
    monkeypatch.setattr(
        adapter, "_append_jsonl_atomic",
        lambda path, records: (_ for _ in ()).throw(
            AssertionError("scheduler 走到舊包裝 _append_jsonl_atomic（應只走 locked）")
        ),
    )
    # 模擬移除閘門：校驗器被換成永遠放行（直接替換排程實際讀取的
    # ``adapter.validate_lifecycle_write_permit`` —— 排程在函式內以
    # ``from ... import elevation_adapter as _lifecycle_gate`` 取用同一模組
    # 對象，故此替換即對排程生效；不得再補 ``sched_mod._lifecycle_gate``
    # 之類的模組屬性 patch——排程根本不讀那個名字，屬引用綁定錯誤，
    # 加了等於沒測還給人「已覆蓋」的假信心，見第四輪修訂）。
    monkeypatch.setattr(
        adapter, "validate_lifecycle_write_permit",
        lambda permit, **kw: (True, "ok-forced"),
    )

    sched = sched_mod.SoulScheduler()
    await sched._fire_lifecycle_eval(_night_dt())

    # 變異確實生效（tmp 內寫入了）＋硬攔全程未觸發（否則上面已 raise）。
    assert len(_events(store)) == 1, "變異未生效（tmp 內都沒寫）即為空轉"

    # 探針：硬攔對生產路徑真的咬得住。
    with pytest.raises(AssertionError):
        _hard_blocked_locked(
            production_root / "elevation" / LIFECYCLE_EVENTS_FILENAME, []
        )


# ══ T9 AST 守衛 ════════════════════════════════════════════════════


def _read_source_of(mod) -> str:
    return Path(mod.__file__).read_text(encoding="utf-8")


def test_t9a_scheduler_uses_gated_path_only():
    """T9a：scheduler 不得再直呼 ``evaluate_lifecycle_all``；只走閘控三件套。"""
    from src.soul import scheduler as sched_mod

    src = _read_source_of(sched_mod)
    tree = ast.parse(src)
    fn = next(
        (n for n in ast.walk(tree)
         if isinstance(n, ast.AsyncFunctionDef) and n.name == "_fire_lifecycle_eval"),
        None,
    )
    assert fn is not None, "缺少 _fire_lifecycle_eval"

    body = ast.dump(fn)
    assert "evaluate_lifecycle_all" not in body, (
        "scheduler 仍直呼 evaluate_lifecycle_all（繞閘寫入路徑必須消失）"
    )
    for name in ("generate_lifecycle_candidates", "append_lifecycle_batch_gated",
                 "load_lifecycle_write_permit"):
        assert name in body, "scheduler 缺少閘控呼叫：%s" % name
    # 既有接線約束（沿用 010b 口徑，不得退化）。
    assert "_last_lifecycle_eval_date" in src, "缺少 at-most-once 冪等鍵"
    assert '"night"' in body, "必須只在 night slot 觸發"
    assert any(isinstance(n, ast.Try) for n in ast.walk(fn)), "必須 try/except"
    import inspect as _inspect

    assert "logger.warning" in _inspect.getsource(
        sched_mod.SoulScheduler._fire_lifecycle_eval
    )


def test_t9b_cli_evidence_only_never_writes_production():
    """T9b：CLI 只出許可綁定證據，永不取得生產寫入能力。"""
    from pathlib import Path as _P

    cli_path = _P(__file__).resolve().parents[2] / "scripts" / "eval_lifecycle_cli.py"
    src = cli_path.read_text(encoding="utf-8")
    assert "permit_binding" in src, "CLI 缺少許可綁定證據輸出"
    for name in ("lifecycle_batch_sha256", "lifecycle_input_snapshot_sha256"):
        assert name in src, "CLI 缺少許可綁定雜湊：%s" % name
    for banned in ("append_lifecycle_batch_gated",
                   "SOUL_OS_LIFECYCLE_PERMIT_DIR", "_append_jsonl"):
        assert banned not in src, "CLI 不得觸碰生產寫入：%s" % banned


def test_t9c_permit_loader_is_read_only_and_generator_never_writes():
    """T9c：許可載入只讀；候選生成零寫入（AST 級釘住）。"""
    import inspect as _inspect

    from src.inner_life import elevation_adapter as adm

    loader_src = _inspect.getsource(adm.load_lifecycle_write_permit)
    loader_tree = ast.parse(loader_src)
    called = set()
    for n in ast.walk(loader_tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            called.add(n.func.attr)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            called.add(n.func.id)
    assert called & {"read_bytes", "read_text"}, "許可載入必須是讀"
    assert not (called & {"write_text", "write_bytes", "mkdir", "_append_jsonl"}), (
        "許可載入不得有任何寫入呼叫：%s" % sorted(called)
    )
    assert "open(" not in loader_src or '"w"' not in loader_src, "不得開寫模式"

    gen_src = _inspect.getsource(adm.generate_lifecycle_candidates)
    assert "_append_jsonl" not in gen_src, "候選生成不得寫入"
    assert "_generate_lifecycle_events" in gen_src


# ══ T10 黑名單／T11 校驗器口徑 ═════════════════════════════════════


def test_t10_blacklist_has_zero_hits_in_scope_files():
    """T10：工單 grep 黑名單在範圍檔內零命中（先驗；有命中必須自首）。"""
    from pathlib import Path as _P

    repo = _P(__file__).resolve().parents[2]
    sched_src = (repo / "src" / "soul" / "scheduler.py").read_text(encoding="utf-8")
    adapter_src = (repo / "src" / "inner_life" / "elevation_adapter.py").read_text(
        encoding="utf-8"
    )
    cli_src = (repo / "scripts" / "eval_lifecycle_cli.py").read_text(encoding="utf-8")
    for term in ("eval_lifecycle_cli", "VETO", "LIFECYCLE_WRITE_GATE",
                 "DISABLE_LIFECYCLE_EVAL"):
        assert term not in sched_src, "scheduler 命中黑名單：%s" % term
        assert term not in adapter_src, "adapter 命中黑名單：%s" % term
    assert "_is_ledger_belief_dormancy" not in cli_src, "CLI 命中 belief 休眠黑名單"


def test_t11_validator_reasons_and_empty_batch(tmp_path):
    """T11：校驗器 reason 口徑（缺件／過窗／exit 非 0／版本缺失／快照漂移／
    批次不符）＋空批次零寫入。"""
    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1
    good = {
        "slot": slot, "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha, "cli_exit": 0,
        "cli_sha256": hashlib.sha256(b"x").hexdigest(),
    }
    assert validate_lifecycle_write_permit(dict(good), slot=slot,
                                           input_snapshot_sha256=input_sha,
                                           batch_sha256=batch_sha) == (True, "ok")

    def _bad(**kw):
        permit = dict(good)
        permit.update(kw)
        return validate_lifecycle_write_permit(
            permit, slot=slot,
            input_snapshot_sha256=input_sha, batch_sha256=batch_sha)

    assert _bad(slot="2000-01-01") == (False, "slot_mismatch")
    assert _bad(cli_exit=3) == (False, "cli_exit_not_zero")
    assert _bad(cli_exit=1) == (False, "cli_exit_not_zero")
    assert _bad(cli_sha256="zzz") == (False, "cli_version_missing")
    assert _bad(input_snapshot_sha256="0" * 64) == (
        False, "input_snapshot_mismatch")
    assert _bad(batch_sha256="0" * 64) == (False, "batch_mismatch")
    assert validate_lifecycle_write_permit(
        None, slot=slot,
        input_snapshot_sha256=input_sha, batch_sha256=batch_sha) == (
        False, "missing_permit")

    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=[], permit=good,
        slot=slot, input_snapshot_sha256=input_sha,
    )
    assert (ok, reason) == (False, "empty_batch")
    assert _events(store) == []


def test_t11b_batch_hash_ignores_ts_only():
    """T11b：批次雜湊只排除 ``ts``（其餘欄位／重複筆皆參與）。"""
    base = {"ts": "2030-02-10T22:00:10+00:00", "node_id": "n1",
            "lifecycle_state": "weakening"}
    same_ts2 = dict(base, ts="2030-02-10T22:00:40+00:00")
    assert lifecycle_batch_sha256([base]) == lifecycle_batch_sha256([same_ts2])
    other = dict(base, lifecycle_state="dormant")
    assert lifecycle_batch_sha256([base]) != lifecycle_batch_sha256([other])
    assert lifecycle_batch_sha256([base, base]) != lifecycle_batch_sha256([base])


# ══ T12 退出碼嚴驗：布林／字串不得當 exit 0 ════════════════════════


def test_t12_bool_and_str_cli_exit_are_not_exit_zero(tmp_path):
    """T12：``cli_exit=False``（``False == 0`` 為真）必須拒收；同理 True／"0"。

    未修時 ``False`` 會溜過 ``!= 0`` 檢查（真破線）；本測試在舊碼上轉綠即
    為空轉——修前已驗證它轉紅（見本票報告 §變異 M-exit-bool）。
    """
    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1

    good = {
        "slot": slot, "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha, "cli_exit": 0,
        "cli_sha256": hashlib.sha256(b"x").hexdigest(),
    }

    def _check(exit_value):
        permit = dict(good, cli_exit=exit_value)
        return validate_lifecycle_write_permit(
            permit, slot=slot,
            input_snapshot_sha256=input_sha, batch_sha256=batch_sha)

    assert _check(0) == (True, "ok")
    assert _check(False) == (False, "cli_exit_not_zero")
    assert _check(True) == (False, "cli_exit_not_zero")
    assert _check("0") == (False, "cli_exit_not_zero")
    assert _check(0.0) == (False, "cli_exit_not_zero")
    assert _check(None) == (False, "cli_exit_not_zero")

    # 端到端：布林 false 的許可即使三項雜湊全符也寫不進去。
    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=events, permit=dict(good, cli_exit=False),
        slot=slot, input_snapshot_sha256=input_sha,
    )
    assert (ok, reason) == (False, "cli_exit_not_zero")
    assert _events(store) == []


# ══ T13 原子提交：失敗無殘留且如實報 ═════════════════════════════════


def test_t13_atomic_commit_leaves_no_residue_on_failure(tmp_path, monkeypatch):
    """T13：提交瞬間失敗 ⇒ 原 sidecar 位元組不變、無暫存殘留、如實報。"""
    import os as _os

    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1
    good = {
        "slot": slot, "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha, "cli_exit": 0,
        "cli_sha256": hashlib.sha256(b"x").hexdigest(),
    }

    sidecar = store / LIFECYCLE_EVENTS_FILENAME
    sentinel = {"ts": "seed", "node_id": "seed-row"}
    sidecar.write_text(json.dumps(sentinel, ensure_ascii=False) + "\n",
                       encoding="utf-8")
    # 發生在的三項綁定是「含種子行」的快照：重算輸入快照＋重簽批次雜湊。
    input_sha2 = lifecycle_input_snapshot_sha256(store)
    batch_sha2 = lifecycle_batch_sha256(events)
    good2 = dict(good, input_snapshot_sha256=input_sha2,
                 batch_sha256=batch_sha2)
    before = sidecar.read_bytes()

    def _boom_replace(src, dst):
        raise OSError("injected replace failure")

    monkeypatch.setattr(_os, "replace", _boom_replace)
    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=events, permit=good2,
        slot=slot, input_snapshot_sha256=input_sha2,
    )
    assert (ok, reason) == (False, "append_failed")
    assert sidecar.read_bytes() == before, "失敗提交留了半批殘留"
    assert list(store.glob("*.tmp.*")) == [], "暫存檔未清除"
    assert _events(store) == [sentinel]


# ══ T14 候選零落盤：禁寫探針 ═══════════════════════════════════════


def test_t14_candidate_generation_writes_nothing_to_disk(tmp_path):
    """T14：生成候選（必有轉變）⇒ trace 檔位元組不變、不新建 sidecar。"""
    from src.inner_life.elevation_adapter import TRACE_FILENAME

    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    trace = store / TRACE_FILENAME
    trace.write_text('{"sentinel": "pre-existing"}\n', encoding="utf-8")
    before = trace.read_bytes()

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1, "必須先有轉變（否則零寫入是空轉）"
    assert trace.read_bytes() == before, "候選生成寫了 trace（未核准落盤）"
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists(), "候選生成建了 sidecar"


def test_t9d_candidate_path_disables_disk_trace_structurally():
    """T9d：候選路徑結構上關掉落盤 trace（AST 級釘住 T14 的行為）。"""
    import inspect as _inspect

    from src.inner_life import elevation_adapter as adm

    gen_src = _inspect.getsource(adm._generate_lifecycle_events)
    assert "enable_disk_trace=False" in gen_src, "候選生成必須關掉落盤 trace"
    rebuild_src = _inspect.getsource(adm._rebuild_engine_for)
    assert "else None" in rebuild_src, "關掉時引擎必須拿不到 writer"


# ══ T15 寫前重驗：TOCTOU 封死 ═════════════════════════════════════


def test_t15_stale_snapshot_with_matching_permit_is_refused(tmp_path):
    """T15：許可與傳入快照都是「漂移前」的舊值且互相匹配 ⇒ 仍零寫入。

    追加端以寫入時刻重算的快照為準；未修時追加端信任傳入值，本測試會寫入
    成功（轉紅失敗），修後拒收 ``input_snapshot_mismatch``。
    """
    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1
    good = {
        "slot": slot, "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha, "cli_exit": 0,
        "cli_sha256": hashlib.sha256(b"x").hexdigest(),
    }

    # 簽發後、寫入前：生產輸入被改動（只改快照雜湊，不碰候選本身）。
    with open(store / EDGES_FILENAME, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_edge("agent_other", "unrelated-node-x", "late")) + "\n")

    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=events, permit=dict(good),
        slot=slot, input_snapshot_sha256=input_sha,  # 陳舊但與許可匹配
    )
    assert (ok, reason) == (False, "input_snapshot_mismatch")
    assert _events(store) == [], "陳舊快照＋舊許可竟寫入了（TOCTOU 破線）"


# ══ T16 重驗後交錯寫入：提交前一刻的插入也必須拒收 ═══════════════


def test_t16_interleaved_write_after_reverify_is_refused(
    tmp_path, monkeypatch
):
    """T16：重驗通過後、提交前插入證據邊 ⇒ 舊批拒收。

    T15 只覆蓋「寫入發生在重驗之前」；本測試把交錯點搬到重驗之後
    （校驗通過後、寫盤之前，經由校驗器鉤子注入一條無關證據邊）：
    未修時舊批照樣提交（轉紅失敗），修後提交前二次重驗擋下
    ``input_snapshot_mismatch``、零寫入。
    """
    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1, "必須先有候選（否則零寫入是空轉）"
    good = {
        "slot": slot, "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha, "cli_exit": 0,
        "cli_sha256": hashlib.sha256(b"x").hexdigest(),
    }

    real_validate = adapter.validate_lifecycle_write_permit

    def _validate_then_race(permit, **kw):
        ok, reason = real_validate(permit, **kw)
        # 交錯寫入：重驗已過、提交未至 —— 新增一條「無關節點」證據邊
        # （只改快照雜湊，不碰候選本身；刻意走不持鎖的原始寫入，
        # 模擬繞過互斥的歷史寫者）。
        with open(store / EDGES_FILENAME, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_edge("agent_other", "unrelated-node-x", "late")) + "\n")
        return ok, reason

    monkeypatch.setattr(
        adapter, "validate_lifecycle_write_permit", _validate_then_race
    )

    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=events, permit=dict(good),
        slot=slot, input_snapshot_sha256=input_sha,
    )
    assert (ok, reason) == (False, "input_snapshot_mismatch")
    assert _events(store) == [], "重驗後插入寫入竟通過了（TOCTOU 後半段破線）"
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists()


def test_t16b_gated_submit_holds_shared_mutex(tmp_path, monkeypatch):
    """T16b：生成＋重驗＋提交全程持同一把互斥（結構探針）。

    在提交核心與快照函式上設探針，記錄臨界區內是否持鎖：修後全為 True；
    把 ``with _LIFECYCLE_WRITE_LOCK`` 拿掉（互斥移除型變異）即轉紅。
    """
    store = tmp_path / "s"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])

    seen = []
    real_snapshot = adapter.lifecycle_input_snapshot_sha256

    def _snap_probe(store_dir=None):
        seen.append(adapter._LIFECYCLE_WRITE_LOCK.locked())
        return real_snapshot(store_dir)

    monkeypatch.setattr(
        adapter, "lifecycle_input_snapshot_sha256", _snap_probe
    )

    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert len(events) == 1, "必須先有候選（否則零寫入是空轉）"
    assert seen == [True], "生成（快照＋評估）未持互斥：%s" % seen
    seen.clear()

    good = {
        "slot": slot, "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha, "cli_exit": 0,
        "cli_sha256": hashlib.sha256(b"x").hexdigest(),
    }

    held = {}
    real_core = adapter._append_jsonl_atomic_locked

    def _core_probe(path, records):
        held["submit"] = adapter._LIFECYCLE_WRITE_LOCK.locked()
        return real_core(path, records)

    monkeypatch.setattr(adapter, "_append_jsonl_atomic_locked", _core_probe)

    ok, reason = append_lifecycle_batch_gated(
        store_dir=store, events=events, permit=dict(good),
        slot=slot, input_snapshot_sha256=input_sha,
    )
    assert (ok, reason) == (True, "appended")
    assert seen == [True, True], "重驗＋提交前二次重驗未持互斥：%s" % seen
    assert held.get("submit") is True, "提交時刻未持互斥（重驗＋提交可被插入）"
    assert len(_events(store)) == 1


# ══ T17 讀錯保史：讀原檔失敗不得抹掉歷史 ════════════════════════


def test_t17_read_error_never_wipes_history(tmp_path, monkeypatch):
    """T17：讀原檔失敗（非缺檔）⇒ 回 False、原檔位元組不變、無暫存殘留。

    未修時任何 OSError 都被當空檔，替換成功便覆蓋既有紀錄（歷史被抹掉
    還回 True）；修後僅 FileNotFoundError 可新建，其餘讀錯一律失敗。
    """
    import pathlib as _pl

    store = tmp_path / "s"
    store.mkdir(parents=True, exist_ok=True)

    # 正向對照：確定缺檔 ⇒ 新建成功。
    fresh = store / "fresh.jsonl"
    assert adapter._append_jsonl_atomic(fresh, [{"a": 1}]) is True
    assert len(fresh.read_text(encoding="utf-8").strip().splitlines()) == 1

    sidecar = store / LIFECYCLE_EVENTS_FILENAME
    sentinel = {"ts": "seed", "node_id": "seed-row"}
    before = (json.dumps(sentinel, ensure_ascii=False) + "\n").encode("utf-8")
    sidecar.write_bytes(before)

    real_read_bytes = _pl.Path.read_bytes

    def _boom(self):
        if self == sidecar:
            raise PermissionError("injected read denial")
        return real_read_bytes(self)

    monkeypatch.setattr(_pl.Path, "read_bytes", _boom)

    ok = adapter._append_jsonl_atomic(sidecar, [{"ts": "x", "node_id": "n"}])
    assert ok is False, "讀錯必須失敗（不得當空檔覆寫歷史）"
    assert real_read_bytes(sidecar) == before, "讀錯竟抹掉了既有紀錄"
    assert list(store.glob("*.tmp.*")) == [], "失敗提交留了暫存殘留"


# ══ T18 生成失敗獨立錯誤：失敗≠no-op≠冪等 ══════════════════════


@pytest.mark.asyncio
async def test_t18_generate_failure_is_independent_error(
    tmp_path, monkeypatch, caplog
):
    """T18：生成失敗走獨立錯誤 —— 日誌＋回傳＋可重試三者都與冪等 no-op 區分。

    未修時 ``if not events`` 把失敗形狀也報成「冪等 no-op」；修後失敗回
    ``generate_failed``、記 error 日誌、不消耗當日冪等鍵（同一實例下一
    tick 恢復後可重試並寫入成功 ⇒ 非冪等）。
    """
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    real_generate = adapter.generate_lifecycle_candidates

    def _failed_generate(*, store_dir=None, now_ts=None):
        probe, _, _, _ = real_generate(store_dir=store, now_ts=now_ts)
        assert len(probe) == 1, "必須先有候選（否則失敗形狀是空轉）"
        slot = adapter._utc_slot_of(now_ts)
        return [], "", adapter.lifecycle_input_snapshot_sha256(store), slot

    monkeypatch.setattr(
        adapter, "generate_lifecycle_candidates", _failed_generate
    )

    sched = sched_mod.SoulScheduler()
    with caplog.at_level("ERROR"):
        result = await sched._fire_lifecycle_eval(_night_dt())

    assert result == "generate_failed"
    assert "生成失敗" in caplog.text
    # 失敗不得走 0 候選的冪等口徑（注意：失敗日誌自身的「非冪等 no-op」
    # 字樣不算，故以 no-op 專屬句式「本槽 0 候選」為錨點）。
    assert "本槽 0 候選" not in caplog.text, "生成失敗被報成了冪等 no-op"
    assert _events(store) == [], "生成失敗必須零寫入"
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists()

    # 非冪等：同一實例下一 tick 可重試 —— 恢復真生成＋簽發許可 ⇒ 整批寫入。
    monkeypatch.setattr(
        adapter, "generate_lifecycle_candidates", real_generate
    )
    events, batch_sha, input_sha, slot = real_generate(
        store_dir=store, now_ts=_night_utc_iso()
    )
    assert len(events) == 1
    _issue_permit(permits, slot=slot, input_sha=input_sha, batch_sha=batch_sha)
    result2 = await sched._fire_lifecycle_eval(_night_dt())
    assert result2 == "appended", "失敗不該消耗當日冪等鍵（須可重試）：%s" % result2
    assert len(_events(store)) == 1


@pytest.mark.asyncio
async def test_t18b_genuine_empty_is_idempotent_noop(
    tmp_path, monkeypatch, caplog
):
    """T18b：確實 0 候選 ⇒ 冪等 no-op（回傳＋日誌與生成失敗區分，且同日跳過）。"""
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    def _empty_generate(*, store_dir=None, now_ts=None):
        slot = adapter._utc_slot_of(now_ts)
        return (
            [],
            lifecycle_batch_sha256([]),
            adapter.lifecycle_input_snapshot_sha256(store),
            slot,
        )

    monkeypatch.setattr(
        adapter, "generate_lifecycle_candidates", _empty_generate
    )

    sched = sched_mod.SoulScheduler()
    with caplog.at_level("INFO"):
        result = await sched._fire_lifecycle_eval(_night_dt())

    assert result == "noop_empty"
    assert "冪等 no-op" in caplog.text
    assert _events(store) == []
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists()

    result2 = await sched._fire_lifecycle_eval(_night_dt())
    assert result2 == "already_evaluated"


# ══ T19 單一寫入進程白名單（第三輪修訂缺陷 #1，選項 a） ═══════


def _src_call_sites(repo_root: Path, subdir: str, targets: set) -> set:
    """掃描 ``<repo>/<subdir>`` 全樹的 Call 節點，回傳 {(檔, 外層函式, 被呼叫名)}。

    只認 AST Call（字串／註解／``__all__`` 不算呼叫，避免文字 grep 誤報）。
    """
    found = set()
    for py in sorted((repo_root / subdir).rglob("*.py")):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for child in ast.walk(node):
                if not isinstance(child, ast.Call):
                    continue
                func = child.func
                name = None
                if isinstance(func, ast.Name):
                    name = func.id
                elif isinstance(func, ast.Attribute):
                    name = func.attr
                if name in targets:
                    found.add(
                        (py.relative_to(repo_root).as_posix(), node.name, name)
                    )
    return found


def test_t19_single_production_writer_whitelist():
    """T19（選項 a 證據）：生產只有夜槽一條寫入路徑，多一條寫者即轉紅。

    白名單（``src/`` 內，AST Call 級）：
      - ``evaluate_lifecycle_all``（舊直寫入口，CLI 沙盒／測試相容保留）：
        在 ``src/`` 內**零呼叫者**（排程已不走它；T9a 另行釘住排程不直呼）；
      - ``_append_jsonl_atomic``（舊包裝）：唯一 ``src/`` 呼叫者在
        ``evaluate_lifecycle_all`` 體內（legacy 相容路）；
      - ``_append_jsonl_atomic_locked``（實際提交點）：呼叫者恰為舊包裝
        （透傳）＋ ``append_lifecycle_batch_gated``（閘控提交）；
      - ``append_lifecycle_batch_gated``（唯一生產 append 點）：``src/`` 內
        唯一呼叫者在排程 ``_fire_lifecycle_eval``。
    另：``src/`` 內提及 ``LIFECYCLE_EVENTS_FILENAME`` 的檔案恰為三檔白名單
    （定義／提交＋快照／唯讀 mtime），多一檔即轉紅。（``__init__`` 只
    re-export loader 函式名、不含檔名常數，故不在內。）
    """
    from pathlib import Path as _P

    repo = _P(__file__).resolve().parents[2]
    calls = _src_call_sites(
        repo, "src",
        {"evaluate_lifecycle_all", "_append_jsonl_atomic",
         "_append_jsonl_atomic_locked", "append_lifecycle_batch_gated"},
    )

    def _sites(name: str) -> set:
        return {(f, fn) for (f, fn, n) in calls if n == name}

    assert _sites("evaluate_lifecycle_all") == set(), (
        "舊直寫入口在 src/ 內出現新呼叫者（生產寫入路徑不再單一）：%s"
        % sorted(_sites("evaluate_lifecycle_all"))
    )
    assert _sites("_append_jsonl_atomic") == {
        ("src/inner_life/elevation_adapter.py", "evaluate_lifecycle_all"),
    }, "舊包裝出現非 legacy 呼叫者：%s" % sorted(_sites("_append_jsonl_atomic"))
    assert _sites("_append_jsonl_atomic_locked") == {
        ("src/inner_life/elevation_adapter.py", "_append_jsonl_atomic"),
        ("src/inner_life/elevation_adapter.py", "append_lifecycle_batch_gated"),
    }, "實際提交點呼叫者漂移：%s" % sorted(_sites("_append_jsonl_atomic_locked"))
    assert _sites("append_lifecycle_batch_gated") == {
        ("src/soul/scheduler.py", "_fire_lifecycle_eval"),
    }, "閘控提交出現第二條生產呼叫路徑：%s" % sorted(
        _sites("append_lifecycle_batch_gated"))

    holders = set()
    for py in sorted((repo / "src").rglob("*.py")):
        try:
            text = py.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if "LIFECYCLE_EVENTS_FILENAME" in text:
            holders.add(py.relative_to(repo).as_posix())
    assert holders == {
        "src/inner_life/lifecycle_overlay.py",
        "src/inner_life/elevation_adapter.py",
        "src/inner_life/recall_prompt.py",
    }, "sidecar 檔名出現新引用檔（潛在第二寫者）：%s" % sorted(holders)


def test_t19b_legacy_writer_never_defaults_to_production():
    """T19b：legacy 直寫入口的全部 repo 內呼叫點都傳明確 ``store_dir``。

    ``evaluate_lifecycle_all(store_dir=None)`` 預設寫生產；本測試斷言
    ``scripts/`` 內每個 AST Call 都帶 ``store_dir=`` 關鍵字（沙盒／sb 明確
    傳入），永遠走不到預設生產。少傳一次即轉紅。
    """
    from pathlib import Path as _P

    repo = _P(__file__).resolve().parents[2]
    scripts = repo / "scripts"
    checked = 0
    for py in sorted(scripts.rglob("*.py")):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else None
            )
            if name != "evaluate_lifecycle_all":
                continue
            checked += 1
            keywords = [kw.arg for kw in node.keywords]
            assert "store_dir" in keywords, (
                "%s 呼叫 evaluate_lifecycle_all 未傳 store_dir（會落回預設生產）"
                % py.name
            )
    assert checked >= 2, "scripts/ 內呼叫點不足（預期至少 CLI＋sim_accel 兩處）"


# ══ T20 節點讀錯走失敗路徑（第三輪修訂缺陷 #3） ═══════════════════


@pytest.mark.asyncio
async def test_t20_nodes_read_failure_is_retryable_generation_error(
    tmp_path, monkeypatch, caplog
):
    """T20：節點檔讀錯 ⇒ scheduler 回獨立錯誤＋當日鍵未耗＋下一 tick 可重試。

    未修時 ``except OSError: return []`` 把讀錯當成「零候選」，排程耗掉當日
    冪等鍵並報冪等 no-op；修後（``strict=True`` raise）走 ``generate_failed``
    獨立錯誤。反例由 T18b 覆蓋（真空零候選仍走冪等 no-op，本檔不重複）。
    """
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    # 反空轉：正常先確實有候選。
    probe, _, _, _ = generate_lifecycle_candidates(store_dir=store)
    assert len(probe) == 1, "必須先有候選（否則失敗形狀是空轉）"

    # 把節點檔換成同名目錄：open() 拋 IsADirectoryError（OSError 子類），
    # 且不依賴作業系統權限語意（Windows chmod 不可靠）。
    nodes_path = store / NODES_FILENAME
    nodes_path.unlink()
    nodes_path.mkdir()

    sched = sched_mod.SoulScheduler()
    with caplog.at_level("ERROR"):
        result = await sched._fire_lifecycle_eval(_night_dt())

    assert result == "generate_failed", "節點讀錯必須走獨立錯誤：%s" % result
    assert "生成失敗" in caplog.text
    # 失敗不得走 0 候選的冪等口徑（與 T18 同一錨點）。
    assert "本槽 0 候選" not in caplog.text, "節點讀錯被報成了冪等 no-op"
    assert _events(store) == [], "生成失敗必須零寫入"
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists()
    assert sched._last_lifecycle_eval_date != _night_dt().date().isoformat(), (
        "生成失敗耗掉了當日冪等鍵（不可重試）"
    )

    # 非冪等：下一 tick 可重試 —— 恢復節點檔＋簽發許可 ⇒ 整批寫入。
    # （與 T18 同口徑：用排程同一時鐘預演，否則 UTC 槽對不上會報 pending。）
    nodes_path.rmdir()
    _write(store, [p], [])
    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store, now_ts=_night_utc_iso()
    )
    assert len(events) == 1
    _issue_permit(permits, slot=slot, input_sha=input_sha, batch_sha=batch_sha)
    result2 = await sched._fire_lifecycle_eval(_night_dt())
    assert result2 == "appended", "讀錯不該消耗當日冪等鍵（須可重試）：%s" % result2
    assert len(_events(store)) == 1


# ══ T21 --report 生產硬拒（四驗#1） ══════════════════════════════


def _load_cli_module():
    """載入 repo 內 CLI 真檔（同行程，不衍生子行程；見 R5 守衛說明）。"""
    import importlib.util as _ilu

    cli_path = Path(__file__).resolve().parents[2] / "scripts" / "eval_lifecycle_cli.py"
    spec = _ilu.spec_from_file_location("eval_lifecycle_cli_t21", str(cli_path))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_t21_report_inside_production_is_hard_refused(tmp_path):
    """T21：``--report`` 落在生產資料目錄內 ⇒ exit 2＋零寫入；沙盒路徑放行。

    反空轉：拒收斷言前先確認生產探針路徑確實落在守門認定的生產根內
    （否則「拒收」可能是路徑配錯的空轉）；放行斷言確認報告檔真的寫出來了
    （否則「放行」可能是靜默丟棄）。全程不建、不讀、不寫生產 ``data/**``
    —— 生產根只做路徑字串比對，探針檔名全程不存在。
    """
    import contextlib as _ctx
    import io as _io

    cli = _load_cli_module()
    from src.paths import production_data_root as _prod_root

    prod_elevation = _prod_root() / "elevation"
    evil = prod_elevation / ("t21_probe_%s.md" % uuid.uuid4().hex)
    assert cli._report_path_inside_production(evil), (
        "探針路徑未被守門認定為生產內（測試配錯，非守門）：%s" % evil
    )
    assert not evil.exists(), "探針檔名竟已存在（前輪殘留），先清掉再跑"

    store = tmp_path / "src"
    _write(store, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])

    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--source-dir", str(store),
                       "--simulated-time", "2030-02-11T03:00:00+00:00",
                       "--report", str(evil)])
    assert rc == 2, "生產內 --report 必須硬拒 exit 2：rc=%s out=%s err=%s" % (
        rc, out.getvalue()[-400:], err.getvalue()[-400:])
    assert "生產資料目錄" in err.getvalue(), "硬拒必須說明原因：%s" % err.getvalue()
    assert not evil.exists(), "--report 硬拒後竟寫出了檔案（零寫入破線）"

    # 放行對照：同一評估、沙盒路徑 ⇒ 報告檔真的寫出來。
    good = tmp_path / "t21_report.md"
    out2, err2 = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out2), _ctx.redirect_stderr(err2):
        rc2 = cli.main(["--source-dir", str(store),
                        "--simulated-time", "2030-02-11T03:00:00+00:00",
                        "--report", str(good)])
    assert rc2 in (0, 1, 3), "沙盒路徑 --report 不得硬拒：rc=%s err=%s" % (
        rc2, err2.getvalue()[-400:])
    assert good.exists() and good.stat().st_size > 0, "放行後報告檔必須真的寫出來"
    assert "[report]" in out2.getvalue(), "寫檔後 stdout 必須回報路徑"

    # 預設（無 --report）⇒ 報告走 stdout，不寫檔。
    out3, err3 = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out3), _ctx.redirect_stderr(err3):
        rc3 = cli.main(["--source-dir", str(store),
                        "--simulated-time", "2030-02-11T03:00:00+00:00"])
    assert rc3 == rc2, "預設 stdout 與寫檔的判定必須一致：%s vs %s" % (rc3, rc2)
    assert "VERDICT" in out3.getvalue(), "預設必須把報告印到 stdout"


# ══ T22 生產三檔寫入點白名單（四驗#1） ═══════════════════════════


def test_t22_three_production_files_write_points_whitelist():
    """T22：生產三檔（nodes／edges／sidecar）寫入點白名單。

    ``src/``＋``scripts/`` 全庫 AST 掃描：凡寫呼叫（open 写模式／write_text／
    write_bytes／copy2／replace／``_append_jsonl*`` 家族）的调用段提及三檔檔名
    或檔名常數（``*_FILENAME``），即視為落在三檔上的寫入點 —— 必須恰為下述
    4 處，多一處（第二寫者）或少一處（重構搬走未登記）即轉紅。``scripts/`` 內
    必須零此類寫入點（CLI 只寫自建沙盒／顯式報告路徑，見 T21）。
    mode 口徑（六驗#1a）：Name-open 看 args[1:2]＋mode 關鍵字；Attribute-open
    （path.open(mode)）看 args[0:2]＋mode 關鍵字 —— 舊口徑會漏掉 Path.open 寫模式。
    """
    from collections import Counter as _Counter

    repo = Path(__file__).resolve().parents[2]
    name_keys = ("elevation_nodes.jsonl", "elevation_edges.jsonl",
                 "elevation_lifecycle_events.jsonl", "NODES_FILENAME",
                 "EDGES_FILENAME", "LIFECYCLE_EVENTS_FILENAME")
    write_calls = {"open", "write_text", "write_bytes", "copy2", "replace",
                   "_append_jsonl", "_append_jsonl_atomic",
                   "_append_jsonl_atomic_locked", "mkdir"}
    # 🔴 七驗#落點：mode 口徑追加 "wb"／"ab"（"w+" 沿用六驗口徑）—— 與 T22b
    #    同一集合；校準探針（見 T22b）證明三者位置參數／關鍵字兩種寫法皆命中。
    # 🔴 八驗#落點：追加 "r+b"／"xb"／"wb+"（讀寫不截斷／獨佔新建／讀寫截斷三形；
    #    與 T22b 同一集合，寫校準見 T22b）。
    write_modes = {"w", "a", "x", "xb", "wb", "ab", "w+", "a+", "r+", "w+b", "a+b",
                   "r+b", "wb+"}

    found = []
    for sub in ("src", "scripts"):
        for py in sorted((repo / sub).rglob("*.py")):
            try:
                text = py.read_text(encoding="utf-8")
                tree = ast.parse(text)
            except (SyntaxError, UnicodeDecodeError):
                continue
            parents = {}
            for node in ast.walk(tree):
                for child in ast.iter_child_nodes(node):
                    parents[child] = node
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                fname = (func.id if isinstance(func, ast.Name)
                         else func.attr if isinstance(func, ast.Attribute)
                         else None)
                if fname not in write_calls:
                    continue
                if fname == "open":
                    # 🔴 六驗#1a：Name-open（open(path, mode)）的 mode 在 args[1]；
                    #    Attribute-open（path.open(mode)／os.fdopen(fd, mode)）的
                    #    mode 首參在 args[0] —— 舊碼一律只看 args[1:2]，會把
                    #    Path.open("w") 誤判成讀者而漏網。故 Attribute 形看
                    #    args[0:2]，Name 形維持 args[1:2]（首參是路徑，看它會把
                    #    open("w") 誤判成寫者）。
                    _pos = (node.args[0:2] if isinstance(func, ast.Attribute)
                            else node.args[1:2])
                    modes = [a.value for a in _pos
                             if isinstance(a, ast.Constant)]
                    modes += [kw.value.value for kw in node.keywords
                              if kw.arg == "mode" and isinstance(kw.value, ast.Constant)]
                    if not any(isinstance(m, str) and m in write_modes
                               for m in modes):
                        continue
                seg = ast.get_source_segment(text, node) or ""
                kinds = set()
                if "NODES_FILENAME" in seg or "elevation_nodes.jsonl" in seg:
                    kinds.add("nodes")
                if "EDGES_FILENAME" in seg or "elevation_edges.jsonl" in seg:
                    kinds.add("edges")
                if ("LIFECYCLE_EVENTS_FILENAME" in seg
                        or "elevation_lifecycle_events.jsonl" in seg):
                    kinds.add("sidecar")
                if not kinds:
                    continue
                enclosing = "<module>"
                probe = node
                while probe in parents:
                    probe = parents[probe]
                    if isinstance(probe, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        enclosing = probe.name
                        break
                for kind in kinds:
                    found.append((py.relative_to(repo).as_posix(),
                                  enclosing, fname, kind))

    assert _Counter(found) == _Counter({
        ("src/inner_life/elevation_adapter.py", "_persist_result",
         "_append_jsonl", "nodes"): 1,
        ("src/inner_life/elevation_adapter.py", "_persist_result",
         "_append_jsonl", "edges"): 1,
        ("src/inner_life/elevation_adapter.py", "evaluate_lifecycle_all",
         "_append_jsonl_atomic", "sidecar"): 1,
        ("src/inner_life/elevation_adapter.py", "append_lifecycle_batch_gated",
         "_append_jsonl_atomic_locked", "sidecar"): 1,
    }), "生產三檔寫入點漂移（第二寫者或重構未登記）：%s" % sorted(set(found))


# ══ T23 ENOTDIR 走失敗路徑（四驗#2） ═════════════════════════════


@pytest.mark.asyncio
async def test_t23_nodes_enotdir_is_retryable_generation_error(
    tmp_path, monkeypatch, caplog
):
    """T23：節點路徑父級被檔案擋住（ENOTDIR）⇒ scheduler 回獨立錯誤＋
    當日鍵未耗＋故障解除後同槽可重試。

    與 T20 的差別：T20 是「同名目錄佔位」（open 直接炸 OSError）；本測試是
    「store 整個被換成檔案」—— ``path.exists()`` 對此回 False，舊碼誤當缺檔
    回 []（Windows 上 open 亦報 FileNotFoundError，不是 NotADirectoryError，
    故修法還須沿父鏈向上確認首個存在的祖先是否為目錄）。未修時排程報
    ``noop_empty`` 並耗鍵；修後走 ``generate_failed``。
    """
    from src.soul import scheduler as sched_mod

    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    store, permits = _setup_prod_store(monkeypatch, tmp_path, [p], [])

    # 反空轉：正常先確實有候選。
    probe, _, _, _ = generate_lifecycle_candidates(store_dir=store)
    assert len(probe) == 1, "必須先有候選（否則失敗形狀是空轉）"

    # ENOTDIR：store 目錄換成同名檔案 —— 節點路徑的父級不是目錄。
    nodes_bytes = (store / NODES_FILENAME).read_bytes()
    edges_bytes = (store / EDGES_FILENAME).read_bytes()
    (store / NODES_FILENAME).unlink()
    (store / EDGES_FILENAME).unlink()
    store.rmdir()
    store.write_bytes(b"not-a-directory")
    try:
        sched = sched_mod.SoulScheduler()
        with caplog.at_level("ERROR"):
            result = await sched._fire_lifecycle_eval(_night_dt())

        assert result == "generate_failed", "ENOTDIR 必須走獨立錯誤：%s" % result
        assert "生成失敗" in caplog.text
        assert "本槽 0 候選" not in caplog.text, "ENOTDIR 被報成了冪等 no-op"
        assert sched._last_lifecycle_eval_date != _night_dt().date().isoformat(), (
            "ENOTDIR 耗掉了當日冪等鍵（不可重試）"
        )
    finally:
        # 故障解除：刪檔案、重建目錄、寫回原位元組。
        store.unlink()
        store.mkdir(parents=True, exist_ok=True)
        (store / NODES_FILENAME).write_bytes(nodes_bytes)
        (store / EDGES_FILENAME).write_bytes(edges_bytes)

    # 非冪等：下一 tick 可重試 —— 簽發許可 ⇒ 整批寫入。
    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store, now_ts=_night_utc_iso()
    )
    assert len(events) == 1
    _issue_permit(permits, slot=slot, input_sha=input_sha, batch_sha=batch_sha)
    result2 = await sched._fire_lifecycle_eval(_night_dt())
    assert result2 == "appended", "ENOTDIR 不該消耗當日冪等鍵（須可重試）：%s" % result2
    assert len(_events(store)) == 1


# ══ T21b 另設資料根硬拒（五驗#1a） ═════════════════════════════


def test_t21b_report_inside_alternate_data_root_is_hard_refused(
    tmp_path, monkeypatch
):
    """T21b：``SOUL_OS_DATA_DIR`` 另設資料根內的 ``--report`` ⇒ exit 2＋零寫入。

    五驗#1a 缺口形狀：舊守門只比預設生產根＋repo 內路徑；``--source`` 指向
    他處、``--report`` 落在環境資料根內**但 source 之外**時會漏網放行（報告
    寫進另設的資料根）。新守門把本行程 env 根自動納入 ⇒ 首檢即硬拒。
    反空轉：探針確實在 source 之外（否則是 T21 已覆蓋的形狀）且檔事先不存在；
    放行對照確認同評估在根外路徑真的寫出報告。
    """
    import contextlib as _ctx
    import io as _io

    from src.paths import reset_data_root

    cli = _load_cli_module()

    alt = tmp_path / "altdata"
    store = alt / "elevation"
    _write(store, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(alt))
    reset_data_root()

    # 缺口形狀：report 在環境資料根內、但在 --source 之外。
    stray = alt / ("t21b_stray_%s.md" % uuid.uuid4().hex)
    assert not stray.exists(), "探針檔名竟已存在（前輪殘留），先清掉再跑"
    assert stray.resolve() != store.resolve()
    assert store.resolve() not in stray.resolve().parents, (
        "探針落在 source 內 —— 那是 T21 已覆蓋的形狀，不是本測試的缺口形狀"
    )
    assert cli._report_path_inside_production(stray, extra_roots=(store,)), (
        "探針未被守門認定在內（僅靠 source＋env 根即應命中）：%s" % stray
    )

    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--source-dir", str(store),
                       "--simulated-time", "2030-02-11T03:00:00+00:00",
                       "--report", str(stray)])
    assert rc == 2, "另設資料根內 --report 必須硬拒 exit 2：rc=%s err=%s" % (
        rc, err.getvalue()[-400:])
    assert "生產資料目錄" in err.getvalue(), "硬拒必須說明原因：%s" % err.getvalue()
    assert not stray.exists(), "--report 硬拒後竟寫出了檔案（零寫入破線）"

    # 放行對照：環境資料根之外 ⇒ 報告檔真的寫出來。
    good = tmp_path / "t21b_report.md"
    out2, err2 = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out2), _ctx.redirect_stderr(err2):
        rc2 = cli.main(["--source-dir", str(store),
                        "--simulated-time", "2030-02-11T03:00:00+00:00",
                        "--report", str(good)])
    assert rc2 in (0, 1, 3), "根外路徑 --report 不得硬拒：rc=%s err=%s" % (
        rc2, err2.getvalue()[-400:])
    assert good.exists() and good.stat().st_size > 0, "放行後報告檔必須真的寫出來"


# ══ T21c 預設來源分支（五驗#1a：source 省略 ⇒ runtime_store_dir） ══════


def test_t21c_report_inside_default_source_is_hard_refused(tmp_path, monkeypatch):
    """T21c：省略 ``--source-dir``（走預設 ``runtime_store_dir()`` 分支）＋
    ``--report`` 落在該預設來源內 ⇒ exit 2＋零寫入。

    鎖定 ``args.source_dir else runtime_store_dir()`` 這行預設分支：若未來重構
    把預設來源寫死成他處，本測試轉紅。全程只做路徑比對，不讀寫生產。
    """
    import contextlib as _ctx
    import io as _io

    from src.paths import reset_data_root

    cli = _load_cli_module()

    alt = tmp_path / "altdata"
    store = alt / "elevation"
    _write(store, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(alt))
    reset_data_root()
    assert cli.runtime_store_dir().resolve() == store.resolve(), (
        "預設來源未指向另設資料根（測試配錯，非守門）：%s"
        % cli.runtime_store_dir()
    )

    evil = store / ("t21c_probe_%s.md" % uuid.uuid4().hex)
    assert not evil.exists(), "探針檔名竟已存在（前輪殘留），先清掉再跑"

    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--simulated-time", "2030-02-11T03:00:00+00:00",
                       "--report", str(evil)])
    assert rc == 2, "預設來源內 --report 必須硬拒 exit 2：rc=%s err=%s" % (
        rc, err.getvalue()[-400:])
    assert "生產資料目錄" in err.getvalue(), "硬拒必須說明原因：%s" % err.getvalue()
    assert not evil.exists(), "--report 硬拒後竟寫出了檔案（零寫入破線）"


# ══ T21d 沙盒次檢（五驗#1a：report 落在本次沙盒內） ═════════════════


def test_t21d_report_inside_sandbox_is_hard_refused_at_second_check(
    tmp_path, monkeypatch
):
    """T21d：``--report`` 落在**本次沙盒**內 ⇒ 首檢放行、次檢硬拒 exit 2。

    沙盒路徑是 ``mkdtemp`` 臨時決定的，首檢時還不存在 —— 只能靠沙盒建好後的
    第二次檢查擋下（寫出後也會被 finally 的 rmtree 刪掉 ⇒ 拒收是唯一安全語意）。
    本測試把 ``mkdtemp`` 釘在已知位置，證明「首檢放行、次檢拒收」的雙層結構
    真實存在：若未來有人刪掉次檢，本測試rc 變 0/1/3 即轉紅。
    """
    import contextlib as _ctx
    import io as _io
    import tempfile as _tempfile

    cli = _load_cli_module()

    store = tmp_path / "src"
    _write(store, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])

    fixed = Path(_tempfile.gettempdir()) / ("t21d_sandbox_%s" % uuid.uuid4().hex)
    fixed.mkdir(parents=True, exist_ok=False)
    monkeypatch.setattr(cli.tempfile, "mkdtemp", lambda *a, **k: str(fixed))
    victim = fixed / "t21d_report.md"
    # 首檢視角：victim 不在來源／預設生產根／repo 內／環境根內 ⇒ 必須放行。
    assert not cli._report_path_inside_production(victim, extra_roots=(store,)), (
        "測試配錯：victim 首檢就應被拒，本測試測不到次檢：%s" % victim
    )

    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--source-dir", str(store),
                       "--simulated-time", "2030-02-11T03:00:00+00:00",
                       "--report", str(victim)])
    assert rc == 2, "沙盒內 --report 必須由次檢硬拒 exit 2：rc=%s err=%s" % (
        rc, err.getvalue()[-400:])
    assert "沙盒" in err.getvalue(), "次檢硬拒必須點名沙盒：%s" % err.getvalue()
    assert not victim.exists(), "--report 次檢硬拒後竟寫出了檔案（零寫入破線）"


# ══ T21e 陳舊快取根拒收（七驗#1b：CLI 與 adapter 共用拒收清單） ══════


def test_t21e_report_inside_stale_cached_data_root_is_hard_refused(
    tmp_path, monkeypatch
):
    """T21e：環境根變更而快取未清時，舊 ``_DATA_ROOT`` 內的 ``--report``
    ⇒ CLI 首檢硬拒 exit 2＋零寫入。

    七驗#1b 缺口形狀（CLI 側）：``src.paths.data_root()`` 是行程期快取單例；
    呼叫端把 env 切到新根卻不清快取時，舊快取值仍是真實生產根。CLI 的
    ``_production_roots()`` 必須與 adapter 側第 5 類同一語意，把已快取值一併
    列入 —— 只比 env 即時值會漏掉它（移除第 5 類的變異即轉紅：首檢放行，
    報告寫進陳舊生產根）。
    全程只做路徑比對＋拒收斷言；陽性對照顯式沙盒外路徑不受影響。

    八驗#變異論證（Mut2 靶心說明）：CLI 子行程冷啟動恆無快取 —— 全新行程的
    ``src.paths._DATA_ROOT`` 為 None，第 5 類在 CLI 層恆為空，故 CLI 層不存在
    「去掉第 5 類」的靶心；移除第 5 類的變異（Mut8B）只紅到本測試的候選斷言
    （第 5 類缺失），未進入 CLI 主流程 —— 見本票變異證據。守衛證據＝單元層
    T21e 轉紅（候選斷言）＋ T21e 本體反例（陳舊快取根行程內拒收）：兩者皆成立
    即證明第 5 類在 CLI 層生效。
    """
    import contextlib as _ctx
    import io as _io

    from src.paths import data_root as _data_root
    from src.paths import reset_data_root

    cli = _load_cli_module()

    root_a = tmp_path / "rootA"
    (root_a / "elevation").mkdir(parents=True)
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(root_a))
    reset_data_root()
    cached_a = _data_root()
    assert cached_a == root_a.resolve(), "測試配錯：快取未指向舊根：%s" % cached_a

    # 環境切到新根，刻意不清快取（模擬生產行程：env 變更，快取仍是舊根）。
    root_b = tmp_path / "rootB"
    store_b = root_b / "elevation"
    _write(store_b, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(root_b))
    assert _data_root() == cached_a, "快取應仍是舊根（否則測不到漂移形狀）"

    # 反空轉：第 5 類確實命中陳舊根（否則拒收可能是別的候選觸發的）。
    assert any(Path(c).resolve() == cached_a
               for c in cli._production_roots()), (
        "第 5 類候選缺失：陳舊快取根未被 CLI 列入")
    evil = cached_a / "elevation" / ("t21e_probe_%s.md" % uuid.uuid4().hex)
    assert not evil.exists(), "探針檔名竟已存在（前輪殘留），先清掉再跑"
    assert cli._report_path_inside_production(evil, extra_roots=(store_b,)), (
        "探針未被守門認定在內（僅靠陳舊快取根即應命中）：%s" % evil)

    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--source-dir", str(store_b),
                       "--simulated-time", "2030-02-11T03:00:00+00:00",
                       "--report", str(evil)])
    assert rc == 2, "陳舊快取根內 --report 必須硬拒 exit 2：rc=%s err=%s" % (
        rc, err.getvalue()[-400:])
    assert "生產資料目錄" in err.getvalue(), "硬拒必須說明原因：%s" % err.getvalue()
    assert not evil.exists(), "--report 硬拒後竟寫出了檔案（零寫入破線）"


# ══ T22b 運行時寫入探針（五驗：T22 的雙斷言） ═════════════════════


def test_t22b_runtime_writer_probe_matches_whitelist(tmp_path, monkeypatch):
    """T22b：運行時位元組碼探針 —— 能寫三檔的函式集合恆等於白名單；
    open 讀寫區分；雙沙盒＋CLI 落點驗證。

    與 T22（AST 全庫掃描）雙斷言，分工如下：
    - 前半探針覆蓋**非 open 寫入原語**（``_append_jsonl`` 家族／``write_text`` 等）
      —— 真正的提交路徑。CLI ``main`` 是唯一例外：``--report`` 顯式用戶路徑
      寫出（T21 守門：生產／來源／沙盒內硬拒），寫入目標由用戶顯式指定，
      從不指向生產三檔。
    - ``open``／``Path.open`` 的**寫模式**由 T22 的 AST mode 分析覆蓋（六驗#1a 起
      含 Attribute-open 的 args[0:2]）；本測試後半把同一口徑在 AST 上重跑一遍，
      把命中三檔的 open 呼叫分成讀／寫兩桶 —— 寫桶必須為空（有一處即第二寫者），
      讀桶如實記述（讀者增減是正常重構，不轉紅；但分類器必須真的看見讀者，
      否則「寫桶為空」可能是分類器瞎了 —— 故讀桶非空斷言是反空轉）。
    - 落點驗證（六驗#1a）：雙沙盒分別跑 ``evaluate_lifecycle_all`` 直寫與
      閘控提交、CLI ``--report`` 到顯式 tmp —— 解析後父目錄必須恰為顯式目標
      （不在生產候選內、不在對方來源內）；真生產根反向否定（拒收＋位元組不變）。
    多一處（第二寫者）或少一處（重構搬走未登記）即轉紅。
    """
    cli = _load_cli_module()
    from src.inner_life import elevation_adapter as _adapter

    write_prims = {"write_text", "write_bytes", "copy2", "replace",
                   "_append_jsonl", "_append_jsonl_atomic",
                   "_append_jsonl_atomic_locked", "mkdir"}
    kind_keys = (("NODES_FILENAME", "nodes"), ("EDGES_FILENAME", "edges"),
                 ("LIFECYCLE_EVENTS_FILENAME", "sidecar"))

    found = []
    for mod in (_adapter, cli):
        for attr_name in dir(mod):
            if attr_name.startswith("__"):
                continue
            obj = getattr(mod, attr_name)
            if getattr(obj, "__module__", None) != mod.__name__:
                continue
            code = getattr(obj, "__code__", None)
            if code is None:
                continue
            prims = set(code.co_names) & write_prims
            if not prims:
                continue
            consts = set(code.co_names) | {
                c for c in code.co_consts if isinstance(c, str)
            }
            kinds = {kind for key, kind in kind_keys if key in consts}
            if not kinds:
                continue
            for prim in sorted(prims):
                for kind in sorted(kinds):
                    found.append((mod.__name__, attr_name, prim, kind))

    assert sorted(found) == sorted([
        ("src.inner_life.elevation_adapter", "_persist_result",
         "_append_jsonl", "edges"),
        ("src.inner_life.elevation_adapter", "_persist_result",
         "_append_jsonl", "nodes"),
        ("src.inner_life.elevation_adapter", "append_lifecycle_batch_gated",
         "_append_jsonl_atomic_locked", "sidecar"),
        ("src.inner_life.elevation_adapter", "evaluate_lifecycle_all",
         "_append_jsonl_atomic", "sidecar"),
        ("eval_lifecycle_cli_t21", "main", "write_text", "edges"),
        ("eval_lifecycle_cli_t21", "main", "write_text", "nodes"),
        ("eval_lifecycle_cli_t21", "main", "write_text", "sidecar"),
    ]), "運行時寫入探針漂移（第二寫者或重構未登記）：%s" % sorted(found)

    # ── 六驗#1a＋七驗#落點：open 讀寫區分（AST；與 T22 同一 mode 口徑）──
    # 🔴 七驗#落點：mode 口徑追加 "wb"／"ab"（"w+" 沿用六驗口徑），位置參數與
    #    關鍵字兩種寫法皆覆蓋；校準探針先證明分類器對三者真的看得見（寫桶命中），
    #    再掃真實庫 —— 若未來有人把某模式移出集合，校準先轉紅（分類器瞎了），
    #    而不是靜默漏網。
    # 🔴 八驗#落點：追加 "r+b"／"xb"／"wb+" —— 與 T22 同一集合；寫校準同步擴到 9 探針。
    repo = Path(__file__).resolve().parents[2]
    write_modes = {"w", "a", "x", "xb", "wb", "ab", "w+", "a+", "r+", "w+b", "a+b",
                   "r+b", "wb+"}

    def _split_open_buckets(tree, text, relpath):
        """與 T22 同一 open-mode 口徑：回 (write_entries, read_entries)。"""
        w_bucket, r_bucket = [], []
        _parents = {}
        for _node in ast.walk(tree):
            for _child in ast.iter_child_nodes(_node):
                _parents[_child] = _node
        for _node in ast.walk(tree):
            if not isinstance(_node, ast.Call):
                continue
            _func = _node.func
            _fname = (_func.id if isinstance(_func, ast.Name)
                      else _func.attr if isinstance(_func, ast.Attribute)
                      else None)
            if _fname != "open":
                continue
            _pos = (_node.args[0:2] if isinstance(_func, ast.Attribute)
                    else _node.args[1:2])
            _modes = [a.value for a in _pos
                      if isinstance(a, ast.Constant)]
            _modes += [kw.value.value for kw in _node.keywords
                       if kw.arg == "mode" and isinstance(kw.value, ast.Constant)]
            _seg = ast.get_source_segment(text, _node) or ""
            _kinds = set()
            if "NODES_FILENAME" in _seg or "elevation_nodes.jsonl" in _seg:
                _kinds.add("nodes")
            if "EDGES_FILENAME" in _seg or "elevation_edges.jsonl" in _seg:
                _kinds.add("edges")
            if ("LIFECYCLE_EVENTS_FILENAME" in _seg
                    or "elevation_lifecycle_events.jsonl" in _seg):
                _kinds.add("sidecar")
            if not _kinds:
                continue
            _enclosing = "<module>"
            _probe = _node
            while _probe in _parents:
                _probe = _parents[_probe]
                if isinstance(_probe, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _enclosing = _probe.name
                    break
            _entry = (relpath, _enclosing, "open", sorted(_kinds))
            if any(isinstance(m, str) and m in write_modes for m in _modes):
                w_bucket.append(_entry)
            else:
                r_bucket.append(_entry)
        return w_bucket, r_bucket

    # —— 校準探針：wb／ab／w+ × 位置參數／關鍵字 × Name／Attribute ——
    #    （只做 ast.parse，不執行；Attribute 形用 Path(...).open(...) 真實形狀，
    #    使檔名常數落在呼叫 segment 內 —— 行尾註解不在 segment 內，寫註解無用。）
    _calib_src = (
        'open("elevation_nodes.jsonl", "wb")\n'        # Name-open，位置參數 wb
        'open("elevation_edges.jsonl", mode="ab")\n'   # Name-open，關鍵字 ab
        'open(NODES_FILENAME, "w+")\n'                 # Name-open，位置參數 w+
        'open(EDGES_FILENAME, mode="w+")\n'            # Name-open，關鍵字 w+
        'Path(NODES_FILENAME).open("wb")\n'            # Attribute-open，位置參數
        'Path(LIFECYCLE_EVENTS_FILENAME).open(mode="ab")\n'  # Attribute-open 關鍵字
        # 🔴 八驗#落點：r+b／xb／wb+ 三形（Name-open 位置／關鍵字 × Attribute-open）——
        #    與 write_modes 追加的三者一一對應；只做 ast.parse，不執行。
        'open("elevation_lifecycle_events.jsonl", "r+b")\n'  # Name-open，位置參數 r+b
        'open(NODES_FILENAME, mode="xb")\n'            # Name-open，關鍵字 xb
        'Path(EDGES_FILENAME).open("wb+")\n'           # Attribute-open，位置參數 wb+
    )
    _cal_w, _cal_r = _split_open_buckets(
        ast.parse(_calib_src), _calib_src, "<calibration>")
    assert len(_cal_w) == 9, (
        "open 寫模式校準未全命中（wb／ab／w+×位置/關鍵字×Name/Attribute＋"
        "r+b／xb／wb+ 須 9/9）："
        "寫桶=%s 讀桶=%s" % (len(_cal_w), len(_cal_r)))
    assert not _cal_r, "校準探針全是寫模式，讀桶必須為空：%s" % (_cal_r,)
    # —— 八驗#落點：讀模式校準探針（r／rb／預設讀 × 位置參數／關鍵字 ×
    #    Name／Attribute）—— 分類器必須看得見讀者：讀探針全進讀桶、寫桶為空；
    #    讀桶非空斷言是寫校準對稱的反空轉 —— 若分類器把讀模式也算成寫（或直接丟棄），
    #    此處先轉紅，而不是讓真實掃描的「寫桶為空」建立在瞎了的分類器上。
    #    （註："r+" 可寫，歸寫桶 —— 見 write_modes；此處只放純讀三形。）
    #    真實庫的讀桶維持現狀不斷言非空：生產讀經變量路徑 open（見 CLI :5053／
    #    :5084）與 read_text，字面檔名不落在呼叫 segment 內 —— 分類器按設計只認
    #    字面，讀者本就不在桶內。
    _calib_r_src = (
        'open("elevation_nodes.jsonl", "r")\n'         # Name-open，位置參數 r
        'open("elevation_edges.jsonl", mode="rb")\n'   # Name-open，關鍵字 rb
        'open(LIFECYCLE_EVENTS_FILENAME)\n'            # Name-open，預設讀（無 mode）
        'Path(EDGES_FILENAME).open("r")\n'             # Attribute-open，位置參數
        'Path(NODES_FILENAME).open(mode="rb")\n'       # Attribute-open，關鍵字
    )
    _cal_rw, _cal_rr = _split_open_buckets(
        ast.parse(_calib_r_src), _calib_r_src, "<calibration-read>")
    assert not _cal_rw, "讀模式校準誤入寫桶（讀寫誤判）：%s" % (_cal_rw,)
    assert len(_cal_rr) == 5, (
        "讀模式校準未全命中（r／rb／預設讀×位置/關鍵字×Name/Attribute 須 5/5）："
        "讀桶=%s 寫桶=%s" % (len(_cal_rr), len(_cal_rw)))

    open_write, open_read = [], []
    _n_scanned = 0
    for sub in ("src", "scripts"):
        for py in sorted((repo / sub).rglob("*.py")):
            try:
                text = py.read_text(encoding="utf-8")
                tree = ast.parse(text)
            except (SyntaxError, UnicodeDecodeError):
                continue
            _n_scanned += 1
            _w, _r = _split_open_buckets(
                tree, text, py.relative_to(repo).as_posix())
            open_write += _w
            open_read += _r
    assert _n_scanned > 0, "open 讀寫掃描零檔案（分類器空轉）"
    assert open_write == [], "三檔出現寫模式 open（白名單外寫者即紅）：%s" % open_write
    # 🔴 七驗#落點：讀桶維持讀模式放行（不轉紅；增減讀者是正常重構）。
    #    反空轉由校準探針（寫桶 6/6 命中，分類器沒瞎）＋掃描檔數（>0，掃描沒空轉）
    #    承擔，不再以「讀桶為空」誤傷正常讀者。
    assert all(e[2] == "open" and isinstance(e[3], list) for e in open_read), (
        "讀桶條目結構異常（分類器管線損壞）：%s" % open_read)

    # ── 六驗#1a：落點驗證（運行時）──
    import contextlib as _ctx
    import io as _io
    import tempfile as _tempfile

    def _prod_resolved():
        out = []
        for cand in _adapter._production_store_candidates():
            try:
                out.append(Path(cand).resolve())
            except OSError:
                continue
        return out

    def _inside_production(path):
        try:
            rp = Path(path).resolve()
        except OSError:
            return True  # 解析失敗 ⇒ 當在內處理
        return any(rp == pp or pp in rp.parents for pp in _prod_resolved())

    # 沙盒 A：evaluate_lifecycle_all 直寫 —— sidecar 父目錄恰為顯式目標。
    store_a = tmp_path / "land_a"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store_a, [p], [])
    ev_a = _adapter.evaluate_lifecycle_all(store_dir=store_a)
    assert len(ev_a) == 1, "落點驗證必須先有候選（否則零寫入是空轉）"
    landed_a = (store_a / LIFECYCLE_EVENTS_FILENAME).resolve()
    assert landed_a.parent == store_a.resolve(), "直寫落點漂移：%s" % landed_a
    assert not _inside_production(landed_a), "直寫落在生產候選內：%s" % landed_a
    # 🔴 七驗#落點：實檔落點驗證 —— 寫出實檔的 resolve 父目錄必須在 sandbox
    #    內，且 sandbox 本身在本次 tmp（sandbox/TEMP）內。
    assert tmp_path.resolve() in landed_a.parents, (
        "直寫實檔落在本輪 tmp 之外：%s" % landed_a)
    # 🔴 八驗#落點：實檔內容雜湊等於本批 batch sha（讀回驗）—— 證明落檔即本批，
    #    無多寫、無少寫、無寫壞（batch 口徑與許可綁定同一函式，ts 排除）。
    assert landed_a.exists() and landed_a.stat().st_size > 0, "直寫 sidecar 實檔缺失"
    _land_a_lines = [ln for ln in landed_a.read_text(encoding="utf-8").splitlines()
                     if ln.strip()]
    assert _land_a_lines, "直寫 sidecar 實檔為空（落點空轉）"
    _land_a_records = [json.loads(ln) for ln in _land_a_lines]
    assert lifecycle_batch_sha256(_land_a_records) == lifecycle_batch_sha256(ev_a), (
        "直寫 sidecar 內容雜湊≠本批 batch（落檔非本批）")

    # 沙盒 B：閘控提交 —— 整批寫入，sidecar 父目錄恰為顯式目標。
    store_b = tmp_path / "land_b"
    _write(store_b, [p], [])
    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store_b
    )
    assert len(events) == 1, "落點驗證必須先有候選（否則零寫入是空轉）"
    good = {
        "slot": slot, "input_snapshot_sha256": input_sha,
        "batch_sha256": batch_sha, "cli_exit": 0,
        "cli_sha256": hashlib.sha256(b"t22b-landing").hexdigest(),
    }
    ok, reason = append_lifecycle_batch_gated(
        store_dir=store_b, events=events, permit=dict(good),
        slot=slot, input_snapshot_sha256=input_sha,
    )
    assert (ok, reason) == (True, "appended")
    landed_b = (store_b / LIFECYCLE_EVENTS_FILENAME).resolve()
    assert landed_b.parent == store_b.resolve(), "閘控落點漂移：%s" % landed_b
    assert not _inside_production(landed_b), "閘控落在生產候選內：%s" % landed_b
    assert landed_b != landed_a, "雙沙盒竟落在同一檔案（隔離破線）"
    # 🔴 七驗#落點：實檔落點驗證 —— 與直寫側同口徑，父目錄在 sandbox 內、
    #    sandbox 在本輪 tmp（sandbox/TEMP）內。
    assert tmp_path.resolve() in landed_b.parents, (
        "閘控實檔落在本輪 tmp 之外：%s" % landed_b)
    # 🔴 八驗#落點：實檔內容雜湊等於本批 batch sha（讀回驗；batch_sha 本輪已知）。
    assert landed_b.exists() and landed_b.stat().st_size > 0, "閘控 sidecar 實檔缺失"
    _land_b_lines = [ln for ln in landed_b.read_text(encoding="utf-8").splitlines()
                     if ln.strip()]
    assert _land_b_lines, "閘控 sidecar 實檔為空（落點空轉）"
    _land_b_records = [json.loads(ln) for ln in _land_b_lines]
    assert lifecycle_batch_sha256(_land_b_records) == batch_sha, (
        "閘控 sidecar 內容雜湊≠本批 batch（落檔非本批）")

    # CLI 端到端：來源 S、報告 R（顯式 tmp）—— 報告父目錄恰為顯式目標，
    # 且不在來源 S 內、不在生產候選內；真 TEMP 無沙盒殘留。
    store_s = tmp_path / "land_src"
    _write(store_s, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])
    rdir = tmp_path / "land_report"
    rdir.mkdir(parents=True, exist_ok=True)
    report = rdir / "t22b_landing.md"
    # 🔴 八驗#落點：殘留快照改以 _safe_temp_dir() 回傳目錄為準 —— 舊碼用
    #    gettempdir() 可能查到另一個目錄（冷啟動快取語意不同，且該呼叫本身會在
    #    生產 TEMP 內探針寫入）；回 None（環境三者皆空）則無目錄可快照，跳過
    #    並註記（既不算過也不算破線，本輪如實記錄）。
    _snap_base = cli._safe_temp_dir()
    if _snap_base is None:
        _snap_dir, temp_before, _snap_skipped = None, set(), True
    else:
        _snap_dir = Path(_snap_base).resolve()
        temp_before = {q.name for q in _snap_dir.iterdir()}
        _snap_skipped = False
    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--source-dir", str(store_s),
                       "--simulated-time", "2030-02-11T03:00:00+00:00",
                       "--report", str(report)])
    assert rc in (0, 1, 3), "落點驗證 CLI 不得硬拒：rc=%s err=%s" % (
        rc, err.getvalue()[-400:])
    assert report.exists() and report.stat().st_size > 0, "報告必須真的寫出來"
    assert report.resolve().parent == rdir.resolve(), "報告落點漂移：%s" % report
    assert not _inside_production(report), "報告落在生產候選內：%s" % report
    assert (report.resolve() != store_s.resolve()
            and store_s.resolve() not in report.resolve().parents), (
        "報告落在本次來源內：%s" % report)
    # 🔴 七驗#落點：報告正文 VERDICT 行斷言（stdout 可得性實證）—— 同一評估
    #    再跑一次預設（無 --report）分支，stdout 必須含 VERDICT 行且與寫檔分支
    #    判定一致；寫出的報告檔正文必須含對應判定行（判定字串由 exit code 導出，
    #    PASS=0／FAIL=1／PENDING_COHORT=3，與 CLI 同口徑）。
    _verdict_word = {0: "PASS", 1: "FAIL", 3: "PENDING_COHORT"}.get(rc)
    assert _verdict_word is not None, "落點 CLI 回了非預期 exit code：%s" % rc
    _report_text = report.read_text(encoding="utf-8")
    assert ("判定：" + _verdict_word) in _report_text, (
        "報告正文缺判定行（須含「判定：%s」）：%s"
        % (_verdict_word, _report_text[-400:]))
    out3, err3 = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out3), _ctx.redirect_stderr(err3):
        rc3 = cli.main(["--source-dir", str(store_s),
                        "--simulated-time", "2030-02-11T03:00:00+00:00"])
    assert rc3 == rc, "預設 stdout 與寫檔的判定必須一致：%s vs %s" % (rc3, rc)
    assert ("VERDICT: %s" % _verdict_word) in out3.getvalue(), (
        "stdout 缺 VERDICT 行（stdout 可得性破線）：%s" % out3.getvalue()[-400:])
    if _snap_skipped:
        # 本輪 _safe_temp_dir() 回 None（TMPDIR/TEMP/TMP 皆空），無快照目錄可做；
        # 跳過殘留檢查並如實註記 —— 不視為通過，前檢零建檔斷言仍獨立生效。
        pass
    else:
        temp_after = {q.name for q in _snap_dir.iterdir()}
        leaked = {n for n in (temp_after - temp_before)
                  if n.startswith("lifecycle_cli_sandbox_")}
        assert not leaked, "CLI 沙盒殘留在 _safe_temp_dir 目錄（%s）：%s" % (
            _snap_dir, sorted(leaked))

    # 反向否定：真生產根 —— 舊入口硬拒＋三檔位元組不變（只讀，不寫一字节）。
    from src.paths import production_data_root as _prod_root

    prod_el = _prod_root() / "elevation"
    pre = {}
    for _name in (NODES_FILENAME, EDGES_FILENAME, LIFECYCLE_EVENTS_FILENAME):
        _p = prod_el / _name
        try:
            pre[_name] = _p.read_bytes()
        except OSError:
            pre[_name] = "<missing>"
    with pytest.raises(RuntimeError, match="生產"):
        _adapter.evaluate_lifecycle_all(store_dir=prod_el)
    for _name in (NODES_FILENAME, EDGES_FILENAME, LIFECYCLE_EVENTS_FILENAME):
        _p = prod_el / _name
        try:
            _cur = _p.read_bytes()
        except OSError:
            _cur = "<missing>"
        assert _cur == pre[_name], "拒收後生產檔竟有位元組變化：%s" % _name


# ══ T23a 真缺檔走正常空路（五驗#2 口徑鎖定） ══════════════════════


@pytest.mark.asyncio
async def test_t23a_true_missing_files_is_empty_noop_and_recovers_cleanly(
    tmp_path, monkeypatch, caplog
):
    """T23a：節點／邊文件真的缺檔 ⇒ 零候選正常路（``noop_empty``，非失敗）。

    與 T20／T23 的差別：那兩者是「讀錯」（失敗＋不耗鍵＋可重試）；本測試是
    「真缺檔」—— batch 為空列表雜湊（非失敗空字串），排程走冪等 no-op 正常路
    （耗當日鍵＋日誌「本槽 0 候選」）。恢復寫回後以**新實例**同槽重試 ⇒ 整批
    寫入，證明缺檔一輪未留下任何污染（無殘缺 sidecar、無中毒狀態）。
    """
    from src.paths import reset_data_root
    from src.soul import scheduler as sched_mod

    data = tmp_path / "data"
    store = data / "elevation"
    store.mkdir(parents=True)
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(data))
    reset_data_root()
    permits = tmp_path / "permits"
    permits.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(adapter.LIFECYCLE_WRITE_PERMIT_DIR_ENV, str(permits))

    # 真缺檔：兩個檔都不存在（連 _write 都不調）。
    assert not (store / NODES_FILENAME).exists()
    assert not (store / EDGES_FILENAME).exists()
    events, batch_sha, input_sha, slot = generate_lifecycle_candidates(
        store_dir=store
    )
    assert events == [], "真缺檔必須是零候選"
    assert batch_sha and batch_sha == lifecycle_batch_sha256([]), (
        "真缺檔 batch 必須是空列表雜湊（非失敗空字串）：%r" % batch_sha
    )
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists()

    sched = sched_mod.SoulScheduler()
    with caplog.at_level("INFO"):
        result = await sched._fire_lifecycle_eval(_night_dt())
    assert result == "noop_empty", "真缺檔必須走正常空路：%s" % result
    assert "本槽 0 候選" in caplog.text, "正常空路必須報冪等 no-op"
    assert sched._last_lifecycle_eval_date == _night_dt().date().isoformat(), (
        "正常空路應耗當日冪等鍵（與失敗路 T20/T23 區分）"
    )
    assert not (store / LIFECYCLE_EVENTS_FILENAME).exists(), "空路必須零寫入"

    # 恢復：寫回節點＋新實例同槽重試 ⇒ 整批寫入（無污染）。
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])
    sched2 = sched_mod.SoulScheduler()
    events2, batch_sha2, input_sha2, slot2 = generate_lifecycle_candidates(
        store_dir=store, now_ts=_night_utc_iso()
    )
    assert len(events2) == 1
    _issue_permit(permits, slot=slot2, input_sha=input_sha2, batch_sha=batch_sha2)
    result2 = await sched2._fire_lifecycle_eval(_night_dt())
    assert result2 == "appended", "缺檔恢復後新實例同槽須可寫（無污染）：%s" % result2
    assert len(_events(store)) == 1


# ══ T24 舊直寫入口結構性拒寫生產（五驗#1b） ══════════════════════


def test_t24_legacy_entrypoint_refuses_production_structurally(
    tmp_path, monkeypatch
):
    """T24：``evaluate_lifecycle_all`` 舊直寫入口不再具備生產寫入能力。

    ``store_dir`` 省略（``None``）或落在五類生產目錄任一之內 ⇒ 在任何
    try／IO 之前直接 ``raise RuntimeError``（不被 fail-closed 吞掉 ⇒ 不可能
    經舊入口寫生產）。只做路徑比對，不建檔、不讀寫生產三檔；顯式沙盒 tmp
    調用不受影響（正常評估＋只寫沙盒）。
    """
    from src.paths import production_data_root, reset_data_root

    with pytest.raises(RuntimeError, match="結構性移除"):
        adapter.evaluate_lifecycle_all(store_dir=None)
    for prod in (production_data_root(),
                 production_data_root() / ELEVATION_DIR_NAME,
                 Path(__file__).resolve().parents[2] / "data" / "elevation"):
        with pytest.raises(RuntimeError, match="生產"):
            adapter.evaluate_lifecycle_all(store_dir=prod)

    # 環境另設根：同樣拒收（鐵律 12：快取根與即時根兩邊都列，只比解析後路徑）。
    alt = tmp_path / "altdata"
    (alt / "elevation").mkdir(parents=True)
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(alt))
    reset_data_root()
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=alt)
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=alt / "elevation")

    # 六驗#1b 第 5 類（同步態）：行程已快取 _DATA_ROOT 同樣拒收，且候選含快取值。
    from src.paths import data_root as _data_root

    cached = _data_root()
    assert cached == alt.resolve(), "測試配錯：快取未指向另設根：%s" % cached
    assert any(Path(c).resolve() == cached
               for c in adapter._production_store_candidates()), (
        "第 5 類候選缺失：已快取 _DATA_ROOT 未被列入：%s" % cached)
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=cached)
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=cached / ELEVATION_DIR_NAME)

    # 陽性對照：顯式沙盒 ⇒ 正常評估、只寫沙盒。
    store = tmp_path / "sandbox"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])
    events = adapter.evaluate_lifecycle_all(store_dir=store)
    assert len(events) == 1, "顯式沙盒調用必須不受影響"
    assert (store / LIFECYCLE_EVENTS_FILENAME).exists(), "沙盒 sidecar 必須寫出"


# ══ T25 CLI 首檢前零建檔＋TEMP 前檢（六驗#1a） ═══════════════════════


def test_t25_cli_no_mkdir_before_first_check_and_temp_pinned_is_refused(
    tmp_path, monkeypatch
):
    """T25：CLI 首檢前零建檔（ghost 環境根不被建出）＋TEMP 落生產內前檢拒收。

    缺口形狀（六驗#1a 兩半，一測覆蓋）：
    (a) 舊 ``main`` 首檢前調 ``runtime_store_dir()`` → ``data_root()`` mkdir ——
        環境根指向不存在路徑（ghost）且省略 ``--source-dir`` 時，舊碼會把 ghost
        實體建出來；新碼以 ``_default_source_dir()`` 純路徑確定來源，首檢
        （來源不存在 ⇒ exit 2）在任何建檔之前，ghost 必須全程不存在。
    (b) TEMP 本就落在生產／本次來源內時，``mkdtemp`` 建出的沙盒一生下來就在
        生產裡 —— 舊碼無前檢；新碼在 ``mkdtemp`` 之前斷言 TEMP 落點，在內 ⇒
        exit 2，且生產樹位元組逐位元不變（無沙盒殘留、無報告寫出）。
    """
    import contextlib as _ctx
    import io as _io

    from src.paths import reset_data_root

    cli = _load_cli_module()
    slot = "2030-02-11T03:00:00+00:00"

    # —— (a) ghost 環境根：省略 --source-dir ⇒ exit 2，且 ghost 未被建出 ——
    ghost = tmp_path / ("ghost_%s" % uuid.uuid4().hex) / "data"
    assert not ghost.exists(), "探針路徑竟已存在（前輪殘留），先清掉再跑"
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(ghost))
    # 刻意不清快取：新碼首檢前不碰 data_root()，快取狀態不得影響「零建檔」。
    assert cli._default_source_dir().resolve() == (ghost / "elevation").resolve(), (
        "預設來源未指向 ghost 環境根（測試配錯）：%s" % cli._default_source_dir())
    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--simulated-time", slot])
    assert rc == 2, "ghost 來源必須硬拒 exit 2：rc=%s err=%s" % (
        rc, err.getvalue()[-400:])
    assert "來源目錄不存在" in err.getvalue(), "硬拒必須說明來源缺失：%s" % err.getvalue()
    assert not ghost.exists(), "首檢前竟建出了 ghost 環境根（mkdir 破線）"
    assert not ghost.parent.exists(), "首檢前竟建出了 ghost 父鏈（mkdir 破線）"

    # —— (b) TEMP 釘入生產內：mkdtemp 前 exit 2＋位元組不變 ——
    alt = tmp_path / "altdata"
    store = alt / "elevation"
    _write(store, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(alt))
    reset_data_root()
    # 解析語意鎖定：純路徑預設來源恆等於 runtime_store_dir() 的解析結果。
    assert cli._default_source_dir().resolve() == cli.runtime_store_dir().resolve(), (
        "預設來源語意漂移：%s vs %s"
        % (cli._default_source_dir(), cli.runtime_store_dir()))

    # 陽性對照：TEMP 正常時同一調用放行（證明後續拒收確由 TEMP 釘住觸發）。
    good_report = tmp_path / "t25_good.md"
    out1, err1 = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out1), _ctx.redirect_stderr(err1):
        rc1 = cli.main(["--source-dir", str(store),
                        "--simulated-time", slot,
                        "--report", str(good_report)])
    assert rc1 in (0, 1, 3), "TEMP 正常時不得硬拒：rc=%s err=%s" % (
        rc1, err1.getvalue()[-400:])
    assert good_report.exists() and good_report.stat().st_size > 0, "放行後報告必須寫出來"

    evil_temp = alt / "pytest_temp_pinned"
    evil_temp.mkdir(parents=True, exist_ok=True)
    before = {p.relative_to(alt).as_posix(): (p.read_bytes() if p.is_file() else "<dir>")
              for p in sorted(alt.rglob("*"))}
    assert cli._temp_dir_inside_production(
        temp_dir=str(evil_temp), extra_roots=(store,)), (
        "測試配錯：釘住的 TEMP 未被判定在內：%s" % evil_temp)
    # 🔴 七驗#1a：TEMP 釘住改走環境字串（TMPDIR→TEMP→TMP）—— 新碼的 TEMP
    #    前檢輸入來自 ``_safe_temp_dir()``（只讀環境），不再讀
    #    ``tempfile.tempdir`` 快取；舊的「只改快取」釘法對新碼無效（快取已無
    #    讀者），故釘環境。子行程級冷啟動實證見 T25b。
    for _k in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(_k, str(evil_temp))
    # victim 刻意放在生產／來源之外 —— 若放在 evil_temp 內，首檢（--report
    # 落生產內）會先開火，測不到 TEMP 前檢；放外面才能證明 TEMP 前檢獨立存在。
    victim = tmp_path / "t25_victim.md"
    out2, err2 = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out2), _ctx.redirect_stderr(err2):
        rc2 = cli.main(["--source-dir", str(store),
                        "--simulated-time", slot,
                        "--report", str(victim)])
    assert rc2 == 2, "TEMP 在生產內時必須 mkdtemp 前硬拒 exit 2：rc=%s err=%s" % (
        rc2, err2.getvalue()[-400:])
    assert "TEMP" in err2.getvalue(), "前檢硬拒必須點名 TEMP：%s" % err2.getvalue()
    assert not victim.exists(), "前檢硬拒後竟寫出了報告（零寫入破線）"
    after = {p.relative_to(alt).as_posix(): (p.read_bytes() if p.is_file() else "<dir>")
             for p in sorted(alt.rglob("*"))}
    assert after == before, (
        "前檢硬拒後生產樹位元組變化（沙盒殘留或寫入破線）：%s"
        % sorted(set(after) ^ set(before)))
    assert not [n for n in after if "lifecycle_cli_sandbox_" in n], (
        "沙盒殘留在生產樹內：%s"
        % [n for n in after if "lifecycle_cli_sandbox_" in n])


# ══ T25b CLI 冷啟動子行程零寫入（七驗#1a 後半） ══════════════════════


def test_t25b_cli_coldstart_subprocess_zero_write_when_temp_inside_production(
    tmp_path, monkeypatch
):
    """T25b（七驗#1a 後半）：全新子行程冷啟動 —— TEMP 釘入生產內時零寫入實證。

    缺口形狀：冷啟動（``tempfile.tempdir`` 快取為空）且 TEMP 落在生產內時，
    舊碼在 TEMP 前檢內部調 ``tempfile.gettempdir()`` —— 該呼叫會先在生產
    TEMP 內建→寫→刪探針才回傳路徑（拒絕之前已經寫過生產）。新碼的 TEMP
    前檢輸入來自 ``_safe_temp_dir()``（只讀環境字串，不調 ``gettempdir()``），
    沙盒以 ``mkdtemp(dir=safe_temp)`` 顯式建立。

    雙半實證（只許用 tmp 目錄，嚴禁碰真實生產）：
    (A) 行程內硬攔：把 ``tempfile.gettempdir`` 換成必 raise 的樁 —— 新碼全程
        不調用它（TEMP 前檢＋沙盒建立皆走 ``_safe_temp_dir`` 結果），故綠；
        回退變異（前檢改回內部調 ``gettempdir``）一調即炸 ⇒ 轉紅。
    (B) 真冷啟動子行程：以 ``.venv`` python 起**全新子行程**跑 CLI 真檔
        （不預填任何 ``tempfile.tempdir`` 快取 —— 全新行程該快取恆為空），
        環境 TEMP/TMP/TMPDIR 指向 tmp 生產根內、``--report`` 指外面 victim；
        斷言 exit 2＋前後位元組快照相同（含生產根內零新建探針殘留、
        evil_temp 目錄 mtime 不變）。
    """
    import contextlib as _ctx
    import io as _io
    import os as _os
    import subprocess as _subprocess
    import sys as _sys
    import tempfile as _tempfile

    from src.paths import reset_data_root

    cli = _load_cli_module()
    repo = Path(__file__).resolve().parents[2]
    slot = "2030-02-11T03:00:00+00:00"
    # 🔴 八驗#冷啟動：進入點快取快照 —— 拒收路徑返回後必須與此同一對象。
    _entry_tempdir = _tempfile.tempdir

    alt = tmp_path / "altdata"
    store = alt / "elevation"
    _write(store, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(alt))
    reset_data_root()

    evil_temp = alt / "pytest_temp_pinned"
    evil_temp.mkdir(parents=True, exist_ok=True)

    def _snap():
        return {p.relative_to(alt).as_posix(): (p.read_bytes() if p.is_file() else "<dir>")
                for p in sorted(alt.rglob("*"))}

    for _k in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(_k, str(evil_temp))
    assert cli._safe_temp_dir().resolve() == evil_temp.resolve(), (
        "測試配錯：_safe_temp_dir 未解析到釘住的 TEMP：%s" % cli._safe_temp_dir())
    assert cli._temp_dir_inside_production(
        temp_dir=cli._safe_temp_dir(), extra_roots=(store,)), (
        "測試配錯：釘住的 TEMP 未被判定在內：%s" % evil_temp)

    # —— (A) 行程內硬攔：新碼全程不得調用 tempfile.gettempdir ——
    def _no_gettempdir(*a, **k):
        raise AssertionError("七驗#1a 破線：TEMP 前檢調用了 tempfile.gettempdir()")
    monkeypatch.setattr(_tempfile, "gettempdir", _no_gettempdir)
    before_a = _snap()
    mtime_a = evil_temp.stat().st_mtime_ns
    victim_a = tmp_path / "t25b_victim_inner.md"
    out_a, err_a = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out_a), _ctx.redirect_stderr(err_a):
        rc_a = cli.main(["--source-dir", str(store),
                         "--simulated-time", slot,
                         "--report", str(victim_a)])
    assert rc_a == 2, "TEMP 在生產內時必須 mkdtemp 前硬拒 exit 2：rc=%s err=%s" % (
        rc_a, err_a.getvalue()[-400:])
    assert "TEMP" in err_a.getvalue(), "前檢硬拒必須點名 TEMP：%s" % err_a.getvalue()
    assert not victim_a.exists(), "前檢硬拒後竟寫出了報告（零寫入破線）"
    assert _snap() == before_a, "前檢硬拒後生產樹位元組變化（探針寫入破線）"
    assert evil_temp.stat().st_mtime_ns == mtime_a, (
        "釘住的 TEMP 目錄 mtime 變化（建→寫→刪探針破線）")
    # 🔴 八驗#冷啟動：拒收路徑返回後 tempfile.tempdir 必須與進入前同一對象
    #    （前檢＋沙盒建立全程只讀環境字串；任何探針寫入若污染快取即轉紅）。
    assert _tempfile.tempdir is _entry_tempdir, (
        "拒收路徑污染了 tempfile.tempdir 快取：%r → %r"
        % (_entry_tempdir, _tempfile.tempdir))

    # —— (B) 真冷啟動子行程（.venv python，全新行程快取恆為空）——
    _venv_py = repo / ".venv" / "Scripts" / "python.exe"
    _py = str(_venv_py) if _venv_py.exists() else _sys.executable
    _cli_path = repo / "scripts" / "eval_lifecycle_cli.py"
    before_b = _snap()
    mtime_b = evil_temp.stat().st_mtime_ns
    victim_b = tmp_path / "t25b_victim.md"
    assert not victim_b.exists(), "探針檔名竟已存在（前輪殘留），先清掉再跑"
    _env = dict(_os.environ)
    _env["SOUL_OS_DATA_DIR"] = str(alt)
    for _k in ("TMPDIR", "TEMP", "TMP"):
        _env[_k] = str(evil_temp)
    proc = _subprocess.run(
        [_py, str(_cli_path), "--source-dir", str(store),
         "--simulated-time", slot, "--report", str(victim_b)],
        env=_env, capture_output=True, timeout=180,
        cwd=str(repo),
    )
    # 子行程輸出編碼隨系統 locale（本機 cp950 讀不動 CLI 的 UTF-8 中文）——
    # 手動以 utf-8/errors=replace 解碼；斷言只依賴 ASCII（"TEMP"）與 exit code。
    _raw_err = proc.stderr if isinstance(proc.stderr, bytes) else b""
    _err_b = _raw_err.decode("utf-8", errors="replace")
    assert proc.returncode == 2, (
        "冷啟動子行程 TEMP 在生產內時必須 mkdtemp 前硬拒 exit 2：rc=%s stderr=%s"
        % (proc.returncode, _err_b[-400:]))
    assert "TEMP" in _err_b, "前檢硬拒必須點名 TEMP：%s" % _err_b
    assert not victim_b.exists(), "冷啟動前檢硬拒後竟寫出了報告（零寫入破線）"
    assert _snap() == before_b, (
        "冷啟動前檢硬拒後生產樹位元組變化（沙盒殘留或寫入破線）：%s"
        % sorted(set(_snap()) ^ set(before_b)))
    assert evil_temp.stat().st_mtime_ns == mtime_b, (
        "冷啟動後釘住的 TEMP 目錄 mtime 變化（建→寫→刪探針破線）")
    assert not [n for n in _snap() if "lifecycle_cli_sandbox_" in n], (
        "沙盒殘留在生產樹內：%s"
        % [n for n in _snap() if "lifecycle_cli_sandbox_" in n])


# ══ T25c mkdtemp dir 釘抗毒化快取（八驗#變異到端：Mut1b 的在樹守衛） ═════


def test_t25c_mkdtemp_dir_pin_survives_poisoned_tempfile_cache(
    tmp_path, monkeypatch
):
    """T25c（八驗#變異到端）：毒化 ``tempfile.tempdir`` 快取時 dir 釘仍生效。

    威脅模型：行程內某段程式把 ``tempfile.tempdir`` 指向生產內路徑（毒化快取），
    而環境 TEMP 正常。``_safe_temp_dir()`` 只讀環境字串 ⇒ 前檢通過；此時沙盒落點
    全靠 ``mkdtemp(dir=_safe_temp)`` 的 dir 釘 —— 拿掉 dir 釘（Mut1b 變異），
    mkdtemp 回落到被毒化的 ``gettempdir()``，沙盒一生下來就在生產裡（本測試的
    mkdtemp 包裝器斷言 dir 釘確實傳入：變異拿掉即紅；殘留快照為端到端旁證）。
    全程只用 tmp 目錄；生產根只做路徑比對，不建、不讀、不寫。
    """
    import contextlib as _ctx
    import io as _io
    import tempfile as _tempfile

    from src.paths import reset_data_root

    cli = _load_cli_module()
    slot = "2030-02-11T03:00:00+00:00"

    alt = tmp_path / "altdata"
    store = alt / "elevation"
    _write(store, [_node("agent_x", "新鮮規律", created_days_ago=0.0)], [])
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(alt))
    reset_data_root()

    # 環境 TEMP 正常（獨立乾淨目錄），與生產根無交集。
    normal_temp = tmp_path / "normal_temp"
    normal_temp.mkdir(parents=True, exist_ok=True)
    for _k in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(_k, str(normal_temp))
    assert cli._safe_temp_dir().resolve() == normal_temp.resolve(), (
        "測試配錯：_safe_temp_dir 未指向乾淨 TEMP：%s" % cli._safe_temp_dir())

    # 毒化行程快取：tempfile.tempdir 指向生產內路徑（模擬行程內污染）。
    poison = alt / "poisoned_temp"
    poison.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_tempfile, "tempdir", str(poison))
    assert _tempfile.gettempdir() == str(poison), "毒化未生效（測試配錯）"

    # 白盒守衛：mkdtemp 包裝器記錄 dir 釘 —— Mut1b（拿掉 dir）即紅。
    _real_mkdtemp = _tempfile.mkdtemp
    _seen = {}

    def _recording_mkdtemp(*a, **k):
        _seen["args"] = a
        _seen["kwargs"] = dict(k)
        return _real_mkdtemp(*a, **k)

    monkeypatch.setattr(_tempfile, "mkdtemp", _recording_mkdtemp)

    def _snap():
        return {p.relative_to(alt).as_posix(): (p.read_bytes() if p.is_file() else "<dir>")
                for p in sorted(alt.rglob("*"))}

    before = _snap()
    rdir = tmp_path / "t25c_report"
    rdir.mkdir(parents=True, exist_ok=True)
    report = rdir / "t25c_landing.md"
    out, err = _io.StringIO(), _io.StringIO()
    with _ctx.redirect_stdout(out), _ctx.redirect_stderr(err):
        rc = cli.main(["--source-dir", str(store),
                       "--simulated-time", slot,
                       "--report", str(report)])
    assert rc in (0, 1, 3), "TEMP 正常時不得硬拒：rc=%s err=%s" % (
        rc, err.getvalue()[-400:])
    assert report.exists() and report.stat().st_size > 0, "放行後報告必須寫出來"
    # dir 釘確實傳入且指向環境 TEMP（而非被毒化的 gettempdir）。
    assert "dir" in _seen.get("kwargs", {}), (
        "mkdtemp 未傳 dir 釘（Mut1b 形狀：回落 gettempdir 即毒化落點）")
    assert Path(_seen["kwargs"]["dir"]).resolve() == normal_temp.resolve(), (
        "mkdtemp dir 釘未指向環境 TEMP：%r" % (_seen["kwargs"].get("dir"),))
    # 端到端：生產樹零變化（沙盒生於正常 TEMP 且 finally 已清理）。
    assert _snap() == before, (
        "毒化快取下生產樹位元組變化（dir 釘失效）：%s"
        % sorted(set(_snap()) ^ set(before)))
    assert not [n for n in _snap() if "lifecycle_cli_sandbox_" in n], (
        "沙盒殘留在生產樹內：%s"
        % [n for n in _snap() if "lifecycle_cli_sandbox_" in n])
    # 毒化快取本身未被 CLI 觸碰（只讀環境，不讀寫快取）。
    assert _tempfile.tempdir == str(poison), "CLI 改寫了 tempdir 快取"


# ══ T26 快取生產根拒收（六驗#1b：環境根變更未清快取） ═══════════════


def test_t26_stale_cached_data_root_still_refused(tmp_path, monkeypatch):
    """T26：環境根變更而快取未清時，舊 ``_DATA_ROOT`` 仍是生產根 ⇒ 舊入口硬拒。

    缺口形狀（六驗#1b）：``data_root()`` 是行程期快取單例；呼叫端把 env 切到
    新根卻不清快取（生產長生命週期行程即如此 —— conftest 每測清快取，但生產
    從不清），舊快取值仍是真實生產根。只比 env 即時值會漏掉它 ⇒ 舊入口必須
    把已快取值（第 5 類候選）一併拒收。只做路徑比對＋拒收斷言，不建、不讀、
    不寫任何生產三檔；陽性對照顯式沙盒不受影響。
    """
    from src.paths import data_root as _data_root
    from src.paths import reset_data_root

    root_a = tmp_path / "rootA"
    (root_a / "elevation").mkdir(parents=True)
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(root_a))
    reset_data_root()
    cached_a = _data_root()
    assert cached_a == root_a.resolve(), "測試配錯：快取未指向舊根：%s" % cached_a

    # 環境切到新根，刻意不清快取（模擬生產行程：env 變更，快取仍是舊根）。
    root_b = tmp_path / "rootB"
    (root_b / "elevation").mkdir(parents=True)
    monkeypatch.setenv("SOUL_OS_DATA_DIR", str(root_b))
    assert _data_root() == cached_a, "快取應仍是舊根（否則測不到漂移形狀）"

    assert any(Path(c).resolve() == cached_a
               for c in adapter._production_store_candidates()), (
        "第 5 類候選缺失：漂移的舊快取根未被列入")
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=cached_a)
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=cached_a / "elevation")
    # 新根（即時值，第 4 類）同樣拒收 —— 兩邊都列，不比漂移的兩個值。
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=root_b)
    with pytest.raises(RuntimeError, match="生產"):
        adapter.evaluate_lifecycle_all(store_dir=root_b / "elevation")

    # 陽性對照：顯式沙盒 ⇒ 正常評估、只寫沙盒。
    store = tmp_path / "sandbox"
    p = _node("agent_x", "十天沒人理會的規律", created_days_ago=10.0)
    _write(store, [p], [])
    events = adapter.evaluate_lifecycle_all(store_dir=store)
    assert len(events) == 1, "顯式沙盒調用必須不受影響"
    assert (store / LIFECYCLE_EVENTS_FILENAME).exists(), "沙盒 sidecar 必須寫出"


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
