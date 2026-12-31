"""Port of the Bus Aura government import.

Source of truth (read-only, not modified):
BusStopApp-IOS- main 474a0bf
  MyApp/Core/Network/GovTransitDataManager.swift
  MyApp/Core/Network/MTRBus.swift
  MyApp/Extensions/TransitHelper.swift  (normalizedBound)

This module stops where performImport stops. The operator sequence merge
runs afterwards in operator_merge.py. CU BUS and polyline import stay out.
Government coordinates stay raw HK80 easting/northing.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Iterable, Iterator
from xml.etree import ElementTree as ET

SCHEMA_VERSION = 1

# A new file this far below the previous committed counts is treated as a
# broken source, not a real shrinkage of the network. 15% is "sharply".
SHARP_DROP_RATIO = 0.15

# Floors sit under the December 2026 import counts in the research notes
# (about 1,621 bus routes + 779 GMB routes, ~69k route-stops, ~9.3k stops)
# so a truncated download cannot be published on the first run.
MIN_COUNTS = {"routes": 1800, "stops": 7500, "routeStops": 55000}

# Operator maps that match almost nothing mean a feed parsed as empty.
MIN_OPERATOR_MATCH_RATIO = 0.25

KMB_ONLY_ROUTE_ID_PREFIX = "KMBONLY-"

_BR_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)
_ANY_TAG = re.compile(r"<[^>]+>")
_PAREN_GROUP = re.compile(r"\([^)]*\)")
_TERMINAL_SPLIT = re.compile(r"[/,，\-－]")


def stripping_html(value: str) -> str:
    """String.strippingHTML. No '<' means trim only; internal spaces stay."""
    if "<" not in value:
        return value.strip()
    cleaned = _ANY_TAG.sub("", _BR_TAG.sub(" ", value))
    return " ".join(part for part in cleaned.split() if part)


def normalize_company_code(code: str) -> str:
    """normalizeCompanyCode. Does not look at the route number."""
    upper = code.strip().upper()
    if ("KMB" in upper and "CTB" in upper) or "CTB+KMB" in upper or "KMB+NWFB" in upper:
        return "KMB+CTB"
    if ("LWB" in upper and "CTB" in upper) or "CTB+LWB" in upper or "LWB+NWFB" in upper:
        return "LWB+CTB"
    if "KMB" in upper:
        return "KMB"
    if "LWB" in upper:
        return "LWB"
    if "NLB" in upper:
        return "NLB"
    if any(token in upper for token in ("CTB", "NWFB", "CITYBUS", "FIRSTBUS", "CITYFLYER")):
        return "CTB"
    if "GMB" in upper:
        return "GMB"
    if "CUHK" in upper:
        return "CUHK"
    return upper


def canonical_route_number(route_number: str) -> str:
    return route_number.strip().upper()


def is_k_number_route(canonical_route: str) -> bool:
    """K followed by a digit. KWUN TONG… is not a K route."""
    return len(canonical_route) >= 2 and canonical_route[0] == "K" and canonical_route[1].isdigit()


def resolved_operator(company_code: str, route_number: str) -> str:
    """MTRBusOperator.resolvedOperator for the 506 special case."""
    norm = normalize_company_code(company_code)
    route = canonical_route_number(route_number)
    displayed = route == "506" or is_k_number_route(route)
    if not displayed:
        return "XB" if norm == "MTR" else norm
    if norm in ("MTR", "LRTFEEDER"):
        return "MTR"
    if norm == "KMB" and route in {"K12", "K14", "K17", "K18"}:
        return "MTR"
    return norm


def imported_company_code(normalized_gov_code: str, route_number: str) -> str:
    """MTRBusOperator.importedCompanyCode.

    Every K<digit> route is stored as MTR. 506 uses resolvedOperator, so a
    KMB 506 stays KMB and an LRTFeeder 506 becomes MTR.
    """
    route = canonical_route_number(route_number)
    if is_k_number_route(route):
        return "MTR"
    if route == "506":
        return resolved_operator(normalized_gov_code, route)
    return normalized_gov_code


def normalized_bound(raw: str) -> str:
    """String.normalizedBound. Anything other than 1 / O / OUTBOUND is I."""
    upper = raw.strip().upper()
    if upper in {"1", "O", "OUTBOUND"}:
        return "O"
    return "I"


def terminal_tokens(raw: str) -> list[str]:
    """terminalTokens. Chinese terminal suffixes are stripped once, longest first."""
    stripped = stripping_html(raw).replace("（", "(").replace("）", ")")
    without_codes = _PAREN_GROUP.sub("", stripped)
    tokens: list[str] = []
    for part in _TERMINAL_SPLIT.split(without_codes):
        cleaned = part.replace(" ", "")
        for suffix in ("巴士總站", "總站", "巴士站"):
            if cleaned == suffix:
                cleaned = ""
                break
            if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
                cleaned = cleaned[: -len(suffix)]
                break
        if len(cleaned) >= 2:
            tokens.append(cleaned)
    return tokens


def terminal_names_match(government: str, operator_name: str) -> bool:
    gov_tokens = terminal_tokens(government)
    op_tokens = terminal_tokens(operator_name)
    if not gov_tokens or not op_tokens:
        return False
    for gov in gov_tokens:
        for op in op_tokens:
            if gov == op:
                return True
            if len(gov) >= 3 and len(op) >= 3 and (gov in op or op in gov):
                return True
    return False


def terminals_match(gov_first: str, gov_last: str, op_first: str | None, op_last: str | None) -> bool:
    if not op_first or not op_last:
        return False
    return terminal_names_match(gov_first, op_first) and terminal_names_match(gov_last, op_last)


@dataclass
class Variant:
    stop_count: int
    first_stop: str
    last_stop: str
    first_name: str | None = None
    last_name: str | None = None
    route_number: str | None = None
    native_route_id: str | None = None


@dataclass
class OperatorQuery:
    kmb_bound: str | None = None
    kmb_service_type: str | None = None
    ctb_bound: str | None = None
    nlb_native_route_id: str | None = None


def resolve_operator_query(
    company: str,
    route: str,
    first_name: str,
    last_name: str,
    target_stop_count: int,
    kmb_variant_map: dict[tuple[str, str, str], Variant],
    ctb_variant_map: dict[str, Variant],
    nlb_variants: Iterable[Variant],
) -> OperatorQuery:
    """resolveOperatorQuery.

    KMB/CTB ties keep the earlier candidate (O before I, service type 1 before 8)
    because the Swift code replaces only when delta is strictly smaller.
    NLB ties keep the earlier variant in API list order. On device, Dictionary
    iteration order is not stable when two NLB routes tie; the file is deterministic.
    """
    query = OperatorQuery()
    upper = company.upper()

    if "KMB" in upper or "LWB" in upper:
        best: tuple[str, str, int] | None = None
        for direction in ("O", "I"):
            for service_type in range(1, 9):
                meta = kmb_variant_map.get((route, direction, str(service_type)))
                if meta is None:
                    continue
                if not terminals_match(first_name, last_name, meta.first_name, meta.last_name):
                    continue
                delta = abs(meta.stop_count - target_stop_count)
                if best is None or delta < best[2]:
                    best = (direction, str(service_type), delta)
        if best is not None:
            query.kmb_bound = best[0]
            query.kmb_service_type = best[1]

    if "CTB" in upper:
        full_best: tuple[str, int] | None = None
        dest_only: list[tuple[str, int]] = []
        for direction in ("O", "I"):
            meta = ctb_variant_map.get(f"{route}-{direction}")
            if meta is None or not meta.first_name or not meta.last_name:
                continue
            first_ok = terminal_names_match(first_name, meta.first_name)
            last_ok = terminal_names_match(last_name, meta.last_name)
            delta = abs(meta.stop_count - target_stop_count)
            if first_ok and last_ok:
                if full_best is None or delta < full_best[1]:
                    full_best = (direction, delta)
            elif last_ok:
                dest_only.append((direction, delta))
        # Full first+last match wins. One destination-only direction binds
        # (307 inbound, 307P). Two destination-only hits, or a short working
        # whose destination also changed, stay unbound.
        if full_best is not None:
            query.ctb_bound = full_best[0]
        elif len(dest_only) == 1:
            query.ctb_bound = dest_only[0][0]

    if "NLB" in upper:
        best_nlb: tuple[str, int] | None = None
        for meta in nlb_variants:
            if (meta.route_number or "").upper() != route or not meta.native_route_id:
                continue
            if not terminals_match(first_name, last_name, meta.first_name, meta.last_name):
                continue
            delta = abs(meta.stop_count - target_stop_count)
            if best_nlb is None or delta < best_nlb[1]:
                best_nlb = (meta.native_route_id, delta)
        if best_nlb is not None:
            query.nlb_native_route_id = best_nlb[0]

    return query


@dataclass
class GovRoute:
    route_id: str
    raw_company: str
    assigned_company: str
    route_number: str
    service_mode: str
    special_type: int
    orig_en: str
    orig_tc: str
    dest_en: str
    dest_tc: str
    full_fare: float | None


@dataclass
class GovRouteStop:
    route_id: str
    route_seq: int
    stop_seq: int
    stop_id: str
    stop_name_c: str
    stop_name_e: str


@dataclass
class GovStopLoc:
    stop_id: str
    easting: float
    northing: float


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].upper()


def _sax_text(elem: ET.Element) -> str:
    """Text XMLParser would see on didEndElement.

    currentText is cleared on every child start, so a nested element leaves
    only the text after the last child. Escaped ``&lt;br&gt;`` stays in the
    parent's own text and is cleaned by strippingHTML.
    """
    children = list(elem)
    if not children:
        return elem.text or ""
    return children[-1].tail or ""


def _child_map(elem: ET.Element) -> dict[str, str]:
    values: dict[str, str] = {}
    for child in elem:
        values[_local_tag(child.tag)] = _sax_text(child).strip()
    return values


def _parse_int(text: str, default: int) -> int:
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text)
    return default


def _parse_double(text: str) -> float | None:
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _iter_records(data: bytes, tags: set[str]) -> Iterator[dict[str, str]]:
    # Government files are UTF-8 with a declaration. iterparse honours it.
    for _event, elem in ET.iterparse(_BytesReader(data), events=("end",)):
        if _local_tag(elem.tag) in tags:
            yield _child_map(elem)
            elem.clear()


class _BytesReader:
    """File-like wrapper so ElementTree can stream a bytes blob."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._offset = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._data) - self._offset
        start = self._offset
        self._offset = min(len(self._data), self._offset + size)
        return self._data[start : self._offset]


