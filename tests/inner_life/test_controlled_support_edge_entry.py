"""受控支持邊補入入口測試（ELEVATION-CONTROLLED-SUPPORT-EDGE-ENTRY-1）。

全合成（SYNTH-*／2030-*，零真實 32-hex、零 2026-*）；同行程呼叫 CLI
main（零 subprocess，R5 守衛維持 23/23）。
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util as _ilu
import io
import json
from pathlib import Path

import pytest

from src.inner_life import elevation_adapter as adapter

AGENT = "agent_synth"
NOW = "2030-05-01T02:00:00+00:00"
NODES_NAME = "elevation_nodes.jsonl"
EDGES_NAME = "elevation_edges.jsonl"
SIDECAR_NAME = "elevation_lifecycle_events.jsonl"
TRACE_NAME = "elevation_trace.jsonl"


def _cli():
    cli_path = (Path(__file__).resolve().parents[2]
                / "scripts" / "endorse_support_cli.py")
    spec = _ilu.spec_from_file_location("endorse_support_cli_test",
                                        str(cli_path))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _node(nid, ntype, created, state="active", content=None, provenance=None):
    rec = {"node_id": nid, "node_type": ntype, "agent_id": AGENT,
           "content": content if content is not None else "synth-%s" % nid,
           "confidence": 0.5, "stability": 0.3, "valence": "neutral",
           "created_ts": created, "last_support_ts": created,
           "lineage_depth": 0, "lineage_path": [],
           "parent_node_id": None, "provenance_ref": None,
           "lifecycle_state": state, "superseded_by": None}
    if provenance is not None:
        rec["provenance"] = provenance
    return rec


def _write_lines(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _read_lines(path):
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    return [json.loads(ln) for ln in raw.decode("utf-8").splitlines()
            if ln.strip()]


def _sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _make_store(root, nodes, sidecar=None):
    store = Path(root) / "data" / "elevation"
    _write_lines(store / NODES_NAME, nodes)
    _write_lines(store / EDGES_NAME, [])
    if sidecar is not None:
        _write_lines(store / SIDECAR_NAME, sidecar)
    return store


def _diary(root, agent, event_id, ts):
    day = ts[:10]
    path = (Path(root) / "data" / "soul" / agent / "diary" / ("%s.jsonl" % day))
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event_id": event_id, "agent_id": agent,
                             "ts": ts, "narrative": "synth-event"},
                            ensure_ascii=False) + "\n")
    return event_id


def _facts(root, agent, fact_id, ts):
    path = Path(root) / "data" / "memory" / agent / "facts.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"fact_id": fact_id, "agent_id": agent,
                             "ts": ts, "content": "synth-fact"},
                            ensure_ascii=False) + "\n")
    return fact_id


def _run_cli(args):
    mod = _cli()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = mod.main(list(args))
    return rc, buf.getvalue()


def _write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2,
                                     sort_keys=True),
                          encoding="utf-8")
    return str(path)


def _permit_from_plan(plan, items_extra, endorsement_id="SYNTH-ENDORSE-0001"):
    assert plan["items"], "plan 不得為空（否則許可無意義）"
    pitems = []
    for entry, extra in zip(plan["items"], items_extra):
        assert entry.get("ok"), "plan 項須先全綠：%s" % entry
        pitems.append({
            "target_node_id": entry["target_node_id"],
            "agent_id": entry["agent_id"],
            "expected_node_type": extra.get("expected_node_type"),
            "node_content_sha256": entry.get("actual_content_sha256"),
            "restore_active": bool(extra.get("restore_active", False)),
            "revive_dormant": bool(extra.get("revive_dormant", False)),
            "allow_news_override": bool(extra.get("allow_news_override",
                                                  False)),
        })
    return {"endorsement_id": endorsement_id, "approved_by": "owner_synth",
            "approved_at_utc": "2030-05-01T00:00:00+00:00",
            "owner_reason": "synth-retain",
            "items": pitems,
            "input_snapshot_sha256": plan["input_snapshot_sha256"],
            "plan_sha256": plan["plan_sha256"]}


def _gen_events(store, now=NOW):
    return adapter._generate_lifecycle_events(store, now)


# ── S1：預設 dry-run 零寫入 ──────────────────────────────────────────


def test_s1_dry_run_writes_nothing(tmp_path):
    nid = "SYNTH-S1-0001"
    store = _make_store(tmp_path, [_node(nid, "belief", "2030-01-05T08:00:00+00:00")])
    _diary(tmp_path, AGENT, "SYNTH-EV-S1-0001", "2030-04-29T08:00:00+00:00")
    req = {"items": [{"channel": "A", "target_node_id": nid,
                      "agent_id": AGENT, "source_type": "inner_life_event",
                      "source_id": "SYNTH-EV-S1-0001"}]}
    req_path = _write_json(tmp_path / "req.json", req)
    before_edges = _sha(store / EDGES_NAME)
    sidecar_exists = (store / SIDECAR_NAME).exists()
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan = json.loads(out)["plan"]
    assert plan["items"][0]["ok"] is True
    assert _sha(store / EDGES_NAME) == before_edges
    assert (store / SIDECAR_NAME).exists() == sidecar_exists


# ── S2：通道 A 真實事件寫入 1 邊，錨點刷新後不再轉弱 ──────────────────


def test_s2_channel_a_real_event_appends_edge_and_holds(tmp_path):
    nid = "SYNTH-S2-0001"
    store = _make_store(tmp_path, [_node(nid, "belief", "2030-01-01T08:00:00+00:00")])
    pre = _gen_events(store)
    assert any(e.get("node_id") == nid and e.get("lifecycle_state") == "weakening"
               for e in pre), "反空轉：無邊時必須先有 weakening 候選"
    _diary(tmp_path, AGENT, "SYNTH-EV-S2-0001", "2030-04-29T08:00:00+00:00")
    req = {"items": [{"channel": "A", "target_node_id": nid,
                      "agent_id": AGENT, "source_type": "inner_life_event",
                      "source_id": "SYNTH-EV-S2-0001"}]}
    req_path = _write_json(tmp_path / "req.json", req)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--now", NOW])
    assert rc == 0, out
    result = json.loads(out)["result"]
    assert result["ok"] is True and result["edges_appended"] == 1
    assert result["sidecar_appended"] == 0
    edges = _read_lines(store / EDGES_NAME)
    assert len(edges) == 1
    assert edges[0]["valid_from_ts"] == "2030-04-29T08:00:00+00:00"
    assert edges[0]["trigger_type"] == "controlled_evidence_support"
    assert not (store / SIDECAR_NAME).exists()
    post = _gen_events(store)
    assert not any(e.get("node_id") == nid for e in post), (
        "錨點刷新後不得再有該節點轉變：%s" % post)


def test_s2b_channel_a_sage_fact_appends_edge(tmp_path):
    nid = "SYNTH-S2B-0001"
    store = _make_store(tmp_path, [_node(nid, "trait", "2030-01-01T08:00:00+00:00")])
    _facts(tmp_path, AGENT, "SYNTH-FACT-S2B-0001", "2030-04-28T08:00:00+00:00")
    req = {"items": [{"channel": "A", "target_node_id": nid,
                      "agent_id": AGENT, "source_type": "sage_fact",
                      "source_id": "SYNTH-FACT-S2B-0001"}]}
    req_path = _write_json(tmp_path / "req.json", req)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--now", NOW])
    assert rc == 0, out
    result = json.loads(out)["result"]
    assert result["ok"] is True and result["edges_appended"] == 1
    edges = _read_lines(store / EDGES_NAME)
    assert edges[0]["source_type"] == "sage_fact"


# ── S3：通道 A 反例全硬拒零寫入 ───────────────────────────────────────


@pytest.mark.parametrize("case", ["missing", "cross_agent", "stale_ts",
                                  "world_event", "world_news"])
def test_s3_channel_a_counterexamples_rejected(tmp_path, case):
    nid = "SYNTH-S3-0001"
    store = _make_store(tmp_path, [_node(nid, "belief", "2030-02-01T08:00:00+00:00")])
    item = {"channel": "A", "target_node_id": nid, "agent_id": AGENT}
    if case == "missing":
        item.update({"source_type": "inner_life_event",
                     "source_id": "SYNTH-EV-NOT-EXIST-0001"})
        expect = "source_not_found"
    elif case == "cross_agent":
        _diary(tmp_path, "agent_other", "SYNTH-EV-S3-0002",
               "2030-04-29T08:00:00+00:00")
        item.update({"source_type": "inner_life_event",
                     "source_id": "SYNTH-EV-S3-0002"})
        expect = "source_not_found"
    elif case == "stale_ts":
        _diary(tmp_path, AGENT, "SYNTH-EV-S3-0003", "2030-01-01T08:00:00+00:00")
        item.update({"source_type": "inner_life_event",
                     "source_id": "SYNTH-EV-S3-0003"})
        expect = "source_not_after_target"
    elif case == "world_event":
        _diary(tmp_path, AGENT, "SYNTH-WORLD-0001",
               "2030-04-29T08:00:00+00:00")
        item.update({"source_type": "world_event",
                     "source_id": "SYNTH-WORLD-0001"})
        expect = "source_type_not_allowed"
    else:
        _diary(tmp_path, AGENT, "world:news:SYNTH-0001",
               "2030-04-29T08:00:00+00:00")
        item.update({"source_type": "inner_life_event",
                     "source_id": "world:news:SYNTH-0001"})
        expect = "world_source_blocked"
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    before = _sha(store / EDGES_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--now", NOW])
    assert rc == 1, out
    assert json.loads(out)["result"]["ok"] is False
    assert _sha(store / EDGES_NAME) == before
    assert not (store / SIDECAR_NAME).exists()
    plan = adapter.plan_controlled_support_edges(store_dir=store,
                                                 requests=[item])
    assert plan["items"][0]["ok"] is False
    assert plan["items"][0]["reason"] == expect


# ── S4：通道 B 合法背書（預設不回復） ────────────────────────────────


def test_s4_channel_b_endorsed_edge_only_and_idempotent(tmp_path):
    nid = "SYNTH-S4-0001"
    created = "2030-04-10T08:00:00+00:00"
    store = _make_store(tmp_path, [_node(nid, "belief", created,
                                          content="synth-retain-me")])
    item = {"channel": "B", "target_node_id": nid, "agent_id": AGENT,
            "expected_node_type": "belief",
            "endorsement_id": "SYNTH-ENDORSE-S4-0001",
            "restore_active": False}
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan = json.loads(out)["plan"]
    permit = _permit_from_plan(plan, [item],
                               endorsement_id="SYNTH-ENDORSE-S4-0001")
    permit_path = _write_json(tmp_path / "permit.json", permit)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--permit", permit_path, "--now", NOW])
    assert rc == 0, out
    result = json.loads(out)["result"]
    assert result["ok"] is True and result["edges_appended"] == 1
    assert result["sidecar_appended"] == 0
    assert not (store / SIDECAR_NAME).exists()
    edges = _read_lines(store / EDGES_NAME)
    assert len(edges) == 1 and edges[0]["trigger_type"] == "owner_endorsement"
    assert edges[0]["source_id"] == "owner:endorsement:SYNTH-ENDORSE-S4-0001"
    post = _gen_events(store)
    assert not any(e.get("node_id") == nid and
                   e.get("lifecycle_state") == "dormant" for e in post)
    # 重跑（新許可，新快照綁定）→ 零重複
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan2 = json.loads(out)["plan"]
    assert plan2["items"][0].get("skipped") is True
    permit2 = _permit_from_plan(plan2, [item],
                               endorsement_id="SYNTH-ENDORSE-S4-0001")
    permit_path2 = _write_json(tmp_path / "permit2.json", permit2)
    before_edges = _sha(store / EDGES_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--permit", permit_path2, "--now", NOW])
    assert rc == 0, out
    assert json.loads(out)["result"]["edges_appended"] == 0
    assert _sha(store / EDGES_NAME) == before_edges


# ── S5：通道 B 選用回復 weakening→active ────────────────────────────


def test_s5_channel_b_restore_weakening_to_active(tmp_path):
    nid = "SYNTH-S5-0001"
    created = "2030-01-10T08:00:00+00:00"
    store = _make_store(
        tmp_path, [_node(nid, "belief", created, content="synth-keep-me")],
        sidecar=[{"node_id": nid, "lifecycle_state": "weakening",
                  "ts": "2030-04-20T02:00:00+00:00"}])
    from src.inner_life.emergent_projection import (
        load_elevation_nodes as _load_nodes)
    assert _load_nodes(store)[0]["lifecycle_state"] == "weakening"
    item = {"channel": "B", "target_node_id": nid, "agent_id": AGENT,
            "expected_node_type": "belief",
            "endorsement_id": "SYNTH-ENDORSE-S5-0001",
            "restore_active": True}
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan = json.loads(out)["plan"]
    permit = _permit_from_plan(plan, [item],
                               endorsement_id="SYNTH-ENDORSE-S5-0001")
    permit_path = _write_json(tmp_path / "permit.json", permit)
    sidecar_before = _sha(store / SIDECAR_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--permit", permit_path, "--now", NOW])
    assert rc == 0, out
    result = json.loads(out)["result"]
    assert result["ok"] is True and result["edges_appended"] == 1
    assert result["sidecar_appended"] == 1
    assert _sha(store / SIDECAR_NAME) != sidecar_before
    events = _read_lines(store / SIDECAR_NAME)
    restores = [e for e in events
                if e.get("lifecycle_state_after") == "active"]
    assert len(restores) == 1
    assert restores[0]["lifecycle_state_before"] == "weakening"
    assert restores[0]["support_edge_id"]
    assert restores[0]["permit_sha256"] == result["permit_sha256"]
    assert _load_nodes(store)[0]["lifecycle_state"] == "active"
    # 重跑零重複
    n_edges = len(_read_lines(store / EDGES_NAME))
    n_events = len(_read_lines(store / SIDECAR_NAME))
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan2 = json.loads(out)["plan"]
    assert plan2["items"][0].get("skipped") is True
    assert len(_read_lines(store / EDGES_NAME)) == n_edges
    assert len(_read_lines(store / SIDECAR_NAME)) == n_events


def test_s5b_dormant_without_revive_rejected_but_revive_allowed(tmp_path):
    nid = "SYNTH-S5B-0001"
    created = "2030-01-01T08:00:00+00:00"
    store = _make_store(
        tmp_path, [_node(nid, "belief", created, content="synth-sleepy")],
        sidecar=[{"node_id": nid, "lifecycle_state": "dormant",
                  "ts": "2030-04-01T02:00:00+00:00"}])
    base = {"channel": "B", "target_node_id": nid, "agent_id": AGENT,
            "expected_node_type": "belief",
            "endorsement_id": "SYNTH-ENDORSE-S5B-0001",
            "restore_active": True}
    req_path = _write_json(tmp_path / "req.json", {"items": [dict(base)]})
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan = json.loads(out)["plan"]
    assert plan["items"][0]["ok"] is False
    assert plan["items"][0]["reason"] == "target_dormant_needs_revive"
    # 帶 revive → 放行
    item = dict(base, revive_dormant=True)
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan = json.loads(out)["plan"]
    assert plan["items"][0]["ok"] is True
    permit = _permit_from_plan(plan, [item],
                               endorsement_id="SYNTH-ENDORSE-S5B-0001")
    permit["items"][0]["revive_dormant"] = True
    permit_path = _write_json(tmp_path / "permit.json", permit)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--permit", permit_path, "--now", NOW])
    assert rc == 0, out
    result = json.loads(out)["result"]
    assert result["ok"] is True and result["sidecar_appended"] == 1


def test_s5c_superseded_never_restored(tmp_path):
    nid = "SYNTH-S5C-0001"
    store = _make_store(
        tmp_path, [_node(nid, "belief", "2030-01-01T08:00:00+00:00")],
        sidecar=[{"node_id": nid, "lifecycle_state": "superseded",
                  "ts": "2030-04-01T02:00:00+00:00"}])
    item = {"channel": "B", "target_node_id": nid, "agent_id": AGENT,
            "expected_node_type": "belief",
            "endorsement_id": "SYNTH-ENDORSE-S5C-0001",
            "restore_active": True}
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    before_edges = _sha(store / EDGES_NAME)
    before_side = _sha(store / SIDECAR_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--now", NOW])
    assert rc == 1, out
    assert _sha(store / EDGES_NAME) == before_edges
    assert _sha(store / SIDECAR_NAME) == before_side


# ── S6：欠許可／綁定不符／禁型／新聞溯源 → 全硬拒零寫入 ─────────────


def _s6_store(tmp_path, ntype="belief", provenance=None):
    nid = "SYNTH-S6-0001"
    store = _make_store(tmp_path, [_node(nid, ntype, "2030-02-01T08:00:00+00:00",
                                          content="synth-guarded",
                                          provenance=provenance)])
    item = {"channel": "B", "target_node_id": nid, "agent_id": AGENT,
            "expected_node_type": "belief",
            "endorsement_id": "SYNTH-ENDORSE-S6-0001",
            "restore_active": False}
    return store, nid, item


def _s6_permit(tmp_path, store, item):
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan = json.loads(out)["plan"]
    assert plan["items"][0]["ok"] is True
    permit = _permit_from_plan(plan, [item],
                               endorsement_id="SYNTH-ENDORSE-S6-0001")
    return _write_json(tmp_path / "permit.json", permit), req_path


def _assert_zero_writes(store, before_edges, before_side):
    assert _sha(store / EDGES_NAME) == before_edges
    if before_side is None:
        assert not (store / SIDECAR_NAME).exists()
    else:
        assert _sha(store / SIDECAR_NAME) == before_side


def test_s6a_missing_permit_rejected(tmp_path):
    store, _nid, item = _s6_store(tmp_path)
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    before_edges = _sha(store / EDGES_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--now", NOW])
    assert rc == 1, out
    assert json.loads(out)["result"]["reason"] == "permit_missing"
    _assert_zero_writes(store, before_edges, None)


def test_s6b_content_hash_mismatch_rejected(tmp_path):
    store, _nid, item = _s6_store(tmp_path)
    permit_path, req_path = _s6_permit(tmp_path, store, item)
    permit = json.loads(Path(permit_path).read_text(encoding="utf-8"))
    permit["items"][0]["node_content_sha256"] = "0" * 64
    permit_path = _write_json(tmp_path / "permit_bad.json", permit)
    before_edges = _sha(store / EDGES_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--permit", permit_path, "--now", NOW])
    assert rc == 1, out
    assert json.loads(out)["result"]["reason"] == "content_binding_mismatch"
    _assert_zero_writes(store, before_edges, None)


def test_s6c_snapshot_and_plan_mismatch_rejected(tmp_path):
    store, _nid, item = _s6_store(tmp_path)
    permit_path, req_path = _s6_permit(tmp_path, store, item)
    before_edges = _sha(store / EDGES_NAME)
    for key in ("input_snapshot_sha256", "plan_sha256"):
        permit = json.loads(Path(permit_path).read_text(encoding="utf-8"))
        permit[key] = "0" * 64
        bad_path = _write_json(tmp_path / ("permit_%s.json" % key), permit)
        rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                            "--apply", "--permit", bad_path, "--now", NOW])
        assert rc == 1, out
        assert (json.loads(out)["result"]["reason"]
                == "permit_binding_mismatch")
        _assert_zero_writes(store, before_edges, None)


@pytest.mark.parametrize("ntype", ["essence", "pattern"])
def test_s6d_forbidden_types_rejected(tmp_path, ntype):
    store, _nid, item = _s6_store(tmp_path, ntype=ntype)
    item = dict(item, expected_node_type=ntype)
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    before_edges = _sha(store / EDGES_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--now", NOW])
    assert rc == 1, out
    _assert_zero_writes(store, before_edges, None)


def test_s6e_news_provenance_blocked_without_override(tmp_path):
    store, _nid, item = _s6_store(
        tmp_path, provenance={"trigger_type": "world:news:digest",
                              "source_system": "world"})
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    before_edges = _sha(store / EDGES_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--now", NOW])
    assert rc == 1, out
    assert json.loads(out)["result"]["reason"] == "news_provenance_blocked"
    _assert_zero_writes(store, before_edges, None)


def test_s6f_restore_without_permit_flag_rejected(tmp_path):
    store, _nid, item = _s6_store(tmp_path)
    item = dict(item, restore_active=True)
    req_path = _write_json(tmp_path / "req.json", {"items": [item]})
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path])
    assert rc == 0, out
    plan = json.loads(out)["plan"]
    assert plan["items"][0]["ok"] is True
    permit = _permit_from_plan(plan, [dict(item, restore_active=False)],
                               endorsement_id="SYNTH-ENDORSE-S6-0001")
    permit_path = _write_json(tmp_path / "permit.json", permit)
    before_edges = _sha(store / EDGES_NAME)
    rc, out = _run_cli(["--store-dir", str(store), "--requests", req_path,
                        "--apply", "--permit", permit_path, "--now", NOW])
    assert rc == 1, out
    assert json.loads(out)["result"]["reason"] == "restore_not_permitted"
    _assert_zero_writes(store, before_edges, None)
