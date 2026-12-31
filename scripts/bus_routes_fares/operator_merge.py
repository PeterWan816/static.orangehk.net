"""Replace government stop sequences with the full operator sequences.

The government import still supplies routes, fares, and the government stop
catalogue. For a bound KMB, Citybus, or NLB direction the published route-stop
list is the operator list, in operator order.

Each operator stop is matched to a government stop on that same route by stop
id first, then by name plus nearby coordinates. Sequence number alone never
matches. 滙 and 匯 are the same character when names are compared.

An operator stop that matches nothing stays in the list as a patch, including
Citybus 307 extras such as Hong Kong Station and Victoria Park. KMB route
numbers that the government XML does not list are added as KMBONLY- routes.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import merge_logic as merge

# Same radius DynamicStopFetcher uses when it matches a KMB stop by name.
NEARBY_METERS = 250.0

_PAREN = re.compile(r"\([^)]*\)")
_SPLIT = re.compile(r"[/,，\-－]")
_SPACE = re.compile(r"\s+")


@dataclass
class OperatorStop:
    stop_id: str
    seq: int
    name_tc: str = ""
    name_en: str = ""
    lat: float | None = None
    lon: float | None = None


@dataclass
class StopCatalogue:
    """Operator stop id -> names and WGS84 coordinates."""

    stops: dict[str, OperatorStop] = field(default_factory=dict)

    def get(self, stop_id: str) -> OperatorStop | None:
        return self.stops.get(stop_id)


def fold_name(value: str) -> str:
    """Compare names with 滙 and 匯 treated as the same character."""
    text = merge.stripping_html(value or "")
    text = text.replace("滙", "匯").replace("（", "(").replace("）", ")")
    return _SPACE.sub("", text).lower()


def name_tokens(value: str) -> list[str]:
    folded = fold_name(value)
    if not folded:
        return []
    pieces: list[str] = []
    for inner in _PAREN.findall(folded):
        token = inner.strip("()")
        if len(token) >= 2 and token not in pieces:
            pieces.append(token)
    without = _PAREN.sub("", folded)
    for part in _SPLIT.split(without):
        cleaned = part
        for suffix in ("巴士轉乘站", "轉乘站", "巴士總站", "總站", "巴士站"):
            if cleaned == suffix:
                cleaned = ""
                break
            if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
                cleaned = cleaned[: -len(suffix)]
                break
        if len(cleaned) >= 2 and cleaned not in pieces:
            pieces.append(cleaned)
    whole = fold_name(value)
    if whole and whole not in pieces:
        pieces.append(whole)
    return pieces


def names_match(left: str, right: str) -> bool:
    left_tokens = name_tokens(left)
    right_tokens = name_tokens(right)
    if not left_tokens or not right_tokens:
        return False
    for a in left_tokens:
        for b in right_tokens:
            if a == b:
                return True
            if len(a) >= 3 and len(b) >= 3 and (a in b or b in a):
                return True
    return False


def hk80_to_wgs84(easting: float, northing: float) -> tuple[float, float]:
    """HK80 grid to WGS84. Same ellipsoid and Helmert shift as HK80Converter."""
    a = 6378388.0
    f = 1.0 / 297.0
    e2 = 2.0 * f - f * f
    e_prime2 = e2 / (1.0 - e2)
    phi0 = 22.31213333333333 * math.pi / 180.0
    lambda0 = 114.17855555555556 * math.pi / 180.0
    n0 = 819069.80
    e0 = 836694.05
    a0 = 1.0 - e2 / 4.0 - 3.0 * e2 * e2 / 64.0 - 5.0 * e2 ** 3 / 256.0
    a2 = (3.0 / 8.0) * (e2 + e2 * e2 / 4.0 + 15.0 * e2 ** 3 / 128.0)
    a4 = (15.0 / 256.0) * (e2 * e2 + 3.0 * e2 ** 3 / 4.0)
    a6 = (35.0 / 3072.0) * e2 ** 3

    def meridional(phi: float) -> float:
        return a * (a0 * phi - a2 * math.sin(2.0 * phi) + a4 * math.sin(4.0 * phi) - a6 * math.sin(6.0 * phi))

    m1 = meridional(phi0) + (northing - n0)
    phi1 = phi0
    for _ in range(10):
        dm = a * (a0 - 2.0 * a2 * math.cos(2.0 * phi1) + 4.0 * a4 * math.cos(4.0 * phi1) - 6.0 * a6 * math.cos(6.0 * phi1))
        phi1 -= (meridional(phi1) - m1) / dm

    sin_phi1 = math.sin(phi1)
    cos_phi1 = math.cos(phi1)
    tan_phi1 = math.tan(phi1)
    v1 = a / math.sqrt(1.0 - e2 * sin_phi1 * sin_phi1)
    rho1 = a * (1.0 - e2) / (1.0 - e2 * sin_phi1 * sin_phi1) ** 1.5
    eta1_sq = e_prime2 * cos_phi1 * cos_phi1
    t1_sq = tan_phi1 * tan_phi1
    e_prime = easting - e0

    phi_hk = (
        phi1
        - (tan_phi1 / (2.0 * rho1 * v1)) * e_prime ** 2
        + (tan_phi1 / (24.0 * rho1 * v1 ** 3)) * (5.0 + 3.0 * t1_sq + eta1_sq - 9.0 * eta1_sq * t1_sq - 4.0 * eta1_sq ** 2) * e_prime ** 4
        - (tan_phi1 / (720.0 * rho1 * v1 ** 5)) * (61.0 + 90.0 * t1_sq + 28.0 * eta1_sq + 45.0 * t1_sq ** 2) * e_prime ** 6
    )
    lambda_hk = (
        lambda0
        + (1.0 / (v1 * cos_phi1)) * e_prime
        - ((1.0 + 2.0 * t1_sq + eta1_sq) / (6.0 * v1 ** 3 * cos_phi1)) * e_prime ** 3
        + ((5.0 + 28.0 * t1_sq + 24.0 * t1_sq ** 2 + 6.0 * eta1_sq + 8.0 * eta1_sq * t1_sq) / (120.0 * v1 ** 5 * cos_phi1)) * e_prime ** 5
    )

    v_hk = a / math.sqrt(1.0 - e2 * math.sin(phi_hk) ** 2)
    x_hk = v_hk * math.cos(phi_hk) * math.cos(lambda_hk)
    y_hk = v_hk * math.cos(phi_hk) * math.sin(lambda_hk)
    z_hk = (v_hk * (1.0 - e2)) * math.sin(phi_hk)

    dx, dy, dz = -162.619, -276.959, -161.764
    rx = (-0.067753 / 3600.0) * math.pi / 180.0
    ry = (2.243648 / 3600.0) * math.pi / 180.0
    rz = (1.158828 / 3600.0) * math.pi / 180.0
    scale = -1.094246 * 1e-6
    x_wgs = (1.0 + scale) * (x_hk + rz * y_hk - ry * z_hk) + dx
    y_wgs = (1.0 + scale) * (-rz * x_hk + y_hk + rx * z_hk) + dy
    z_wgs = (1.0 + scale) * (ry * x_hk - rx * y_hk + z_hk) + dz

    a_wgs = 6378137.0
    f_wgs = 1.0 / 298.257223563
    e2_wgs = 2.0 * f_wgs - f_wgs * f_wgs
    p = math.sqrt(x_wgs * x_wgs + y_wgs * y_wgs)
    lon = math.atan2(y_wgs, x_wgs)
    lat = math.atan2(z_wgs, p * (1.0 - e2_wgs))
    for _ in range(10):
        v_wgs = a_wgs / math.sqrt(1.0 - e2_wgs * math.sin(lat) ** 2)
        lat = math.atan2(z_wgs + e2_wgs * v_wgs * math.sin(lat), p)
    return lat * 180.0 / math.pi, lon * 180.0 / math.pi


def distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    d_lat = (lat1 - lat2) * 110_740.0
    d_lon = (lon1 - lon2) * 111_320.0 * math.cos(lat1 * math.pi / 180.0)
    return math.hypot(d_lat, d_lon)


def _gov_wgs84(stop: dict) -> tuple[float, float] | None:
    x, y = stop.get("x"), stop.get("y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    return hk80_to_wgs84(float(x), float(y))


def _nearby(gov: dict, operator: OperatorStop) -> bool:
    gov_pos = _gov_wgs84(gov)
    if gov_pos is None or operator.lat is None or operator.lon is None:
        return False
    return distance_meters(gov_pos[0], gov_pos[1], operator.lat, operator.lon) <= NEARBY_METERS


def match_operator_stop(
    operator: OperatorStop,
    government_stops: list[dict],
    used_gov_ids: set[str],
) -> tuple[dict | None, str]:
    """Return (government stop, reason). Sequence is never a match key."""
    for gov in government_stops:
        stop_id = str(gov.get("stopId", ""))
        if stop_id and stop_id == operator.stop_id and stop_id not in used_gov_ids:
            return gov, "id"

    named: list[tuple[float, dict]] = []
    for gov in government_stops:
        stop_id = str(gov.get("stopId", ""))
        if not stop_id or stop_id in used_gov_ids:
            continue
        gov_name_tc = str(gov.get("nameTc") or "")
        gov_name_en = str(gov.get("nameEn") or "")
        name_ok = names_match(gov_name_tc, operator.name_tc) or names_match(gov_name_en, operator.name_en)
        if not name_ok:
            continue
        if not _nearby(gov, operator):
            continue
        gov_pos = _gov_wgs84(gov)
        dist = 0.0
        if gov_pos is not None and operator.lat is not None and operator.lon is not None:
            dist = distance_meters(gov_pos[0], gov_pos[1], operator.lat, operator.lon)
        named.append((dist, gov))
    if not named:
        return None, "patch"
    named.sort(key=lambda item: item[0])
    return named[0][1], "name"


def _company_has(route: dict, token: str) -> bool:
    return token in str(route.get("companyCode", "")).upper()


def choose_operator_sequence(
    route: dict,
    kmb_sequences: dict[tuple[str, str, str], list[OperatorStop]],
    ctb_sequences: dict[str, list[OperatorStop]],
    nlb_sequences: dict[str, list[OperatorStop]],
) -> tuple[str | None, list[OperatorStop]]:
    """Citybus sequence wins on a joint route so 307 extras stay in the list."""
    if _company_has(route, "CTB") and route.get("ctbBound"):
        key = f"{route['routeNumber']}-{route['ctbBound']}"
        sequence = ctb_sequences.get(key) or []
        if sequence:
            return "CTB", sequence
    if (_company_has(route, "KMB") or _company_has(route, "LWB")) and route.get("kmbBound"):
        service = str(route.get("kmbServiceType") or "1")
        key = (route["routeNumber"], route["kmbBound"], service)
        sequence = kmb_sequences.get(key) or []
        if sequence:
            return "KMB", sequence
    if _company_has(route, "NLB") and route.get("nlbNativeRouteId"):
        sequence = nlb_sequences.get(str(route["nlbNativeRouteId"])) or []
        if sequence:
            return "NLB", sequence
    return None, []


def _stop_index(stops: list[dict]) -> dict[tuple[str, str], dict]:
    return {(str(row["companyCode"]), str(row["stopId"])): row for row in stops}


def apply_operator_sequences(
    arrays: dict[str, list],
    kmb_sequences: dict[tuple[str, str, str], list[OperatorStop]],
    ctb_sequences: dict[str, list[OperatorStop]],
    nlb_sequences: dict[str, list[OperatorStop]],
    kmb_catalogue: StopCatalogue,
    ctb_catalogue: StopCatalogue,
    nlb_catalogue: StopCatalogue,
) -> dict[str, list]:
    catalogues = {"KMB": kmb_catalogue, "CTB": ctb_catalogue, "NLB": nlb_catalogue}
    stops_by_key = _stop_index(arrays["stops"])
    route_stops_by_route: dict[tuple[str, str, str], list[dict]] = {}
    for row in arrays["routeStops"]:
        key = (str(row["companyCode"]), str(row["routeId"]), str(row["bound"]))
        route_stops_by_route.setdefault(key, []).append(row)

    new_route_stops: list[dict] = []
    replaced: set[tuple[str, str, str]] = set()
    patch_stops: list[dict] = []
    seen_patch: set[tuple[str, str]] = set()

    for route in arrays["routes"]:
        key = (str(route["companyCode"]), str(route["routeId"]), str(route["bound"]))
        operator, sequence = choose_operator_sequence(route, kmb_sequences, ctb_sequences, nlb_sequences)
        if not operator or not sequence:
            continue
        gov_rows = sorted(route_stops_by_route.get(key, []), key=lambda row: int(row["seq"]))
        gov_stops = []
        for row in gov_rows:
            stop = stops_by_key.get((str(row["companyCode"]), str(row["stopId"])))
            if stop is not None:
                gov_stops.append(stop)
        used: set[str] = set()
        catalogue = catalogues[operator]
        built: list[dict] = []
        for operator_stop in sequence:
            detail = catalogue.get(operator_stop.stop_id) or operator_stop
            matched, reason = match_operator_stop(detail, gov_stops, used)
            if matched is not None:
                used.add(str(matched["stopId"]))
                stop_id = str(matched["stopId"])
                patch = False
            else:
                stop_id = detail.stop_id
                patch = True
                patch_key = (str(route["companyCode"]), stop_id)
                if patch_key not in seen_patch and patch_key not in stops_by_key:
                    seen_patch.add(patch_key)
                    patch_stops.append(
                        {
                            "stopId": stop_id,
                            "companyCode": route["companyCode"],
                            "nameEn": detail.name_en,
                            "nameTc": detail.name_tc,
                            "x": None,
                            "y": None,
                            "lat": detail.lat,
                            "lon": detail.lon,
                            "patch": True,
                            "operatorStopId": detail.stop_id,
                        }
                    )
            built.append(
                {
                    "routeId": route["routeId"],
                    "companyCode": route["companyCode"],
                    "routeNumber": route["routeNumber"],
                    "bound": route["bound"],
                    "seq": operator_stop.seq,
                    "stopId": stop_id,
                    "operatorStopId": detail.stop_id,
                    "patch": patch,
                    "match": reason,
                }
            )
        if not built:
            continue
        replaced.add(key)
        new_route_stops.extend(built)
        route["stopCount"] = len(built)

    kept = [
        row
        for row in arrays["routeStops"]
        if (str(row["companyCode"]), str(row["routeId"]), str(row["bound"])) not in replaced
    ]
    arrays["routeStops"] = kept + new_route_stops
    arrays["stops"] = list(arrays["stops"]) + patch_stops
    return arrays


def add_kmb_only_routes(
    arrays: dict[str, list],
    kmb_route_rows: list[dict],
    kmb_sequences: dict[tuple[str, str, str], list[OperatorStop]],
    kmb_catalogue: StopCatalogue,
) -> dict[str, list]:
    """Add KMB route numbers that the government XML does not list."""
    gov_numbers = {str(route["routeNumber"]).upper() for route in arrays["routes"]}
    existing_ids = {(str(route["routeId"]), str(route["bound"])) for route in arrays["routes"]}
    seen_stops = {(str(stop["companyCode"]), str(stop["stopId"])) for stop in arrays["stops"]}

    for item in kmb_route_rows:
        route_number = str(item.get("route") or "").strip().upper()
        if not route_number or route_number in gov_numbers:
            continue
        bound = merge.normalized_bound(str(item.get("bound") or ""))
        service = str(item.get("service_type") or "1").strip() or "1"
        route_id = f"{merge.KMB_ONLY_ROUTE_ID_PREFIX}{route_number}-{service}"
        if (route_id, bound) in existing_ids:
            continue
        sequence = kmb_sequences.get((route_number, bound, service)) or []
        if not sequence:
            continue
        existing_ids.add((route_id, bound))
        arrays["routes"].append(
            {
                "routeId": route_id,
                "routeNumber": route_number,
                "companyCode": "KMB",
                "bound": bound,
                "serviceMode": "R",
                "isSpecial": service != "1",
                "kmbServiceType": service,
                "fullFare": None,
                "origEn": merge.stripping_html(str(item.get("orig_en") or "")),
                "origTc": merge.stripping_html(str(item.get("orig_tc") or "")),
                "destEn": merge.stripping_html(str(item.get("dest_en") or "")),
                "destTc": merge.stripping_html(str(item.get("dest_tc") or "")),
                "stopCount": len(sequence),
                "govRouteSeq": 1 if bound == "O" else 2,
                "kmbBound": bound,
                "ctbBound": None,
                "nlbNativeRouteId": None,
            }
        )
        for operator_stop in sequence:
            detail = kmb_catalogue.get(operator_stop.stop_id) or operator_stop
            arrays["routeStops"].append(
                {
                    "routeId": route_id,
                    "companyCode": "KMB",
                    "routeNumber": route_number,
                    "bound": bound,
                    "seq": operator_stop.seq,
                    "stopId": detail.stop_id,
                    "operatorStopId": detail.stop_id,
                    "patch": True,
                    "match": "kmb-only",
                }
            )
            stop_key = ("KMB", detail.stop_id)
            if stop_key in seen_stops:
                continue
            seen_stops.add(stop_key)
            arrays["stops"].append(
                {
                    "stopId": detail.stop_id,
                    "companyCode": "KMB",
                    "nameEn": detail.name_en,
                    "nameTc": detail.name_tc,
                    "x": None,
                    "y": None,
                    "lat": detail.lat,
                    "lon": detail.lon,
                    "patch": True,
                    "operatorStopId": detail.stop_id,
                }
            )
    return arrays


def route_stop_line_count(arrays: dict[str, list]) -> int:
    return len(arrays["routeStops"])


def fewer_route_stop_lines_reason(previous_count: int, current_count: int) -> str | None:
    if current_count < previous_count:
        return f"route-stop line count {current_count} is fewer than the previous file ({previous_count})"
    return None
