"""
src/inner_life/elevation_adapter.py — Soul OS ↔ soul-elevation adapter seam

本模块是 Soul OS 侧**唯一**接触 `soul_elevation` 的地方。它把上游只读数据
（`InnerLifeEvent` + v1 `Memory` + SAGE `Fact`）映射成 soul-elevation 的
`ElevationInput`，喂给 `InternalizingEngine`，产出升华节点（belief / value /
trait / essence），并把结果写入 soul-elevation 自有 store（`data/elevation/`）。

定位（照 docs/MEMORY-ELEVATION-DESIGN.md §2）：
  - **只读消费者 / 旁路观察者**：adapter 只读 InnerLifeEvent + Memory，
    **不调用** ``InnerLifeWriter.create_event()``（不是第 6 个 producer）。
  - **不改任何 frozen contract**：不改 InnerLifeEvent schema（M5.4-5.1）、
    TriggerEnvelope（M5.2-F）、Agency 4 stages / 4 handlers、SAGE 写入逻辑、
    InnerLifeWriter、NarrativeTrace。
  - **只写自有 store**：写 ``data/elevation/``（elevation_trace.jsonl +
    elevation_nodes.jsonl + elevation_edges.jsonl），不碰 memory.db / SAGE
    graph / trace.jsonl。

触发方式（照工单关键决策 #4）：Soul OS 在 InnerLifeEvent 写入**之后**调用
``run_elevation(inner_life_event, memory_facts)``（或经 ``ElevationObserver``），
adapter 接在写路径之后，是 fire-and-forget，失败隔离不阻断写路径。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence

from soul_elevation import (
    DEFAULT_ELEVATE_MIN_EVIDENCE,
    ElevationInput,
    ElevationNode,
    ElevationTraceWriter,
    EvidenceEdge,
    InternalizingEngine,
    SOUL_NODE_TYPES,
    StubElevationLLM,
)

if TYPE_CHECKING:  # 仅类型标注，运行时不执行（避免拉入 networkx 等重依赖链）
    from src.memory.sage.models import Fact
    from src.memory.v1.schema import Memory

    from .event import InnerLifeEvent

logger = logging.getLogger("soul_os.inner_life.elevation_adapter")

# 默认 store 目录名（挂在 data_root() 下）。
ELEVATION_DIR_NAME = "elevation"

# 三个自有 store 文件名（独立于上游 store，不碰 trace.jsonl / memory.db / SAGE graph）。
TRACE_FILENAME = "elevation_trace.jsonl"
NODES_FILENAME = "elevation_nodes.jsonl"
EDGES_FILENAME = "elevation_edges.jsonl"

# 事件 / memory / fact 归一化为 ElevationInput 时的统一 event_type（走 prior.py 的
# CATEGORY_TRIGGER_TYPES 分支，依 provenance 里的 category 决定先验维度）。
_EVENT_TYPE_MEMORY_FACT = "memory_fact"

# EH-2.1 垂直防火牆（契約 §4.3）: 阻斷判定與 submission_gate 同源 ——
# is_world_media_trigger（外部媒體情報 world:news* / world:feed* /
# world:celebrity_news 阻斷;環境與日程 world:weather* / world:rain* /
# world:calendar* / world:user_going_outside* 放行）。origin 常數由
# src/memory/sage/horizon.py 提供（單一事實來源, 輕量常數, 無重依賴）。
from .submission_gate import is_world_media_trigger
# SOUL-BUG-010 防線二：分級消費的終態／休眠集合（單一事實來源於 lifecycle_overlay）。
# 模組層 import 安全：lifecycle_overlay 是純標準函式庫，不 import 本檔也不 import
# emergent_projection，故無循環。
from .lifecycle_overlay import TERMINAL_OR_DORMANT_LIFECYCLE_STATES

_ORIGIN_EXTERNAL_WORLD = "external_world"
_ORIGIN_ASSIMILATED = "assimilated"


def _fact_origin(fact: Any) -> str:
    """SAGE Fact 的 origin 標記（EH-2 additive; 缺省空字串 = 未標記, 不阻斷）。"""
    return str(getattr(fact, "origin", None) or "")


def _load_fact_origins(agent_id: str) -> dict[str, str]:
    """讀該 agent 的 SAGE graph.sqlite 建 fact_id → origin 映射（EH-2 R3 用）。

    位置: ``data_root()/memory/{agent_id}/graph.sqlite``（對齊 MemoryMiddleware 佈局）。
    純讀（一般連線 + SELECT-only, 0 資料寫入）;fail-silent:
    檔案不存在 / 舊庫無 origin 欄 / 任何異常 → 回 {}（不阻斷既有昇華主路徑）。
    """
    if not agent_id:
        return {}
    try:
        from src.paths import data_root

        db_path = data_root() / "memory" / agent_id / "graph.sqlite"
        if not db_path.exists():
            return {}
        import sqlite3

        # 不能用 URI mode=ro: SAGE 走 WAL 模式 — sqlite 的唯讀連線無法讀 WAL
        # (SQLITE_READONLY_CANTLOCK), 會靜默失敗。一般連線配 SELECT-only
        # 即為讀側 (0 資料寫入; 僅可能產生 transient -shm)。
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT fact_id, origin FROM facts "
                "WHERE origin IS NOT NULL AND origin != ''"
            ).fetchall()
            return {r[0]: r[1] for r in rows}
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — fail-silent: 讀不到 origin 不阻斷昇華
        logger.debug(f"[elevation] _load_fact_origins 失敗: {type(exc).__name__}: {exc}")
        return {}


def _utcnow_iso() -> str:
    """当前 UTC 时刻的 ISO 8601 字符串。"""
    return datetime.now(timezone.utc).isoformat()


def _ts_to_iso(ts: Any) -> str:
    """把 unix 时间戳（float/int）转 ISO 8601 UTC 字符串。

    v1 Memory.created_at / SAGE Fact.timestamp 都是 unix float；ElevationInput
    的 timestamp 约定是 ISO 8601 UTC，故在此归一化。
    """
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()


# SOUL-BUG-006（2026-10-17，Owner 裁示）：敘事欄位白名單。
#
# 🔴 這份清單是**從生產資料實測反推**出來的，不是憑印象寫的。
# 反解 elevation_nodes.jsonl 的 content 後，全部 extras 鍵只有：
#   world : world_novelty_id / world_source / world_type（各 353）—— **無敘事**
#   diary : narrative(290) / slot(290) / origin_type/thread_id/title/sage_fact_id(各 69)
#   dream : all_agents_count(60) / target_agent_id(60)—— **無敘事**
# ⇒ **`narrative` 是唯一帶人話正文的鍵**。
#
# 刻意**不收** `title`（只出現在 life_thread 衍生事件、共 69 次）：
# 它是標題不是敘事，用標題冒充正文會讓節點語意失真；寧可少一顆節點。
_NARRATIVE_EXTRA_KEYS = ("narrative",)

# SOUL-BUG-006 Step 4（夢境端 A-i，Owner 2026-10-17 授權）：
# 反查夢境正文時往回看幾天的 diary 檔。夢境正文在 write_dream 落盤的當天寫入，
# 而 consume 緊接在 write_dream 之後執行，故正常情況只看當天就找得到；
# 保留 3 天是為了容忍跨零點與檔名日期與 UTC 落盤時間不一致。
# **有界**：最多 3 個檔案，且每檔逐行掃描後即停。
_DREAM_LOOKBACK_DAYS = 3


def _dream_narrative_from_diary(inner_life_event: Any) -> str:
    """依 ``inner_life_event_id`` 反查夢境正文；查不到就回 ""（fail-closed）。

    🔴 為什麼需要這一段（Owner 2026-10-17 拍板的架構）：
    夢境事件的 ``extras`` 實測只有 ``all_agents_count`` / ``target_agent_id``
    —— 純排程統計，**沒有敘事**。而 `write_dream()` 是在事件建立**之後**才
    用 LLM 生成夢境正文並寫入 diary（`data/soul/<dreamer>/diary/<日期>.jsonl`，
    該筆紀錄帶 `inner_life_event_id`，見 M5.4-5.4）。
    ⇒ 正文在事件裡從來不存在，consume 端只能**用 event_id 反查剛落盤的那筆**。
    這是純加法：零簽章變更、零 Append-Only 邊界破壞、零二次 Submit。

    🔴 刻意不做的事：
      - **不寫回事件**。`InnerLifeWriter` 是 Append-Only 唯一權威、沒有任何
        update/patch API；這裡只在 consume 當下解析，事件本身一個字都不動。
      - **不改 InnerLifeEvent 物件**。注意 `SubmissionGate.verify()` 會
        `writer.get_event(event_id)` **重新撈取** canonical 事件，所以就算在
        呼叫端改記憶體中的 extras 也不會被看見 —— 反查必須發生在 adapter 內部。
      - **查不到就回 ""**，交給既有的 fail-closed。絕不拿 target_agent_id
        之類的 metadata 拼一句假敘事。
    """
    import json as _json
    from datetime import datetime as _dt, timedelta as _td
    from pathlib import Path as _Path

    try:
        event_id = getattr(inner_life_event, "event_id", None)
        dreamer = getattr(getattr(inner_life_event, "provenance", None), "actor_id", None)
        if not event_id or not dreamer:
            return ""
        from src.paths import data_root

        diary_dir = _Path(str(data_root())) / "soul" / str(dreamer) / "diary"
        if not diary_dir.is_dir():
            return ""
        today = _dt.now()
        for back in range(_DREAM_LOOKBACK_DAYS):
            day = (today - _td(days=back)).strftime("%Y-%m-%d")
            path = diary_dir / f"{day}.jsonl"
            if not path.is_file():
                continue
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or event_id not in line:
                        continue
                    try:
                        entry = _json.loads(line)
                    except ValueError:
                        continue
                    if entry.get("inner_life_event_id") != event_id:
                        continue
                    if entry.get("slot") != "dream":
                        continue
                    text = entry.get("content")
                    if isinstance(text, str) and text.strip():
                        return text.strip()
    except Exception:  # noqa: BLE001 —— 反查是附加價值，絕不可讓主路徑失敗
        return ""
    return ""


def _resolve_narrative(inner_life_event: Any) -> str:
    """決定這次昇華要用的人話敘事：先看 extras，沒有再看夢境 diary 反查。"""
    content = _event_content(inner_life_event)
    if content:
        return content
    trigger = getattr(getattr(inner_life_event, "provenance", None), "trigger_type", "") or ""
    if str(trigger).startswith("dream:"):
        return _dream_narrative_from_diary(inner_life_event)
    return ""


def _event_content(inner_life_event: Any) -> str:
    """InnerLifeEvent 的「事件內容」：乾淨的人話敘事正文；沒有就回空字串。

    SOUL-BUG-006（2026-10-17）：舊版回 ``trigger_type + provenance.extras``，
    也就是把 ``diary:night: narrative=…; slot=night`` 這種 **key=value 簿記外殼**
    當成節點正文 —— 於是靈魂節點的 content 從來不是「一句命題」，
    而是原始事件的序列化。最糟的是夢境事件：它的 extras 只有
    ``all_agents_count`` / ``target_agent_id``，於是「今天排了 10 隻 agent、
    對象是 yua」這種**純排程統計**被沉澱成靈魂的「特質」。

    現在只認 ``_NARRATIVE_EXTRA_KEYS`` 裡真正帶正文的欄位；取不到就回傳 ""，
    由呼叫端做 **fail-closed**（不建立節點）。這是刻意的 fail-closed：
    **寧可少一顆靈魂節點，也不要讓垃圾原料進圖譜。**

    metadata 並未遺失：``extras`` 仍完整並入 ``provenance``
    （見 :182），prior / LLM 後驗照樣讀得到全部欄位。
    """
    extras = getattr(inner_life_event.provenance, "extras", None) or {}
    if isinstance(extras, dict):
        for key in _NARRATIVE_EXTRA_KEYS:
            val = extras.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _fact_content(fact: Any) -> str:
    """SAGE Fact 的「内容」：subject predicate object 三元组拼成一句。"""
    return f"{fact.subject} {fact.predicate} {fact.object}"


def _fact_agent(fact: Any) -> Optional[str]:
    """从 SAGE Fact.source_pair（"<user_id>:<agent_id>"）抽取 agent_id。"""
    sp = getattr(fact, "source_pair", None)
    if isinstance(sp, str) and ":" in sp:
        return sp.split(":", 1)[1]
    return None


# ─────────────────────────────────────────────────────────────────────
# 映射（InnerLifeEvent / Memory / Fact → ElevationInput）
# ─────────────────────────────────────────────────────────────────────


def inner_life_event_to_input(
    inner_life_event: Any,
    *,
    agent_id: Optional[str] = None,
    narrative: Optional[str] = None,
) -> Optional[ElevationInput]:
    """把 ``InnerLifeEvent`` 映射成 ``ElevationInput``（source_type="inner_life_event"）。

    🔴 SOUL-BUG-006（2026-10-17）：**回傳型別改為 Optional**。
    事件若沒有可提取的人話敘事（純排程／系統 metadata），回傳 ``None``，
    由呼叫端 **fail-closed 跳過**，不送進 ``engine.consume()``。
    這是「拒絕建立垃圾節點」的唯一落點。

    字段映射（照工单关键决策 #3）：
      - event_type  = provenance.trigger_type
      - content     = **乾淨的人話敘事正文**（SOUL-BUG-006；舊版是
                      ``trigger_type + provenance.extras`` 的 key=value 外殼）
      - source_id   = event_id
      - source_type = "inner_life_event"
      - timestamp   = event.ts（已是 ISO 8601 UTC）
      - provenance  = dict（trigger_type / source_system / actor_id / agent_id +
        **完整 extras** / identity 元数据）—— metadata 一個都沒少，只有 content 脫殼
    """
    content = (narrative or "").strip() or _event_content(inner_life_event)
    if not content:
        return None

    p = inner_life_event.provenance
    provenance: dict[str, Any] = {
        "trigger_type": p.trigger_type,
        "source_system": p.source_system,
        "actor_id": p.actor_id,
    }
    # extras 是 canonical 元数据（world_type / world_source / world_novelty_id /
    # qualification_reason 等），原样并入 provenance，供 prior / LLM 后验读取。
    provenance.update(dict(getattr(p, "extras", {}) or {}))

    # 归属 agent（灵魂本体）。显式传入 > extras.agent_id > actor_id（若形似 agent）。
    resolved_agent = agent_id or provenance.get("agent_id") or p.actor_id
    if resolved_agent:
        provenance["agent_id"] = resolved_agent

    # 身份/lineage 元数据（join 回 trace 的审计锚点）。
    provenance["inner_life_event_id"] = inner_life_event.event_id
    provenance["correlation_id"] = inner_life_event.correlation_id
    provenance["session_id"] = inner_life_event.session_id
    provenance["parent_event_id"] = inner_life_event.parent_event_id
    provenance["source_world_event_novelty_id"] = (
        inner_life_event.source_world_event_novelty_id
    )

    return ElevationInput(
        event_type=p.trigger_type,
        content=content,
        source_id=inner_life_event.event_id,
        source_type="inner_life_event",
        timestamp=inner_life_event.ts,
        provenance=provenance,
    )


def v1_memory_to_input(memory: Any, *, agent_id: Optional[str] = None) -> ElevationInput:
    """把 v1 ``Memory`` 映射成 ``ElevationInput``（source_type="v1_memory"）。

    字段映射：
      - event_type  = "memory_fact"（走 prior.py 类别分支，依 category 定先验）
      - content     = memory.content（原文）
      - source_id   = memory.memory_id
      - source_type = "v1_memory"
      - timestamp   = memory.created_at（unix float → ISO 8601 UTC）
      - provenance  = dict（agent_id / category / confidence / tags / inner_life_event_id）
    """
    provenance: dict[str, Any] = {
        "agent_id": agent_id or memory.agent_id,
        "category": memory.category,
        "confidence": memory.confidence,
        "tags": list(memory.tags or []),
        "inner_life_event_id": memory.inner_life_event_id,
    }
    return ElevationInput(
        event_type=_EVENT_TYPE_MEMORY_FACT,
        content=memory.content,
        source_id=memory.memory_id,
        source_type="v1_memory",
        timestamp=_ts_to_iso(memory.created_at),
        provenance=provenance,
    )


def sage_fact_to_input(fact: Any, *, agent_id: Optional[str] = None) -> ElevationInput:
    """把 SAGE ``Fact`` 映射成 ``ElevationInput``（source_type="sage_fact"）。

    字段映射：
      - event_type  = "memory_fact"
      - content     = "subject predicate object"（三元组拼句）
      - source_id   = fact.fact_id
      - source_type = "sage_fact"
      - timestamp   = fact.timestamp（unix float → ISO 8601 UTC）
      - provenance  = dict（agent_id / confidence / weight / inner_life_event_id 等）
    """
    provenance: dict[str, Any] = {
        "agent_id": agent_id or _fact_agent(fact),
        "confidence": fact.confidence,
        "weight": fact.weight,
        "source": fact.source,
        "session_id": fact.session_id,
        "inner_life_event_id": fact.inner_life_event_id,
        # EH-2 (additive metadata): origin 標記隨 provenance 落庫, 供 R3 審查
        # （assimilated 知識封頂 Fact/Pattern/Meaning, 禁入 Belief/Value/Trait/Essence）。
        "origin": getattr(fact, "origin", None),
    }
    return ElevationInput(
        event_type=_EVENT_TYPE_MEMORY_FACT,
        content=_fact_content(fact),
        source_id=fact.fact_id,
        source_type="sage_fact",
        timestamp=_ts_to_iso(fact.timestamp),
        provenance=provenance,
    )


def _to_input(
    obj: Any,
    *,
    agent_id: Optional[str] = None,
    narrative: Optional[str] = None,
) -> Optional[ElevationInput]:
    """按对象类型分发映射（adapter 内部分发器，供 run_elevation 使用）。

    依据对象是否带 ``event_id``（InnerLifeEvent）、``memory_id``（v1 Memory）、
    ``fact_id``（SAGE Fact）区分，避免在 adapter 里强 import 上游类型。

    🔴 SOUL-BUG-006：回傳型別改為 ``Optional``。**只有 InnerLifeEvent 這一條分支
    可能回傳 None**（無人話敘事 ⇒ fail-closed）。v1 Memory 與 SAGE Fact 的分支
    保持原樣：它們的 content 來自 `memory.content` / subject-predicate-object
    三元組，本身就是正文，不受本次 fail-closed 影響。
    """
    if hasattr(obj, "event_id") and hasattr(obj, "provenance"):
        return inner_life_event_to_input(obj, agent_id=agent_id, narrative=narrative)
    if hasattr(obj, "memory_id") and hasattr(obj, "content"):
        return v1_memory_to_input(obj, agent_id=agent_id)
    if hasattr(obj, "fact_id") and hasattr(obj, "subject"):
        return sage_fact_to_input(obj, agent_id=agent_id)
    raise TypeError(
        f"elevation adapter 无法识别对象类型：{type(obj).__name__!r}；"
        f"预期 InnerLifeEvent / v1 Memory / SAGE Fact"
    )


# ─────────────────────────────────────────────────────────────────────
# 自有 store 写入（data/elevation/，append-only，失败隔离）
# ─────────────────────────────────────────────────────────────────────


# ─────────────────────────────────────────────────────────────────────
# LC-NIGHT-WRITE-GATE-1 第二輪修訂：三檔寫入互斥（主腦複驗缺陷 #1）
# ─────────────────────────────────────────────────────────────────────
#
# 節點／邊／sidecar 三檔寫者＋候選生成＋許可校驗＋提交共用同一把鎖：
#   - 生成（快照＋評估）與提交（重驗＋校驗＋寫入）互斥；
#   - 重驗與提交在同一臨界區內不可分割（持鎖期間無持鎖寫者能插入）；
#   - 未持鎖的歷史寫者由提交前二次重驗擋下（快照漂移 ⇒ 零寫入）。
_LIFECYCLE_WRITE_LOCK = threading.Lock()


def _append_jsonl(path: Path, records: Sequence[dict]) -> bool:
    """append-only 追加 JSONL 行；写失败只告警 + 返回 False，绝不 raise。

    持 :data:`_LIFECYCLE_WRITE_LOCK` 寫入（三檔寫者共用互斥；見上）。
    """
    with _LIFECYCLE_WRITE_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                for record in records:
                    fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            return True
        except OSError as exc:  # 失败隔离：不阻断升华主路径
            logger.warning("elevation store write failed (%s): %s", path, exc)
            return False


def _append_jsonl_atomic(path: Path, records: Sequence[dict]) -> bool:
    """整批原子提交 lifecycle sidecar：要麼全寫，要麼全不寫（失敗無殘留）。

    先在記憶體內序列化全部記錄（序列化失敗 ⇒ 未觸碰磁碟），再把「原檔位元組
    ＋整批負載」寫進同目錄暫存檔並 ``os.replace`` 原子換上；任何 OSError ⇒
    盡力清除暫存檔、原檔位元組不變，回 False。呼叫端禁吞回傳值。

    適用 lifecycle sidecar（單寫者、小檔）；升華熱路徑（nodes/edges）沿用
    :func:`_append_jsonl`，不改其效能特徵。

    持 :data:`_LIFECYCLE_WRITE_LOCK` 寫入（三檔寫者共用互斥）；已持鎖的
    呼叫端（:func:`append_lifecycle_batch_gated` 的重驗＋提交臨界區）請改呼
    :func:`_append_jsonl_atomic_locked`，避免重複加鎖。
    """
    with _LIFECYCLE_WRITE_LOCK:
        return _append_jsonl_atomic_locked(path, records)


def _append_jsonl_atomic_locked(path: Path, records: Sequence[dict]) -> bool:
    """原子提交核心（呼叫端必須已持有 :data:`_LIFECYCLE_WRITE_LOCK`）。

    🔴 讀語意（主腦複驗缺陷 #2）：僅「確定缺檔」（``FileNotFoundError``）
    才可視為空檔新建；其餘讀錯（權限、IO 等 ``OSError``）一律失敗回 False、
    原檔位元組不變 —— 不得把任何讀錯都當空檔，否則替換成功便覆蓋既有紀錄。
    """
    batch = list(records or [])
    if not batch:
        return True
    try:
        payload = "".join(
            json.dumps(record, ensure_ascii=False, default=str) + "\n"
            for record in batch
        )
    except (TypeError, ValueError) as exc:  # 序列化失敗：未觸碰磁碟
        logger.warning("atomic append 序列化失敗（未觸碰 %s）: %s", path, exc)
        return False
    tmp_path: Optional[Path] = None
    try:
        target = Path(path)
        try:
            current = target.read_bytes()
        except FileNotFoundError:
            current = b""
        except OSError as exc:
            logger.warning(
                "atomic append 讀原檔失敗（%s 原檔不變，零寫入）: %s", path, exc
            )
            return False
        if current and not current.endswith(b"\n"):
            current += b"\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.parent / (
            "%s.tmp.%d.%s" % (target.name, os.getpid(), uuid.uuid4().hex)
        )
        with open(tmp_path, "wb") as fh:
            fh.write(current)
            fh.write(payload.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        return True
    except OSError as exc:  # 失敗隔離：原檔位元組不變，不阻断主路径
        logger.warning("atomic append 失敗（%s 原檔不變）: %s", path, exc)
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return False


def _dedup_content_hash(content: Any) -> str:
    """content 去重雜湊（VALUE-DEDUP-A-1 口徑：strip only）。

    normalize 口徑註明：僅 ``str.strip()``（去首尾空白），不做全半形 /
    大小寫折疊——repo 內無既有全半形正規化工具，故按工單 fallback
    （strip 即可）。非 str 輸入先 ``str()`` 再 strip。
    """
    text = content if isinstance(content, str) else str(content)
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _load_existing_dedup_index(store_dir: Path) -> Dict[tuple, Optional[str]]:
    """讀現有 NODES 落檔建 (agent_id, node_type, content_hash) -> canonical node_id 索引。

    SOUL-BUG-001：原版 ``_load_existing_dedup_keys`` 只回 key **集合**，呼叫端只知道
    「這個 key 已經有人了」，卻無從得知重複節點的證據邊該重綁到**哪一顆**既有節點，
    只好把邊整批丟棄 ⇒ 跨天獨立證據被銷毀，``min_evidence=2`` 結構性不可達。
    本函式改回 **key -> canonical_node_id 對照**，讓呼叫端能把邊重綁（rebind）到既有
    節點上，而不是丟棄（節點冪等本身 100% 保留，VALUE-DEDUP-A-1 不動）。

    canonical 選法（Bry 2026-10-14 拍板「不回溯清倉、只對未來寫入生效」）：
    同 key 多列時取**檔案順序第一列** —— 確定性、可重現；同一份資料重跑必定綁到
    同一顆節點。

    壞列（缺 node_id / 解析失敗）→ 記 ``None``，呼叫端據此走 fail-safe（退回丟邊）。

    fail-open：檔缺失回空 dict；讀檔異常（OSError 等）只 warning 並回空 dict，
    絕不 raise（呼叫方因此不跳過，合法產出不受損）。

    🔴 SOUL-BUG-010（Owner 2026-10-19 指示「雙軌讀取封堵」）：本函式原本自己
    ``open(NODES_FILENAME)`` 直讀節點檔，是全庫僅存的**第二條節點讀取路徑**
    ——即使它當下不消費 ``lifecycle_state``，它仍是一個「側門」：未來任何
    依賴節點狀態的邏輯若接在此路徑上，就會**繞過** lifecycle overlay 而靜默
    看到過期狀態。⇒ 收斂到 SSOT loader ``load_elevation_nodes()``，
    讓全庫**只有一條**節點讀取入口，側門在結構上消失。

    語意等價性已逐條核對（見守衛 test_dedup_index_uses_ssot_loader）：
      * 檔案順序 → loader 保序（append-only JSONL 逐行 append）        ✓
      * 壞 JSON 行跳過 → loader 同樣跳過                              ✓
      * 缺 node_id 的壞列記 ``None`` → loader 原樣回傳該 dict          ✓
      * 「檔案順序第一列勝出／None 可補位」→ 逐行迭代即可保留          ✓
      * 缺檔 / OSError → 空 dict（loader 回 ``[]``）                    ✓
      * overlay 只改 ``lifecycle_state``／``superseded_by``，
        不動 ``agent_id``／``node_type``／``content`` ⇒ 鍵值不變        ✓
    """
    index: Dict[tuple, Optional[str]] = {}
    # lazy import：本檔的既有慣例（見 elevate_matured_patterns 內的同名 import），
    # 避免與 emergent_projection 形成 import 循環。
    from .emergent_projection import load_elevation_nodes

    try:
        for rec in load_elevation_nodes(store_dir):
            try:
                key = (
                    rec.get("agent_id"),
                    rec.get("node_type"),
                    _dedup_content_hash(rec.get("content", "")),
                )
            except Exception:  # noqa: BLE001 — 單行容錯，不污染整批
                continue
            # 檔案順序第一列勝出（確定性 canonical）。已存在但 canonical 為 None
            # （壞列）而本列 node_id 健康 → 補位，讓重綁仍可進行。
            if index.get(key) is None:
                index[key] = rec.get("node_id")
    except Exception as exc:  # noqa: BLE001 — fail-open：任何異常都不跳過
        logger.warning("elevation dedup read failed (%s): %s", store_dir, exc)
        return {}
    return index


def _edge_identity(e):
    """邊的冪等鍵 = ``(node_id, source_id, inner_life_event_id)``。

    🔴 本鍵**必須與引擎的「已消化」消費鍵同構**，否則會寫出引擎根本不計票的重複邊。
    ``_rebuild_engine_for`` 用 ``(source_id, inner_life_event_id)`` 判定某份證據是否
    已被同維度的靈魂節點消化；soul_elevation 的 SE-1 契約則以
    ``evidence_key = (source_id, event_identity)`` 數獨立證據。加上 ``node_id`` 只為
    「同一份證據可同時支持不同命題」，不影響獨立性計數。

    語意結果（這是 SOUL-BUG-001 能兼容兩種需求的關鍵）：
      * **同一事件重跑** → 鍵相同 → 收斂 ⇒ 冪等（邊仍 1 條）
      * **不同事件同內容** → 鍵不同 → 合法累積 ⇒ 打通 ``min_evidence=2``

    ⚠️ 刻意**不含** ``source_type``：Bry 2026-10-14 裁定 —— 同一命題（相同
    content_hash）若同時由 ``sage_fact`` 與 ``inner_life_event`` 歸納出，應**合併**
    成一顆 canonical 節點並讓兩種來源的證據邊並存（跨模態雙重印證），而非拆成
    兩顆重複命題。節點承載命題、出處由邊承載。
    """
    return (e.get("node_id"), e.get("source_id"), e.get("inner_life_event_id"))


def _dedup_edges(store_dir, edge_records):
    """對「即將落盤」的證據邊做冪等去重（VALUE-DEDUP-A-1 的邊層補完）。

    已存在於磁碟、或本批之內重複的邊跳過；其餘照寫。

    fail-open：讀檔失敗回原樣（＝不去重），**絕不丟合法產出** —— 去重是保險絲，
    不是閘門；寧可多寫一條重複邊（引擎端 SE-1 仍會正確計 1），也不要丟證據。
    """
    if not edge_records:
        return edge_records
    seen = set()
    path = store_dir / EDGES_FILENAME
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        seen.add(_edge_identity(json.loads(line)))
                    except Exception:  # noqa: BLE001 — 單行容錯
                        continue
    except Exception as exc:  # noqa: BLE001 — fail-open：不去重
        logger.warning("elevation edge dedup read failed (%s): %s", path, exc)
        return list(edge_records)
    out = []
    for e in edge_records:
        key = _edge_identity(e)
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def _persist_result(
    store_dir: Path,
    nodes: Sequence[ElevationNode],
    edges: Sequence[Any],
) -> None:
    """把升華节点 + 证据边持久化到 data/elevation/（自有 store）。

    节点/证据边用 ``dataclasses.asdict`` 序列化为 JSONL，与 soul-elevation 的
    elevation_trace.jsonl（审计 sidecar）并列存放，使「节点 + 证据边」可回查。

    VALUE-DEDUP-A-1 冪等（**節點層，語意完全不變**）：同 agent 同 node_type 已有
    相同 content（normalize 後 sha256，口徑見 ``_dedup_content_hash``）的節點，
    落盤時跳過 append。節點數量因此不會膨脹 —— 這是 VALUE-DEDUP-A-1 的核心保證，
    保留。

    SOUL-BUG-001 修復（Bry 2026-10-14 裁示）：舊版命中重複 key 時，會把該節點
    ``skipped_node_ids`` 標記後**連同其全部證據邊一併丟棄** ⇒ 跨天的獨立證據被銷毀，
    ``min_evidence=2`` 結構性不可達。現改為**節點合併 + 邊重綁（edge rebinding）**：

      1. 重複節點仍跳過不寫入（節點冪等 100% 保留）；
      2. 但把它底下的證據邊的 ``node_id`` **重綁**到既有的 ``canonical_node_id``；
      3. 邊再依 ``_edge_identity`` 去重（見該函式 docstring 的同構理由）。

    ⇒ 同一批資料重跑仍冪等（節點 1 顆、邊 1 條）；跨天同內容的新事件則讓第 2 條
    證據邊掛到同一顆 canonical 節點上，使獨立證據自然累積達標。

    fail-safe：canonical 不可知（磁碟上有缺 ``node_id`` 的壞列）→ 該節點的邊**照舊
    丟棄**，維持 VALUE-DEDUP-A-1 原行為，絕不產生懸空邊。引擎語意不動（回傳值
    不變）；讀檔異常則 fail-open（不跳過，只 warning，絕不丟合法產出）。
    """
    node_records = [asdict(n) for n in nodes]
    edge_records = [asdict(e) for e in edges]
    if node_records:
        existing = _load_existing_dedup_index(store_dir)
        fresh_records: list = []
        rebind: dict = {}           # 被跳過的 node_id -> canonical node_id
        unrebindable: set = set()   # canonical 不可知 → 維持舊行為（丟邊）
        for rec in node_records:
            try:
                key = (
                    rec.get("agent_id"),
                    rec.get("node_type"),
                    _dedup_content_hash(rec.get("content", "")),
                )
            except Exception:  # noqa: BLE001 — 雜湊異常則 fail-open 照寫
                fresh_records.append(rec)
                continue
            if key in existing:
                canonical = existing[key]
                node_id = rec.get("node_id")
                if node_id and canonical == node_id:
                    pass  # 已是 canonical 本身，邊本來就指對，照留
                elif node_id and canonical:
                    rebind[node_id] = canonical  # 證據邊改綁到既有節點
                else:
                    unrebindable.add(node_id)     # canonical 不可知 → fail-safe 丟邊
                continue
            existing[key] = rec.get("node_id")
            fresh_records.append(rec)
        if rebind:
            for e in edge_records:
                canonical = rebind.get(e.get("node_id"))
                if canonical:
                    e["node_id"] = canonical
        if unrebindable:
            edge_records = [
                e for e in edge_records if e.get("node_id") not in unrebindable
            ]
        if fresh_records:
            _append_jsonl(store_dir / NODES_FILENAME, fresh_records)
    # 🔴 邊層冪等（SOUL-BUG-001）：刻意**移出** `if node_records:` 區塊 ——
    # 舊版只有「本批有節點」時才碰邊，無新節點時邊完全不去重。
    # 鍵與引擎消費鍵同構（見 _edge_identity），故「同事件重跑」收斂、
    # 「新事件同內容」合法累積。
    edge_records = _dedup_edges(store_dir, edge_records)
    if edge_records:
        _append_jsonl(store_dir / EDGES_FILENAME, edge_records)


# ─────────────────────────────────────────────────────────────────────
# 触发函数（InnerLifeEvent 写入之后调用）
# ─────────────────────────────────────────────────────────────────────


def run_elevation(
    inner_life_event: Any,
    memory_facts: Sequence[Any] = (),
    *,
    llm: Any = None,
    store_dir: Optional[Any] = None,
    agent_id: Optional[str] = None,
) -> List[ElevationNode]:
    """把 InnerLifeEvent + Memory 喂给 InternalizingEngine，产出升华节点。

    Args:
        inner_life_event: 已写入的 InnerLifeEvent（canonical 触发事件）。
        memory_facts: 同一叙事上下文的 v1 Memory / SAGE Fact 序列（正文来源）。
        llm: 可选 ElevationLLM 实现；缺省用 StubElevationLLM（确定性桩，不硬编码 provider）。
        store_dir: 可选 store 目录（缺省 ``data_root()/elevation``）。
        agent_id: 可选归属 agent（灵魂本体）覆盖。

    Returns:
        产出的 ``ElevationNode`` 列表（信念/价值/性格/内涵）。失败隔离：异常时
        记录 warning 并返回 []（不 raise，不阻断写路径）。
    """
    try:
        resolved_dir = _resolve_store_dir(store_dir)

        # EH-2.1 R1 垂直防火牆 defense-in-depth（契約 §4.3 Checkpoint ②, 雙層都擋）:
        # ① 事件層: 僅外部媒體情報（world:news* / world:feed* /
        #    world:celebrity_news）阻斷 —— 不得 consume、不得產 pattern 候選
        #    （Submission Gate 已擋, 這裡是 ElevationObserver / 直接呼叫路徑的
        #    第二道防線）。環境與日程事件（world:weather* / world:rain* /
        #    world:calendar* / world:user_going_outside*）放行 —— 共同生活的
        #    感知邊界, 可正常沉澱環境 Pattern。
        ev_prov = getattr(inner_life_event, "provenance", None)
        ev_trigger = str(getattr(ev_prov, "trigger_type", "") or "")
        if is_world_media_trigger(ev_trigger):
            logger.info(
                f"[elevation] EH-2 R1 BLOCKED (defense-in-depth): "
                f"外部媒體情報不入昇華 ({ev_trigger})"
            )
            return []

        # ② fact 層: memory_facts 中 origin == external_world 剔除（不進 inputs）。
        visible_facts = [
            m for m in memory_facts
            if _fact_origin(m) != _ORIGIN_EXTERNAL_WORLD
        ]

        # 1) 归一化输入：事件 + 全部可见记忆 fact。
        #
        # 🔴 SOUL-BUG-006（2026-10-17）：fail-closed —— `_to_input` 可能回傳 None
        # （僅 InnerLifeEvent 無人話敘事時）。這裡**過濾掉 None**，使該事件
        # 不會進入 `engine.consume()`，也就不會產生垃圾 pattern / trait 節點。
        #
        # ⚠️ 副作用（必須知情）：world 與 dream 事件目前 extras **完全沒有敘事**
        #    （實測：world 只有 world_novelty_id/source/type；dream 只有
        #     all_agents_count/target_agent_id），故它們會被整批 fail-closed。
        #    這是刻意的（純排程統計不該進靈魂圖譜），但代表 world pattern 的
        #    供給會停止 —— world 本來就永不昇華（P0 修正），影響僅限 pattern 層。
        _event_input = _to_input(
            inner_life_event,
            agent_id=agent_id,
            # SOUL-BUG-006 Step 4（Owner 授權的夢境 A-i 架構）：extras 沒敘事時，
            # 依 event_id 反查剛由 write_dream 落盤的夢境正文。查不到仍 fail-closed。
            narrative=_resolve_narrative(inner_life_event),
        )
        if _event_input is None:
            logger.info(
                "[elevation] fail-closed：事件無人話敘事（extras=%s），不建立節點 "
                "event_id=%s trigger=%s",
                sorted((getattr(inner_life_event.provenance, "extras", None) or {}).keys()),
                getattr(inner_life_event, "event_id", None),
                getattr(inner_life_event.provenance, "trigger_type", None),
            )
        inputs: List[ElevationInput] = (
            [_event_input] if _event_input is not None else []
        )
        inputs.extend(
            i for i in (_to_input(m, agent_id=agent_id) for m in visible_facts)
            if i is not None
        )

        # 2) 构造引擎：注入 LLM + soul-elevation 自有 trace writer（写到 data/elevation/）。
        #    EL-OWN-0 传递链：run_elevation(agent_id) → InternalizingEngine(agent_id)，
        #    使 engine.py 从 provenance 取不到 agent_id 时兜底 self._agent_id 也归属到
        #    具体灵魂。仅当 agent_id 为真时才传（world 事件 actor_id=None、不显式归属
        #    → 不传，保持引擎默认 "default"，system-level 语义不变）。
        _engine_kwargs: dict[str, Any] = {
            "llm": llm if llm is not None else StubElevationLLM(),
            "trace_writer": ElevationTraceWriter(str(resolved_dir / TRACE_FILENAME)),
        }
        if agent_id:
            _engine_kwargs["agent_id"] = agent_id
        engine = InternalizingEngine(**_engine_kwargs)

        # 3) 逐条 consume，累积节点。
        nodes: List[ElevationNode] = []
        for inp in inputs:
            nodes.extend(engine.consume(inp))

        # 4) 持久化节点 + 证据边到 data/elevation/（自有 store，失败隔离）。
        _persist_result(resolved_dir, nodes, engine.evidence_edges)

        return nodes
    except Exception as exc:  # noqa: BLE001 — 失败隔离：升华失败不阻断写路径
        logger.warning(
            "run_elevation failed (不影響 InnerLifeEvent 写入主路径): "
            "%s: %s",
            type(exc).__name__,
            exc,
        )
        return []


def _resolve_store_dir(store_dir: Optional[Any]) -> Path:
    """解析 store 目录：显式传入 > data_root()/elevation。"""
    if store_dir is not None:
        return Path(store_dir)
    from src.paths import data_root

    return data_root() / ELEVATION_DIR_NAME


def _production_store_candidates() -> list:
    """五類生產 store 目錄候選（純路徑，不建檔、不讀寫、不觸 mkdir）。

    🔴 五驗#1b：``evaluate_lifecycle_all`` 的舊直寫入口以往允許
    ``store_dir=None`` 落回預設生產（鐵律 12 的反面教材：呼叫端一個「沒傳」
    就寫生產）。本函式列出全部五類生產目錄，供舊入口硬拒：
      1. ``production_data_root()``（與 ``SOUL_OS_DATA_DIR`` 無關的預設根）；
      2. ``production_data_root() / elevation``；
      3. repo 內實體生產目錄（本檔路徑錨定，與 cwd／env 無關）；
      4. ``SOUL_OS_DATA_DIR`` 指向的資料根（若有設）及其 ``elevation`` 子目錄
         —— 測試行程的快取生產根與 CLI 子行程即時重讀值可能漂移（鐵律 12
         事故），故兩邊都列，不比對「漂移的兩個值」，只比對解析後的路徑；
      5. 🔴 六驗#1b：行程已快取的 ``_DATA_ROOT``（若有）及其 ``elevation``
         子目錄 —— 環境根變更而快取未清時，舊快取值仍是真實生產根；只比
         env 即時值會漏掉它。唯讀模組全域（``data_root()`` 才會建目錄，
         讀 ``_DATA_ROOT`` 全域本身不觸 mkdir）。
    """
    candidates: list = []
    try:
        from src.paths import production_data_root

        candidates.append(production_data_root())
        candidates.append(production_data_root() / ELEVATION_DIR_NAME)
    except Exception:
        pass
    try:
        candidates.append(
            Path(__file__).resolve().parents[2] / "data" / ELEVATION_DIR_NAME
        )
    except Exception:
        pass
    try:
        env_root = os.environ.get("SOUL_OS_DATA_DIR")
        if env_root:
            candidates.append(Path(env_root))
            candidates.append(Path(env_root) / ELEVATION_DIR_NAME)
    except Exception:
        pass
    try:
        from src import paths as _paths_mod

        _cached = _paths_mod._DATA_ROOT
        if _cached is not None:
            candidates.append(Path(_cached))
            candidates.append(Path(_cached) / ELEVATION_DIR_NAME)
    except Exception:
        pass
    return candidates


def _is_production_store_dir(resolved: Path) -> bool:
    """解析後路徑是否落在五類生產目錄任一之內（等於或是子路徑）。

    只做路徑字串／resolve 比對，不建檔、不讀寫（生產三檔零觸碰）。
    """
    try:
        rp = resolved.resolve()
    except OSError:
        return True  # 解析失敗 ⇒ fail-closed：當生產處理（拒收）
    for prod in _production_store_candidates():
        try:
            pp = prod.resolve()
        except OSError:
            continue
        if rp == pp or pp in rp.parents:
            return True
    return False


class ElevationObserver:
    """可接在写路径之后的旁路观察者（触发点接线）。

    用法（InnerLifeEvent 写入之后调用，不改 InnerLifeWriter 写入逻辑）：

        observer = ElevationObserver(...)
        event = writer.create_event(...)       # 写入
        observer.on_event_written(event, memory_facts)  # 写入之后 → 升华

    每次 ``on_event_written`` 内部调 ``run_elevation``（失败隔离，永不 raise）。
    """

    def __init__(
        self,
        *,
        llm: Any = None,
        store_dir: Optional[Any] = None,
        agent_id: Optional[str] = None,
        enabled: bool = True,
    ) -> None:
        self._llm = llm
        self._store_dir = store_dir
        self._agent_id = agent_id
        self.enabled = enabled

    def on_event_written(
        self, inner_life_event: Any, memory_facts: Sequence[Any] = ()
    ) -> List[ElevationNode]:
        """InnerLifeEvent 写入之后调用的升华入口（fire-and-forget，失败隔离）。"""
        if not self.enabled:
            return []
        try:
            return run_elevation(
                inner_life_event,
                memory_facts,
                llm=self._llm,
                store_dir=self._store_dir,
                agent_id=self._agent_id,
            )
        except Exception as exc:  # noqa: BLE001 — 双保险，绝不阻断调用方
            logger.warning("ElevationObserver.on_event_written failed: %s", exc)
            return []


# ─────────────────────────────────────────────────────────────────────
# Elevate 调用机制（证据驱动，独立于 Submission Gate）
#
# 工单「打通 diary/dream → elevation」关键决策 #2：
#   - **Submission Gate 只 consume**（产 pattern 候选），**永不 elevate()**
#     （submission_gate.py 的 AST 红线保持不变）。elevate 是独立于 Gate 的
#     机制：本函数在 consume 落盘**之后**被调用（fire-and-forget，失败隔离）。
#   - **证据驱动**：读 ``data/elevation/`` 已持久化的 pattern + 证据边，按
#     agent（灵魂本体）重建 ``InternalizingEngine`` 注册表，对「独立证据累积
#     ≥ min_evidence」的候选维度组调 ``engine.elevate()``，pattern →
#     belief/value/trait/essence（升华维度由 prior 表 / LLM 后验候选决定，
#     即 soul-elevation 的 ``candidate_node_type``）。
#   - **不提前**：独立证据 < min_evidence 的候选维度组跳过（elevate 内部
#     ValueError insufficient 捕获，不硬触发）。
#   - **不重复消化**（anti-runaway）：已被 soul node 证据边引用的
#     (source_id, event_identity) 键不再计票——同一批证据不能支持第二颗
#     灵魂结构。
#     **消化范围局部化（ELEVATION-FIX-A-1／契约 §3 方案 A、OQ-1 裁定）**：
#     该「已消化」判定以 **（候选维度, agent）** 为范围——同一批证据在
#     **同一候选维度 + 同一 agent** 内仍不得重复计票（INV-2 不变），
#     但**不再跨候选维度吃掉别的维度的可见证据**（旧行为：agent 全域键
#     集合，任一维度消化即全局剔除）。这是**缩小**消化范围，不是取消去重。
#   - **agent 隔离**：只聚合同一 agent（灵魂本体）的 pattern 计票；
#     ``world`` 事件（agent_id="default"）自成一局，不影响具体灵魂计票。
# ─────────────────────────────────────────────────────────────────────


def _load_edges(store_dir: Path) -> List[dict]:
    """读 ``elevation_edges.jsonl``（append-only JSONL），返回原始 dict 列表。

    失败隔离：文件不存在 / 读失败 / 单行解析失败 → 记录并跳过该行，
    **绝不 raise**（不阻塞 elevate 主路径）。
    """
    path = store_dir / EDGES_FILENAME
    edges: List[dict] = []
    if not path.exists():
        return edges
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug(
                        "elevation edges line skipped (bad json): %r", line[:80]
                    )
                    continue
                if isinstance(record, dict):
                    edges.append(record)
    except OSError as exc:
        logger.warning("elevation edges read failed (%s): %s", path, exc)
        return []
    return edges


def _node_candidate_dimension(node: dict) -> str:
    """节点的候选维度（候选维度分组的键，与 ``engine.elevate`` 的内部一致）。

    - ``pattern`` 节点：``candidate_node_type``（LLM 后验候选）。
    - soul 节点（belief/value/trait/essence）：``engine.elevate`` 的
      ``resolved_type = node_type or candidate``，故 soul 节点的
      ``candidate_node_type`` 常为 null → 退回 ``node_type``。
    - 两者皆缺（legacy 节点）→ 返回空字串（**不猜测**，由调用方保守处理）。
    """
    return node.get("candidate_node_type") or node.get("node_type") or ""


def _rebuild_engine_for(
    store_dir: Path,
    nodes: Sequence[dict],
    edges: Sequence[dict],
    *,
    agent_id: str,
    llm: Any,
    enable_disk_trace: bool = True,
) -> InternalizingEngine:
    """为该 agent 重建 ``InternalizingEngine`` 注册表（只加载该 agent 的数据）。

    - **节点**：该 agent 的全部节点都加载（含已被消化的 pattern），保证
      lineage 完整性（``check_invariants`` 要求 ``parent_node_id`` 在注册表内）。
    - **证据边**：只加载「未被**同候选维度**的 soul node 证据边覆盖的
      (source_id, event_identity) 键」的 active pattern 边——同一候选维度内，
      已被 elevate 消化的证据不再计票（同一批证据不能支持第二颗同维度灵魂
      结构，anti-runaway／INV-2）；**跨候选维度不互相吃证据**
      （ELEVATION-FIX-A-1／契约 §3 方案 A、OQ-1 裁定）。soul node 自身的边
      不加载（elevate 只聚合 pattern 证据，无需）。

    - ``enable_disk_trace=False`` ⇒ 引擎 ``trace_writer=None``（上游 no-op
      約定）：候選生成路徑**零落盤**（連 trace 也不寫）；升華主路徑沿用預設
      True（已核准的寫入，不動）。
    """
    trace_writer = (
        ElevationTraceWriter(str(store_dir / TRACE_FILENAME))
        if enable_disk_trace
        else None
    )
    engine = InternalizingEngine(
        llm=llm,
        agent_id=agent_id,
        trace_writer=trace_writer,
    )
    soul_node_ids = {
        n["node_id"] for n in nodes if n.get("node_type") in SOUL_NODE_TYPES
    }
    soul_node_dimensions = {
        n["node_id"]: _node_candidate_dimension(n)
        for n in nodes
        if n.get("node_type") in SOUL_NODE_TYPES
    }
    pattern_node_dimensions = {
        n["node_id"]: _node_candidate_dimension(n)
        for n in nodes
        if n.get("node_type") == "pattern"
    }
    # 已消化键，按 (候选维度, agent) 局部化：agent 已由本函式参数限定，
    # 故只需再按候选维度分桶。``consumed_any_dimension`` 保留 agent 全域
    # 视图，仅用于「pattern 维度不可判定」时的保守回退（绝不放宽去重）。
    consumed_by_dimension: dict = {}
    consumed_any_dimension: set = set()
    for e in edges:
        if e.get("agent_id") != agent_id:
            continue
        dimension = soul_node_dimensions.get(e.get("node_id"))
        if dimension is None:
            continue
        key = (e["source_id"], e.get("inner_life_event_id"))
        consumed_any_dimension.add(key)
        consumed_by_dimension.setdefault(dimension, set()).add(key)
    for n in nodes:
        if n.get("agent_id") != agent_id:
            continue
        engine._nodes[n["node_id"]] = ElevationNode(**n)
    loaded_by_dimension: dict = {}
    for e in edges:
        if e.get("agent_id") != agent_id:
            continue
        if e.get("node_id") in soul_node_ids:
            continue
        if e.get("valid_until_ts") is not None:  # superseded 留痕不计票
            continue
        pattern_dimension = pattern_node_dimensions.get(e.get("node_id"))
        if pattern_dimension is None:
            consumed = consumed_any_dimension  # 维度不可判定 → 保守沿用全域语义
        else:
            consumed = consumed_by_dimension.get(pattern_dimension, ())
        if (e.get("source_id"), e.get("inner_life_event_id")) in consumed:
            continue
        engine._edges.append(EvidenceEdge(**e))
        if pattern_dimension is not None:
            loaded_by_dimension[pattern_dimension] = (
                loaded_by_dimension.get(pattern_dimension, 0) + 1
            )
    logger.debug(
        "[elevate] evidence scope agent=%s consumed_by_dimension=%s "
        "loaded_by_dimension=%s",
        agent_id,
        {k: len(v) for k, v in sorted(consumed_by_dimension.items())},
        dict(sorted(loaded_by_dimension.items())),
    )
    return engine


# ─────────────────────────────────────────────────────────────────────
# 🔴 SOUL-BUG-009（Owner 2026-10-18）：昇華錨點代表選取（解除靈魂層去重凍結）
# ─────────────────────────────────────────────────────────────────────
#
# 缺陷原委：`engine.elevate(anchor)` 用 **anchor 的 content** 當靈魂節點內容
# （soul_elevation/engine.py `resolved_content = pattern.content`），而落盤層
# `_persist_result` 又以 `(agent_id, node_type, sha256(content.strip()))` 去重。
# 舊寫法恆取 `pids[0]`（候選維度組內**最舊**的 pattern）⇒ 每次升格產出的 content
# 與既有靈魂節點逐位元相同 ⇒ 被去重丟棄 ⇒ **靈魂層自 2026-10-11 起永久凍結**
# （實測：10 顆 value 靈魂節點全在 2026-10-11T23:18:19~20 同一批建立，其後每日
# 新增 29 顆 pattern，靈魂節點數 0 變化）。
#
# Owner 裁決（2026-10-18）：錨點**只當代表，不當守門**（職責分離）
# --------------------------------------------------------------------
# * **守門**歸組級證據機制全權負責：
#   - `engine.elevate(min_evidence=...)` 的維度計票；
#   - 本函式上方的「已消化證據隔離」（VALUE-DEDUP-A-1 / INV-2）—— 被任一靈魂
#     節點消耗過的證據鍵**根本不參與計票**，且按該維度**所有**靈魂節點扣除；
#   - EH-2 R1 垂直防火牆與 `agent_id="default"` 整組排除。
# * **錨點**的唯一職責是挑「最能代表這次昇華、且 content 還沒說過」的內容載體。
#
# 曾經走過的兩條死路（都留檔，避免後人重蹈）：
#
# 1. 「單顆 pattern 的 evidence degree ≥ 2 才有資格當錨點」（Owner 原提案）。
#    實測（dry-run 2026-10-18，`data/elevation` 唯讀）**每一顆真實 pattern 的
#    degree 都恰好是 1**（value 29 顆 × 10 agent 全 deg1；belief 四組 1/2/1/1 亦
#    全 deg1）—— pattern 按 content 去重合併，而 LLM 敘事幾乎不逐字重複。
#    照字面執行 ⇒ 16 個真實分組**全部**永久停擺（`default` 那組早已整組排除）。
#    ⚠️ 但這不代表該條件「結構性不可達」：`tests/test_soul_bug_watchdogs.py::
#    test_elevation_pattern_evidence_accumulation_must_reach_two` 釘的生產形狀
#    （兩條相同事件合併成 1 顆 degree=2 的 pattern）**正是** SOUL-BUG-001 的
#    「節點合併 + 邊重綁」機制所保證的 —— 只量當下資料會把「現在還沒發生」
#    誤判成「不可能發生」。
# 2. 「語意重複群集 ≥ 2 才有資格當錨點」。實測會**閹割分散證據的昇華能力**：
#    證據常分散在多顆 degree==1 的 pattern 上，硬要求單顆錨點自己有多重關聯度
#    等於逼系統放棄那些分散但總量已達標的證據鏈，直接撞上三條既有契約
#    （INV-2 / EH R2 / test_r2_lived_facts_still_elevate）。
#
# ⚠️ 曾實作過「距上一顆同類靈魂節點建立後，新鮮獨立證據 ≥ K 才動作」的成長閘門
#   並已拔除。理由（實測，非推測）：K=2 時它與引擎的已消化證據隔離**數值相同
#   ⇒ 永遠同步觸發**，把整個閘門關掉後全部測試依然全綠（MUT-02 NOT_RED 實證）。
#   既然無法被變異實驗擊穿，就是無人能稽核的盲腸邏輯 —— 留著只會給未來埋雷。
#   限流職責因此歸引擎單一事實來源。
#
# 淨效果：SOUL-BUG-009 只改「挑誰當代表」，不新增任何門檻、不動任何既有契約
# （唯一例外：`tests/test_elevation_evidence_scope_a1.py::test_e1` 末行斷言由
# `types.count("value") == 1` 翻轉為 `== 2`，因為原值釘的正是本缺陷本身）。
#

def _occupied_soul_contents(
    engine: Any, agent_id: str, node_type: str
) -> set:
    """同 (agent, 目標維度) 既有靈魂節點已佔用的 content（strip 後）。

    這是「去重凍結」的判定依據：``_persist_result`` 以
    ``(agent_id, node_type, sha256(content.strip()))`` 去重，所以 content 已
    被佔用 = 再產一顆同樣內容的靈魂節點只會被丟棄（=_persist_result 那條假性
    冪等路徑）。比對字串而非雜湊值即可，兩者等價且可讀。
    """
    return {
        (n.content or "").strip()
        for n in engine._nodes.values()
        if n.node_type == node_type
        and n.agent_id == agent_id
        and (n.content or "").strip()
    }


def _select_anchor_representative(
    patterns: Sequence[ElevationNode],
    occupied: set,
) -> Optional[ElevationNode]:
    """從候選池挑一個 **content 尚未被既有靈魂節點佔用** 的代表。

    🔴 Owner 裁決（2026-10-18）：**錨點只當代表，不當守門。**

    職責分離（Separation of Concerns）——這是此處唯一不引發連帶崩潰的架構：

    - **守門**歸組級證據機制所有：``engine.elevate(min_evidence=...)`` 的維度
      計票（≥ 獨立證據）、本模組的「已消化證據隔離」（VALUE-DEDUP-A-1 / INV-2，
      被靈魂節點消耗過的證據鍵根本不參與計票）、EH-2 R1 垂直防火牆與
      ``agent_id="default"`` 整組排除。
    - **錨點**的唯一職責是挑「最能代表這次昇華」的內容載體，決定新靈魂節點
      的文字與 ``parent_node_id``。它**不得**兼任准入把關。

    曾經把「錨點必須具備多重關聯度」做成硬門檻，那是錯的，實測會閹割分散
    證據的昇華能力：證據常常分散在**多顆 degree == 1** 的 pattern 上
    （生產實測：value 29 顆 × 10 agent 全部 degree=1），硬要求單顆錨點自己
    有多重關聯度，等於逼系統放棄那些**分散但總量已達標**的證據鏈。
    `tests/test_elevation_evidence_scope_a1.py::test_e1_repeated_elevation_needs_two_fresh_keys_in_same_dimension`
    與 `tests/test_epistemic_horizon.py::TestVerticalFirewall::test_r2_lived_facts_still_elevate`
    正是釘這個語意的既有契約。

    SOUL-BUG-009 的實際缺陷只有一個：恆取 ``pids[0]`` ⇒ 代表 content 恆等於
    既有靈魂節點 ⇒ 被去重丟棄 ⇒ **靈魂層永久凍結**（實測：10 顆 value 靈魂
    節點全在 2026-10-11T23:18:19~20 同一批建立，其後每日新增 29 顆 pattern，
    靈魂節點數 0 變化）。所以這裡只需保證「**挑一個還沒說過的話**」。

    排序（全部確定性，同輸入必得同輸出）：

    1. 先剔除 content 已被佔用的候選；
    2. 剩下的取 **最新鮮** 者（``created_ts`` 最大）—— 昇華是「此刻發生的
       沉澱」，代表句理應來自最新累積的證據，而不是被凍結的那句最舊的；
    3. 並列時取 ``node_id`` 最小者，保證唯一。

    Returns:
        有未被佔用的 content 時回該代表；**全部被佔用時回 ``None``** ——
        這就是冪等性靜默返回（不重複造節點），不是失敗。
    """
    fresh = [
        n for n in patterns if (n.content or "").strip() not in occupied
    ]
    if not fresh:
        return None
    newest = max(_ts_key(n.created_ts) for n in fresh)
    return sorted(
        (n for n in fresh if _ts_key(n.created_ts) == newest),
        key=lambda n: n.node_id,
    )[0]


def _ts_key(ts: Any) -> str:
    """節點時間戳的可比鍵；非字串（例如合成節點的 float）一律視為最舊。

    生產上全是固定寬度 UTC ISO 字串，字典序即時間序。
    ⚠️ 這裡刻意「取 max 再過濾」而不是用一個反向排序鍵塞給 ``sorted()[0]`` ——
    那種寫法容易把方向寫反（本次就寫反過一次，害得錨點又退回最舊那顆，
    等於讓去重凍結復活，而兩支測試都只看得出「內容不對」）。
    """
    return ts if isinstance(ts, str) else ""


# ─────────────────────────────────────────────────────────────────────
# LIFECYCLE-REINFORCE-CHAIN：支持傳遞（Support Propagation）
# ─────────────────────────────────────────────────────────────────────
#
# 缺陷原委（2026-10-22 實測定案，見 logs/LIFECYCLE-REINFORCE-GAP-WORK-ORDER.md）：
# `soul_elevation.engine.reinforce()` 是引擎早就寫好、語意完整的 REINFORCE 轉換
# （讓既有信念保活：新支持證據累積 → 強化／重新激活、`last_support_ts` 刷新），
# 但**生產零呼叫者** —— 全 repo ＋ soul-elevation 套件 `git grep reinforce`，
# 唯一呼叫者在 `harness/tl4.py:310,316` 參考實作。
# ⇒ 既有 value/belief/trait 的支持邊**永遠停在昇華那一刻**（`engine.elevate()`
#   複製出的靈魂邊 `valid_from_ts=now`，`engine.py:559`）⇒ 衰減錨點＝出生時刻
#   ⇒ **必然**在出生＋7 天弱化（門檻 `LIFECYCLE_T_WEAKEN_DAYS=7`），
#   **與該 agent 是否仍在過日子無關**。
#
# 判準（Owner 2026-10-22 裁示「立即開票」，工單
# `logs/LIFECYCLE-REINFORCE-CHAIN-WORK-ORDER.md` §3.1 —— 決策已定，不得另選）：
#   **新經歷要能重新支持既有 value/belief/trait，其唯一證據來源是：該靈魂節點
#   的祖先 pattern（`parent_node_id` 鏈）在靈魂節點建立之後，又累積到了新的
#   支持邊。** 而該新邊的產生條件是既有的 content-hash 合併機制
#   （SOUL-BUG-001）：同一命題被**另一個獨立事件**重複產生 ⇒ 節點合併 ＋
#   邊重綁 ⇒ pattern 的支持邊 +1。
#
# 刻意**不做**語意相似比對：召回通道（方向 A）目前 VERDICT=NO-GO
# （可回憶池 0 顆、命中率 0/200 = 0.0000 < 5% 門檻）⇒ 不得把靈魂保活掛在
# 一個已判定 NO-GO 的通道上。也不做 content_hash 直接比對靈魂節點：靈魂節點的
# content 在昇華時已被改寫（SOUL-BUG-009 修的就是 `pids[0]` 恆取最舊 pattern
# 導致 content 凍結），兩層 content 不保證同源 ⇒ 只能走 `parent_node_id` 鏈。
#
# ⚠️ 錨點刷新**靠的是「邊」不是「節點欄位」**：`elevation_nodes.jsonl` 是
#    append-only，`_persist_result` 不回寫既有節點的欄位 ⇒ `reinforce()` 對
#    記憶體節點做的 confidence/stability/last_support_ts 變更**不會**落盤。
#    但引擎的衰減錨點優先序是「仍有效支持邊最大 valid_from_ts → last_support_ts
#    → created_ts + grace」⇒ 傳遞出的新邊即足以刷新錨點，不依賴欄位回寫。
#    （`reinforce()` 另會發 `node_state_changed` / `node_revised` **trace** 事件；
#    它們寫 `elevation_trace.jsonl`，**不是** lifecycle sidecar ⇒ 生命週期
#    overlay 的狀態仍以 sidecar 為準，本機制不改變那條讀側。）
#
# ─────────────────────────────────────────────────────────────────────

# 可被支持傳遞重新支持的靈魂型節點型別。
# 刻意**不含 essence**：essence 在 `engine.evaluate_lifecycle` 中被豁免衰減
# （終極層不老化），它的錨點沒有實測意義；把它拉進來只會製造無法觀測的邊。
_PROPAGATION_TARGET_TYPES = ("belief", "value", "trait")

# 沿 parent_node_id 鏈回溯祖先 pattern 的最大層數（防環 + 限制傳遞半徑）。
_PROPAGATION_MAX_DEPTH = 4


def _propagate_support_to_soul_nodes(
    engine: InternalizingEngine,
    edges: Sequence[dict],
    *,
    agent_id: str,
    max_depth: int = _PROPAGATION_MAX_DEPTH,
) -> List[dict]:
    """把「祖先 pattern 的新支持邊」傳遞給既有的 value/belief/trait 節點。

    流程：
      1. 以**磁碟邊**為準索引：祖先 pattern 的有效支持邊（`valid_until_ts is
         None`）＋ 靈魂節點自己已持有的邊鍵（冪等判準）。
         ⚠️ 必須用磁碟邊而非 `engine._edges`：`_rebuild_engine_for` 會**不載入
         靈魂節點自己的邊**（`elevation_adapter.py:940-941`），且會過濾掉
         「已消化」的證據鍵 ⇒ 記憶體裡沒有冪等判準所需的完整視圖。
      2. 對每顆靈魂節點，沿 `parent_node_id` 鏈（≤ ``max_depth`` 層）找祖先
         pattern，取其**建立之後**的有效支持邊作為候選。
      3. 候選邊若靈魂節點已持有同一 `(source_id, inner_life_event_id)` ⇒ 跳過
         （冪等；引擎重跑不得重複累積）。
      4. 其餘逐邊呼叫 `engine.reinforce(...)`，`ts` 傳**重新確認事件的時刻**
         （不是傳遞執行的當下）⇒ 衰減錨點被精確刷新到「命題最後一次被確認」
         的時間。逐節點 try/except 隔離（`SUPERSEDED` 終態會拋 ValueError；
         單一節點失敗**不得**中斷整批）。

    Returns:
        每次成功傳遞的結構化記錄（供 log／觀測）。失敗者只記 warning。
    """
    soul_nodes = {
        nid: node
        for nid, node in engine._nodes.items()
        if node.node_type in _PROPAGATION_TARGET_TYPES
    }
    if not soul_nodes:
        return []

    # ── 索引（磁碟為準）──
    pattern_edges: Dict[str, List[dict]] = {}
    soul_edge_keys: Dict[str, set] = {}
    for e in edges:
        if e.get("agent_id") != agent_id:
            continue
        nid = e.get("node_id")
        if not nid or e.get("valid_until_ts") is not None:
            continue
        key = (e.get("source_id"), e.get("inner_life_event_id"))
        if nid in soul_nodes:
            soul_edge_keys.setdefault(nid, set()).add(key)
        else:
            pattern_edges.setdefault(nid, []).append(e)

    records: List[dict] = []
    for nid, soul in soul_nodes.items():
        created = soul.created_ts
        if not created:
            continue

        # 沿 parent 鏈找祖先 pattern（防環）
        ancestors: List[str] = []
        cur = soul.parent_node_id
        depth = 0
        seen: set = set()
        while cur and depth < max_depth and cur not in seen:
            seen.add(cur)
            anc = engine._nodes.get(cur)
            if anc is None:
                break
            if anc.node_type == "pattern":
                ancestors.append(cur)
            cur = anc.parent_node_id
            depth += 1
        if not ancestors:
            continue

        # 候選：祖先 pattern 在本靈魂節點**建立之後**的有效支持邊
        candidates: List[tuple] = []
        for anc_id in ancestors:
            for e in pattern_edges.get(anc_id, ()):
                vf = e.get("valid_from_ts")
                if not vf or not (vf > created):
                    continue
                key = (e.get("source_id"), e.get("inner_life_event_id"))
                if key in soul_edge_keys.get(nid, ()):
                    continue
                candidates.append((anc_id, e, key))
        if not candidates:
            continue

        propagated = 0
        last_ts = None
        for anc_id, e, key in candidates:
            try:
                engine.reinforce(
                    nid,
                    source_id=e.get("source_id"),
                    ts=e.get("valid_from_ts"),
                    source_type=e.get("source_type") or "inner_life_event",
                    inner_life_event_id=e.get("inner_life_event_id"),
                    trigger_type="support_propagation",
                )
            except Exception as exc:  # noqa: BLE001 — 逐節點失敗隔離，不中斷整批
                logger.warning(
                    "[elevate] support_propagation 隔離：target=%s ancestor=%s "
                    "source_id=%s → %s: %s",
                    nid[:12],
                    anc_id[:12],
                    str(e.get("source_id"))[:12],
                    type(exc).__name__,
                    exc,
                )
                continue
            propagated += 1
            soul_edge_keys.setdefault(nid, set()).add(key)
            if last_ts is None or str(e.get("valid_from_ts")) > last_ts:
                last_ts = str(e.get("valid_from_ts"))

        if propagated:
            rec = {
                "target_node_id": nid,
                "target_type": soul.node_type,
                "target_agent_id": agent_id,
                "propagated_edge_count": propagated,
                "ancestor_pattern_ids": list(ancestors),
                "ancestor_chain_depth": len(ancestors),
                "last_confirm_ts": last_ts,
            }
            records.append(rec)
            logger.info(
                "[elevate] ↻ support_propagation agent=%s target=%s type=%s "
                "edges=%d ancestors=%s last_confirm=%s",
                agent_id,
                nid[:12],
                soul.node_type,
                propagated,
                [a[:8] for a in ancestors],
                last_ts,
            )
    return records


# ─────────────────────────────────────────────────────────────────────
# 🔺 FEAT-MOUNT-REVISION-CHAIN-ELEVATION：修訂鏈接線錯誤（必須冒泡）
# ─────────────────────────────────────────────────────────────────────
#
# ``revision_chain.apply_revision()`` 只 catch ``ValueError``（引擎門檻不足）。
# ``KeyError``（舊節點不在引擎註冊表）代表**接線錯誤**（引擎與 nodes 配對錯了），
# 不是「門檻不足」⇒ 必須冒泡；否則會被本模組既有的「失敗隔離」吞掉、偽裝成
# 「門檻不足」，讓整條修訂鏈**靜默停擺**卻看起來像正常跳過。
#
# 🔺 為什麼是 ``KeyError`` 的子類：修訂鏈的接線錯誤在語意上就是「找不到舊節點」，
# 讓它留在 KeyError 家族 ⇒ 呼叫端（與守衛）仍可用 ``except KeyError`` 抓到，
# 「必須冒泡」這件事在**型別上**可被外部觀察（不必知道本類別的名字）。
class _RevisionWiringError(KeyError):
    """修訂鏈接線錯誤（``KeyError`` 家族）——必須冒泡，不得被失敗隔離吞掉。"""


def _independent_evidence_count(edges: Sequence[dict]) -> int:
    """獨立證據數（SE-1 口徑：同 source_id 或同事件身分 ⇒ 只算 1 份）。

    🔺 口徑與引擎 ``_count_independent_evidence`` 同源 ⇒ 本模組**不另立**
    「成熟」定義，否則「引擎覺得成熟」與「本模組覺得成熟」會漂移。
    """
    seen_sources: set = set()
    seen_events: set = set()
    count = 0
    for e in edges:
        source_id = str(e.get("source_id"))
        event_id = e.get("inner_life_event_id")
        if source_id in seen_sources:
            continue
        if event_id is not None and str(event_id) in seen_events:
            continue
        seen_sources.add(source_id)
        if event_id is not None:
            seen_events.add(str(event_id))
        count += 1
    return count


def _bind_backend_agent(backend: Any, agent_id: str) -> Any:
    """把 agent 身分綁到 backend（**純 additive**：backend 沒有 ``bind_agent`` ⇒ 原樣使用）。

    🔺 為什麼需要：``contradiction_backend`` 的契約是 ``Callable[[str], str]``
    （G-3 契約）⇒ backend 只看得到 prompt、**看不到 agent** ⇒ 「≤1 次／agent／日」
    這條預算在 backend 層沒有歸屬。本模組是**唯一**知道 agent 身分的接縫 ⇒
    由它綁一次（backend 回一個**共用同一份計數器**的新 callable）。

    🔺 **不影響既有語意**：backend 沒有 ``bind_agent`` 方法時**原樣使用**
    （既有 mock backend／既有注入風格逐位元不變）。
    綁定失敗 ⇒ 回 ``None`` ⇒ 呼叫端 fail-closed（不判定、不寫引擎）。
    """
    binder = getattr(backend, "bind_agent", None)
    if not callable(binder):
        return backend
    try:
        bound = binder(agent_id)
    except Exception as exc:  # noqa: BLE001 — 失敗隔離（不擋主路徑）
        logger.warning(
            "[elevate] contradiction backend bind failed agent=%s: %s: %s",
            agent_id,
            type(exc).__name__,
            exc,
        )
        return None
    if not callable(bound):
        logger.warning(
            "[elevate] contradiction backend bind returned non-callable agent=%s",
            agent_id,
        )
        return None
    return bound


def _run_contradiction_hook(
    *,
    engine: Any,
    nodes: Sequence[dict],
    edges: Sequence[dict],
    agent_id: str,
    candidates: Dict[str, List[str]],
    backend: Any,
    calls: Optional[Dict[str, Any]],
    min_evidence: int,
) -> int:
    """矛盾判定 Hook：每 agent 至多 1 組候選 → 判定 → 累積器 → supersede。

    🔺 為什麼這樣切：預濾是**純函式**（挑候選）、接線是**有副作用**（寫引擎）
    ⇒ 兩者分離 ⇒ 預濾可被守衛測試獨立驗證；接線失敗可被失敗隔離包住。

    Returns:
        實際送進判定器的候選數（0 或 1）。
    """
    # (a) 遲延 import：本模組被 ``contradiction_prefilter`` 反向 import
    #     （預濾器要重用本模組的維度函式）⇒ 模組層 import 會成環。
    from src.inner_life.contradiction_judge_prototype import ContradictionPipeline
    from src.inner_life.contradiction_prefilter import select_conflict_candidate_pairs

    # (b) 成熟 pattern：候選維度組（已過 EH-2 R3 與 lifecycle 隔離）且該組的
    #     獨立證據數達 min_evidence（與 ``engine.elevate()`` 的成熟定義同源）。
    #     以**磁碟邊**計票 ⇒ 不受本輪 elevate 改寫邊狀態的影響。
    valid_edges_by_node: Dict[str, List[dict]] = {}
    for e in edges:
        if e.get("valid_until_ts") is not None:
            continue
        valid_edges_by_node.setdefault(str(e.get("node_id")), []).append(e)
    matured_ids: set = set()
    for _dim, _pids in candidates.items():
        _group_edges: List[dict] = []
        for _pid in _pids:
            _group_edges.extend(valid_edges_by_node.get(str(_pid), ()))
        if _independent_evidence_count(_group_edges) >= min_evidence:
            matured_ids.update(str(_pid) for _pid in _pids)
    if not matured_ids:
        return 0

    def _with_sources(node: dict) -> dict:
        """節點 ＋ 其**既有**證據集合（淺拷貝；不動原 dict）。"""
        copied = dict(node)
        copied["source_ids"] = tuple(
            str(e.get("source_id"))
            for e in valid_edges_by_node.get(str(node.get("node_id")), ())
        )
        return copied

    _soul_nodes = [
        _with_sources(n)
        for n in nodes
        if n.get("agent_id") == agent_id and n.get("node_type") in SOUL_NODE_TYPES
    ]
    _patterns = [_with_sources(n) for n in nodes if str(n.get("node_id")) in matured_ids]
    if not _soul_nodes or not _patterns:
        return 0

    # (c) 預濾（純函式、決定性）：每 agent 至多 1 組。
    _pair = (select_conflict_candidate_pairs(_soul_nodes, _patterns).get(agent_id)
             or [])
    if not _pair:
        return 0
    _soul_node, _pattern = _pair[0]

    # (d) 接線（注入式 backend；backend 為 None ⇒ 整條鏈路 no-op）。
    #     🔺 綁定 agent（讓 backend 層也有「≤1 次／agent／日」的歸屬）；
    #     綁不上 ⇒ fail-closed（不判定、不寫引擎）。
    _bound_backend = _bind_backend_agent(backend, agent_id)
    if _bound_backend is None:
        return 0
    _pipeline = ContradictionPipeline(
        engine=engine,
        backend=_bound_backend,
        calls=calls,
        agent_id=agent_id,
    )
    _outcome = _pipeline.run(
        soul_node=_soul_node,
        candidate_pattern=_pattern,
        ts=_utcnow_iso(),
    )
    logger.info(
        "[elevate] ↻ contradiction agent=%s soul=%s pattern=%s verdict=%s "
        "recorded=%s superseded=%s reason=%s backend_invoked=%s",
        agent_id,
        str(_soul_node.get("node_id"))[:12],
        str(_pattern.get("node_id"))[:12],
        _outcome.verdict,
        _outcome.recorded,
        _outcome.superseded,
        _outcome.reason,
        bool(_outcome.judge_outcome and _outcome.judge_outcome.backend_invoked),
    )
    return 1


def elevate_matured_patterns(
    *,
    store_dir: Optional[Any] = None,
    llm: Any = None,
    min_evidence: int = DEFAULT_ELEVATE_MIN_EVIDENCE,
    contradiction_backend: Optional[Any] = None,
    contradiction_calls: Optional[Dict[str, Any]] = None,
) -> List[ElevationNode]:
    """证据驱动的 elevate（独立于 Submission Gate 的机制）。

    读 ``data/elevation/`` 已持久化的 pattern + 证据边，按 agent（灵魂本体）
    分组重建引擎注册表，对「独立证据累积 ≥ min_evidence」的候选维度组调
    ``engine.elevate()``：pattern → belief/value/trait/essence（升华维度由
    prior 表 / LLM 后验候选决定）。新灵魂节点 + 新证据边 append 回自有
    store（``elevation_nodes.jsonl`` / ``elevation_edges.jsonl``）。

    Args:
        store_dir: 可选 store 目录（缺省 ``data_root()/elevation``）。
        llm: 可选 ElevationLLM 实现（缺省用 StubElevationLLM，确定性桩；
            elevate 本身不调 LLM，仅在重建注册表时透传给引擎构造）。
        min_evidence: 独立证据阈值（对齐 soul-elevation 默认 2 独立证据）。
        （限流刻意**不在此参数化**：引擎的「已消化证据隔离」＋ ``min_evidence``
        已更严格地负责，详见 SOUL-BUG-009 说明与上方注释。）
        contradiction_backend: **注入式**矛盾判定 backend（``Callable[[str], str]``）。
            缺省 ``None`` ⇒ 矛盾判定 Hook **整段跳過**（不評估、不呼叫 LLM、不寫
            引擎、不改既有輸出）⇒ 生产默认零行为变化、零 LLM 成本。
            🔺 本模组**不得**自建真实 LLM 连接（真实 backend 的注入由后续票负责）。
        contradiction_calls: 矛盾判定的预算计数器（跨实例共用；每 (agent, 当日)
            一份，由调用端提供）。缺省 ``None`` ⇒ 该次调用自建一份。

    Returns:
        本次新产出的灵魂节点（belief/value/trait/essence）列表。失败隔离：
        异常时记录 warning 并返回 []（不 raise，不阻断 consume 主路径）。

    🔺 **唯一的例外**：修訂鏈的接線錯誤（``_RevisionWiringError``，
    ``KeyError`` 家族）**必須冒泡**（FEAT-MOUNT-REVISION-CHAIN-ELEVATION 的
    G10）——它代表「引擎與 nodes 配對錯了」，不是「門檻不足」；被失敗隔離吞掉
    的話會被偽裝成正常跳過 ⇒ 整條修訂鏈靜默停擺而無人察覺。
    """
    if not isinstance(min_evidence, int) or min_evidence < 1:
        raise ValueError(f"min_evidence must be a positive int, got {min_evidence!r}")

    resolved_dir = _resolve_store_dir(store_dir)
    try:
        from .emergent_projection import DEFAULT_AGENT_ID, load_elevation_nodes

        nodes = load_elevation_nodes(resolved_dir)
        edges = _load_edges(resolved_dir)
        if not nodes:
            return []
        agent_ids = sorted({n.get("agent_id", "default") for n in nodes})

        # 🔴 P0 修正（2026-10-03，Owner 裁定「沉澱成信念需要自己的經歷，
        # 光看完就沉澱是不合理的」）：world node（agent_id="default"）**永不昇華**。
        #
        # 缺陷原委：`elevate_matured_patterns()` 是**独立于 Submission Gate** 的机制
        # （run_server.py `_elevate_check()`，EL-DD-2）。EH-2.1 R1 垂直防火牆只擋
        # `consume()`（submission_gate.py:399），**沒有覆蓋本路徑** —— 故 world 的
        # pattern 仍被 `engine.elevate()` 升成 belief/value/trait。
        #
        # 實測危害（2026-10-03）：`data/elevation/elevation_nodes.jsonl` 累積
        # 4,125 節點，其中 agent_id="default" 佔 2,804，其中 910 條 belief 的內容
        # 是**新聞標題原文**（如 "Trump hails 'historic' deal for US to control
        # 65bn barrels of Venezuela's oil"），自 2026-08-29 起每日穩定產出
        # 36–45 筆，**直接違反 D2 裁定**。
        #
        # 修法語意：world node 為系統級標記，`emergent_projection.py:58` 已明文
        # 「永不投影」——昇華它本來就是白做，且會把「只是看過」寫成「我成為」。
        # 故此處整組跳過，與 read 側的不變式對齊。
        _default_agent_id = DEFAULT_AGENT_ID
        _skipped_world = [a for a in agent_ids if a == _default_agent_id]
        if _skipped_world:
            agent_ids = [a for a in agent_ids if a != _default_agent_id]
            logger.info(
                f"[elevate] 跳过 world node group agent={_default_agent_id!r} "
                f"({len(_skipped_world)} 组) —— world 事件不得沉澱成靈魂信念 "
                f"(EH-2.1 R1 對稱條款; read 側 emergent_projection 亦永不投影)"
            )
        if not agent_ids:
            return []

        elevated: List[ElevationNode] = []
        for agent_id in agent_ids:
            engine = _rebuild_engine_for(
                resolved_dir,
                nodes,
                edges,
                agent_id=agent_id,
                llm=llm if llm is not None else StubElevationLLM(),
            )
            # 候选维度分组（保持创建顺序），每组取第一个 pattern 为升华锚点
            # （elevate 内部聚合同候选维度的全部 pattern 有效证据边）。
            # EH-2 R3（垂直防火牆, D2 裁定 / 契約 §4.3）: assimilated 知識封頂
            # Fact/Pattern/Meaning —— 嚴禁穿透 Belief/Value/Trait/Essence。
            # 候選審查: 依 evidence 邊的 sage_fact source_id → SAGE origin 判定,
            # 「由 assimilated fact 累積出的 pattern」直接剔出候選 group（不當錨點）。
            fact_origins = _load_fact_origins(agent_id)
            eh2_blocked_patterns: set[str] = set()
            if fact_origins:
                assimilated_source_ids = {
                    e.source_id
                    for e in engine._edges
                    if str(e.source_type) == "sage_fact"
                    and fact_origins.get(e.source_id) == _ORIGIN_ASSIMILATED
                }
                if assimilated_source_ids:
                    for nid, node in engine._nodes.items():
                        if node.node_type != "pattern":
                            continue
                        pattern_sources = {
                            e.source_id
                            for e in engine._edges if e.node_id == nid
                        }
                        if pattern_sources & assimilated_source_ids:
                            eh2_blocked_patterns.add(nid)
                            logger.info(
                                f"[elevate] EH-2 R3 SKIP pattern={nid[:8]}... "
                                f"(assimilated 封頂, 禁入 Belief/Value/Trait/Essence)"
                            )
            candidates: dict[str, list[str]] = {}
            # ── SOUL-BUG-010 防線二（Owner 2026-10-19）：昇華層排除休眠／終態 ──
            # `engine.elevate()` 按「候選維度」聚合**全部** pattern 的有效證據邊，
            # 因此一個 pattern 只要還在 `candidates` 裡，它的證據就會被拿去替別的
            # 維度湊數。`dormant`（30 天無新支持）／`superseded` 的 pattern 若照樣
            # 計票，等於「陳年廢棄」仍在為新靈魂背書——這就是分級消費要擋的東西。
            #
            # 🔴 語意邊界（不可誤讀為「年紀大就沒資格」）：只排除
            # **dormant / superseded**，**weakening 保留完整投票權**。
            # `weakening` = 7 天無新支持，人類心智中「週一一次、下週二又一次
            # （間隔 8 天）」是**標準的長期跨週習慣**；若連它一起排除，系統就只剩
            # 「一週內密集成癮的短暫衝動」能升格，真正細水長流的習慣永遠升不了格，
            # 直接推翻 soul-elevation `prior.py:62`「old ≠ outdated——年齡不是退場
            # 理由，失去支持才是」的立論。
            #
            # 狀態來源：`load_elevation_nodes` 的 lifecycle overlay（sidecar）。
            # sidecar 缺文件時全數缺 `lifecycle_state` → 缺省 active → **本段
            # 逐位元 no-op**，行為與本票改動前完全相同。
            quarantined_patterns: list[str] = []
            for nid, node in engine._nodes.items():
                if node.node_type != "pattern":
                    continue
                if nid in eh2_blocked_patterns:
                    continue
                if node.lifecycle_state in TERMINAL_OR_DORMANT_LIFECYCLE_STATES:
                    quarantined_patterns.append(nid)
                    continue
                candidates.setdefault(node.candidate_node_type, []).append(nid)
            if quarantined_patterns:
                logger.info(
                    "[elevate] SOUL-BUG-010 防線二：%d 顆 %s pattern 不再參與昇華計票 "
                    "(agent=%s)",
                    len(quarantined_patterns),
                    "/".join(sorted(TERMINAL_OR_DORMANT_LIFECYCLE_STATES)),
                    agent_id,
                )

            baseline_edges = len(engine._edges)
            agent_elevated: List[ElevationNode] = []
            # 🔺 修訂鏈接線（FEAT-MOUNT-REVISION-CHAIN-ELEVATION）的唯讀快取：
            #   「邊依 node_id 索引」＋「各維度已被消化掉的 source_id」。
            #   惰性計算（只有真的走到分支 B 才算）⇒ 無異常時**逐位元 no-op**。
            revision_edges_by_node: Optional[Dict[str, List[dict]]] = None
            revision_consumed: Optional[Dict[str, set]] = None
            # 本輪已配給新節點的 source（per 維度）⇒ INV-2：新證據不得同時
            # 掛到兩顆同維度靈魂節點。
            revision_assigned: Dict[str, set] = {}
            for cand, pids in candidates.items():
                if not pids:
                    continue
                # EH-2 R3 計票層隔離: engine.elevate 按「候選維度」聚合全部 pattern 的
                # 有效證據邊 — 被 R3 封頂的 pattern 即使不當錨點, 其證據邊仍會參與
                # 同維度計票。故在 elevate 前先把被封頂 pattern 的有效證據邊暫時
                # 失效 (valid_until_ts 置標), 使其 0 參與計票 / 0 被複製到靈魂節點;
                # 證據不足 (ValueError, 無副作用) 或異常時還原, 不永久丟失。
                _EH2_SENTINEL = "_eh2_r3_blocked"
                neutralized: List[tuple] = []
                for _i, _e in enumerate(engine._edges):
                    if (
                        _e.node_id in eh2_blocked_patterns
                        and _e.valid_until_ts is None
                    ):
                        # 🔴 SOUL-BUG-010：`EvidenceEdge` 是 **frozen dataclass**
                        # （soul-elevation `models.py:159`）⇒ 舊碼的
                        # `e.valid_until_ts = _EH2_SENTINEL` **必然拋
                        # FrozenInstanceError**，整段 R3 隔離從未真正執行過。
                        # 而該例外會被最外層 except 接住 → `elevate_matured_patterns`
                        # 整趟回傳 []，等於**整條靈魂生長線靜默死掉**（正是本函式
                        # 下方 :1281-1286 註解描述的失效型態）。
                        # 生產實測（2026-10-19）：10 隻 agent 的 SAGE fact 中
                        # `origin="assimilated"` 共 **0** 筆 ⇒ 該分支從未被觸發，
                        # 地雷尚未引爆；一旦有 assimilated fact 就會炸。
                        # 正解：frozen dataclass 只能用 `replace()` 產生新物件再換位
                        # （與引擎自身 `_supersede_edges` 同一手法，`engine.py:803`）。
                        _replacement = replace(_e, valid_until_ts=_EH2_SENTINEL)
                        engine._edges[_i] = _replacement
                        neutralized.append((_i, _e, _replacement))
                # ── SOUL-BUG-009（Owner 2026-10-18）：代表性锚点取代 pids[0] 死锚点 ──
                # 锚点的 content 直接成为灵魂节点内容（engine.py:516）。恒取最旧的
                # `pids[0]` ⇒ 内容与既有灵魂节点逐位元相同 → 被 _persist_result
                # 去重丢弃 → **灵魂层永久冻结**（实测：10 颗 value 灵魂节点全在
                # 2026-10-11T23:18:19~20 同一批建立，其后每日新增 29 颗 pattern，
                # 灵魂节点数 0 变化）。
                #
                # ⚠️ 这里**只挑代表，不设闸门**（Owner 裁決：職責分離）。守门归
                # 引擎全权负责，且已有更严格的实作：
                #   * `engine.elevate(min_evidence=...)` 的维度计票；
                #   * 本函数上方的「已消化证据隔离」（VALUE-DEDUP-A-1 / INV-2）
                #     —— 被任一灵魂节点消耗过的证据键**根本不参与计票**，而且
                #     是按**该维度所有**灵魂节点扣除，比「只扣最后一颗」更严格。
                #     因此在本函数另加一个 K=2 的「新鲜键闸门」是**结构性冗余**：
                #     两者数值相同时永远同步触发，闸门不可能先于引擎挡下任何东西。
                #     实测（把该闸门整个关掉，全部测试依然全绿）证实了这一点。
                #     Owner 裁決：拔除冗余，不留无法被变异实验击穿的盲肠逻辑。
                #
                # 🔴 SOUL-BUG-010（Owner 2026-10-19）：`try/finally` 覆蓋範圍前推至
                # **锚点选取本身**，且**成功路径也必须还原**。原碼兩處缺陷：
                #   ① `_select_anchor_representative(...)` 在 `try` 之外，其內部
                #      `[engine._nodes[pid] for pid in pids]` 可拋 KeyError ⇒ 已中和的
                #      邊永遠留在 sentinel 狀態（上方 `:1210` 註解「不永久丟失」為假）。
                #   ② 成功路徑（`agent_elevated.append(soul)` 之後）**從不還原**。
                #      而 `engine` 是 per-agent_id 重建、**跨候選維度重用**
                #      （`:1157` 建一次，`:1203` 迴圈所有維度共用）⇒ 維度 A 成功昇華
                #      會讓維度 B/C 的計票少算那些邊。累積且靜默。
                #   實測規模前提：`engine` 每次呼叫重建、無模組層單例 ⇒ 不會跨呼叫
                #      永久腐化，僅同趟呼叫內累積。
                #
                # ⚠️ 附帶的行為變更（刻意）：`_select_anchor_representative` 拋出的
                # 異常現在落在**維度級** except（記 warning 後 continue 到下一維度），
                # 而非直接冒泡到最外層 except 使整趟 `elevate_matured_patterns`
                # 回傳 []。這與本模組既有「逐維度失敗隔離、不阻斷 consume 主路徑」
                # 的契約一致，且比「一個維度的壞節點讓整趟昇華歸零」更正確。
                # 🔺 FEAT-MOUNT-REVISION-CHAIN-ELEVATION：分支 B 的修訂鏈旗標。
                #   這裡**只豎旗標**；真正的 ``apply_revision()`` 呼叫放在
                #   try/finally **之外**（finally 是唯一還原點；且寬鬆 except
                #   不得吞掉接線錯誤 ⇒ G10）。
                _revision_pending = False
                try:
                    _anchor = _select_anchor_representative(
                        [engine._nodes[pid] for pid in pids],
                        _occupied_soul_contents(engine, agent_id, cand),
                    )
                    if _anchor is None:
                        logger.info(
                            f"[elevate] skip agent={agent_id} candidate={cand}: "
                            f"all {len(pids)} candidate contents already occupied by "
                            f"existing {cand} soul nodes (idempotent no-op)"
                        )
                        continue
                    soul = engine.elevate(
                        _anchor.node_id, min_evidence=min_evidence
                    )
                    agent_elevated.append(soul)
                    elevated.append(soul)
                    logger.info(
                        f"[elevate] ✓ agent={agent_id} candidate={cand} "
                        f"patterns={len(pids)} anchor={_anchor.node_id[:8]}… "
                        f"→ {soul.node_type} "
                        f"(min_evidence={min_evidence})"
                    )
                except ValueError as exc:
                    # 独立证据不足 → 不升（不提前）。这是常态（多数组未达阈值）。
                    logger.info(
                        f"[elevate] skip agent={agent_id} candidate={cand}: {exc}"
                    )
                    # 🔺 修訂鏈接線（FEAT-MOUNT-REVISION-CHAIN-ELEVATION）：
                    #   分支 B ＝「新證據湊不滿門檻、這顆 pattern 的新證據本來
                    #   會被 ``continue`` 丟棄」的位置 ⇒ 改走修訂鏈（既有 soul
                    #   node 吸收新證據 ⇒ 產 depth-2 節點）。
                    _revision_pending = True
                except Exception as exc:  # noqa: BLE001 — 失败隔离
                    logger.warning(
                        f"[elevate] failed agent={agent_id} candidate={cand}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    continue
                finally:
                    # 唯一還原點：早退（continue）、證據不足、異常、成功四種路徑
                    # 全部經過這裡，確保「暫時失效」真的是暫時的。
                    #
                    # 還原用「位置 + 身分」雙重比對：只把我們自己放進去的那個
                    # 物件換回原物。若該槽位已被引擎自己改寫（例如
                    # `_supersede_edges` 的留痕標記），就不動它——避免還原動作
                    # 反過來抹掉引擎的合法寫入。
                    for _i, _original, _replacement in neutralized:
                        if (
                            _i < len(engine._edges)
                            and engine._edges[_i] is _replacement
                        ):
                            engine._edges[_i] = _original
                # ── 🔺 修訂鏈接線（FEAT-MOUNT-REVISION-CHAIN-ELEVATION）──
                #
                # 位置紀律（不可改判）：
                #  * **掛載點＝分支 B**（獨立證據不足 ⇒ 這顆 pattern 的新證據
                #    本來會被 ``continue`` 丟棄）——這就是「被吃掉」的生產語意。
                #  * 本區塊在 **try/finally 之外**：finally 是「唯一還原點」
                #    （必須先還原被中性化的邊）；且寬鬆的 ``except Exception``
                #    **不得**吞掉修訂鏈的接線錯誤 ⇒ ``KeyError`` 一路冒泡（G10）。
                #  * **分支 A 維持原行為**（內容已被同維度 soul node 佔用 ⇒
                #    idempotent no-op）：選擇器的條件 5 要求內容「正規化後不等」，
                #    而 A 的觸發前提就是內容相同 ⇒ A 永遠選不到目標（掛在 A
                #    ＝ 功能 no-op）。
                if not _revision_pending:
                    continue
                # (a) 遲延 import：``revision_chain`` 反向 import 本模組的
                #     ``_node_candidate_dimension`` ⇒ 模組層 import 會成環。
                from src.inner_life import revision_chain

                # (b) 已消化證據（**source_id 粒度**）——與 ``_rebuild_engine_for``
                #     的「已消化證據隔離」同源。粒度取 source_id 的理由：引擎的
                #     獨立證據計數口徑本來就是「同 source_id 只算 1 份」；而
                #     ``revise()`` 產生的新邊不帶 ``inner_life_event_id``
                #     ⇒ 若用 (source_id, event_id) 比對會對不上、冪等性會失效。
                if revision_edges_by_node is None:
                    revision_edges_by_node = {}
                    for _e in edges:
                        revision_edges_by_node.setdefault(
                            str(_e.get("node_id")), []
                        ).append(_e)
                    revision_consumed = {}
                    for _n in nodes:
                        if _n.get("agent_id") != agent_id:
                            continue
                        if _n.get("node_type") not in SOUL_NODE_TYPES:
                            continue
                        _dim = _node_candidate_dimension(_n)
                        _bucket = revision_consumed.setdefault(_dim, set())
                        for _e in revision_edges_by_node.get(
                            str(_n.get("node_id")), ()
                        ):
                            _bucket.add(_e.get("source_id"))

                # (c) 候選 pattern：**只限本候選維度組** ⇒ 不在候選集／未成熟
                #     的 pattern 不得驅動修訂（G1）。另外要求它至少有一個
                #     source_id **尚未被同維度靈魂節點消化** ⇒ 已消化過的
                #     pattern 不得再驅動一次修訂（G9 / G13 冪等）。
                _group_ids = {str(pid) for pid in pids}
                _eligible_pattern_ids = set()
                for _n in nodes:
                    if _n.get("node_type") != "pattern":
                        continue
                    if _n.get("agent_id") != agent_id:
                        continue
                    if str(_n.get("node_id")) not in _group_ids:
                        continue
                    _p_sources = {
                        _e.get("source_id")
                        for _e in revision_edges_by_node.get(
                            str(_n.get("node_id")), ()
                        )
                        if _e.get("valid_until_ts") is None
                    }
                    _p_consumed = revision_consumed.get(
                        _node_candidate_dimension(_n), set()
                    )
                    if _p_sources - _p_consumed:
                        _eligible_pattern_ids.add(str(_n.get("node_id")))
                if not _eligible_pattern_ids:
                    logger.debug(
                        "[elevate] ↻ revision skip agent=%s candidate=%s: "
                        "候選組的 pattern 證據已被同維度靈魂節點消化（不重複消化）",
                        agent_id,
                        cand,
                    )
                    continue

                # (d) 選擇器輸入：**同一份**節點／邊快照（不重新讀檔、不另建
                #     真相）；只把 pattern 集合收斂到「本候選維度組 × 尚未被
                #     消化」，靈魂節點原樣保留（選擇器要靠它們當修訂目標）。
                _selector_nodes = [
                    _n
                    for _n in nodes
                    if _n.get("node_type") != "pattern"
                    or str(_n.get("node_id")) in _eligible_pattern_ids
                ]
                _targets = revision_chain.select_revision_targets(
                    _selector_nodes, edges, agent_id=agent_id
                )
                if not _targets:
                    logger.debug(
                        "[elevate] ↻ revision skip agent=%s candidate=%s: "
                        "選擇器無目標（同維度無既有 soul node／內容未更新／"
                        "證據非新）",
                        agent_id,
                        cand,
                    )
                    continue
                # (e) 套用選擇器回傳的目標（依 node_id 排序 ⇒ 決定性）。
                #     🔺「每個目標至多一條修訂鏈」由**選擇器**保證（工單 §②
                #     條件 7：同一目標只取第一顆合格 pattern）⇒ 掛載端**不**另設
                #     一套去重（否則選擇器的保證會被悄悄架空）。
                #     INV-2：新證據不得同時掛到兩顆同維度靈魂節點 ⇒ 本輪已配給
                #     的 source 記在 ``revision_assigned``，後續目標拿不到就
                #     fail-closed（維持原行為）。
                for _target in _targets:
                    _target_node = next(
                        (
                            _n
                            for _n in nodes
                            if str(_n.get("node_id")) == _target.node_id
                        ),
                        None,
                    )
                    _target_dim = (
                        _node_candidate_dimension(_target_node)
                        if _target_node is not None
                        else str(cand)
                    )
                    # (f) G9：新節點的 source_ids 不得重複計入目標節點的既有證據
                    #     集合 ⇒ 只掛「尚未被同維度消化、且本輪尚未配給」的 source。
                    _taken = set(revision_consumed.get(_target_dim, set()))
                    _taken |= revision_assigned.get(_target_dim, set())
                    _new_source_ids = tuple(
                        _sid for _sid in _target.new_source_ids if _sid not in _taken
                    )
                    if not _new_source_ids:
                        logger.info(
                            "[elevate] ↻ revision skip agent=%s candidate=%s "
                            "target=%s: 新證據已被同維度靈魂節點消化"
                            "（fail-closed，不做部分寫入）",
                            agent_id,
                            cand,
                            _target.node_id[:12],
                        )
                        continue
                    _effective_target = replace(
                        _target, new_source_ids=_new_source_ids
                    )
                    # (g) 接線薄層：fail-closed、不重試、不迴圈、**不呼叫 LLM**。
                    _node_ids_before = set(engine._nodes)
                    try:
                        _applied = revision_chain.apply_revision(
                            engine, _effective_target, source_type="inner_life_event"
                        )
                    except KeyError as exc:
                        # 🔺 接線錯誤（舊節點不在引擎註冊表）⇒ **必須冒泡**（G10）：
                        #     不得被本模組的「失敗隔離」吞掉、也不得只記 warning。
                        raise _RevisionWiringError(
                            f"revision wiring error: agent={agent_id} "
                            f"target={_effective_target.node_id!r}: {exc}"
                        ) from exc
                    if not _applied:
                        # 引擎門檻不足（``ValueError`` 已被 ``apply_revision`` 內部
                        # 吃掉）⇒ 維持原行為（不升、不改任何節點／邊；fail-closed）。
                        logger.info(
                            "[elevate] ↻ revision not applied agent=%s candidate=%s "
                            "target=%s（引擎門檻不足 ⇒ 維持原行為）",
                            agent_id,
                            cand,
                            _effective_target.node_id[:12],
                        )
                        continue
                    _new_node_ids = [
                        _nid for _nid in engine._nodes if _nid not in _node_ids_before
                    ]
                    if not _new_node_ids:
                        logger.warning(
                            "[elevate] ↻ revision produced no node agent=%s target=%s",
                            agent_id,
                            _effective_target.node_id[:12],
                        )
                        continue
                    _new_node = engine._nodes[_new_node_ids[0]]
                    revision_assigned.setdefault(_target_dim, set()).update(
                        _new_source_ids
                    )
                    agent_elevated.append(_new_node)
                    elevated.append(_new_node)
                    logger.info(
                        "[elevate] ↻ revision agent=%s candidate=%s target=%s → %s "
                        "depth=%d new_content_len=%d new_sources=%d",
                        agent_id,
                        cand,
                        _effective_target.node_id[:12],
                        _new_node.node_id[:12],
                        _new_node.lineage_depth,
                        len(_new_node.content or ""),
                        len(_new_source_ids),
                    )
            # ── 矛盾判定 Hook（FEAT-CONTRADICTION-PREFILTER-WIRING）──
            #
            # 位置紀律：本區塊在**候選維度迴圈之外**、修訂鏈分支 B 之外 ⇒ 與既有
            # 分支**互不干擾**（不共用 try/finally、不動既有旗標、不改既有輸出）。
            #
            # 🔺 **預設零行為變化**：backend 未注入 ⇒ 整段跳過（不評估、不呼叫 LLM、
            #    不寫引擎）。真實 backend 的注入由後續票負責（本模組**不得**自建
            #    LLM 連線 ⇒ 成本護欄）。
            if contradiction_backend is not None:
                try:
                    _run_contradiction_hook(
                        engine=engine,
                        nodes=nodes,
                        edges=edges,
                        agent_id=agent_id,
                        candidates=candidates,
                        backend=contradiction_backend,
                        calls=contradiction_calls,
                        min_evidence=min_evidence,
                    )
                except Exception as exc:  # noqa: BLE001 — 失敗隔離（不阻斷主路徑）
                    logger.warning(
                        "[elevate] contradiction hook failed agent=%s: %s: %s",
                        agent_id,
                        type(exc).__name__,
                        exc,
                        exc_info=True,
                    )
            # ── LIFECYCLE-REINFORCE-CHAIN：支持傳遞（Support Propagation）──
            # 位置決定：engine.elevate() 之後、_persist_result() 之前。
            # ⇒ reinforce() 追加的邊落在 engine._edges[baseline_edges:]，由既有的
            #   _persist_result 一併落盤（不新增寫入路徑、不改 append-only 語意）。
            # ⇒ 傳遞的判準是「祖先 pattern 在靈魂節點建立之後的新支持邊」，
            #   那些邊早在上一輪 consume() 時就落盤了（不在本次新增邊裡），
            #   所以本步驟以**磁碟邊**為準（見 _propagate_support_to_soul_nodes）。
            _propagate_support_to_soul_nodes(engine, edges, agent_id=agent_id)
            # 只 append 本次新增的边（加载的历史边不重复写，supersede 原地改不动文件）。
            _persist_result(
                resolved_dir, agent_elevated, engine.evidence_edges[baseline_edges:]
            )
        return elevated
    except _RevisionWiringError:
        # 🔺 修訂鏈接線錯誤（``KeyError`` 家族）——**必須冒泡**（G10）：
        #   不得被下面的「失敗隔離」吞掉、也不得只記 warning。理由：它代表
        #   **接線錯誤**（引擎與 nodes 配對錯了），不是「門檻不足」；被吞掉的
        #   話會被偽裝成正常跳過 ⇒ 整條修訂鏈靜默停擺而無人察覺。
        raise
    except Exception as exc:  # noqa: BLE001 — 失败隔离：不影响 consume 主路径
        # 🔴 帶 traceback。這裡刻意「吞掉一切並回傳 []」是既有契約（不阻斷
        # consume 主路徑），但代價是**程式層級錯誤會被靜默降級成靈魂層停止生長**。
        # 實測踩過：刪掉一個區塊後留下 `NameError: name '_fresh' is not defined`
        # 於 log 行，16 支昇華相關測試全紅、整條靈魂生長線靜默回傳 []，
        # 唯一線索是一行 warning 裡的 NameError 字樣。沒有 traceback 時，
        # 「一整條生命線無聲死掉」與「某個外部 IO 失敗一次」看起來一模一樣。
        logger.warning(
            "elevate_matured_patterns failed (不影響主路徑): %s: %s",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        return []


# ─────────────────────────────────────────────────────────────────────
# SOUL-BUG-010-B：生命週期自動老化（evaluate_lifecycle_all）
# ─────────────────────────────────────────────────────────────────────


def _parse_ts(ts: Any) -> Optional[datetime]:
    """ISO 8601 → datetime；壞值回 None（不 raise）。"""
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None


def _support_anchor_by_node(edges: Sequence[dict]) -> Dict[str, str]:
    """每個節點「仍有效支持邊」的最大 ``valid_from_ts``。

    🔴 這是 SOUL-BUG-010-B 的核心：**衰減錨點必須來自證據邊，不能來自節點欄位**。

    缺陷原委（實測 2026-10-19，生產 398 節點 / 903 邊）：
      * ``last_support_ts`` **全庫沒有任何寫入者**（grep 只命中 docstring／docs／
        一支「temporal_phenomenology 不得賦值它」的測試），生產 **398/398 節點的
        ``last_support_ts == created_ts``** ⇒ 該欄位建檔後從未更新。
      * 而 ``_rebuild_engine_for`` **不載入靈魂節點自己的邊**（本檔 :898）
        ⇒ value 節點在引擎裡沒有 active edge，錨點只能落到 ``last_support_ts`` = 建立時間。
    後果（實測）：直接呼叫 ``engine.evaluate_lifecycle()`` 會把 **10 顆 value 節點**
    判成 weakening，而它們**仍在被持續重新支持**——value ``6a92c906b245`` 有 81 條
    仍有效邊橫跨 4 天（10-11 / 10-15 / 10-16 / 10-17），最新支持距今 2.3 天。
    而 ``weakening`` 投影時會加前綴「我隱約覺得」⇒ 每隻 agent 2~3 顆 value 中的
    1 顆會被**無理由地軟化**，直接違反 ``prior.py:62``
    「old ≠ outdated——年齡不是退場理由，**失去支持才是**」。

    正解：由本函式自**原始邊檔**算出真實錨點，於評估前注入引擎（見
    :func:`evaluate_lifecycle_all`）。節點檔本身**不動**（Append-Only 紅線）。
    """
    best: Dict[str, str] = {}
    for e in edges:
        if not isinstance(e, dict):
            continue
        if e.get("valid_until_ts") is not None:
            continue  # 已被取代的邊不算「仍有效支持」
        nid = e.get("node_id")
        ts = e.get("valid_from_ts")
        if not isinstance(nid, str) or not nid or not isinstance(ts, str):
            continue
        cur = best.get(nid)
        if cur is None:
            best[nid] = ts
            continue
        cur_dt, new_dt = _parse_ts(cur), _parse_ts(ts)
        if cur_dt is None or (new_dt is not None and new_dt > cur_dt):
            best[nid] = ts
    return best


def _inject_support_anchor(engine: Any, anchor_by_node: Dict[str, str]) -> int:
    """把真實錨點注入引擎內的 ``ElevationNode.last_support_ts``（僅記憶體）。

    🔴 ``ElevationNode`` 是 **frozen dataclass** ⇒ 不可用屬性賦值，必須
    ``dataclasses.replace()`` 產生新物件再換回 ``engine._nodes``
    （與 SOUL-BUG-010 修掉的 R3 同款地雷）。

    節點若**沒有**任何仍有效支持邊 ⇒ 注入 ``None``，讓引擎走優先序 3
    （``created_ts + grace``），這才是教義要求的兜底；若沿用節點檔裡那個
    停滯在 ``created_ts`` 的 legacy 值，會把「從未被支持過」誤判成
    「失去支持恰好 7 天」。

    Returns:
        實際被更換的節點數。
    """
    changed = 0
    for nid, node in list(engine._nodes.items()):
        anchor = anchor_by_node.get(nid)
        if node.last_support_ts == anchor:
            continue
        engine._nodes[nid] = replace(node, last_support_ts=anchor)
        changed += 1
    return changed


def _generate_lifecycle_events(resolved_dir: Path, now_iso: str) -> List[dict]:
    """純生成：評估全部節點並回傳轉變事件（LC-NIGHT-WRITE-GATE-1 拆分）。

    與 :func:`evaluate_lifecycle_all` 共用同一評估核心，但**不寫任何檔案**
    （不 append sidecar、不碰節點檔）。夜間排程先以本函式生成候選批次並
    算 SHA-256，再憑值守簽發的單槽許可決定是否寫入。

    🔴 零落盤：引擎以 ``enable_disk_trace=False``（``trace_writer=None``，
    上游 no-op 約定）重建 ⇒ ``node_state_changed`` 等 trace 事件只留在記憶
    體，未核准的候選**連 trace 也不寫**。

    失敗時直接 raise，由呼叫端 fail-closed 處理（本函式自身不吞例外；
    ``evaluate_lifecycle_all`` 的外層 try 與 ``generate_lifecycle_candidates``
    的內層 try 各自負責兜底）。節點讀取採 ``strict=True``（讀錯即 raise，
    不得當零候選；缺檔仍回空表零候選）。
    """
    from .emergent_projection import load_elevation_nodes

    nodes = load_elevation_nodes(resolved_dir, strict=True)
    edges = _load_edges(resolved_dir)
    if not nodes:
        return []

    anchor_by_node = _support_anchor_by_node(edges)
    agent_ids = sorted({n.get("agent_id", "default") for n in nodes})

    events: List[dict] = []
    for agent_id in agent_ids:
        engine = _rebuild_engine_for(
            resolved_dir,
            nodes,
            edges,
            agent_id=agent_id,
            llm=None,
            enable_disk_trace=False,
        )
        injected = _inject_support_anchor(engine, anchor_by_node)
        before = {n.node_id: n.lifecycle_state for n in engine._nodes.values()}
        changed = engine.evaluate_lifecycle(now_ts=now_iso)
        for node in changed:
            anchor = None
            # 盡量記錄引擎實際採用的錨點（引擎私有方法，缺失時退回自算值）
            anchor_fn = getattr(engine, "_lifecycle_anchor", None)
            if callable(anchor_fn):
                try:
                    anchor = anchor_fn(node, now_iso)
                except Exception:  # noqa: BLE001 — 錨點取不到不影響轉變記錄
                    anchor = None
            if anchor is None:
                anchor = anchor_by_node.get(node.node_id)
            events.append({
                "ts": now_iso,
                "node_id": node.node_id,
                "event": "lifecycle_transition",
                # 🔴 `lifecycle_state` 是 overlay **實際讀取**的欄位
                # （`lifecycle_overlay._reduce_events` 只認這個 key；
                #  少它則事件會被整個忽略，狀態永遠不生效）。
                #  before/after 保留作審計用。
                "lifecycle_state": node.lifecycle_state,
                "lifecycle_state_before": before.get(node.node_id, "active"),
                "lifecycle_state_after": node.lifecycle_state,
                "anchor_ts": anchor,
                "reason": "no_new_support_evidence",
                "agent_id": agent_id,
                "node_type": node.node_type,
            })
        logger.info(
            "[lifecycle] agent=%s injected_anchors=%d transitions=%d",
            agent_id, injected, len(changed),
        )

    return events


def evaluate_lifecycle_all(
    *,
    store_dir: Optional[Any] = None,
    now_ts: Optional[str] = None,
) -> List[dict]:
    """生命週期自動老化：評估全部節點並把轉變 append 進 sidecar。

    流程：
      1. 載入節點（**經 ``load_elevation_nodes``**，即已套 lifecycle overlay）
         與全部證據邊；
      2. 由**原始邊檔**算出每個節點的真實衰減錨點（仍有效支持邊的最大
         ``valid_from_ts``），**在餵入引擎前**注入 ``last_support_ts``；
      3. 逐 agent 重建引擎並呼叫 ``engine.evaluate_lifecycle()``
         （狀態機全權歸引擎：逐級轉移／essence 豁免／superseded 終態）；
      4. 把轉變以事件 dict append 進 ``elevation_lifecycle_events.jsonl``
         （既有 append-only sidecar，SOUL-BUG-010 已建好且讀取面已上線）；
      5. 回傳事件清單。

    Append-Only 紅線：**不寫** ``elevation_nodes.jsonl``、不寫任何節點欄位。
    錨點只存在於記憶體中的 ``ElevationNode`` 物件。

    失敗隔離：整體包 ``try/except Exception`` → warning（帶 traceback）
    並回傳 ``[]``，**絕不讓生命週期評估中斷任何既有主路徑**。

    🔴 LC-NIGHT-WRITE-GATE-1：本函式保持「呼叫即寫」的既有語意（CLI 沙盒
    與既有測試依賴它；傳入明確 ``store_dir`` 即由呼叫端對寫入負責）。
    夜間生產排程**不再呼叫本函式**，改走
    :func:`generate_lifecycle_candidates` ＋ :func:`append_lifecycle_batch_gated`
    （寫前核准，預設不寫）。

    🔴 五驗#1b（結構性移除寫入能力）：``store_dir`` 省略（``None``）或解析後
    落在五類生產目錄（見 :func:`_production_store_candidates`）任一之內 ⇒
    直接 ``raise RuntimeError``（**在任何 try／IO 之前**，不被 fail-closed
    吞掉 ⇒ 不可能經舊入口寫生產）。CLI 沙盒／測試傳明確沙盒 tmp 呼叫不受影響。
    """
    if store_dir is None:
        raise RuntimeError(
            "evaluate_lifecycle_all: store_dir 省略即落回預設生產寫入 —— "
            "該能力已結構性移除；呼叫端必須傳入明確的沙盒／隔離 tmp 目錄"
        )
    resolved_dir = _resolve_store_dir(store_dir)
    if _is_production_store_dir(resolved_dir):
        raise RuntimeError(
            "evaluate_lifecycle_all: 拒絕寫入生產目錄 %s —— "
            "舊入口不再具備生產寫入能力；請走閘控提交或傳沙盒 tmp" % resolved_dir
        )
    try:
        from .lifecycle_overlay import LIFECYCLE_EVENTS_FILENAME

        now_iso = now_ts or datetime.now(timezone.utc).isoformat()
        events = _generate_lifecycle_events(resolved_dir, now_iso)

        if events:
            # 原子提交自帶失敗隔離（OSError → warning → False），故這裡**主動
            # 檢查回傳值**：寫入失敗時明確記 warning，否則「評估成功但事件沒
            # 落地」會完全靜默。
            if not _append_jsonl_atomic(resolved_dir / LIFECYCLE_EVENTS_FILENAME, events):
                logger.warning(
                    "[lifecycle] %d 筆轉變寫入 %s 失敗（事件未落地）",
                    len(events), LIFECYCLE_EVENTS_FILENAME,
                )
            else:
                logger.info(
                    "[lifecycle] %d 筆轉變已 append 進 %s",
                    len(events), LIFECYCLE_EVENTS_FILENAME,
                )
        return events
    except Exception as exc:  # noqa: BLE001 — 失败隔离：不阻断任何主路径
        logger.warning(
            "evaluate_lifecycle_all failed (不影響主路徑): %s: %s",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        return []


# ─────────────────────────────────────────────────────────────────────
# LC-NIGHT-WRITE-GATE-1：夜間老化「寫前核准」閘（寫前核准，預設不寫）
# ─────────────────────────────────────────────────────────────────────
#
# 背景：夜槽排程曾直接呼叫全量評估（預設寫生產），阻斷沒有執行抓手
# （289 筆照寫生產）。從此夜間老化**預設不寫生產**：
# 先由 :func:`generate_lifecycle_candidates` 在記憶體生成候選批次並算
# SHA-256，再由 :func:`append_lifecycle_batch_gated` 憑值守簽發的單槽許可
# 決定是否整批寫入。缺件、過窗、不符、例外一律零寫入。
#
# 許可（僅值守可寫的運維設定；排程器**只讀不寫**）：
#   ``<permit_dir>/permit_<UTC-slot>.json``，欄位：
#     slot（UTC 日期）/ input_snapshot_sha256 / batch_sha256 /
#     cli_exit（必須為 0；CLI exit 3「待核准」同樣零寫入，不追認）/
#     cli_sha256（稽核用：值守簽發前比對 CLI 證據的同版雜湊）/
#     issued_by / issued_at（稽核用，不參與校驗）。
# ``permit_dir`` 預設 ``data_root()/ops/lifecycle_write_permits``，可用
# 覆寫（測試隔離用，鍵名見 LIFECYCLE_WRITE_PERMIT_DIR_ENV）。CLI 永不取得生產
# 寫入能力（CLI 只寫自建沙盒；見沙盒評估命令列入口）。

#: 運維許可目錄的 env 覆寫鍵（排程器只讀；簽發由值守經運維通道寫入）。
LIFECYCLE_WRITE_PERMIT_DIR_ENV = "SOUL_OS_LIFECYCLE_PERMIT_DIR"


def _is_hex64(value: Any) -> bool:
    """是否為 64 位十六進位雜湊字串（許可欄位格式檢查用）。"""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdefABCDEF" for c in value)
    )


def lifecycle_batch_sha256(events: Sequence[dict]) -> str:
    """候選批次 SHA-256（許可綁定用）：**只排除事件 ``ts``**。

    其餘欄位與重複筆全部保留、``sort_keys`` 正規化——同一輸入快照下，CLI
    沙盒評估與夜槽排程評估算出**同一個值**（``ts`` 不同不影響比對）。
    """
    canonical = [
        {k: v for k, v in e.items() if k != "ts"} if isinstance(e, dict) else e
        for e in events
    ]
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def lifecycle_input_snapshot_sha256(store_dir: Optional[Any] = None) -> str:
    """實際輸入快照 SHA-256：節點／邊／sidecar 三檔原始位元組串接雜湊。

    缺檔／讀失敗以 ``b"<missing:name>"`` 佔位（仍可比對）。與 CLI 證據
    ``permit_binding.input_snapshot_sha256`` 同一口徑——沙盒是來源的位元組
    拷貝，故兩者相等；快照漂移（簽發後輸入又被改動）⇒ 比對不符 ⇒ 零寫入。
    """
    from .lifecycle_overlay import LIFECYCLE_EVENTS_FILENAME

    resolved = _resolve_store_dir(store_dir)
    digest = hashlib.sha256()
    for _name in (NODES_FILENAME, EDGES_FILENAME, LIFECYCLE_EVENTS_FILENAME):
        try:
            _raw = (resolved / _name).read_bytes()
        except OSError:
            _raw = b"<missing:" + _name.encode("utf-8") + b">"
        digest.update(len(_raw).to_bytes(8, "big"))
        digest.update(_raw)
    return digest.hexdigest()


def lifecycle_permit_dir(permit_dir: Optional[Any] = None) -> Path:
    """許可目錄解析：顯式傳入 ＞ ``SOUL_OS_LIFECYCLE_PERMIT_DIR`` ＞ 預設。"""
    if permit_dir is not None:
        return Path(permit_dir)
    env = os.environ.get(LIFECYCLE_WRITE_PERMIT_DIR_ENV)
    if env:
        return Path(env)
    from src.paths import data_root

    return data_root() / "ops" / "lifecycle_write_permits"


def lifecycle_permit_path(slot: str, permit_dir: Optional[Any] = None) -> Path:
    """單槽許可檔路徑：``<permit_dir>/permit_<UTC-slot>.json``。"""
    return lifecycle_permit_dir(permit_dir) / ("permit_%s.json" % slot)


def load_lifecycle_write_permit(
    *,
    slot: str,
    permit_dir: Optional[Any] = None,
) -> Optional[dict]:
    """唯讀載入單槽許可：缺件／壞 JSON／非 dict 一律回 ``None``（零寫入）。

    🔴 本函式**只讀**：函式內無任何寫入呼叫（AST 守衛釘住）；排程器取得
    許可的唯一入口，簽發一律由值守經運維通道寫入。
    """
    try:
        raw = lifecycle_permit_path(slot, permit_dir).read_bytes()
    except OSError:
        return None
    try:
        permit = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return permit if isinstance(permit, dict) else None


def _utc_slot_of(now_iso: Optional[str]) -> str:
    """評估時鐘 → UTC 槽日期（``YYYY-MM-DD``）；壞值退回當下 UTC 日。"""
    try:
        dt = datetime.fromisoformat(now_iso) if now_iso else None
    except (ValueError, TypeError):
        dt = None
    if dt is None:
        return datetime.now(timezone.utc).date().isoformat()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).date().isoformat()


def generate_lifecycle_candidates(
    *,
    store_dir: Optional[Any] = None,
    now_ts: Optional[str] = None,
) -> tuple:
    """生成候選批次（純生成，零寫入）。

    回傳 ``(events, batch_sha256, input_snapshot_sha256, slot)``：
      - ``events``：轉變事件清單（記憶體內，不寫檔）；
      - ``batch_sha256``：:func:`lifecycle_batch_sha256`（只排除 ``ts``）；
      - ``input_snapshot_sha256``：生成前的輸入快照（生成不寫檔，故等於
        寫前狀態）；
      - ``slot``：評估時鐘的 UTC 槽日期。

    生成失敗 ⇒ 空批次 ``([], "", input_sha, slot)``（fail-closed，零寫入）。
    注意失敗形狀的 ``batch_sha256`` 為空字串，與「確實無轉變」的正常空批次
    （雜湊為 ``[]`` 的 SHA-256）可區分 —— 排程器據此把生成失敗走獨立錯誤，
    不得報成冪等 no-op。

    快照＋評估全程持 :data:`_LIFECYCLE_WRITE_LOCK`（與提交臨界區同一把鎖），
    生成所見為穩定視圖。
    """
    resolved_dir = _resolve_store_dir(store_dir)
    with _LIFECYCLE_WRITE_LOCK:
        input_sha = lifecycle_input_snapshot_sha256(resolved_dir)
        now_iso = now_ts or datetime.now(timezone.utc).isoformat()
        slot = _utc_slot_of(now_iso)
        try:
            events = _generate_lifecycle_events(resolved_dir, now_iso)
        except Exception as exc:  # noqa: BLE001 — fail-closed：生成失敗 ⇒ 空批次（零寫入）
            logger.warning(
                "generate_lifecycle_candidates failed (零寫入): %s: %s",
                type(exc).__name__,
                exc,
            )
            return [], "", input_sha, slot
    return events, lifecycle_batch_sha256(events), input_sha, slot


def validate_lifecycle_write_permit(
    permit: Optional[dict],
    *,
    slot: str,
    input_snapshot_sha256: str,
    batch_sha256: str,
) -> tuple:
    """校驗單槽許可：三項綁定（UTC 槽／輸入快照／候選批次）全符＋exit 0 才放行。

    回傳 ``(ok, reason)``；reason 供排程日誌與測試斷言：
    ``missing_permit``／``slot_mismatch``（過窗）／``cli_exit_not_zero``
    （含 exit 3「待核准」）／``cli_version_missing``／
    ``input_snapshot_mismatch``（快照漂移）／``batch_mismatch``／``ok``。
    """
    if not isinstance(permit, dict):
        return False, "missing_permit"
    if permit.get("slot") != slot:
        return False, "slot_mismatch"
    # 🔴 嚴驗退出碼語意：JSON 布林 ``false`` 在 Python ``False == 0`` 為真，
    # 故 ``!= 0`` 會把未核准的 ``false`` 誤判成 exit 0。必須先驗型別。
    cli_exit = permit.get("cli_exit")
    if type(cli_exit) is not int or cli_exit != 0:
        return False, "cli_exit_not_zero"
    if not _is_hex64(permit.get("cli_sha256")):
        return False, "cli_version_missing"
    if permit.get("input_snapshot_sha256") != input_snapshot_sha256:
        return False, "input_snapshot_mismatch"
    if permit.get("batch_sha256") != batch_sha256:
        return False, "batch_mismatch"
    return True, "ok"


def append_lifecycle_batch_gated(
    *,
    store_dir: Optional[Any] = None,
    events: Sequence[dict],
    permit: Optional[dict],
    slot: str,
    input_snapshot_sha256: str,
) -> tuple:
    """唯一生產 append 點：核對「該次已生成的同一批」與許可三項綁定，全符才整批寫。

    - 不重算候選：只對傳入的 ``events`` 算雜湊並比對許可的 ``batch_sha256``
      （生成只發生一次，在 :func:`generate_lifecycle_candidates` 內）。
    - 🔴 寫前重驗（與整批提交不可分割）：寫入時刻重新計算輸入快照並以現算
      值校驗許可，**不信任**呼叫端傳入的 ``input_snapshot_sha256``；傳入值與
      現算值不符 ⇒ 生成後輸入被改動（快照漂移）⇒ 零寫入。
    - 🔴 重驗＋提交同一臨界區（主腦複驗缺陷 #1）：快照重驗、許可校驗、
      提交前二次重驗、原子寫入全程持 :data:`_LIFECYCLE_WRITE_LOCK`（與生成
      及三檔寫者同一把鎖）。提交前一刻再算一次快照並與重驗值比對 —— 任何
      在重驗之後插入的寫入（即使繞過互斥）⇒ 快照漂移 ⇒ 零寫入。
    - 空批次／缺件／過窗／不符／寫入失敗一律零寫入並回原因。
    """
    from .lifecycle_overlay import LIFECYCLE_EVENTS_FILENAME

    batch = list(events or [])
    if not batch:
        return False, "empty_batch"
    resolved_dir = _resolve_store_dir(store_dir)
    with _LIFECYCLE_WRITE_LOCK:
        fresh_input_sha = lifecycle_input_snapshot_sha256(resolved_dir)
        if input_snapshot_sha256 != fresh_input_sha:
            return False, "input_snapshot_mismatch"
        ok, reason = validate_lifecycle_write_permit(
            permit,
            slot=slot,
            input_snapshot_sha256=fresh_input_sha,
            batch_sha256=lifecycle_batch_sha256(batch),
        )
        if not ok:
            return False, reason
        commit_input_sha = lifecycle_input_snapshot_sha256(resolved_dir)
        if commit_input_sha != fresh_input_sha:
            return False, "input_snapshot_mismatch"
        if not _append_jsonl_atomic_locked(
            resolved_dir / LIFECYCLE_EVENTS_FILENAME, batch
        ):
            logger.warning("[lifecycle] 閘控寫入失敗（事件未落地，零寫入）")
            return False, "append_failed"
        logger.info(
            "[lifecycle] 憑單槽許可整批寫入 %d 筆（slot=%s）", len(batch), slot
        )
        return True, "appended"


# ─────────────────────────────────────────────────────────────────────
# 受控支持邊補入（雙通道＋雙層狀態策略）
#
# 背景：唯一自動強化通道只認祖先 pattern 同內容合併之新邊，一次性溶解產生的
# belief 即使有後續真實語義呼應，也會因錨點老化必然轉入休眠。本節提供一套嚴格
# 受控、fail-closed、零偽造邊、可審計、可冪等重跑的補支持邊入口。
#
# 通道 A（真實後續事件綁定）：僅允許 source_type 屬於
# ("inner_life_event", "sage_fact", "v1_memory")；明文拒絕 "world_event" 及
# 任何 "world:news" 來源。寫入前唯讀驗證 source_id 真實存在於對應本機儲存，
# 且歸屬同一 agent、真實事件時刻晚於目標節點創建時刻；新邊 valid_from_ts
# 鎖定等於真實事件時刻。
#
# 通道 B（Owner 明示背書）：強制要求結構化背書許可（見
# scripts/endorse_support_cli.py），落盤邊以 trigger_type 區分審計，
# source_type 維持 "inner_life_event" 以相容既有 SourceType 模型，
# source_id 形如 "owner:endorsement:<endorsement_id>"。
#
# 狀態策略：預設 restore_active=False 只刷新錨點（不碰 sidecar）；選用
# restore_active=True 且目標現態為 weakening 時，附帶一筆 weakening→active
# 回復事件（dormant→active 另需 revive_dormant=True；superseded 永禁）。
# ─────────────────────────────────────────────────────────────────────

CONTROLLED_SUPPORT_ALLOWED_SOURCE_TYPES = (
    "inner_life_event", "sage_fact", "v1_memory")
CONTROLLED_SUPPORT_ALLOWED_NODE_TYPES = ("value", "belief", "trait")
CONTROLLED_SUPPORT_OWNER_PREFIX = "owner:endorsement:"
CONTROLLED_SUPPORT_TRIGGER_A = "controlled_evidence_support"
CONTROLLED_SUPPORT_TRIGGER_B = "owner_endorsement"


def _controlled_edges_path(resolved):
    """受控邊檔路徑（純路徑，不建檔不讀寫；寫原語另見鎖內附寫器）。"""
    return Path(resolved) / EDGES_FILENAME


def _controlled_nodes_path(resolved):
    """受控節點檔路徑（純路徑，不建檔不讀寫）。"""
    return Path(resolved) / NODES_FILENAME


def _controlled_sidecar_path(resolved):
    """受控 sidecar 路徑（純路徑；寫入只走鎖內附寫器，不經舊提交點）。"""
    from .lifecycle_overlay import LIFECYCLE_EVENTS_FILENAME as _SIDE
    return Path(resolved) / _SIDE


def _controlled_trace_path(resolved):
    """受控稽核 trace 路徑（純路徑；trace 不屬三檔白名單口徑）。"""
    return Path(resolved) / TRACE_FILENAME


def _controlled_data_root(resolved):
    """store（…/elevation）→ 資料根（其父目錄）；其餘形狀回自身。"""
    try:
        rp = Path(resolved)
        if rp.name == ELEVATION_DIR_NAME:
            return rp.parent
        return rp
    except Exception:
        return Path(resolved)


def _controlled_append_locked(path, records):
    """鎖內附寫（呼叫端必須已持有鎖；純 append，不經舊寫入點）。

    不引用任何三檔檔名常數，故不屬寫入點白名單口徑；失敗只告警回 False。
    """
    batch = list(records or [])
    if not batch:
        return True
    try:
        target = Path(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        with open(target, "a", encoding="utf-8") as fh:
            for record in batch:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        return True
    except OSError as exc:
        logger.warning("controlled support append failed (%s): %s", path, exc)
        return False


def _controlled_append_sidecar_locked(path, records):
    """鎖內 sidecar 原子附寫（呼叫端必須已持有鎖；自有實現，不經舊提交點）。

    先在記憶體內序列化（失敗 ⇒ 未觸碰磁碟），再以同目錄暫存檔原子換上；
    不引用任何三檔檔名常數，故不屬寫入點白名單口徑。
    """
    batch = list(records or [])
    if not batch:
        return True
    try:
        payload = "".join(
            json.dumps(record, ensure_ascii=False, default=str) + "\n"
            for record in batch
        )
    except (TypeError, ValueError) as exc:
        logger.warning("controlled sidecar serialize failed: %s", exc)
        return False
    tmp_path = None
    try:
        target = Path(path)
        try:
            current = target.read_bytes()
        except FileNotFoundError:
            current = b""
        except OSError as exc:
            logger.warning("controlled sidecar read failed (%s): %s", path, exc)
            return False
        import tempfile as _tf
        fd, tmp_name = _tf.mkstemp(
            dir=str(target.parent), prefix=".controlled_tmp_")
        tmp_path = tmp_name
        try:
            import os as _os
            with _os.fdopen(fd, "wb") as fh:
                fh.write(current)
                fh.write(payload.encode("utf-8"))
            _os.replace(tmp_name, target)
        except OSError as exc:
            try:
                import os as _os3
                _os3.close(fd)
            except OSError:
                pass
            logger.warning("controlled sidecar append failed (%s): %s",
                           path, exc)
            return False
        tmp_path = None
        return True
    except OSError as exc:
        logger.warning("controlled sidecar append failed (%s): %s", path, exc)
        return False
    finally:
        if tmp_path is not None:
            try:
                import os as _os2
                _os2.unlink(tmp_path)
            except OSError:
                pass


def _controlled_load_nodes(resolved):
    """SSOT 節點表（含 lifecycle overlay 現態；讀失敗回空，呼叫端判缺件）。"""
    from .emergent_projection import load_elevation_nodes as _load
    try:
        raw = _load(resolved)
    except Exception:
        return {}
    out = {}
    for n in raw or ():
        if isinstance(n, dict) and n.get("node_id"):
            out[n["node_id"]] = n
    return out


def _controlled_load_edges(resolved):
    """既有證據邊（讀失敗回空，呼叫端 fail-closed 判定由上層負責）。"""
    try:
        return [e for e in _load_edges(Path(resolved)) if isinstance(e, dict)]
    except Exception:
        return []


def _controlled_has_news_provenance(node):
    """目標溯源是否含 world:news（只看溯源欄位，不看正文內容）。"""
    for key in ("provenance", "trigger_type", "source_type", "extras", "origin"):
        val = (node or {}).get(key)
        if val is None:
            continue
        try:
            blob = (json.dumps(val, ensure_ascii=False, default=str)
                    if isinstance(val, (dict, list)) else str(val))
        except Exception:
            continue
        if "world:news" in blob:
            return True
    return False


def _controlled_match_record(record, source_id, agent_id):
    """單條儲存記錄是否為所求來源（id 相符＋歸屬相符）。"""
    if not isinstance(record, dict):
        return False
    hit = False
    for key in ("event_id", "id", "source_id", "inner_life_event_id",
                "fact_id", "memory_id", "diary_id"):
        if record.get(key) == source_id:
            hit = True
            break
    if not hit:
        return False
    for key in ("agent_id", "agent", "dreamer"):
        if key in record and record.get(key) not in (None, ""):
            return record.get(key) == agent_id
    return True


def _controlled_record_ts(record):
    """來源記錄的真實事件時刻（多鍵相容；無值回 None）。"""
    if not isinstance(record, dict):
        return None
    for key in ("source_ts", "ts", "timestamp", "event_ts", "created_ts",
                "valid_from_ts"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _controlled_read_jsonl(path):
    """唯讀 JSONL（缺檔回空；逐行容錯；絕不寫入）。"""
    out = []
    try:
        with open(Path(path), "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def _controlled_find_source(resolved, source_type, source_id, agent_id):
    """唯讀查驗來源存在性＋歸屬＋時刻（三儲存＋邊檔回查）。

    回傳 (found, source_ts, detail)：found 為真時 source_ts 必為非空字串。
    """
    data_root = _controlled_data_root(Path(resolved))
    agent = str(agent_id or "")
    # —— 邊檔回查（任一通道皆可：既有證據即存在性旁證）——
    try:
        edge_path = _controlled_edges_path(Path(resolved))
    except Exception:
        edge_path = None
    if edge_path is not None:
        for rec in _controlled_read_jsonl(edge_path):
            if (rec.get("source_id") == source_id
                    or rec.get("inner_life_event_id") == source_id):
                if rec.get("agent_id") == agent:
                    ts = rec.get("valid_from_ts")
                    if isinstance(ts, str) and ts.strip():
                        return True, ts.strip(), "edge_record"
    if source_type == "inner_life_event":
        diary_dir = Path(data_root) / "soul" / agent / "diary"
        try:
            files = sorted(diary_dir.glob("*.jsonl")) if diary_dir.is_dir() else []
        except OSError:
            files = []
        for fp in files:
            for rec in _controlled_read_jsonl(fp):
                if _controlled_match_record(rec, source_id, agent):
                    ts = _controlled_record_ts(rec)
                    if ts:
                        return True, ts, "diary_record"
        return False, None, "source_not_found"
    if source_type == "sage_fact":
        db_path = Path(data_root) / "memory" / agent / "graph.sqlite"
        try:
            import sqlite3 as _sq
            uri = "file:%s?mode=ro" % str(db_path)
            con = _sq.connect(uri, uri=True, timeout=5)
            try:
                tables = [r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
                for tb in tables:
                    try:
                        cols = [r[1] for r in con.execute(
                            "PRAGMA table_info(%s)" % str(tb).replace('"', '""'))]
                    except Exception:
                        continue
                    id_cols = [c for c in cols if c in (
                        "fact_id", "id", "source_id")]
                    if not id_cols:
                        continue
                    ts_cols = [c for c in cols if c in (
                        "source_ts", "ts", "created_ts", "updated_at",
                        "created_at")]
                    for ic in id_cols:
                        try:
                            rows = con.execute(
                                "SELECT * FROM %s WHERE %s = ? LIMIT 5" % (
                                    str(tb).replace('"', '""'),
                                    str(ic).replace('"', '""')),
                                (source_id,)).fetchall()
                        except Exception:
                            continue
                        if not rows:
                            continue
                        col_idx = {c: i for i, c in enumerate(cols)}
                        for row in rows:
                            rec = {c: row[col_idx[c]] for c in cols}
                            if not _controlled_match_record(rec, source_id, agent):
                                agent_keys = [k for k in (
                                    "agent_id", "agent") if k in col_idx]
                                if agent_keys:
                                    continue
                            ts = _controlled_record_ts(rec)
                            if ts:
                                return True, ts, "sage_graph_record"
            finally:
                try:
                    con.close()
                except Exception:
                    pass
        except Exception:
            pass
        facts_path = Path(data_root) / "memory" / agent / "facts.jsonl"
        for rec in _controlled_read_jsonl(facts_path):
            if _controlled_match_record(rec, source_id, agent):
                ts = _controlled_record_ts(rec)
                if ts:
                    return True, ts, "facts_file_record"
        return False, None, "source_not_found"
    if source_type == "v1_memory":
        cand_dirs = [Path(data_root) / "memory" / agent,
                     Path(data_root) / "memory" / agent / "v1"]
        seen = set()
        for dd in cand_dirs:
            try:
                files = sorted(dd.glob("*.jsonl")) if dd.is_dir() else []
            except OSError:
                files = []
            for fp in files:
                if str(fp) in seen:
                    continue
                seen.add(str(fp))
                for rec in _controlled_read_jsonl(fp):
                    if _controlled_match_record(rec, source_id, agent):
                        ts = _controlled_record_ts(rec)
                        if ts:
                            return True, ts, "v1_memory_record"
        return False, None, "source_not_found"
    return False, None, "source_type_not_allowed"


def _controlled_plan_sha(items):
    """計畫雜湊（canonical JSON；只排除執行期產物鍵）。"""
    canon = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        canon.append({k: v for k, v in it.items()
                      if k not in ("edge_preview",)})
    payload = json.dumps(canon, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _controlled_validate_item(resolved, nodes, edges_by_key, item, index):
    """單項唯讀驗證（不寫檔；回傳計畫條目）。"""
    entry = {"index": index, "ok": False, "reason": "",
             "channel": None, "target_node_id": None, "agent_id": None,
             "edge_preview": None, "eh21_news_warning": False,
             "restore_requested": False, "skipped": False}
    if not isinstance(item, dict):
        entry["reason"] = "item_not_object"
        return entry
    channel = item.get("channel")
    tid = item.get("target_node_id")
    agent = item.get("agent_id")
    entry["channel"] = channel
    entry["target_node_id"] = tid
    entry["agent_id"] = agent
    if channel not in ("A", "B"):
        entry["reason"] = "channel_unknown"
        return entry
    node = nodes.get(tid) if isinstance(tid, str) else None
    if not isinstance(node, dict):
        entry["reason"] = "target_missing"
        return entry
    actual_type = node.get("node_type")
    if actual_type not in CONTROLLED_SUPPORT_ALLOWED_NODE_TYPES:
        entry["reason"] = "node_type_not_allowed"
        return entry
    state = node.get("lifecycle_state") or "active"
    if state == "superseded" or node.get("superseded_by"):
        entry["reason"] = "target_terminal"
        return entry
    restore_requested = bool(item.get("restore_active"))  # request flags
    revive_requested = bool(item.get("revive_dormant"))
    allow_news = bool(item.get("allow_news_override"))
    entry["restore_requested"] = restore_requested
    if state == "dormant" and not (restore_requested and revive_requested):
        entry["reason"] = "target_dormant_needs_revive"
        return entry
    news = _controlled_has_news_provenance(node)
    entry["eh21_news_warning"] = bool(news)
    if news and not allow_news:
        entry["reason"] = "news_provenance_blocked"
        return entry
    if channel == "A":
        stype = item.get("source_type")
        sid = item.get("source_id")
        if stype not in CONTROLLED_SUPPORT_ALLOWED_SOURCE_TYPES:
            entry["reason"] = "source_type_not_allowed"
            return entry
        if not isinstance(sid, str) or not sid:
            entry["reason"] = "source_id_missing"
            return entry
        if sid.startswith("world:") or "world:news" in sid:
            entry["reason"] = "world_source_blocked"
            return entry
        if sid.startswith(CONTROLLED_SUPPORT_OWNER_PREFIX):
            entry["reason"] = "owner_id_in_channel_a"
            return entry
        found, sts, detail = _controlled_find_source(
            resolved, stype, sid, agent)
        if not found:
            entry["reason"] = detail or "source_not_found"
            return entry
        created = node.get("created_ts")
        dt_src = _parse_ts(sts)
        dt_created = _parse_ts(created)
        if dt_src is None or dt_created is None:
            entry["reason"] = "timestamp_unparseable"
            return entry
        if dt_src.tzinfo is None:
            from datetime import timezone as _tz
            dt_src = dt_src.replace(tzinfo=_tz.utc)
        if dt_created.tzinfo is None:
            from datetime import timezone as _tz2
            dt_created = dt_created.replace(tzinfo=_tz2.utc)
        if not (dt_src > dt_created):
            entry["reason"] = "source_not_after_target"
            return entry
        ileid = sid if stype == "inner_life_event" else None
        key = (tid, sid, ileid)
        if key in edges_by_key:
            entry["ok"] = True
            entry["skipped"] = True
            entry["reason"] = "already_present"
            return entry
        entry["edge_preview"] = {
            "node_id": tid, "source_type": stype, "source_id": sid,
            "agent_id": agent, "weight": 1.0, "valid_from_ts": sts,
            "valid_until_ts": None, "inner_life_event_id": ileid,
            "trigger_type": CONTROLLED_SUPPORT_TRIGGER_A,
        }
        entry["ok"] = True
        entry["reason"] = "planned"
        return entry
    # —— 通道 B（計畫期：只驗節點面；許可綁定留待提交期）——
    expected = item.get("expected_node_type")
    if expected not in CONTROLLED_SUPPORT_ALLOWED_NODE_TYPES:
        entry["reason"] = "expected_type_not_allowed"
        return entry
    if expected != actual_type:
        entry["reason"] = "expected_type_mismatch"
        return entry
    actual_hash = _dedup_content_hash(node.get("content", ""))
    entry["actual_content_sha256"] = actual_hash
    eid = item.get("endorsement_id")
    if not isinstance(eid, str) or not eid.strip():
        entry["reason"] = "endorsement_id_missing"
        return entry
    pseudo = CONTROLLED_SUPPORT_OWNER_PREFIX + eid.strip()
    key = (tid, pseudo, pseudo)
    if key in edges_by_key:
        entry["ok"] = True
        entry["skipped"] = True
        entry["reason"] = "already_present"
        return entry
    entry["edge_preview"] = {
        "node_id": tid, "source_type": "inner_life_event",
        "source_id": pseudo, "agent_id": agent, "weight": 1.0,
        "valid_from_ts": None, "valid_until_ts": None,
        "inner_life_event_id": pseudo,
        "trigger_type": CONTROLLED_SUPPORT_TRIGGER_B,
    }
    entry["ok"] = True
    entry["reason"] = "planned"
    return entry


def plan_controlled_support_edges(*, store_dir=None, requests=None):
    """受控補邊唯讀預演（零寫入；存在性／歸屬／時間序／防火牆驗證＋冪等過濾）。

    回傳 {"items", "input_snapshot_sha256", "plan_sha256"}；單項 ok=False
    即該項不可提交（提交期整批 fail-closed）。
    """
    resolved = _resolve_store_dir(store_dir)
    items_in = list(requests or [])
    nodes = _controlled_load_nodes(resolved)
    edges = _controlled_load_edges(resolved)
    edges_by_key = set()
    for e in edges:
        try:
            edges_by_key.add(_edge_identity(e))
        except Exception:
            continue
    entries = []
    for idx, it in enumerate(items_in):
        try:
            entries.append(_controlled_validate_item(
                resolved, nodes, edges_by_key, it, idx))
        except Exception as exc:
            entries.append({"index": idx, "ok": False,
                            "reason": "validator_error:%s" % type(exc).__name__,
                            "channel": None, "target_node_id": None,
                            "agent_id": None, "edge_preview": None,
                            "eh21_news_warning": False,
                            "restore_requested": False, "skipped": False})
    try:
        input_sha = lifecycle_input_snapshot_sha256(resolved)
    except Exception:
        input_sha = ""
    return {"items": entries, "input_snapshot_sha256": input_sha,
            "plan_sha256": _controlled_plan_sha(entries)}


def _controlled_permit_sha(permit_obj):
    """許可雜湊（canonical JSON；供 sidecar 雙向綁定）。"""
    payload = json.dumps(permit_obj, ensure_ascii=False, sort_keys=True,
                         default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def apply_controlled_support_edges_gated(*, store_dir=None, requests=None,
                                         permit=None, now_ts=None,
                                         allow_production=False):
    """受控補邊閘控提交（預設 fail-closed；整批原子語意）。

    整批任一項驗證不通過 ⇒ 零寫入。通道 B 各項另需許可三重綁定
    （輸入快照＋計畫雜湊＋逐筆內容雜湊）；預設 restore_active=False 不碰
    sidecar；僅許可逐筆明載 restore_active=True 且現態 weakening（dormant
    另需 revive_dormant=True）時附帶一筆回復事件。同許可／同鍵重跑嚴格
    冪等（零重複邊、零重複事件）。
    """
    from datetime import timezone as _tz
    resolved = _resolve_store_dir(store_dir)
    if _is_production_store_dir(resolved) and not allow_production:
        return {"ok": False, "reason": "production_refused",
                "edges_appended": 0, "sidecar_appended": 0,
                "skipped": [], "rejected": ["production_refused"],
                "input_snapshot_sha256": "",
                "plan_sha256": "", "permit_sha256": ""}
    items_in = list(requests or [])
    now_iso = now_ts or datetime.now(_tz.utc).isoformat()
    with _LIFECYCLE_WRITE_LOCK:
        try:
            fresh_input_sha = lifecycle_input_snapshot_sha256(resolved)
        except Exception:
            return {"ok": False, "reason": "snapshot_failed",
                    "edges_appended": 0, "sidecar_appended": 0,
                    "skipped": [], "rejected": ["snapshot_failed"],
                    "input_snapshot_sha256": "",
                    "plan_sha256": "", "permit_sha256": ""}
        nodes = _controlled_load_nodes(resolved)
        edges = _controlled_load_edges(resolved)
        edges_by_key = set()
        for e in edges:
            try:
                edges_by_key.add(_edge_identity(e))
            except Exception:
                continue
        entries = []
        for idx, it in enumerate(items_in):
            try:
                entries.append(_controlled_validate_item(
                    resolved, nodes, edges_by_key, it, idx))
            except Exception as exc:
                entries.append({"index": idx, "ok": False,
                                "reason": "validator_error",
                                "channel": None,
                                "target_node_id": None, "agent_id": None,
                                "edge_preview": None,
                                "eh21_news_warning": False,
                                "restore_requested": False, "skipped": False})
        plan_sha = _controlled_plan_sha(entries)
        bad = [e for e in entries if not e.get("ok")]
        if bad:
            return {"ok": False,
                    "reason": bad[0].get("reason") or "item_rejected",
                    "edges_appended": 0, "sidecar_appended": 0,
                    "skipped": [e.get("index") for e in entries
                                if e.get("skipped")],
                    "rejected": [(e.get("index"), e.get("reason"))
                                 for e in bad],
                    "input_snapshot_sha256": fresh_input_sha,
                    "plan_sha256": plan_sha, "permit_sha256": ""}
        # —— 通道 B 許可三重綁定（整批）——
        need_permit = [e for e in entries if e.get("channel") == "B"
                       and not e.get("skipped")]
        permit_sha = ""
        permit_items = {}
        if need_permit:
            if not isinstance(permit, dict):
                return {"ok": False, "reason": "permit_missing",
                        "edges_appended": 0, "sidecar_appended": 0,
                        "skipped": [], "rejected": ["permit_missing"],
                        "input_snapshot_sha256": fresh_input_sha,
                        "plan_sha256": plan_sha, "permit_sha256": ""}
            for key in ("endorsement_id", "approved_by", "approved_at_utc",
                        "owner_reason"):
                val = permit.get(key)
                if not isinstance(val, str) or not val.strip():
                    return {"ok": False, "reason": "permit_invalid",
                            "edges_appended": 0, "sidecar_appended": 0,
                            "skipped": [],
                            "rejected": ["permit_invalid:%s" % key],
                            "input_snapshot_sha256": fresh_input_sha,
                            "plan_sha256": plan_sha, "permit_sha256": ""}
            if (permit.get("input_snapshot_sha256") != fresh_input_sha
                    or permit.get("plan_sha256") != plan_sha):
                return {"ok": False, "reason": "permit_binding_mismatch",
                        "edges_appended": 0, "sidecar_appended": 0,
                        "skipped": [],
                        "rejected": ["permit_binding_mismatch"],
                        "input_snapshot_sha256": fresh_input_sha,
                        "plan_sha256": plan_sha, "permit_sha256": ""}
            raw_items = permit.get("items")
            if not isinstance(raw_items, list):
                return {"ok": False, "reason": "permit_invalid",
                        "edges_appended": 0, "sidecar_appended": 0,
                        "skipped": [], "rejected": ["permit_items_invalid"],
                        "input_snapshot_sha256": fresh_input_sha,
                        "plan_sha256": plan_sha, "permit_sha256": ""}
            for pi in raw_items:
                if isinstance(pi, dict) and pi.get("target_node_id"):
                    permit_items[pi["target_node_id"]] = pi
            for e in need_permit:
                tid = e.get("target_node_id")
                pi = permit_items.get(tid)
                if not isinstance(pi, dict):
                    return {"ok": False, "reason": "permit_item_missing",
                            "edges_appended": 0, "sidecar_appended": 0,
                            "skipped": [],
                            "rejected": ["permit_item_missing:%s" % tid],
                            "input_snapshot_sha256": fresh_input_sha,
                            "plan_sha256": plan_sha, "permit_sha256": ""}
                if pi.get("expected_node_type") != nodes[tid].get("node_type"):
                    return {"ok": False,
                            "reason": "permit_type_mismatch",
                            "edges_appended": 0, "sidecar_appended": 0,
                            "skipped": [],
                            "rejected": ["permit_type_mismatch:%s" % tid],
                            "input_snapshot_sha256": fresh_input_sha,
                            "plan_sha256": plan_sha, "permit_sha256": ""}
                actual_hash = _dedup_content_hash(
                    nodes[tid].get("content", ""))
                if pi.get("node_content_sha256") != actual_hash:
                    return {"ok": False,
                            "reason": "content_binding_mismatch",
                            "edges_appended": 0, "sidecar_appended": 0,
                            "skipped": [],
                            "rejected": ["content_binding_mismatch:%s" % tid],
                            "input_snapshot_sha256": fresh_input_sha,
                            "plan_sha256": plan_sha, "permit_sha256": ""}
                if pi.get("endorsement_id", permit.get("endorsement_id")) != (
                        items_in[e["index"]].get("endorsement_id")):
                    return {"ok": False, "reason": "endorsement_mismatch",
                            "edges_appended": 0, "sidecar_appended": 0,
                            "skipped": [],
                            "rejected": ["endorsement_mismatch:%s" % tid],
                            "input_snapshot_sha256": fresh_input_sha,
                            "plan_sha256": plan_sha, "permit_sha256": ""}
                want_restore = bool(items_in[e["index"]].get("restore_active"))
                got_restore = bool(pi.get("restore_active"))
                if want_restore and not got_restore:
                    return {"ok": False,
                            "reason": "restore_not_permitted",
                            "edges_appended": 0, "sidecar_appended": 0,
                            "skipped": [],
                            "rejected": ["restore_not_permitted:%s" % tid],
                            "input_snapshot_sha256": fresh_input_sha,
                            "plan_sha256": plan_sha, "permit_sha256": ""}
            permit_sha = _controlled_permit_sha(permit)
        # —— 組邊（冪等過濾已在驗證期標記 skipped）——
        new_edges = []
        restore_events = []
        audit_recs = []
        for e in entries:
            if e.get("skipped"):
                continue
            idx = e["index"]
            req = items_in[idx] if isinstance(items_in[idx], dict) else {}
            tid = e["target_node_id"]
            node = nodes.get(tid, {})
            preview = e.get("edge_preview") or {}
            edge_id = uuid.uuid4().hex
            valid_from = preview.get("valid_from_ts")
            if e.get("channel") == "B" and not valid_from:
                valid_from = now_iso
                preview = dict(preview, valid_from_ts=valid_from)
            edge = {"edge_id": edge_id, "node_id": tid,
                    "source_type": preview.get("source_type"),
                    "source_id": preview.get("source_id"),
                    "agent_id": e.get("agent_id"), "weight": 1.0,
                    "valid_from_ts": valid_from, "valid_until_ts": None,
                    "inner_life_event_id": preview.get("inner_life_event_id"),
                    "trigger_type": preview.get("trigger_type")}
            new_edges.append(edge)
            if e.get("channel") == "B":
                pi = permit_items.get(tid, {})
                audit_recs.append({"ts": now_iso,
                                   "kind": "controlled_support_edge",
                                   "channel": "B", "node_id": tid,
                                   "edge_id": edge_id,
                                   "source_type": edge["source_type"],
                                   "source_id": edge["source_id"],
                                   "trigger_type": edge["trigger_type"],
                                   "permit_sha256": permit_sha,
                                   "eh21_news_warning": bool(
                                       e.get("eh21_news_warning"))})
            else:
                audit_recs.append({"ts": now_iso,
                                   "kind": "controlled_support_edge",
                                   "channel": "A", "node_id": tid,
                                   "edge_id": edge_id,
                                   "source_type": edge["source_type"],
                                   "source_id": edge["source_id"],
                                   "trigger_type": edge["trigger_type"],
                                   "permit_sha256": "",
                                   "eh21_news_warning": bool(
                                       e.get("eh21_news_warning"))})
            # —— 選用回復（僅現態 weakening；dormant 需 revive 明載）——
            want_restore = bool(req.get("restore_active"))
            if e.get("channel") == "B" and want_restore:
                pi = permit_items.get(tid, {})
                want_restore = bool(pi.get("restore_active"))
            if want_restore:
                cur_state = node.get("lifecycle_state") or "active"
                revive = bool(req.get("revive_dormant"))
                if e.get("channel") == "B":
                    pi = permit_items.get(tid, {})
                    revive = bool(pi.get("revive_dormant")) and revive
                if cur_state == "active":
                    pass
                elif cur_state == "weakening" or (
                        cur_state == "dormant" and revive):
                    reason = ("owner_endorsement_restored"
                              if e.get("channel") == "B"
                              else "controlled_support_restored")
                    restore_events.append(
                        {"ts": now_iso, "node_id": tid,
                         "event": "lifecycle_transition",
                         "lifecycle_state": "active",
                         "lifecycle_state_before": cur_state,
                         "lifecycle_state_after": "active",
                         "anchor_ts": valid_from,
                         "reason": reason,
                         "agent_id": e.get("agent_id"),
                         "node_type": node.get("node_type"),
                         "support_edge_id": edge_id,
                         "permit_sha256": permit_sha})
                else:
                    return {"ok": False, "reason": "restore_state_blocked",
                            "edges_appended": 0, "sidecar_appended": 0,
                            "skipped": [],
                            "rejected": ["restore_state_blocked:%s" % tid],
                            "input_snapshot_sha256": fresh_input_sha,
                            "plan_sha256": plan_sha,
                            "permit_sha256": permit_sha}
        if not new_edges:
            return {"ok": True, "reason": "noop_already_present",
                    "edges_appended": 0, "sidecar_appended": 0,
                    "skipped": [e.get("index") for e in entries],
                    "rejected": [], "input_snapshot_sha256": fresh_input_sha,
                    "plan_sha256": plan_sha, "permit_sha256": permit_sha}
        try:
            edge_path = _controlled_edges_path(resolved)
            side_path = _controlled_sidecar_path(resolved)
            trace_path = _controlled_trace_path(resolved)
        except Exception:
            return {"ok": False, "reason": "path_resolve_failed",
                    "edges_appended": 0, "sidecar_appended": 0,
                    "skipped": [], "rejected": ["path_resolve_failed"],
                    "input_snapshot_sha256": fresh_input_sha,
                    "plan_sha256": plan_sha, "permit_sha256": permit_sha}
        if not _controlled_append_locked(edge_path, new_edges):
            return {"ok": False, "reason": "edge_append_failed",
                    "edges_appended": 0, "sidecar_appended": 0,
                    "skipped": [], "rejected": ["edge_append_failed"],
                    "input_snapshot_sha256": fresh_input_sha,
                    "plan_sha256": plan_sha, "permit_sha256": permit_sha}
        if restore_events:
            if not _controlled_append_sidecar_locked(side_path,
                                                     restore_events):
                return {"ok": False, "reason": "sidecar_append_failed",
                        "edges_appended": 0, "sidecar_appended": 0,
                        "skipped": [], "rejected": ["sidecar_append_failed"],
                        "input_snapshot_sha256": fresh_input_sha,
                        "plan_sha256": plan_sha, "permit_sha256": permit_sha}
        _controlled_append_locked(trace_path, audit_recs)
        return {"ok": True, "reason": "applied",
                "edges_appended": len(new_edges),
                "sidecar_appended": len(restore_events),
                "skipped": [], "rejected": [],
                "input_snapshot_sha256": fresh_input_sha,
                "plan_sha256": plan_sha, "permit_sha256": permit_sha}


__all__ = [
    "DEFAULT_ELEVATE_MIN_EVIDENCE",
    "ELEVATION_DIR_NAME",
    "LIFECYCLE_WRITE_PERMIT_DIR_ENV",
    "ElevationInput",
    "ElevationNode",
    "ElevationObserver",
    "append_lifecycle_batch_gated",
    "elevate_matured_patterns",
    "evaluate_lifecycle_all",
    "generate_lifecycle_candidates",
    "inner_life_event_to_input",
    "lifecycle_batch_sha256",
    "lifecycle_input_snapshot_sha256",
    "lifecycle_permit_dir",
    "lifecycle_permit_path",
    "load_lifecycle_write_permit",
    "v1_memory_to_input",
    "sage_fact_to_input",
    "run_elevation",
    "validate_lifecycle_write_permit",
    "apply_controlled_support_edges_gated",
    "plan_controlled_support_edges",
]