def parse_route_bus_xml(data: bytes) -> list[GovRoute]:
    """RouteBusXMLParser. Same element names for ROUTE_BUS and ROUTE_GMB."""
    routes: list[GovRoute] = []
    for fields in _iter_records(data, {"ROUTE", "ROUTE_BUS", "RECORD", "ROW"}):
        route_id = fields.get("ROUTE_ID", "")
        route_name = fields.get("ROUTE_NAMEE") or fields.get("ROUTE_NAMEC") or ""
        if not route_id or not route_name:
            continue
        raw_company = fields.get("COMPANY_CODE", "")
        assigned = imported_company_code(normalize_company_code(raw_company), route_name)
        routes.append(
            GovRoute(
                route_id=route_id,
                raw_company=raw_company,
                assigned_company=assigned,
                route_number=route_name,
                service_mode=fields.get("SERVICE_MODE", ""),
                special_type=_parse_int(fields.get("SPECIAL_TYPE", ""), 0),
                orig_en=stripping_html(fields.get("LOC_START_NAMEE", "")),
                orig_tc=stripping_html(fields.get("LOC_START_NAMEC", "")),
                dest_en=stripping_html(fields.get("LOC_END_NAMEE", "")),
                dest_tc=stripping_html(fields.get("LOC_END_NAMEC", "")),
                full_fare=_parse_double(fields.get("FULL_FARE", "")),
            )
        )
    return routes


