#!/usr/bin/env python3
"""Unit tests for the Bus Aura import port. No network."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import compare_bus_routes_fares as compare
import import_bus_routes_fares as importer
import merge_logic as merge
import operator_merge as operators


def variant(stop_count: int, first: str, last: str, route: str | None = None, native: str | None = None) -> merge.Variant:
    return merge.Variant(
        stop_count=stop_count,
        first_stop="a",
        last_stop="b",
        first_name=first,
        last_name=last,
        route_number=route,
        native_route_id=native,
    )


class StrippingAndCompanyTests(unittest.TestCase):
    def test_stripping_html_matches_the_app(self) -> None:
        self.assertEqual(merge.stripping_html("  foo  bar  "), "foo  bar")
        self.assertEqual(merge.stripping_html("美孚/<br>荔枝角"), "美孚/ 荔枝角")
        self.assertEqual(merge.stripping_html("Mei Foo/<br/>Lai Chi Kok"), "Mei Foo/ Lai Chi Kok")
        self.assertEqual(merge.stripping_html("A<BR />B"), "A B")
        self.assertEqual(merge.stripping_html("Foo <b>Bar</b>"), "Foo Bar")
        self.assertEqual(merge.stripping_html("  <br>  "), "")

    def test_company_normalization_and_mtr_assignment(self) -> None:
        self.assertEqual(merge.normalize_company_code(" kmb "), "KMB")
        self.assertEqual(merge.normalize_company_code("CTB+KMB"), "KMB+CTB")
        self.assertEqual(merge.normalize_company_code("KMB+NWFB"), "KMB+CTB")
        self.assertEqual(merge.normalize_company_code("LWB+NWFB"), "LWB+CTB")
        self.assertEqual(merge.normalize_company_code("NWFB"), "CTB")
        self.assertEqual(merge.normalize_company_code("LRTFeeder"), "LRTFEEDER")
        self.assertEqual(merge.imported_company_code("KMB", "K12"), "MTR")
        self.assertEqual(merge.imported_company_code("KMB", "K18"), "MTR")
        self.assertEqual(merge.imported_company_code("LWB", "K11"), "MTR")
        self.assertEqual(merge.imported_company_code("KMB", "506"), "KMB")
        self.assertEqual(merge.imported_company_code("LRTFEEDER", "506"), "MTR")
        self.assertEqual(merge.imported_company_code("MTR", "506"), "MTR")
        self.assertEqual(merge.imported_company_code("KMB", "1"), "KMB")
        self.assertEqual(merge.imported_company_code("XB", "KWUN TONG - HUANGGANG"), "XB")
        self.assertFalse(merge.is_k_number_route("KWUN TONG - HUANGGANG"))

    def test_bound_normalization(self) -> None:
        for raw in ("O", "o", "1", "outbound", "OUTBOUND"):
            self.assertEqual(merge.normalized_bound(raw), "O")
        for raw in ("I", "inbound", "2", "", "X"):
            self.assertEqual(merge.normalized_bound(raw), "I")


class TerminalAndMergeTests(unittest.TestCase):
    def test_terminal_tokens_strip_suffixes_and_parentheticals(self) -> None:
        self.assertEqual(merge.terminal_tokens("竹園邨總站"), ["竹園邨"])
        self.assertEqual(merge.terminal_tokens("數碼港巴士總站"), ["數碼港"])
        self.assertEqual(merge.terminal_tokens("鰂魚涌(船塢里)(循環線)"), ["鰂魚涌"])
        self.assertTrue(merge.terminal_names_match("中環碼頭總站", "中環碼頭"))
        self.assertTrue(merge.terminal_names_match("香港站", "香港站總站"))
        # Two-character tokens do not substring-match. This is the app's >= 3 rule.
        self.assertFalse(merge.terminal_names_match("中環碼頭總站", "中環（港澳碼頭）"))
        self.assertFalse(merge.terminals_match("中環", "金鐘", "中環", ""))

    def test_kmb_picks_closest_stop_count_and_keeps_earlier_tie(self) -> None:
        kmb = {
            ("1", "O", "1"): variant(10, "竹園邨總站", "尖沙咀碼頭"),
            ("1", "O", "2"): variant(12, "竹園邨", "尖沙咀"),
            ("1", "I", "1"): variant(10, "竹園邨", "尖沙咀碼頭"),
        }
        tied = merge.resolve_operator_query("KMB", "1", "竹園邨總站", "尖沙咀碼頭", 11, kmb, {}, [])
        self.assertEqual((tied.kmb_bound, tied.kmb_service_type), ("O", "1"))
        closer = merge.resolve_operator_query("KMB", "1", "竹園邨總站", "尖沙咀碼頭", 12, kmb, {}, [])
        self.assertEqual((closer.kmb_bound, closer.kmb_service_type), ("O", "2"))
        lwb = merge.resolve_operator_query("LWB", "A47X", "機場", "大埔", 5, {}, {}, [])
        self.assertIsNone(lwb.kmb_bound)

    def test_ctb_full_match_beats_destination_only_and_short_workings_stay_unbound(self) -> None:
        ctb = {
            "307-O": variant(20, "中環碼頭", "大埔中心"),
            "307-I": variant(18, "香港站", "大埔中心"),
            "307P-O": variant(12, "中環", "大埔中心"),
            "307P-I": variant(11, "金鐘", "科學園"),
        }
        inbound = merge.resolve_operator_query(
            "KMB+CTB", "307", "中環碼頭總站", "大埔中心總站", 18, {}, ctb, []
        )
        # Full match on outbound (delta 2) beats the closer destination-only inbound.
        self.assertEqual(inbound.ctb_bound, "O")
        dest_only = merge.resolve_operator_query(
            "CTB", "307", "香港站", "大埔中心", 18, {}, ctb, []
        )
        self.assertEqual(dest_only.ctb_bound, "I")
        unique_dest = merge.resolve_operator_query(
            "CTB", "307P", "天后", "大埔中心總站", 9, {}, ctb, []
        )
        self.assertEqual(unique_dest.ctb_bound, "O")
        short = merge.resolve_operator_query(
            "CTB", "307P", "天后", "太和", 8, {}, ctb, []
        )
        self.assertIsNone(short.ctb_bound)
        both_dest = {
            "9-O": variant(5, "甲端總站", "科學園"),
            "9-I": variant(6, "乙端總站", "科學園總站"),
        }
        unbound = merge.resolve_operator_query("CTB", "9", "別處總站", "科學園", 5, {}, both_dest, [])
        self.assertIsNone(unbound.ctb_bound)

    def test_nlb_closest_native_id_and_stable_tie(self) -> None:
        nlb = [
            variant(10, "梅窩碼頭", "東涌市中心", route="XB2", native="11"),
            variant(14, "梅窩碼頭總站", "東涌市中心", route="XB2", native="22"),
            variant(10, "梅窩碼頭", "東涌市中心", route="XB2", native="33"),
        ]
        closer = merge.resolve_operator_query("NLB", "XB2", "梅窩碼頭", "東涌市中心", 14, {}, {}, nlb)
        self.assertEqual(closer.nlb_native_route_id, "22")
        tied = merge.resolve_operator_query("NLB", "XB2", "梅窩碼頭", "東涌市中心", 12, {}, {}, nlb)
        self.assertEqual(tied.nlb_native_route_id, "11")


ROUTE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<dataroot>
  <ROUTE>
    <ROUTE_ID>100</ROUTE_ID>
    <COMPANY_CODE>KMB</COMPANY_CODE>
    <ROUTE_NAMEE>k12</ROUTE_NAMEE>
    <SERVICE_MODE>R</SERVICE_MODE>
    <SPECIAL_TYPE>0</SPECIAL_TYPE>
    <LOC_START_NAMEC>起點總站</LOC_START_NAMEC>
    <LOC_START_NAMEE>Origin</LOC_START_NAMEE>
    <LOC_END_NAMEC>終點總站</LOC_END_NAMEC>
    <LOC_END_NAMEE>Destination</LOC_END_NAMEE>
    <FULL_FARE>5.5</FULL_FARE>
  </ROUTE>
  <ROUTE>
    <ROUTE_ID>506</ROUTE_ID>
    <COMPANY_CODE>KMB</COMPANY_CODE>
    <ROUTE_NAMEE>506</ROUTE_NAMEE>
    <SERVICE_MODE>R</SERVICE_MODE>
    <SPECIAL_TYPE>0</SPECIAL_TYPE>
    <LOC_START_NAMEC>屯門碼頭</LOC_START_NAMEC>
    <LOC_START_NAMEE>Tuen Mun</LOC_START_NAMEE>
    <LOC_END_NAMEC>兆康</LOC_END_NAMEC>
    <LOC_END_NAMEE>Siu Hong</LOC_END_NAMEE>
    <FULL_FARE>5</FULL_FARE>
  </ROUTE>
  <ROUTE>
    <ROUTE_ID>200</ROUTE_ID>
    <COMPANY_CODE>GMB</COMPANY_CODE>
    <ROUTE_NAMEE>69</ROUTE_NAMEE>
    <SERVICE_MODE>T</SERVICE_MODE>
    <SPECIAL_TYPE>1</SPECIAL_TYPE>
    <LOC_START_NAMEC>數碼港</LOC_START_NAMEC>
    <LOC_START_NAMEE>Cyberport</LOC_START_NAMEE>
    <LOC_END_NAMEC>鰂魚涌/&lt;br&gt;循環線</LOC_END_NAMEC>
    <LOC_END_NAMEE>Quarry Bay</LOC_END_NAMEE>
  </ROUTE>
</dataroot>
""".encode()

