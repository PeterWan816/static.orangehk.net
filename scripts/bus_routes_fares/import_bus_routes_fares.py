#!/usr/bin/env python3
"""Download government XML plus KMB, Citybus, and NLB feeds and write one JSON.

The government import matches GovTransitDataManager.performImport. The
operator merge then keeps the full KMB, Citybus, and NLB stop sequences.
Output stays under api/transport/BusStopTime/, which is the same repository
path static.orangehk.net serves:
https://static.orangehk.net/api/transport/BusStopTime/bus_routes_fares.json
https://static.orangehk.net/api/transport/BusStopTime/bus_routes_fares.manifest.json
This script refuses to write bus_routes_google.json or anything under
api/transport/cubus/.

Exit 0 when the file is written or when contentHash is unchanged.
Exit 1 when a source fails, the route-stop line count is fewer than the
previous file, the manifest hash does not match, or a locked case fails.
The previous JSON is left in place on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import merge_logic as merge
import operator_merge as operators

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = ROOT / "api/transport/BusStopTime/bus_routes_fares.json"
DEFAULT_MANIFEST = ROOT / "api/transport/BusStopTime/bus_routes_fares.manifest.json"
DEFAULT_CACHE = Path(os.environ.get("BUS_FARES_CACHE", "/tmp/bus-fares-cache"))

GOV_BASE = "https://static.data.gov.hk/td/routes-fares-xml"
KMB_ROUTE_STOP_URL = "https://data.etabus.gov.hk/v1/transport/kmb/route-stop"
KMB_STOP_URL = "https://data.etabus.gov.hk/v1/transport/kmb/stop"
KMB_ROUTE_URL = "https://data.etabus.gov.hk/v1/transport/kmb/route"
CTB_ROUTE_URL = "https://rt.data.gov.hk/v2/transport/citybus/route/CTB"
NLB_ROUTE_URL = "https://rt.data.gov.hk/v2/transport/nlb/route.php?action=list"

# Same User-Agent as URLRequest.jsonAPIRequest in the app.
USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

GOV_FILES = {
    "ROUTE_BUS.xml": f"{GOV_BASE}/ROUTE_BUS.xml",
    "RSTOP_BUS.xml": f"{GOV_BASE}/RSTOP_BUS.xml",
    "STOP_BUS.xml": f"{GOV_BASE}/STOP_BUS.xml",
    "ROUTE_GMB.xml": f"{GOV_BASE}/ROUTE_GMB.xml",
    "RSTOP_GMB.xml": f"{GOV_BASE}/RSTOP_GMB.xml",
    "STOP_GMB.xml": f"{GOV_BASE}/STOP_GMB.xml",
}


class SourceFailure(RuntimeError):
    """A feed failed. The previous JSON must stay as it is."""


def assert_output_allowed(path: Path) -> None:
    try:
        relative = path.resolve().relative_to(ROOT.resolve())
    except ValueError as exc:
        raise SourceFailure(f"refusing to write outside the repo: {path}") from exc
    text = relative.as_posix()
    if text.startswith("api/transport/cubus/") or text == "api/transport/cubus":
        raise SourceFailure(f"refusing to write under api/transport/cubus: {text}")
    if text.endswith("bus_routes_google.json"):
        raise SourceFailure("refusing to write bus_routes_google.json")
    if not text.startswith("api/transport/BusStopTime/"):
        raise SourceFailure(f"output must stay under api/transport/BusStopTime/: {text}")


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    """Headers and a short body. Azure Front Door's 403 page says what it blocked."""
    try:
        raw = exc.read(500)
    except Exception:
        raw = b""
    text = raw.decode("utf-8", "replace").replace("\n", " ").strip()[:300]
    bits = [f"HTTP {exc.code} {exc.reason}"]
    for key in ("server", "via", "x-azure-ref", "x-cache", "cf-ray", "content-type"):
        value = exc.headers.get(key) if exc.headers else None
        if value:
            bits.append(f"{key}={value}")
    if text:
        bits.append(f"body={text}")
    return "; ".join(bits)