def parse_route_stop_bus_xml(data: bytes) -> list[GovRouteStop]:
    rows: list[GovRouteStop] = []
    for fields in _iter_records(data, {"RSTOP", "RECORD", "ROW"}):
        route_id = fields.get("ROUTE_ID", "")
        stop_id = fields.get("STOP_ID", "")
        if not route_id or not stop_id:
            continue
        rows.append(
            GovRouteStop(
                route_id=route_id,
                route_seq=_parse_int(fields.get("ROUTE_SEQ", ""), 1),
                stop_seq=_parse_int(fields.get("STOP_SEQ", ""), 0),
                stop_id=stop_id,
                stop_name_c=stripping_html(fields.get("STOP_NAMEC", "")),
                stop_name_e=stripping_html(fields.get("STOP_NAMEE", "")),
            )
        )
    return rows


def parse_stop_bus_xml(data: bytes) -> list[GovStopLoc]:
    rows: list[GovStopLoc] = []
    for fields in _iter_records(data, {"STOP", "RECORD", "ROW"}):
        stop_id = fields.get("STOP_ID", "")
        easting = _parse_double(fields.get("X", ""))
        northing = _parse_double(fields.get("Y", ""))
        if not stop_id or easting is None or northing is None:
            continue
        rows.append(GovStopLoc(stop_id=stop_id, easting=easting, northing=northing))
    return rows