RSTOP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<dataroot>
  <RSTOP>
    <ROUTE_ID>100</ROUTE_ID><ROUTE_SEQ>1</ROUTE_SEQ><STOP_SEQ>2</STOP_SEQ><STOP_ID>2</STOP_ID>
    <STOP_NAMEC>第二站</STOP_NAMEC><STOP_NAMEE>Second</STOP_NAMEE>
  </RSTOP>
  <RSTOP>
    <ROUTE_ID>100</ROUTE_ID><ROUTE_SEQ>1</ROUTE_SEQ><STOP_SEQ>1</STOP_SEQ><STOP_ID>1</STOP_ID>
    <STOP_NAMEC>起點/&lt;br&gt;總站</STOP_NAMEC><STOP_NAMEE>Origin/&lt;br/&gt;Terminus</STOP_NAMEE>
  </RSTOP>
  <RSTOP>
    <ROUTE_ID>100</ROUTE_ID><ROUTE_SEQ>2</ROUTE_SEQ><STOP_SEQ>1</STOP_SEQ><STOP_ID>9</STOP_ID>
    <STOP_NAMEC>終點總站</STOP_NAMEC><STOP_NAMEE>Destination</STOP_NAMEE>
  </RSTOP>
  <RSTOP>
    <ROUTE_ID>506</ROUTE_ID><ROUTE_SEQ>1</ROUTE_SEQ><STOP_SEQ>1</STOP_SEQ><STOP_ID>50</STOP_ID>
    <STOP_NAMEC>屯門碼頭總站</STOP_NAMEC><STOP_NAMEE>Tuen Mun</STOP_NAMEE>
  </RSTOP>
  <RSTOP>
    <ROUTE_ID>506</ROUTE_ID><ROUTE_SEQ>1</ROUTE_SEQ><STOP_SEQ>2</STOP_SEQ><STOP_ID>51</STOP_ID>
    <STOP_NAMEC>兆康總站</STOP_NAMEC><STOP_NAMEE>Siu Hong</STOP_NAMEE>
  </RSTOP>
  <RSTOP>
    <ROUTE_ID>200</ROUTE_ID><ROUTE_SEQ>1</ROUTE_SEQ><STOP_SEQ>1</STOP_SEQ><STOP_ID>70</STOP_ID>
    <STOP_NAMEC>數碼港</STOP_NAMEC><STOP_NAMEE>Cyberport</STOP_NAMEE>
  </RSTOP>
