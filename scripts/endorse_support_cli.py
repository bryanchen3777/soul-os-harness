"""受控支持邊補入 CLI（唯讀優先；預設 dry-run 零寫入）。

用法：
  endorse_support_cli.py --store-dir <elev.DIR> --requests <items.json>
  endorse_support_cli.py --store-dir <elev.DIR> --requests <items.json> --report <out.json>
  endorse_support_cli.py --store-dir <elev.DIR> --requests <items.json> --apply [--permit <permit.json>]
  endorse_support_cli.py --store-dir <elev.DIR> --requests <items.json> --apply --permit <p.json> --report <out.json>

requests 檔：{"items": [...]} 或 [...]（見 adapter plan 介面）。
permit 檔：Owner 背書許可 JSON（通道 B 必備；純通道 A 可省略）。

生產守門：目標落在生產資料根內時，無 --allow-production-apply 一律
exit 2 零寫入；有旗標仍須有效許可（提交期三重綁定），否則同樣拒收。
TEMP 守門：環境 TEMP 字串落在生產內 ⇒ 啟動前 exit 2（冷啟動防寫）。
--report 落在生產內 ⇒ exit 2（寫前檢查，不觸碰目標）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path


def _production_roots():
    roots = []
    try:
        from src.paths import production_data_root
        roots.append(production_data_root())
        roots.append(production_data_root() / "elevation")
    except Exception:
        pass
    try:
        here = Path(__file__).resolve()
        for parent in here.parents:
            if parent.name == "data":
                roots.append(parent)
                roots.append(parent / "elevation")
                break
        else:
            roots.append(here.parents[2] / "data")
            roots.append(here.parents[2] / "data" / "elevation")
    except Exception:
        pass
    try:
        env_root = os.environ.get("SOUL_OS_DATA_DIR")
        if env_root:
            roots.append(Path(env_root))
            roots.append(Path(env_root) / "elevation")
    except Exception:
        pass
    try:
        from src import paths as _paths_mod
        cached = getattr(_paths_mod, "_DATA_ROOT", None)
        if cached is not None:
            roots.append(Path(cached))
            roots.append(Path(cached) / "elevation")
    except Exception:
        pass
    return roots


def _inside_production(path):
    try:
        rp = Path(path).resolve()
    except OSError:
        return True
    for prod in _production_roots():
        try:
            pp = Path(prod).resolve()
        except OSError:
            continue
        if rp == pp or pp in rp.parents:
            return True
    return False


def _temp_inside_production():
    for key in ("TMPDIR", "TEMP", "TMP"):
        val = os.environ.get(key)
        if isinstance(val, str) and val.strip():
            if _inside_production(val.strip()):
                return True
    return False


def _load_json_file(path):
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        return None, b"", "read_failed:%s" % type(exc).__name__
    try:
        return json.loads(raw.decode("utf-8")), raw, ""
    except (ValueError, UnicodeDecodeError):
        return None, raw, "bad_json"


def _sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def build_parser():
    parser = argparse.ArgumentParser(
        description="Controlled support-edge entry (dry-run first).")
    parser.add_argument("--store-dir", required=True)
    parser.add_argument("--requests", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--permit", default=None)
    parser.add_argument("--report", default=None)
    parser.add_argument("--allow-production-apply", action="store_true")
    parser.add_argument("--now", default=None)
    return parser


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code != 0 else 0
    if _temp_inside_production():
        print("refused: TEMP inside production", file=sys.stderr)
        return 2
    try:
        from src.inner_life import elevation_adapter as adapter
    except Exception as exc:
        print("import_failed:%s" % type(exc).__name__, file=sys.stderr)
        return 1
    try:
        resolved = adapter._resolve_store_dir(args.store_dir)
    except Exception:
        print("store_resolve_failed", file=sys.stderr)
        return 1
    if adapter._is_production_store_dir(resolved) and not args.allow_production_apply:
        print("refused: production store without flag", file=sys.stderr)
        return 2
    if args.report and _inside_production(args.report):
        print("refused: report inside production", file=sys.stderr)
        return 2
    req_obj, req_raw, req_err = _load_json_file(args.requests)
    if req_obj is None:
        print("requests_%s" % (req_err or "invalid"), file=sys.stderr)
        return 1
    items = req_obj.get("items") if isinstance(req_obj, dict) else req_obj
    if not isinstance(items, list):
        print("requests_items_invalid", file=sys.stderr)
        return 1
    if not args.apply:
        try:
            plan = adapter.plan_controlled_support_edges(
                store_dir=resolved, requests=items)
        except Exception as exc:
            print("plan_failed:%s" % type(exc).__name__, file=sys.stderr)
            return 1
        out = {"mode": "dry_run", "plan": plan}
        payload = json.dumps(out, ensure_ascii=False, indent=2,
                             sort_keys=True, default=str)
        if args.report:
            try:
                Path(args.report).write_text(payload, encoding="utf-8")
            except OSError as exc:
                print("report_write_failed:%s" % type(exc).__name__,
                      file=sys.stderr)
                return 1
        print(payload)
        return 0
    permit_obj = None
    if args.permit:
        permit_obj, _permit_raw, permit_err = _load_json_file(args.permit)
        if permit_obj is None:
            print("permit_%s" % (permit_err or "invalid"), file=sys.stderr)
            return 1
        if not isinstance(permit_obj, dict):
            print("permit_not_object", file=sys.stderr)
            return 1
    try:
        result = adapter.apply_controlled_support_edges_gated(
            store_dir=resolved, requests=items, permit=permit_obj,
            now_ts=args.now,
            allow_production=bool(args.allow_production_apply))
    except Exception as exc:
        print("apply_failed:%s" % type(exc).__name__, file=sys.stderr)
        return 1
    out = {"mode": "apply", "result": result}
    payload = json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True,
                         default=str)
    if args.report:
        try:
            Path(args.report).write_text(payload, encoding="utf-8")
        except OSError as exc:
            print("report_write_failed:%s" % type(exc).__name__,
                  file=sys.stderr)
            return 1
    print(payload)
    if not result.get("ok"):
        if result.get("reason") == "production_refused":
            return 2
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