def json_number(value: float | int | None) -> int | float | None:
    """Whole HK80 coordinates and fares stay integers so the hash is stable."""
    if value is None:
        return None
    number = float(value)
    if number.is_integer():
        return int(number)
    return number


def perform_import(
    routes: list[GovRoute],
    route_stops: list[GovRouteStop],
    stop_locations: list[GovStopLoc],
    kmb_variant_map: dict[tuple[str, str, str], Variant],
    ctb_variant_map: dict[str, Variant],
    nlb_variants: list[Variant],
) -> dict[str, list[dict]]:
    """performImport, without SwiftData and without HK80 conversion.

    Route seq 1 is bound O and seq 2 is bound I. Inbound origin/destination
    are the government fields swapped. Stops keep the first name seen for
    (companyCode, stopId). Coordinates are the last X/Y for that stop id.
    """
    coord_map: dict[str, tuple[float, float]] = {}
    for loc in stop_locations:
        coord_map[loc.stop_id] = (loc.easting, loc.northing)

    grouped: dict[str, list[GovRouteStop]] = {}
    for row in route_stops:
        grouped.setdefault(row.route_id, []).append(row)

    seen_signatures: set[str] = set()
    valid_route_map: dict[tuple[str, int], tuple[str, str, str]] = {}
    out_routes: list[dict] = []

    for route in routes:
        clean_num = canonical_route_number(route.route_number)
        company = route.assigned_company
        stops_for_route = grouped.get(route.route_id, [])
        seq1 = sorted((row for row in stops_for_route if row.route_seq == 1), key=lambda row: row.stop_seq)
        seq2 = sorted((row for row in stops_for_route if row.route_seq == 2), key=lambda row: row.stop_seq)

        for stops, is_seq1 in ((seq1, True), (seq2, False)):
            if not stops:
                continue
            gov_seq = 1 if is_seq1 else 2
            gov_bound = "O" if is_seq1 else "I"
            query = resolve_operator_query(
                company,
                clean_num,
                stops[0].stop_name_c,
                stops[-1].stop_name_c,
                len(stops),
                kmb_variant_map,
                ctb_variant_map,
                nlb_variants,
            )
            is_special = route.special_type in (1, 3)
            if query.kmb_service_type is not None and query.kmb_service_type != "1":
                is_special = True
            if is_seq1:
                orig_tc, dest_tc = stripping_html(route.orig_tc), stripping_html(route.dest_tc)
                orig_en, dest_en = stripping_html(route.orig_en), stripping_html(route.dest_en)
            else:
                orig_tc, dest_tc = stripping_html(route.dest_tc), stripping_html(route.orig_tc)
                orig_en, dest_en = stripping_html(route.dest_en), stripping_html(route.orig_en)

            signature = f"{company}-{route.route_id}-{gov_bound}"
            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)
            valid_route_map[(route.route_id, gov_seq)] = (gov_bound, company, clean_num)
            out_routes.append(
                {
                    "routeId": route.route_id,
                    "routeNumber": clean_num,
                    "companyCode": company,
                    "bound": gov_bound,
                    "serviceMode": route.service_mode,
                    "isSpecial": is_special,
                    "kmbServiceType": query.kmb_service_type,
                    "fullFare": json_number(route.full_fare),
                    "origEn": orig_en,
                    "origTc": orig_tc,
                    "destEn": dest_en,
                    "destTc": dest_tc,
                    "stopCount": len(stops),
                    "govRouteSeq": gov_seq,
                    "kmbBound": query.kmb_bound,
                    "ctbBound": query.ctb_bound,
                    "nlbNativeRouteId": query.nlb_native_route_id,
                }
            )

    out_stops: list[dict] = []
    out_route_stops: list[dict] = []
    seen_stop_keys: set[tuple[str, str]] = set()
    for row in route_stops:
        info = valid_route_map.get((row.route_id, row.route_seq))
        if info is None:
            continue
        bound, company, number = info
        out_route_stops.append(
            {
                "routeId": row.route_id,
                "companyCode": company,
                "routeNumber": number,
                "bound": bound,
                "seq": row.stop_seq,
                "stopId": row.stop_id,
            }
        )
        stop_key = (company, row.stop_id)
        if stop_key in seen_stop_keys:
            continue
        seen_stop_keys.add(stop_key)
        coords = coord_map.get(row.stop_id)
        out_stops.append(
            {
                "stopId": row.stop_id,
                "companyCode": company,
                "nameEn": row.stop_name_e,
                "nameTc": row.stop_name_c,
                "x": json_number(coords[0]) if coords else None,
                "y": json_number(coords[1]) if coords else None,
            }
        )

    return {"routes": out_routes, "stops": out_stops, "routeStops": out_route_stops}