</dataroot>
""".encode()

STOP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<dataroot>
  <STOP><STOP_ID>1</STOP_ID><X>832123</X><Y>820001</Y></STOP>
  <STOP><STOP_ID>2</STOP_ID><X>832200.5</X><Y>820100</Y></STOP>
  <STOP><STOP_ID>9</STOP_ID><X>833000</X><Y>821000</Y></STOP>
  <STOP><STOP_ID>50</STOP_ID><X>815000</X><Y>828000</Y></STOP>
  <STOP><STOP_ID>51</STOP_ID><X>816000</X><Y>829000</Y></STOP>
  <STOP><STOP_ID>70</STOP_ID><X>833333</X><Y>814000</Y></STOP>
</dataroot>
""".encode()


class ImportTests(unittest.TestCase):
    def test_parser_assigns_companies_and_cleans_br(self) -> None:
        routes = merge.parse_route_bus_xml(ROUTE_XML)
        self.assertEqual([route.assigned_company for route in routes], ["MTR", "KMB", "GMB"])
        self.assertEqual(routes[0].route_number, "k12")
        self.assertEqual(routes[1].full_fare, 5.0)
        self.assertIsNone(routes[2].full_fare)
        self.assertEqual(routes[2].dest_tc, "鰂魚涌/ 循環線")
        stops = merge.parse_route_stop_bus_xml(RSTOP_XML)
        self.assertEqual(stops[1].stop_name_c, "起點/ 總站")
        self.assertEqual(stops[1].stop_name_e, "Origin/ Terminus")
        locs = merge.parse_stop_bus_xml(STOP_XML)
        self.assertEqual(locs[0].easting, 832123)

    def test_perform_import_keeps_hk80_and_skips_promoter_routes(self) -> None:
        routes = merge.parse_route_bus_xml(ROUTE_XML)
        route_stops = merge.parse_route_stop_bus_xml(RSTOP_XML)
        locations = merge.parse_stop_bus_xml(STOP_XML)
        kmb = {("506", "O", "2"): variant(2, "屯門碼頭", "兆康")}
        arrays = merge.perform_import(routes, route_stops, locations, kmb, {}, [])
        by_key = {f"{row['companyCode']}-{row['routeId']}-{row['bound']}": row for row in arrays["routes"]}
        k12 = by_key["MTR-100-O"]
        self.assertEqual(k12["routeNumber"], "K12")
        self.assertIsNone(k12["kmbBound"])
        self.assertEqual(k12["stopCount"], 2)
        inbound = by_key["MTR-100-I"]
        self.assertEqual(inbound["origTc"], "終點總站")
        self.assertEqual(inbound["destTc"], "起點總站")
        self.assertEqual(inbound["govRouteSeq"], 2)
        kmb_506 = by_key["KMB-506-O"]
        self.assertEqual(kmb_506["kmbBound"], "O")
        self.assertEqual(kmb_506["kmbServiceType"], "2")
        self.assertTrue(kmb_506["isSpecial"])
        self.assertEqual(kmb_506["fullFare"], 5)
        gmb = by_key["GMB-200-O"]
        self.assertTrue(gmb["isSpecial"])
        self.assertIsNone(gmb["kmbBound"])
        self.assertIsNone(gmb["ctbBound"])
        self.assertIsNone(gmb["nlbNativeRouteId"])
        stop = next(row for row in arrays["stops"] if row["stopId"] == "1")
        self.assertEqual((stop["x"], stop["y"]), (832123, 820001))
        fractional = next(row for row in arrays["stops"] if row["stopId"] == "2")
        self.assertEqual(fractional["x"], 832200.5)
        self.assertEqual(arrays["routeStops"][0]["seq"], 2)
        self.assertTrue(all(not str(row["routeId"]).startswith("KMBONLY-") for row in arrays["routes"]))

    def test_content_hash_ignores_generated_at_and_changes_with_data(self) -> None:
        arrays = merge.perform_import(
            merge.parse_route_bus_xml(ROUTE_XML),
            merge.parse_route_stop_bus_xml(RSTOP_XML),
            merge.parse_stop_bus_xml(STOP_XML),
            {},
            {},
            [],
        )
        first = merge.build_document(arrays, "2026-12-15T00:00:00Z")
        second = merge.build_document(arrays, "2026-12-16T00:00:00Z")
        self.assertEqual(first["contentHash"], second["contentHash"])
        arrays["routes"][0]["fullFare"] = 9
        changed = merge.content_hash(arrays["routes"], arrays["stops"], arrays["routeStops"])
        self.assertNotEqual(first["contentHash"], changed)

    def test_sharp_drop_and_floors(self) -> None:
        self.assertIsNone(merge.sharp_drop_reason({"routes": 100, "stops": 100, "routeStops": 100}, {"routes": 90, "stops": 100, "routeStops": 100}))
        self.assertIsNotNone(merge.sharp_drop_reason({"routes": 100, "stops": 100, "routeStops": 100}, {"routes": 80, "stops": 100, "routeStops": 100}))
        self.assertIsNotNone(merge.below_minimum_reason({"routes": 10, "stops": 10, "routeStops": 10}))


