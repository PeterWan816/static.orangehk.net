#!/usr/bin/env python3
"""Compare this JSON with an export from the Bus Aura import.

Keys:
  routes:      companyCode-routeId-bound
  stops:       companyCode-stopId
  route stops: companyCode-routeId-bound-seq-stopId

The app export should use the same field names. Stops in SwiftData are stored
as latitude/longitude after HK80Converter; this file keeps raw HK80 x,y.
When the export has latitude/longitude and no x,y, coordinates are reported
once and are not counted as a mismatch on every stop.

Route ids that start with KMBONLY- are the post-import KMB-only promotion
(for example 872). They are listed separately and do not fail the compare,
because this JSON intentionally stops where performImport stops.
Pass --strict-kmb-only to count those rows as differences.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import merge_logic as merge

ROUTE_FIELDS = [
    "routeId",
    "routeNumber",
    "companyCode",
    "bound",
    "serviceMode",
    "isSpecial",
    "kmbServiceType",
    "fullFare",
    "origEn",
    "origTc",
    "destEn",
    "destTc",
    "stopCount",
    "govRouteSeq",
    "kmbBound",
    "ctbBound",
    "nlbNativeRouteId",
]
STOP_FIELDS = ["stopId", "companyCode", "nameEn", "nameTc", "x", "y"]
ROUTE_STOP_FIELDS = ["routeId", "companyCode", "routeNumber", "bound", "seq", "stopId"]


def route_key(row: dict) -> str:
    return f"{row.get('companyCode')}-{row.get('routeId')}-{row.get('bound')}"


def stop_key(row: dict) -> str:
    return f"{row.get('companyCode')}-{row.get('stopId')}"


def route_stop_key(row: dict) -> str:
    return (
        f"{row.get('companyCode')}-{row.get('routeId')}-{row.get('bound')}-"
        f"{row.get('seq')}-{row.get('stopId')}"
    )


def values_equal(left: object, right: object) -> bool:
    if left == right:
        return True
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    return False


def load_arrays(path: Path) -> dict[str, list]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise SystemExit(f"{path} is not a JSON object")
    arrays = {}
    for key in ("routes", "stops", "routeStops"):
        value = document.get(key)
        if not isinstance(value, list):
            raise SystemExit(f"{path} is missing a {key} array")
        arrays[key] = value
    return arrays


def _index(rows: list[dict], key_fn) -> tuple[dict[str, dict], list[str]]:
    indexed: dict[str, dict] = {}
    duplicates: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            duplicates.append("<non-object row>")
            continue
        key = key_fn(row)
        if key in indexed:
            duplicates.append(key)
            continue
        indexed[key] = row
    return indexed, duplicates


def _field_diffs(left: dict, right: dict, fields: list[str], skip: set[str] | None = None) -> list[str]:
    skipped = skip or set()
    diffs = []
    for field in fields:
        if field in skipped:
            continue
        if not values_equal(left.get(field), right.get(field)):
            diffs.append(f"{field}: online={left.get(field)!r} app={right.get(field)!r}")
    return diffs


def compare_documents(online: dict[str, list], app: dict[str, list], strict_kmb_only: bool = False, limit: int = 30) -> dict:
    """Return a report. unexpected is the count that should fail a parity run."""
    report: dict = {"sections": [], "unexpected": 0, "expectedKmbOnly": 0, "notes": []}
    online_routes, online_route_dups = _index(online["routes"], route_key)
    app_routes, app_route_dups = _index(app["routes"], route_key)
    if online_route_dups or app_route_dups:
        report["notes"].append(
            f"duplicate route keys online={len(online_route_dups)} app={len(app_route_dups)}"
        )

    only_online = []
    only_app = []
    expected_kmb_only = []
    field_mismatches = []
    for key in sorted(set(online_routes) | set(app_routes)):
        left = online_routes.get(key)
        right = app_routes.get(key)
        if left is None:
            route_id = str(right.get("routeId", ""))
            if route_id.startswith(merge.KMB_ONLY_ROUTE_ID_PREFIX) and not strict_kmb_only:
                expected_kmb_only.append(key)
            else:
                only_app.append(key)
            continue
        if right is None:
            only_online.append(key)
            continue
        diffs = _field_diffs(left, right, ROUTE_FIELDS)
        if diffs:
            field_mismatches.append((key, diffs))

    report["expectedKmbOnly"] = len(expected_kmb_only)
    report["sections"].append(_section("routes only in online JSON", only_online, limit))
    report["sections"].append(_section("routes only in app export", only_app, limit))
    report["sections"].append(_section("expected app-only KMB promotion routes", expected_kmb_only, limit, unexpected=False))
    report["sections"].append(_mismatch_section("route field mismatches", field_mismatches, limit))

    online_stops, _ = _index(online["stops"], stop_key)
    app_stops, _ = _index(app["stops"], stop_key)
    app_has_xy = any("x" in row and "y" in row for row in app["stops"][:50]) if app["stops"] else True
    app_has_latlon = any("latitude" in row or "longitude" in row for row in app["stops"][:50]) if app["stops"] else False
    skip_coords: set[str] = set()
    if not app_has_xy and app_has_latlon:
        skip_coords = {"x", "y"}
        report["notes"].append(
            "app stops use latitude/longitude; x,y were not compared (this JSON keeps raw HK80)"
        )
    stop_only_online = sorted(set(online_stops) - set(app_stops))
    stop_only_app = sorted(set(app_stops) - set(online_stops))
    stop_mismatches = []
    for key in sorted(set(online_stops) & set(app_stops)):
        diffs = _field_diffs(online_stops[key], app_stops[key], STOP_FIELDS, skip_coords)
        if diffs:
            stop_mismatches.append((key, diffs))
    report["sections"].append(_section("stops only in online JSON", stop_only_online, limit))
    report["sections"].append(_section("stops only in app export", stop_only_app, limit))
    report["sections"].append(_mismatch_section("stop field mismatches", stop_mismatches, limit))

    online_rs, _ = _index(online["routeStops"], route_stop_key)
    app_rs, _ = _index(app["routeStops"], route_stop_key)
    rs_only_online = sorted(set(online_rs) - set(app_rs))
    rs_only_app = []
    expected_rs = []
    for key in sorted(set(app_rs) - set(online_rs)):
        route_id = str(app_rs[key].get("routeId", ""))
        if route_id.startswith(merge.KMB_ONLY_ROUTE_ID_PREFIX) and not strict_kmb_only:
            expected_rs.append(key)
        else:
            rs_only_app.append(key)
    rs_mismatches = []
    for key in sorted(set(online_rs) & set(app_rs)):
        diffs = _field_diffs(online_rs[key], app_rs[key], ROUTE_STOP_FIELDS)
        if diffs:
            rs_mismatches.append((key, diffs))
    report["sections"].append(_section("route stops only in online JSON", rs_only_online, limit))
    report["sections"].append(_section("route stops only in app export", rs_only_app, limit))
    report["sections"].append(
        _section("expected app-only KMB promotion route stops", expected_rs, limit, unexpected=False)
    )
    report["sections"].append(_mismatch_section("route stop field mismatches", rs_mismatches, limit))

    report["unexpected"] = sum(section["count"] for section in report["sections"] if section["unexpected"])
    return report


def _section(title: str, keys: list[str], limit: int, unexpected: bool = True) -> dict:
    return {
        "title": title,
        "count": len(keys),
        "sample": keys[:limit],
        "unexpected": unexpected and len(keys) > 0,
    }


def _mismatch_section(title: str, rows: list[tuple[str, list[str]]], limit: int) -> dict:
    return {
        "title": title,
        "count": len(rows),
        "sample": [f"{key}: {'; '.join(diffs)}" for key, diffs in rows[:limit]],
        "unexpected": len(rows) > 0,
    }


def format_report(report: dict) -> str:
    lines = []
    for note in report["notes"]:
        lines.append(f"note: {note}")
    for section in report["sections"]:
        lines.append(f"{section['title']}: {section['count']}")
        for sample in section["sample"]:
            lines.append(f"  {sample}")
    lines.append(f"unexpected differences: {report['unexpected']}")
    lines.append(f"expected KMB-only promotion routes: {report['expectedKmbOnly']}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare merged JSON with a Bus Aura export")
    parser.add_argument("online_json", type=Path)
    parser.add_argument("app_export", type=Path)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument(
        "--strict-kmb-only",
        action="store_true",
        help="Count KMBONLY- rows as differences instead of expected app-only rows",
    )
    args = parser.parse_args()
    report = compare_documents(
        load_arrays(args.online_json),
        load_arrays(args.app_export),
        strict_kmb_only=args.strict_kmb_only,
        limit=args.limit,
    )
    print(format_report(report))
    return 1 if report["unexpected"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