def http_get(
    url: str,
    timeout: float = 120,
    retries: int = 4,
    throttle_waits: tuple[int, ...] = (2, 4, 8),
) -> bytes:
    """GET with retries. 403/429 wait longer: etabus sits behind Azure Front Door.

    GitHub-hosted runners are also on Azure. The bulk stop list answered 403
    on all four tries inside seven seconds, immediately after route-stop
    succeeded. A short retry never leaves that block.
    """
    last_detail = "no response"
    for attempt in range(retries):
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json, application/xml, text/xml, */*",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_detail = _http_error_detail(exc)
            print(f"GET attempt {attempt + 1}/{retries} {url} {last_detail}", flush=True)
            if exc.code not in (403, 429, 500, 502, 503, 504):
                raise SourceFailure(f"GET {url} failed: {last_detail}") from exc
            if attempt + 1 >= retries:
                break
            wait = throttle_waits[min(attempt, len(throttle_waits) - 1)] if exc.code in (403, 429) else min(2**attempt, 8)
            print(f"waiting {wait}s before retry", flush=True)
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_detail = str(exc)
            print(f"GET attempt {attempt + 1}/{retries} {url} {last_detail}", flush=True)
            if attempt + 1 >= retries:
                break
            time.sleep(min(2**attempt, 8))
    raise SourceFailure(f"GET {url} failed after {retries} tries: {last_detail}")


def cached_bytes(
    cache: Path,
    name: str,
    url: str,
    refresh: bool,
    timeout: float = 120,
    retries: int = 4,
    throttle_waits: tuple[int, ...] = (2, 4, 8),
) -> bytes:
    path = cache / name
    if path.is_file() and path.stat().st_size > 0 and not refresh:
        print(f"cache {name} ({path.stat().st_size} bytes)", flush=True)
        return path.read_bytes()
    print(f"download {url}", flush=True)
    data = http_get(url, timeout=timeout, retries=retries, throttle_waits=throttle_waits)
    if not data:
        raise SourceFailure(f"empty response from {url}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print(f"saved {name} ({len(data)} bytes)", flush=True)
    return data


def terminal_stop_ids(route_stop_payload: object) -> list[str]:
    """First and last stop of each KMB variant. Matching only needs those names."""
    rows = route_stop_payload.get("data") if isinstance(route_stop_payload, dict) else None
    if not isinstance(rows, list):
        return []
    grouped: dict[tuple[str, str, str], list[tuple[int, str]]] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        seq_text = _as_str(item.get("seq"))
        if not seq_text.isdigit():
            continue
        key = (
            _as_str(item.get("route")).upper(),
            merge.normalized_bound(_as_str(item.get("bound"))),
            _as_str(item.get("service_type")),
        )
        grouped.setdefault(key, []).append((int(seq_text), _as_str(item.get("stop"))))
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for stops in grouped.values():
        stops.sort()
        for stop_id in (stops[0][1], stops[-1][1]):
            if stop_id and stop_id not in seen:
                seen.add(stop_id)
                ordered_ids.append(stop_id)
    return ordered_ids


def download_kmb_stop_catalogue(cache: Path, refresh: bool, route_stop_blob: bytes) -> bytes:
    """Bulk stop list, then the per-stop API if Front Door keeps returning 403.

    The per-stop payload is the same stop object the bulk list contains. Only
    terminal stops are requested, which is every name the KMB matcher reads.
    """
    try:
        # The stop list is documented as a once-a-day download. Give a 403
        # time to expire before treating the runner as blocked.
        return cached_bytes(
            cache,
            "kmb/stop.json",
            KMB_STOP_URL,
            refresh,
            timeout=180,
            retries=4,
            throttle_waits=(20, 45, 90),
        )
    except SourceFailure as exc:
        if "HTTP 403" not in str(exc):
            raise
        print(f"bulk KMB stop list blocked: {exc}", flush=True)
        print("falling back to per-stop KMB stop API for terminal names", flush=True)

    payload = _load_json(route_stop_blob, KMB_ROUTE_STOP_URL)
    stop_ids = terminal_stop_ids(payload)
    if len(stop_ids) < 500:
        raise SourceFailure(f"KMB route-stop file did not yield enough terminal stops ({len(stop_ids)})")
    records: list[dict] = []
    consecutive_forbidden = 0
    last_forbidden = ""
    for index, stop_id in enumerate(stop_ids, start=1):
        url = KMB_STOP_URL + "/" + urllib.parse.quote(stop_id, safe="")
        try:
            blob = cached_bytes(
                cache,
                f"kmb/stop/{stop_id}.json",
                url,
                refresh,
                timeout=45,
                retries=3,
                throttle_waits=(15, 40),
            )
        except SourceFailure as exc:
            if "HTTP 403" in str(exc):
                consecutive_forbidden += 1
                last_forbidden = str(exc)
                print(f"per-stop 403 {stop_id} ({consecutive_forbidden} in a row)", flush=True)
                if consecutive_forbidden >= 3:
                    raise SourceFailure(
                        "KMB stop catalogue is blocked from this runner. "
                        f"Bulk list and per-stop both returned 403. Last response: {last_forbidden}"
                    ) from exc
                continue
            print(f"skip stop {stop_id}: {exc}", flush=True)
            continue
        consecutive_forbidden = 0
        body = _load_json(blob, url)
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and _as_str(data.get("stop")) and _as_str(data.get("name_tc")):
            records.append(data)
        if index % 100 == 0 or index == len(stop_ids):
            print(f"KMB terminal stops {index}/{len(stop_ids)} named={len(records)}", flush=True)
        time.sleep(0.35)
    if len(records) < 1000:
        raise SourceFailure(
            f"KMB terminal stop fallback only named {len(records)} of {len(stop_ids)} stops. Last 403: {last_forbidden}"
        )
    print(f"KMB terminal stop fallback named {len(records)} stops", flush=True)
    return json.dumps({"type": "StopList", "version": "1.0", "data": records}, ensure_ascii=False).encode("utf-8")


def _as_str(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    return str(value).strip()


def _load_json(data: bytes, url: str) -> object:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceFailure(f"JSON decode failed for {url}") from exc


def build_kmb_map(route_stop_blob: bytes, stop_blob: bytes) -> dict[tuple[str, str, str], merge.Variant]:
    route_payload = _load_json(route_stop_blob, KMB_ROUTE_STOP_URL)
    stop_payload = _load_json(stop_blob, KMB_STOP_URL)
    rows = route_payload.get("data") if isinstance(route_payload, dict) else None
    stop_rows = stop_payload.get("data") if isinstance(stop_payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SourceFailure("KMB route-stop feed has no data array")
    if not isinstance(stop_rows, list) or not stop_rows:
        raise SourceFailure("KMB stop feed has no data array")

    names: dict[str, str] = {}
    for item in stop_rows:
        if not isinstance(item, dict):
            continue
        stop_id = _as_str(item.get("stop"))
        name = _as_str(item.get("name_tc"))
        if stop_id and name:
            names[stop_id] = name
    if len(names) < 1000:
        raise SourceFailure(f"KMB stop names look truncated ({len(names)})")

    grouped: dict[tuple[str, str, str], list[tuple[int, str]]] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        seq_text = _as_str(item.get("seq"))
        if not seq_text.isdigit():
            continue
        key = (
            _as_str(item.get("route")).upper(),
            merge.normalized_bound(_as_str(item.get("bound"))),
            _as_str(item.get("service_type")),
        )
        grouped.setdefault(key, []).append((int(seq_text), _as_str(item.get("stop"))))

    variant_map: dict[tuple[str, str, str], merge.Variant] = {}
    for key, stops in grouped.items():
        ordered = sorted(stops, key=lambda pair: pair[0])
        if not ordered:
            continue
        first, last = ordered[0][1], ordered[-1][1]
        variant_map[key] = merge.Variant(
            stop_count=len(ordered),
            first_stop=first,
            last_stop=last,
            first_name=names.get(first),
            last_name=names.get(last),
            route_number=key[0],
        )
    if len(variant_map) < 1000:
        raise SourceFailure(f"KMB variant map looks truncated ({len(variant_map)})")
    print(f"KMB variants={len(variant_map)} stop names={len(names)}", flush=True)
    return variant_map


def _ctb_get_json(cache: Path, name: str, url: str, refresh: bool) -> object | None:
    path = cache / name
    try:
        data = cached_bytes(cache, name, url, refresh, timeout=45)
    except SourceFailure as exc:
        print(f"ctb miss {url}: {exc}", flush=True)
        if path.is_file():
            path.unlink()
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        print(f"ctb bad json {url}", flush=True)
        if path.is_file():
            path.unlink()
        return None


def build_ctb_map(cache: Path, refresh: bool) -> dict[str, merge.Variant]:
    payload = _ctb_get_json(cache, "ctb/routes.json", CTB_ROUTE_URL, refresh)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SourceFailure("Citybus route list failed")
    route_numbers: list[str] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        number = _as_str(item.get("route")).upper()
        if number and number not in seen:
            seen.add(number)
            route_numbers.append(number)
    if len(route_numbers) < 100:
        raise SourceFailure(f"Citybus route list looks truncated ({len(route_numbers)})")

    jobs: list[tuple[str, str]] = [(route, direction) for route in route_numbers for direction in ("outbound", "inbound")]
    print(f"Citybus route-stop calls={len(jobs)}", flush=True)
    fetched: dict[tuple[str, str], list[tuple[int, str]]] = {}
    errors = 0

    def fetch_one(route: str, direction: str) -> tuple[str, str, list[tuple[int, str]] | None]:
        url = f"https://rt.data.gov.hk/v2/transport/citybus/route-stop/CTB/{route}/{direction}"
        safe_name = f"ctb/route-stop/{route}-{direction}.json"
        body = _ctb_get_json(cache, safe_name, url, refresh)
        data = body.get("data") if isinstance(body, dict) else None
        # The app decodes data as an array. An object is a decode failure there.
        if not isinstance(data, list):
            return route, direction, None
        stops: list[tuple[int, str]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            seq = item.get("seq")
            stop_id = _as_str(item.get("stop"))
            if isinstance(seq, bool) or not isinstance(seq, (int, float)) or not stop_id:
                continue
            stops.append((int(seq), stop_id))
        return route, direction, stops

    with ThreadPoolExecutor(max_workers=15) as pool:
        futures = [pool.submit(fetch_one, route, direction) for route, direction in jobs]
        done = 0
        for future in as_completed(futures):
            route, direction, stops = future.result()
            done += 1
            if stops is None:
                errors += 1
            elif stops:
                fetched[(route, direction)] = stops
            if done % 100 == 0 or done == len(futures):
                print(f"Citybus route-stop {done}/{len(futures)} errors={errors}", flush=True)

    if errors > max(10, int(len(jobs) * 0.05)):
        raise SourceFailure(f"Citybus route-stop error rate too high ({errors}/{len(jobs)})")
    if not fetched:
        raise SourceFailure("Citybus route-stop feed produced no variants")

    variant_map: dict[str, merge.Variant] = {}
    for (route, direction), stops in fetched.items():
        ordered = sorted(stops, key=lambda pair: pair[0])
        bound = "O" if direction == "outbound" else "I"
        variant_map[f"{route}-{bound}"] = merge.Variant(
            stop_count=len(ordered),
            first_stop=ordered[0][1],
            last_stop=ordered[-1][1],
            route_number=route,
        )

    stop_ids = sorted({stop for meta in variant_map.values() for stop in (meta.first_stop, meta.last_stop)})
    print(f"Citybus terminal stop lookups={len(stop_ids)}", flush=True)
    names: dict[str, str] = {}
    name_errors = 0

    def fetch_stop(stop_id: str) -> tuple[str, str | None]:
        url = f"https://rt.data.gov.hk/v2/transport/citybus/stop/{stop_id}"
        body = _ctb_get_json(cache, f"ctb/stop/{stop_id}.json", url, refresh)
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return stop_id, None
        name = _as_str(data.get("name_tc"))
        return stop_id, name or None

    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(fetch_stop, stop_id) for stop_id in stop_ids]
        for future in as_completed(futures):
            stop_id, name = future.result()
            if name:
                names[stop_id] = name
            else:
                name_errors += 1
    if name_errors > max(10, int(len(stop_ids) * 0.05)):
        raise SourceFailure(f"Citybus stop-name error rate too high ({name_errors}/{len(stop_ids)})")

    for key, meta in variant_map.items():
        meta.first_name = names.get(meta.first_stop)
        meta.last_name = names.get(meta.last_stop)
        variant_map[key] = meta
    print(f"Citybus variants={len(variant_map)} named terminals={len(names)}", flush=True)
    return variant_map


def build_nlb_variants(cache: Path, refresh: bool) -> list[merge.Variant]:
    data = cached_bytes(cache, "nlb/routes.json", NLB_ROUTE_URL, refresh, timeout=45)
    payload = _load_json(data, NLB_ROUTE_URL)
    rows = payload.get("routes") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SourceFailure("NLB route list failed")

    routes: list[tuple[str, str]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        route_id = _as_str(item.get("routeId"))
        route_no = _as_str(item.get("routeNo"))
        if route_id:
            routes.append((route_id, route_no))
    if not routes:
        raise SourceFailure("NLB route list was empty")
    print(f"NLB routes={len(routes)}", flush=True)

    def fetch_one(route_id: str, route_no: str) -> tuple[str, str, list[dict] | None]:
        url = f"https://rt.data.gov.hk/v2/transport/nlb/stop.php?action=list&routeId={route_id}"
        try:
            blob = cached_bytes(cache, f"nlb/stops/{route_id}.json", url, refresh, timeout=45)
        except SourceFailure as exc:
            print(f"nlb miss {route_id}: {exc}", flush=True)
            return route_id, route_no, None
        try:
            body = json.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return route_id, route_no, None
        stops = body.get("stops") if isinstance(body, dict) else None
        if not isinstance(stops, list):
            return route_id, route_no, None
        return route_id, route_no, [item for item in stops if isinstance(item, dict)]

    variants: list[merge.Variant] = []
    errors = 0
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(fetch_one, route_id, route_no) for route_id, route_no in routes]
        for future in as_completed(futures):
            route_id, route_no, stops = future.result()
            if stops is None:
                errors += 1
                continue
            if not stops or not route_id:
                continue
            def stop_id(item: dict) -> str:
                return _as_str(item.get("stopId"))

            def name_c(item: dict) -> str:
                return _as_str(item.get("stopName_c") or item.get("stopNameC"))

            variants.append(
                merge.Variant(
                    stop_count=len(stops),
                    first_stop=stop_id(stops[0]),
                    last_stop=stop_id(stops[-1]),
                    first_name=name_c(stops[0]) or None,
                    last_name=name_c(stops[-1]) or None,
                    route_number=route_no.upper(),
                    native_route_id=route_id,
                )
            )
    # Preserve API list order for the NLB tie-break. as_completed reorders,
    # so sort back by the original route list.
    order = {route_id: index for index, (route_id, _route_no) in enumerate(routes)}
    variants.sort(key=lambda meta: order.get(meta.native_route_id or "", 10**9))
    if errors > len(routes) / 2 or not variants:
        raise SourceFailure(f"NLB stop lists failed ({errors} errors, {len(variants)} variants)")
    print(f"NLB variants={len(variants)} errors={errors}", flush=True)
    return variants


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_kmb_catalogue(stop_blob: bytes) -> operators.StopCatalogue:
    payload = _load_json(stop_blob, KMB_STOP_URL)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) < 4000:
        raise SourceFailure("KMB stop catalogue is missing or truncated")
    catalogue = operators.StopCatalogue()
    for item in rows:
        if not isinstance(item, dict):
            continue
        stop_id = _as_str(item.get("stop"))
        if not stop_id:
            continue
        catalogue.stops[stop_id] = operators.OperatorStop(
            stop_id=stop_id,
            seq=0,
            name_tc=_as_str(item.get("name_tc")),
            name_en=_as_str(item.get("name_en")),
            lat=_as_float(item.get("lat")),
            lon=_as_float(item.get("long")),
        )
    return catalogue


def parse_kmb_sequences(
    route_stop_blob: bytes, catalogue: operators.StopCatalogue
) -> dict[tuple[str, str, str], list[operators.OperatorStop]]:
    payload = _load_json(route_stop_blob, KMB_ROUTE_STOP_URL)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SourceFailure("KMB route-stop feed has no data array")
    grouped: dict[tuple[str, str, str], list[operators.OperatorStop]] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        seq_text = _as_str(item.get("seq"))
        stop_id = _as_str(item.get("stop"))
        if not seq_text.isdigit() or not stop_id:
            continue
        key = (
            _as_str(item.get("route")).upper(),
            merge.normalized_bound(_as_str(item.get("bound"))),
            _as_str(item.get("service_type")) or "1",
        )
        detail = catalogue.get(stop_id)
        grouped.setdefault(key, []).append(
            operators.OperatorStop(
                stop_id=stop_id,
                seq=int(seq_text),
                name_tc=detail.name_tc if detail else "",
                name_en=detail.name_en if detail else "",
                lat=detail.lat if detail else None,
                lon=detail.lon if detail else None,
            )
        )
    for key, stops in grouped.items():
        grouped[key] = sorted(stops, key=lambda stop: stop.seq)
    if len(grouped) < 1000:
        raise SourceFailure(f"KMB sequences look truncated ({len(grouped)})")
    return grouped


def kmb_route_rows_from_sequences(
    sequences: dict[tuple[str, str, str], list[operators.OperatorStop]],
) -> list[dict]:
    """Build KMB-only candidates from the route-stop file already downloaded.

    The route list is a second call to data.etabus.gov.hk. GitHub runners have
    been answered with 403 after the earlier KMB downloads. The route-stop file
    already has route, bound, and service type. Origin and destination names
    come from the first and last stops.
    """
    rows: list[dict] = []
    for (route, bound, service), stops in sequences.items():
        if not stops:
            continue
        rows.append(
            {
                "route": route,
                "bound": bound,
                "service_type": service,
                "orig_tc": stops[0].name_tc,
                "orig_en": stops[0].name_en,
                "dest_tc": stops[-1].name_tc,
                "dest_en": stops[-1].name_en,
            }
        )
    return rows


def load_kmb_route_rows(
    cache: Path,
    refresh: bool,
    sequences: dict[tuple[str, str, str], list[operators.OperatorStop]] | None = None,
) -> list[dict]:
    try:
        blob = cached_bytes(
            cache,
            "kmb/route.json",
            KMB_ROUTE_URL,
            refresh,
            timeout=120,
            retries=4,
            throttle_waits=(20, 45, 90),
        )
    except SourceFailure as exc:
        if sequences and "HTTP 403" in str(exc):
            print(f"KMB route list blocked, using route-stop sequences: {exc}", flush=True)
            rows = kmb_route_rows_from_sequences(sequences)
            if len(rows) < 500:
                raise SourceFailure("KMB route-stop sequences could not replace the blocked route list") from exc
            return rows
        raise
    payload = _load_json(blob, KMB_ROUTE_URL)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) < 500:
        raise SourceFailure("KMB route list failed")
    return [item for item in rows if isinstance(item, dict)]


def load_ctb_sequences_and_catalogue(
    cache: Path, refresh: bool
) -> tuple[dict[str, list[operators.OperatorStop]], operators.StopCatalogue]:
    route_dir = cache / "ctb" / "route-stop"
    if not route_dir.is_dir():
        raise SourceFailure("Citybus route-stop cache is missing")
    sequences: dict[str, list[operators.OperatorStop]] = {}
    stop_ids: set[str] = set()
    for path in sorted(route_dir.glob("*.json")):
        name = path.stem  # 307-outbound
        if name.endswith("-outbound"):
            route, bound = name[: -len("-outbound")], "O"
        elif name.endswith("-inbound"):
            route, bound = name[: -len("-inbound")], "I"
        else:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list) or not data:
            continue
        stops: list[operators.OperatorStop] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            seq = item.get("seq")
            stop_id = _as_str(item.get("stop"))
            if isinstance(seq, bool) or not isinstance(seq, (int, float)) or not stop_id:
                continue
            stops.append(operators.OperatorStop(stop_id=stop_id, seq=int(seq)))
            stop_ids.add(stop_id)
        if stops:
            sequences[f"{route.upper()}-{bound}"] = sorted(stops, key=lambda stop: stop.seq)
    if len(sequences) < 100:
        raise SourceFailure(f"Citybus sequences look truncated ({len(sequences)})")

    catalogue = operators.StopCatalogue()
    missing = 0

    def fetch_stop(stop_id: str) -> tuple[str, operators.OperatorStop | None]:
        url = f"https://rt.data.gov.hk/v2/transport/citybus/stop/{stop_id}"
        body = _ctb_get_json(cache, f"ctb/stop/{stop_id}.json", url, refresh)
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return stop_id, None
        return stop_id, operators.OperatorStop(
            stop_id=stop_id,
            seq=0,
            name_tc=_as_str(data.get("name_tc")),
            name_en=_as_str(data.get("name_en")),
            lat=_as_float(data.get("lat")),
            lon=_as_float(data.get("long")),
        )

    print(f"Citybus stop catalogue lookups={len(stop_ids)}", flush=True)
    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(fetch_stop, stop_id) for stop_id in sorted(stop_ids)]
        done = 0
        for future in as_completed(futures):
            stop_id, detail = future.result()
            done += 1
            if detail is None:
                missing += 1
            else:
                catalogue.stops[stop_id] = detail
            if done % 200 == 0 or done == len(futures):
                print(f"Citybus stops {done}/{len(futures)} missing={missing}", flush=True)
    if missing > max(10, int(len(stop_ids) * 0.05)):
        raise SourceFailure(f"Citybus stop catalogue error rate too high ({missing}/{len(stop_ids)})")

    for key, stops in sequences.items():
        filled = []
        for stop in stops:
            detail = catalogue.get(stop.stop_id)
            if detail is None:
                filled.append(stop)
            else:
                filled.append(
                    operators.OperatorStop(
                        stop_id=stop.stop_id,
                        seq=stop.seq,
                        name_tc=detail.name_tc,
                        name_en=detail.name_en,
                        lat=detail.lat,
                        lon=detail.lon,
                    )
                )
        sequences[key] = filled
    return sequences, catalogue


def load_nlb_sequences_and_catalogue(
    cache: Path,
) -> tuple[dict[str, list[operators.OperatorStop]], operators.StopCatalogue]:
    stop_dir = cache / "nlb" / "stops"
    if not stop_dir.is_dir():
        raise SourceFailure("NLB stop cache is missing")
    sequences: dict[str, list[operators.OperatorStop]] = {}
    catalogue = operators.StopCatalogue()
    for path in sorted(stop_dir.glob("*.json")):
        route_id = path.stem
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        rows = payload.get("stops") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            continue
        stops: list[operators.OperatorStop] = []
        for index, item in enumerate(rows, start=1):
            if not isinstance(item, dict):
                continue
            stop_id = _as_str(item.get("stopId"))
            if not stop_id:
                continue
            detail = operators.OperatorStop(
                stop_id=stop_id,
                seq=index,
                name_tc=_as_str(item.get("stopName_c") or item.get("stopNameC")),
                name_en=_as_str(item.get("stopName_e") or item.get("stopNameE")),
                lat=_as_float(item.get("latitude")),
                lon=_as_float(item.get("longitude")),
            )
            stops.append(detail)
            catalogue.stops[stop_id] = detail
        if stops:
            sequences[route_id] = stops
    if not sequences:
        raise SourceFailure("NLB sequences are missing")
    return sequences, catalogue


def load_previous_arrays(path: Path) -> dict[str, list] | None:
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SourceFailure(f"previous JSON at {path} is unreadable: {exc}") from exc
    if not isinstance(document, dict):
        raise SourceFailure(f"previous JSON at {path} is not an object")
    arrays = {}
    for key in ("routes", "stops", "routeStops"):
        value = document.get(key)
        if not isinstance(value, list):
            raise SourceFailure(f"previous JSON is missing {key}")
        arrays[key] = value
    return arrays


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def run(output: Path, manifest: Path, cache: Path, refresh: bool) -> int:
    assert_output_allowed(output)
    assert_output_allowed(manifest)
    cache.mkdir(parents=True, exist_ok=True)

    gov: dict[str, bytes] = {}
    for name, url in GOV_FILES.items():
        gov[name] = cached_bytes(cache, f"gov/{name}", url, refresh, timeout=180)

    print("parsing government XML", flush=True)
    routes = merge.parse_route_bus_xml(gov["ROUTE_BUS.xml"]) + merge.parse_route_bus_xml(gov["ROUTE_GMB.xml"])
    route_stops = merge.parse_route_stop_bus_xml(gov["RSTOP_BUS.xml"]) + merge.parse_route_stop_bus_xml(
        gov["RSTOP_GMB.xml"]
    )
    stop_locations = merge.parse_stop_bus_xml(gov["STOP_BUS.xml"]) + merge.parse_stop_bus_xml(gov["STOP_GMB.xml"])
    print(
        f"gov routes={len(routes)} routeStops={len(route_stops)} stopLocations={len(stop_locations)}",
        flush=True,
    )
    if len(routes) < 1500 or len(route_stops) < 40000 or len(stop_locations) < 5000:
        raise SourceFailure("government XML parsed to an unexpectedly small dataset")

    route_stop_blob = cached_bytes(cache, "kmb/route-stop.json", KMB_ROUTE_STOP_URL, refresh, timeout=180)
    # Front Door has been returning 403 on the bulk stop list a few seconds
    # after route-stop. A short pause keeps the two daily calls from looking
    # like a burst.
    time.sleep(5)
    stop_blob = download_kmb_stop_catalogue(cache, refresh, route_stop_blob)
    kmb_map = build_kmb_map(route_stop_blob, stop_blob)
    # Fetch the KMB route list while this host is still accepting KMB calls.
    # A later call, after the Citybus stop catalogue, has been answered with 403.
    time.sleep(5)
    kmb_catalogue = parse_kmb_catalogue(stop_blob)
    kmb_sequences = parse_kmb_sequences(route_stop_blob, kmb_catalogue)
    kmb_route_rows = load_kmb_route_rows(cache, refresh, kmb_sequences)
    ctb_map = build_ctb_map(cache, refresh)
    nlb_variants = build_nlb_variants(cache, refresh)

    print("merging government import", flush=True)
    arrays = merge.perform_import(routes, route_stops, stop_locations, kmb_map, ctb_map, nlb_variants)

    print("merging operator stop sequences", flush=True)
    ctb_sequences, ctb_catalogue = load_ctb_sequences_and_catalogue(cache, refresh)
    nlb_sequences, nlb_catalogue = load_nlb_sequences_and_catalogue(cache)
    arrays = operators.apply_operator_sequences(
        arrays,
        kmb_sequences,
        ctb_sequences,
        nlb_sequences,
        kmb_catalogue,
        ctb_catalogue,
        nlb_catalogue,
    )
    arrays = operators.add_kmb_only_routes(arrays, kmb_route_rows, kmb_sequences, kmb_catalogue)
    current_counts = merge.counts_of(arrays)
    print(f"counts {json.dumps(current_counts, sort_keys=True)}", flush=True)
    company_counts: dict[str, int] = {}
    for route in arrays["routes"]:
        company_counts[route["companyCode"]] = company_counts.get(route["companyCode"], 0) + 1
    print(f"companies {json.dumps(company_counts, sort_keys=True)}", flush=True)
    for name, (matched, eligible) in merge.operator_match_ratio(arrays["routes"]).items():
        ratio = (matched / eligible) if eligible else 0
        print(f"match {name} {matched}/{eligible} ({ratio:.1%})", flush=True)

    report = merge.locked_case_report(
        arrays["routes"], arrays["stops"], gov_routes=routes, route_stops=arrays["routeStops"]
    )
    print("\n".join(report.lines), flush=True)
    problems = []
    if report.failures:
        problems.append("locked cases: " + "; ".join(report.failures))
    floor = merge.below_minimum_reason(current_counts)
    if floor:
        problems.append(floor)
    match_problem = merge.low_match_reason(arrays["routes"])
    if match_problem:
        problems.append(match_problem)
    previous = load_previous_arrays(output)
    if previous is not None:
        drop = merge.sharp_drop_reason(merge.counts_of(previous), current_counts)
        if drop:
            problems.append(drop)
        fewer = operators.fewer_route_stop_lines_reason(
            operators.route_stop_line_count(previous),
            operators.route_stop_line_count(arrays),
        )
        if fewer:
            problems.append(fewer)
        previous_hash = merge.content_hash(previous["routes"], previous["stops"], previous["routeStops"])
        new_hash = merge.content_hash(arrays["routes"], arrays["stops"], arrays["routeStops"])
        if not problems and previous_hash == new_hash:
            print(f"contentHash unchanged {new_hash}", flush=True)
            print("leaving the previous JSON in place", flush=True)
            return 0
    if problems:
        raise SourceFailure("refusing to replace the JSON: " + " | ".join(problems))

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    document = merge.build_document(arrays, generated_at)
    recomputed = merge.content_hash(document["routes"], document["stops"], document["routeStops"])
    if recomputed != document["contentHash"]:
        raise SourceFailure("contentHash does not match the merged arrays")
    text = merge.document_text(document)
    manifest_doc = {
        "schema": document["schema"],
        "contentHash": document["contentHash"],
        "generatedAt": generated_at,
        "counts": document["counts"],
    }
    if manifest_doc["contentHash"] != recomputed:
        raise SourceFailure("manifest contentHash does not match the JSON")
    atomic_write(output, text)
    atomic_write(manifest, json.dumps(manifest_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    written = json.loads(output.read_text(encoding="utf-8"))
    written_hash = merge.content_hash(written["routes"], written["stops"], written["routeStops"])
    written_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    if written_hash != written_manifest.get("contentHash") or written.get("contentHash") != written_hash:
        raise SourceFailure("written JSON and manifest failed the contentHash check")
    print(f"contentHash {document['contentHash']}", flush=True)
    print(f"wrote {output} ({output.stat().st_size} bytes)", flush=True)
    print(f"wrote {manifest}", flush=True)
    print(
        "publish paths "
        "https://static.orangehk.net/api/transport/BusStopTime/bus_routes_fares.json "
        "https://static.orangehk.net/api/transport/BusStopTime/bus_routes_fares.manifest.json",
        flush=True,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the merged Bus Aura routes/fares JSON")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--refresh", action="store_true", help="Ignore cached downloads")
    args = parser.parse_args()
    try:
        return run(args.output, args.manifest, args.cache_dir, args.refresh)
    except SourceFailure as exc:
        print(f"ERROR {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