class KmbRouteFallbackTests(unittest.TestCase):
    def test_route_rows_can_be_built_from_sequences(self) -> None:
        sequences = {
            ("872", "O", "1"): [
                operators.OperatorStop("A", 1, "沙田", "Sha Tin"),
                operators.OperatorStop("B", 2, "馬場", "Racecourse"),
            ]
        }
        rows = importer.kmb_route_rows_from_sequences(sequences)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["route"], "872")
        self.assertEqual(rows[0]["orig_tc"], "沙田")
        self.assertEqual(rows[0]["dest_en"], "Racecourse")


class KmbStopDownloadTests(unittest.TestCase):
    def test_terminal_stop_ids_follow_the_kmb_variant_key(self) -> None:
        payload = {
            "data": [
                {"route": "1", "bound": "O", "service_type": "1", "seq": "2", "stop": "B"},
                {"route": "1", "bound": "O", "service_type": "1", "seq": "1", "stop": "A"},
                {"route": "1", "bound": "outbound", "service_type": "1", "seq": "3", "stop": "C"},
                {"route": "1", "bound": "I", "service_type": "1", "seq": "1", "stop": "C"},
                {"route": "1", "bound": "I", "service_type": "1", "seq": "2", "stop": "A"},
            ]
        }
        self.assertEqual(importer.terminal_stop_ids(payload), ["A", "C"])