def arrays_blob(routes: list[dict], stops: list[dict], route_stops: list[dict]) -> bytes:
    """Canonical UTF-8 JSON of the three arrays. generatedAt is not included."""
    payload = {"routeStops": route_stops, "routes": routes, "stops": stops}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def content_hash(routes: list[dict], stops: list[dict], route_stops: list[dict]) -> str:
    return hashlib.sha256(arrays_blob(routes, stops, route_stops)).hexdigest()


def counts_of(document_arrays: dict[str, list]) -> dict[str, int]:
    return {
        "routes": len(document_arrays["routes"]),
        "stops": len(document_arrays["stops"]),
        "routeStops": len(document_arrays["routeStops"]),
    }


def sharp_drop_reason(previous: dict[str, int], current: dict[str, int], ratio: float = SHARP_DROP_RATIO) -> str | None:
    reasons = []
    for key in ("routes", "stops", "routeStops"):
        old = previous.get(key)
        new = current.get(key)
        if not isinstance(old, int) or not isinstance(new, int) or old <= 0:
            continue
        if new < old * (1 - ratio):
            reasons.append(f"{key} {old} -> {new} (more than {ratio:.0%} drop)")
    if not reasons:
        return None
    return "; ".join(reasons)


def below_minimum_reason(current: dict[str, int]) -> str | None:
    reasons = []
    for key, floor in MIN_COUNTS.items():
        value = current.get(key, 0)
        if value < floor:
            reasons.append(f"{key} {value} is below the floor {floor}")
    if not reasons:
        return None
    return "; ".join(reasons)


def _company_has(route: dict, token: str) -> bool:
    return token in route["companyCode"].upper()


def operator_match_ratio(routes: list[dict]) -> dict[str, tuple[int, int]]:
    """(matched, eligible) for KMB/LWB, CTB, and NLB rows."""
    groups = {"kmb": [0, 0], "ctb": [0, 0], "nlb": [0, 0]}
    for route in routes:
        if _company_has(route, "KMB") or _company_has(route, "LWB"):
            groups["kmb"][1] += 1
            if route.get("kmbBound"):
                groups["kmb"][0] += 1
        if _company_has(route, "CTB"):
            groups["ctb"][1] += 1
            if route.get("ctbBound"):
                groups["ctb"][0] += 1
        if _company_has(route, "NLB"):
            groups["nlb"][1] += 1
            if route.get("nlbNativeRouteId"):
                groups["nlb"][0] += 1
    return {name: (matched, eligible) for name, (matched, eligible) in groups.items()}