def _gov_stop(stop_id: str, name_tc: str, name_en: str, x: float, y: float) -> dict:
    return {
        "stopId": stop_id,
        "companyCode": "KMB+CTB",
        "nameEn": name_en,
        "nameTc": name_tc,
        "x": x,
        "y": y,
    }


class OperatorMergeTests(unittest.TestCase):
    def test_hui_characters_match(self) -> None:
        self.assertTrue(operators.names_match("中環滙豐總行大廈", "中環匯豐總行大廈"))
        self.assertEqual(operators.fold_name("滙豐"), operators.fold_name("匯豐"))

    def test_stop_id_matches_before_name(self) -> None:
        gov = [
            _gov_stop("100", "甲站", "Stop A", 836694, 819070),
            _gov_stop("200", "乙站", "Stop B", 836800, 819200),
        ]
        operator = operators.OperatorStop("100", 1, "完全不同", "Different", 22.28, 114.16)
        matched, reason = operators.match_operator_stop(operator, gov, set())
        self.assertEqual(reason, "id")
        self.assertEqual(matched["stopId"], "100")

    def test_sequence_alone_does_not_match(self) -> None:
        gov = [_gov_stop("100", "中環碼頭", "Central Ferry", 834000, 816000)]
        # Same sequence index, different id, different name, far away.
        operator = operators.OperatorStop("999", 1, "大埔中心", "Tai Po Centre", 22.45, 114.17)
        matched, reason = operators.match_operator_stop(operator, gov, set())
        self.assertIsNone(matched)
        self.assertEqual(reason, "patch")

    def test_name_plus_nearby_coordinates_match(self) -> None:
        # Convert a known HK80 point and place the operator stop on it.
        lat, lon = operators.hk80_to_wgs84(836694.05, 819069.80)
        gov = [_gov_stop("100", "香港站", "Hong Kong Station", 836694.05, 819069.80)]
        operator = operators.OperatorStop("001196", 1, "香港站", "Hong Kong Station", lat, lon)
        matched, reason = operators.match_operator_stop(operator, gov, set())
        self.assertEqual(reason, "name")
        self.assertEqual(matched["stopId"], "100")

    def test_same_name_far_away_does_not_match(self) -> None:
        gov = [_gov_stop("100", "香港站", "Hong Kong Station", 836694.05, 819069.80)]
        operator = operators.OperatorStop("001196", 1, "香港站", "Hong Kong Station", 22.45, 114.17)
        matched, reason = operators.match_operator_stop(operator, gov, set())
        self.assertIsNone(matched)
        self.assertEqual(reason, "patch")

    def test_citybus_307_keeps_hong_kong_station_and_victoria_park_patches(self) -> None:
        lat, lon = operators.hk80_to_wgs84(834500, 816000)
        arrays = {
            "routes": [
                {
                    "routeId": "1757",
                    "routeNumber": "307",
                    "companyCode": "KMB+CTB",
                    "bound": "I",
                    "ctbBound": "I",
                    "kmbBound": "I",
                    "kmbServiceType": "1",
                    "stopCount": 1,
                    "nlbNativeRouteId": None,
                }
            ],
            "stops": [_gov_stop("240", "中環碼頭", "Central Ferry", 834500, 816000)],
            "routeStops": [
                {
                    "routeId": "1757",
                    "companyCode": "KMB+CTB",
                    "routeNumber": "307",
                    "bound": "I",
                    "seq": 1,
                    "stopId": "240",
                }
            ],
        }
        ctb_catalogue = operators.StopCatalogue(
            {
                "001196": operators.OperatorStop("001196", 0, "香港站", "Hong Kong Station", lat - 0.01, lon),
                "001145": operators.OperatorStop("001145", 0, "中環碼頭", "Central Ferry", lat, lon),
                "001213": operators.OperatorStop("001213", 0, "維多利亞公園, 高士威道", "Victoria Park, Causeway Road", lat + 0.01, lon),
            }
        )
        sequence = [
            operators.OperatorStop("001196", 1),
            operators.OperatorStop("001145", 2),
            operators.OperatorStop("001213", 3),
        ]
        merged = operators.apply_operator_sequences(
            arrays, {}, {"307-I": sequence}, {}, operators.StopCatalogue(), ctb_catalogue, operators.StopCatalogue()
        )
        rows = sorted(merged["routeStops"], key=lambda row: row["seq"])
        self.assertEqual([row["seq"] for row in rows], [1, 2, 3])
        self.assertEqual(rows[0]["stopId"], "001196")
        self.assertTrue(rows[0]["patch"])
        self.assertEqual(rows[1]["stopId"], "240")
        self.assertFalse(rows[1]["patch"])
        self.assertEqual(rows[2]["stopId"], "001213")
        self.assertTrue(rows[2]["patch"])
        patch_names = {stop["nameEn"] for stop in merged["stops"] if stop.get("patch")}
        self.assertIn("Hong Kong Station", patch_names)
        self.assertIn("Victoria Park, Causeway Road", patch_names)

    def test_kmb_only_routes_are_added(self) -> None:
        arrays = {"routes": [{"routeNumber": "1", "routeId": "10", "bound": "O", "companyCode": "KMB"}], "stops": [], "routeStops": []}
        catalogue = operators.StopCatalogue(
            {"ABC": operators.OperatorStop("ABC", 0, "測試站", "Test Stop", 22.3, 114.2)}
        )
        sequences = {("872", "O", "1"): [operators.OperatorStop("ABC", 1)]}
        merged = operators.add_kmb_only_routes(
            arrays,
            [{"route": "872", "bound": "O", "service_type": "1", "orig_tc": "沙田", "dest_tc": "馬場", "orig_en": "Sha Tin", "dest_en": "Racecourse"}],
            sequences,
            catalogue,
        )
        self.assertTrue(any(str(route["routeId"]).startswith("KMBONLY-872") for route in merged["routes"]))
        self.assertEqual(len(merged["routeStops"]), 1)
        self.assertTrue(merged["routeStops"][0]["patch"])

    def test_fewer_route_stop_lines_are_rejected(self) -> None:
        self.assertIsNone(operators.fewer_route_stop_lines_reason(10, 10))
        self.assertIsNone(operators.fewer_route_stop_lines_reason(10, 12))
        reason = operators.fewer_route_stop_lines_reason(10, 9)
        self.assertIsNotNone(reason)
        self.assertIn("fewer", reason)

    def test_hash_covers_merged_route_stops(self) -> None:
        arrays = {
            "routes": [{"routeId": "1", "routeNumber": "1"}],
            "stops": [{"stopId": "9"}],
            "routeStops": [{"routeId": "1", "seq": 1, "stopId": "9"}],
        }
        first = merge.content_hash(arrays["routes"], arrays["stops"], arrays["routeStops"])
        arrays["routeStops"].append({"routeId": "1", "seq": 2, "stopId": "001196", "patch": True})
        second = merge.content_hash(arrays["routes"], arrays["stops"], arrays["routeStops"])
        self.assertNotEqual(first, second)


class CompareTests(unittest.TestCase):
    def test_compare_ignores_kmb_only_promotion_and_reports_field_drift(self) -> None:
        online = {
            "routes": [
                {
                    "routeId": "1",
                    "routeNumber": "1",
                    "companyCode": "KMB",
                    "bound": "O",
                    "serviceMode": "R",
                    "isSpecial": False,
                    "kmbServiceType": "1",
                    "fullFare": 5,
                    "origEn": "A",
                    "origTc": "甲",
                    "destEn": "B",
                    "destTc": "乙",
                    "stopCount": 1,
                    "govRouteSeq": 1,
                    "kmbBound": "O",
                    "ctbBound": None,
                    "nlbNativeRouteId": None,
                }
            ],
            "stops": [{"stopId": "9", "companyCode": "KMB", "nameEn": "A", "nameTc": "甲", "x": 800000, "y": 800000}],
            "routeStops": [
                {"routeId": "1", "companyCode": "KMB", "routeNumber": "1", "bound": "O", "seq": 1, "stopId": "9"}
            ],
        }
        app = json.loads(json.dumps(online))
        app["routes"].append(
            {
                **online["routes"][0],
                "routeId": "KMBONLY-872-1",
                "routeNumber": "872",
            }
        )
        app["routeStops"].append(
            {**online["routeStops"][0], "routeId": "KMBONLY-872-1", "routeNumber": "872"}
        )
        same = compare.compare_documents(online, app)
        self.assertEqual(same["unexpected"], 0)
        self.assertEqual(same["expectedKmbOnly"], 1)
        app["routes"][0]["fullFare"] = 6
        drifted = compare.compare_documents(online, app)
        self.assertGreater(drifted["unexpected"], 0)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            left = folder / "online.json"
            right = folder / "app.json"
            left.write_text(json.dumps(online), encoding="utf-8")
            right.write_text(json.dumps(app), encoding="utf-8")
            saved_argv = sys.argv
            saved_stdout = sys.stdout
            sys.argv = ["compare", str(left), str(right)]
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
            try:
                self.assertEqual(compare.main(), 1)
            finally:
                sys.stdout.close()
                sys.stdout = saved_stdout
                sys.argv = saved_argv


if __name__ == "__main__":
    unittest.main()