def low_match_reason(routes: list[dict]) -> str | None:
    reasons = []
    for name, (matched, eligible) in operator_match_ratio(routes).items():
        if eligible == 0:
            reasons.append(f"no {name.upper()} routes")
            continue
        ratio = matched / eligible
        if ratio < MIN_OPERATOR_MATCH_RATIO:
            reasons.append(f"{name} bound on {matched}/{eligible} ({ratio:.1%})")
    if not reasons:
        return None
    return "; ".join(reasons)


@dataclass
class LockedCaseReport:
    lines: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def add(self, line: str) -> None:
        self.lines.append(line)

    def fail(self, message: str) -> None:
        self.failures.append(message)
        self.lines.append(f"FAIL {message}")


def _routes_named(routes: list[dict], number: str) -> list[dict]:
    return [route for route in routes if route["routeNumber"] == number]


def locked_case_report(
    routes: list[dict],
    stops: list[dict],
    gov_routes: list[GovRoute] | None = None,
    route_stops: list[dict] | None = None,
) -> LockedCaseReport:
    """Spot-checks the research notes called out as locked."""
    report = LockedCaseReport()

    a47x = _routes_named(routes, "A47X")
    a47x_ids = sorted({route["routeId"] for route in a47x})
    a47x_companies = sorted({route["companyCode"] for route in a47x})
    report.add(f"A47X routes={len(a47x)} routeIds={a47x_ids} companies={a47x_companies}")
    if not a47x:
        report.fail("A47X is missing")
    elif a47x_companies != ["LWB"]:
        report.fail(f"A47X companies are {a47x_companies}, expected only LWB")

    for number in ("K12", "K18"):
        rows = _routes_named(routes, number)
        companies = sorted({route["companyCode"] for route in rows})
        report.add(f"{number} routes={len(rows)} companies={companies}")
        if not rows:
            report.fail(f"{number} is missing")
        elif companies != ["MTR"]:
            report.fail(f"{number} companies are {companies}, expected only MTR")

    rows_506 = _routes_named(routes, "506")
    companies_506 = sorted({route["companyCode"] for route in rows_506})
    report.add(f"506 routes={len(rows_506)} companies={companies_506}")
    # Today's government file may not tag any 506 as KMB (the feeders are
    # LRTFeeder). When it does, that row must stay KMB. LRTFeeder 506 becomes MTR.
    # The assignment itself is unit-tested in imported_company_code.
    if gov_routes is not None:
        for source in gov_routes:
            if canonical_route_number(source.route_number) != "506":
                continue
            raw = normalize_company_code(source.raw_company)
            stored = sorted(
                {
                    route["companyCode"]
                    for route in routes
                    if route["routeId"] == source.route_id and route["routeNumber"] == "506"
                }
            )
            report.add(f"506 id={source.route_id} raw={source.raw_company} stored={stored}")
            if raw == "KMB" and stored != ["KMB"]:
                report.fail(f"KMB 506 {source.route_id} stored as {stored}")
            if raw == "LRTFEEDER" and stored != ["MTR"]:
                report.fail(f"LRTFeeder 506 {source.route_id} stored as {stored}")
    elif not any(route["companyCode"] == "KMB" for route in rows_506):
        report.fail("KMB 506 is missing")

    def describe(route: dict) -> str:
        return (
            f"  {route['companyCode']} id={route['routeId']} bound={route['bound']} "
            f"ctbBound={route['ctbBound']} stops={route['stopCount']} "
            f"dest={route['destTc']}"
        )

    for number in ("307", "307P"):
        rows = _routes_named(routes, number)
        report.add(f"{number} variants={len(rows)}")
        for route in rows:
            report.add(describe(route))
    inbound_307 = [
        route for route in _routes_named(routes, "307") if route["bound"] == "I" and route.get("ctbBound")
    ]
    bound_307p = [route for route in _routes_named(routes, "307P") if route.get("ctbBound")]
    if not inbound_307:
        report.fail("307 inbound has no ctbBound")
    if not bound_307p:
        report.fail("307P has no ctbBound")
    inbound_ids = {route["routeId"] for route in inbound_307}
    report.add(f"307 inbound bound rows={len(inbound_307)} ids={sorted(inbound_ids)}")
    if route_stops is not None:
        inbound_rows = [
            row
            for row in route_stops
            if row.get("routeNumber") == "307" and row.get("bound") == "I" and row.get("routeId") in inbound_ids
        ]
        stop_by_key = {
            (str(stop.get("companyCode")), str(stop.get("stopId"))): stop for stop in stops
        }
        names = []
        for row in inbound_rows:
            stop = stop_by_key.get((str(row.get("companyCode")), str(row.get("stopId"))))
            if stop:
                names.append(str(stop.get("nameTc") or "") + " " + str(stop.get("nameEn") or ""))
        joined = " | ".join(names)
        report.add(f"307 inbound merged stops={len(inbound_rows)}")
        if not any("香港站" in name or "Hong Kong Station" in name for name in names):
            report.fail("307 inbound is missing the Hong Kong Station patch")
        if not any("高士威" in name or "Causeway Road" in name for name in names):
            report.fail("307 inbound is missing the Victoria Park Causeway Road patch")
        report.add("307 inbound names: " + joined)
    unbound_307 = [
        route
        for route in routes
        if route["routeNumber"].startswith("307") and "CTB" in route["companyCode"] and not route.get("ctbBound")
    ]
    report.add(
        "307* CTB rows with ctbBound unset (short workings stay unbound): "
        + (
            ", ".join(f"{route['routeNumber']}/{route['routeId']}/{route['bound']}" for route in unbound_307)
            or "none"
        )
    )

    xb2 = [route for route in _routes_named(routes, "XB2") if route["companyCode"] == "NLB"]
    report.add(
        "NLB XB2 "
        + ", ".join(f"id={route['routeId']} bound={route['bound']} nlb={route['nlbNativeRouteId']}" for route in xb2)
    )
    if not xb2 or not any(route.get("nlbNativeRouteId") for route in xb2):
        report.fail("NLB XB2 is missing nlbNativeRouteId")

    gmb_routes = sum(1 for route in routes if route["companyCode"] == "GMB")
    gmb_stops = sum(1 for stop in stops if stop["companyCode"] == "GMB")
    report.add(f"GMB routes={gmb_routes} stops={gmb_stops}")
    if gmb_routes <= 0 or gmb_stops <= 0:
        report.fail("GMB routes or stops are missing")

    promoted = [route["routeId"] for route in routes if str(route["routeId"]).startswith(KMB_ONLY_ROUTE_ID_PREFIX)]
    route_872 = _routes_named(routes, "872")
    report.add(
        f"KMB-only promotion rows={len(promoted)} "
        f"route 872 rows={len(route_872)}"
    )
    if not promoted:
        report.fail("KMB-only routes are missing")
    if route_872 and not any(str(route["routeId"]).startswith(KMB_ONLY_ROUTE_ID_PREFIX) for route in route_872):
        report.fail("route 872 is present without a KMBONLY- id")

    cuhk = sum(1 for route in routes if route["companyCode"] == "CUHK")
    report.add(f"CUHK routes={cuhk}")
    if cuhk:
        report.fail("CU BUS routes are in the JSON")

    xs = [stop["x"] for stop in stops if isinstance(stop.get("x"), (int, float))]
    if xs:
        xs_sorted = sorted(xs)
        median_x = xs_sorted[len(xs_sorted) // 2]
        report.add(f"stop x median={median_x} (HK80 easting, not latitude)")
        if median_x < 1000:
            report.fail(f"stop x median {median_x} looks converted, expected raw HK80")
    else:
        report.fail("stops have no HK80 x values")

    return report


def build_document(arrays: dict[str, list], generated_at: str) -> dict:
    routes = arrays["routes"]
    stops = arrays["stops"]
    route_stops = arrays["routeStops"]
    return {
        "schema": SCHEMA_VERSION,
        "contentHash": content_hash(routes, stops, route_stops),
        "generatedAt": generated_at,
        "counts": counts_of(arrays),
        "routes": routes,
        "stops": stops,
        "routeStops": route_stops,
    }


def document_text(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
