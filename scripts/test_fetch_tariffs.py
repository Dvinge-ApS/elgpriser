"""Tests for fetch_tariffs.py. No network: rows are built here in DatahubPricelist's real shape.

    python3 -m unittest discover -s scripts -v
"""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_tariffs as ft  # noqa: E402

TODAY = dt.date(2026, 12, 6)
ALLOWLIST = ft.load_allowlist()
LAESO, ELINORD, FORSYNING, TREFOR = "5790001103460", "5790001095277", "5790001088309", "5790000392261"
SANITY = "5799994000107"
ENERGINET = "5790000432752"


def row(gln, code, valid_from, valid_to, prices, charge_type="D03"):
    """One DatahubPricelist record. `prices`: one number (flat tariff: Price2…24 null) or 24 numbers."""
    if not isinstance(prices, list):
        prices = [prices] + [None] * 23
    r = {"ChargeOwner": None, "GLN_Number": gln, "ChargeType": charge_type, "ChargeTypeCode": code,
         "Note": "Nettarif C", "Description": "Nettarif C", "ValidFrom": f"{valid_from}T00:00:00",
         "ValidTo": f"{valid_to}T00:00:00" if valid_to else None, "VATClass": "D02",
         "TransparentInvoicing": 1, "TaxIndicator": 0,
         "ResolutionDuration": "P1D" if all(p is None for p in prices[1:]) else "PT1H"}
    r.update({f"Price{h}": prices[h - 1] for h in range(1, 25)})
    return r


def national_records():
    """Energinet's live rows for 2026 and 2027 (DatahubPricelist, 2026-12-07): flat P1D, ChargeOwner null."""
    return [
        row(ENERGINET, "40000", "2026-01-01", "2027-01-01", 0.043),
        row(ENERGINET, "40000", "2027-01-01", "2028-01-01", 0.056),
        row(ENERGINET, "41000", "2026-01-01", "2027-01-01", 0.072),
        row(ENERGINET, "41000", "2027-01-01", "2028-01-01", 0.049),
        row(ENERGINET, "EA-001", "2026-01-01", "2028-01-01", 0.008),
    ]


def rejected_national_records():
    """Energinet rows that are not the household's per-kWh charges, as DatahubPricelist sends them."""
    net_loss = [0.021779] * 24
    return [
        row(ENERGINET, "EA-002", "2021-01-01", "2028-01-01", 0.008),
        row(ENERGINET, "EA-003", "2021-01-01", "2028-01-01", -0.008),
        row(ENERGINET, "EA-004", "2015-01-01", "2028-01-01", 0.0),
        row(ENERGINET, "EA-007", "2015-01-01", "2028-01-01", 0.0),
        row(ENERGINET, "TrEA-001", "2026-01-01", "2028-01-01", 0.008),
        row(ENERGINET, "41004", "2026-01-01", "2027-01-01", 15.583333, charge_type="D01"),
        row(ENERGINET, "40021", "2026-12-06", "2027-01-01", net_loss),
        row(ENERGINET, "40023", "2026-12-06", "2027-01-01", net_loss),
    ]


def complete_records(rate=0.2):
    """A valid row covering TODAY for every curated company and charge type code, plus Energinet's charges."""
    return [row(c["gln"], code, "2026-10-01", "2027-01-01", rate)
            for c in ALLOWLIST["gridCompanies"] for code in c["chargeTypeCodes"]] + national_records()


def run(records, output: Path):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"total": len(records), "records": records}, f)
    return ft.main(["--input", f.name, "--output", str(output), "--today", TODAY.isoformat()])


class AllowlistTests(unittest.TestCase):
    def test_has_32_companies_and_excludes_sanity(self):
        glns = [c["gln"] for c in ALLOWLIST["gridCompanies"]]
        self.assertEqual(len(glns), 32)
        self.assertEqual(len(set(glns)), 32)
        self.assertNotIn(SANITY, glns)
        self.assertIn(SANITY, {e["gln"] for e in ALLOWLIST["excludedGLNs"]})

    def test_request_is_one_filtered_get_without_a_start(self):
        url = ft.request_url(ALLOWLIST)
        self.assertNotIn("start=", url)
        self.assertIn("limit=0", url)
        query = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))
        filt = json.loads(ft.urllib.parse.unquote_plus(query["filter"]))
        self.assertEqual(filt["ChargeType"], ["D03"])
        self.assertEqual(len(filt["GLN_Number"]), 33)
        self.assertIn(ENERGINET, filt["GLN_Number"])
        self.assertLessEqual({"40000", "41000", "EA-001"}, set(filt["ChargeTypeCode"]))
        self.assertFalse({"EA-002", "EA-003", "40021", "40023", "TrEA-001"} & set(filt["ChargeTypeCode"]))

    def test_energinet_is_not_a_grid_company(self):
        self.assertNotIn(ENERGINET, {c["gln"] for c in ALLOWLIST["gridCompanies"]})
        self.assertEqual(ft.national_pairs(ALLOWLIST), {
            "energinetTariffs": [(ENERGINET, "40000"), (ENERGINET, "41000")],
            "electricityTax": [(ENERGINET, "EA-001")]})


class ScheduleTests(unittest.TestCase):
    def build(self, records):
        return ft.build_schedules(records, ALLOWLIST, TODAY)

    def test_sanity_test_actor_is_rejected(self):
        # Even with a code that a real company uses.
        out = self.build([row(SANITY, "C", "2026-01-01", None, 0.1), row(SANITY, "DT_C_01", "2026-01-01", None, 0.1)])
        self.assertNotIn(SANITY, out)

    def test_laeso_and_elinord_codes_do_not_cross_match(self):
        out = self.build([
            row(LAESO, "43100", "2025-01-01", "2027-01-01", 0.3588),   # Læsø nettarif C
            row(LAESO, "43300", "2025-01-01", "2027-01-01", 0.0056),   # Læsø indfødning: not ours
            row(ELINORD, "43300", "2026-02-01", "2027-02-01", 0.1864),  # Elinord nettarif C
            row(ELINORD, "43100", "2026-02-01", "2027-02-01", 0.0369),  # Elinord nettarif A lav: not ours
        ])
        self.assertEqual([s["hourly"][0] for s in out[LAESO]], [0.3588])
        self.assertEqual([s["hourly"][0] for s in out[ELINORD]], [0.1864])

    def test_only_tariffs_d03_are_read(self):
        out = self.build([row(TREFOR, "C", "2026-10-01", None, 0.1, charge_type="D01")])
        self.assertNotIn(TREFOR, out)

    def test_flat_tariff_expands_to_24_hours(self):
        out = self.build([row(ELINORD, "43300", "2026-02-01", "2027-02-01", 0.1864)])
        self.assertEqual(out[ELINORD][0]["hourly"], [0.1864] * 24)

    def test_hourly_tariff_keeps_its_hours(self):
        night = [0.1998] * 3 + [0.0666] * 3 + [0.1998] * 18  # TREFOR 2027: lavlast 03–06
        out = self.build([row(TREFOR, "C", "2027-01-01", "2027-04-01", night)])
        self.assertEqual(out[TREFOR][0]["hourly"], night)

    def test_partly_filled_row_is_dropped(self):
        prices = [0.1] * 12 + [None] * 12
        self.assertNotIn(TREFOR, self.build([row(TREFOR, "C", "2026-10-01", None, prices)]))

    def test_ended_periods_are_dropped_but_long_flat_ones_kept(self):
        out = self.build([
            row(LAESO, "43100", "2024-01-01", "2025-01-01", 0.30),
            row(LAESO, "43100", "2025-01-01", "2027-01-01", 0.3588),
            row(LAESO, "43100", "2027-01-01", "2028-01-01", 0.3336),
        ])
        self.assertEqual([str(s["validFrom"]) for s in out[LAESO]], ["2025-01-01", "2027-01-01"])

    def test_period_ending_today_is_dropped(self):
        out = self.build([row(TREFOR, "C", "2026-10-01", TODAY.isoformat(), 0.1)])
        self.assertNotIn(TREFOR, out)

    def test_forsyning_elnet_adds_lokal_and_regional_nettarif(self):
        # Forsyning Elnet C-kunde tariff sheets: 2026 lokal 31,07 + regional 3,75 øre; 2027 4,71 + 2,09 øre.
        out = self.build([
            row(FORSYNING, "STR-NT-03", "2026-01-01", "2027-01-01", 0.3107),
            row(FORSYNING, "STR-NT-03", "2027-01-01", "2028-01-02", 0.0471),
            row(FORSYNING, "STR-NT-02", "2026-01-01", "2027-01-01", 0.0375),
            row(FORSYNING, "STR-NT-02", "2027-01-01", "2028-01-02", 0.0209),
            row(FORSYNING, "STR-NT-01", "2026-01-01", "2027-01-01", 9.0),  # another code: ignored
        ])
        got = [(str(s["validFrom"]), str(s["validTo"]), s["hourly"][0]) for s in out[FORSYNING]]
        self.assertEqual(got, [("2026-01-01", "2027-01-01", 0.3482), ("2027-01-01", "2028-01-02", 0.068)])

    def test_added_components_split_where_either_changes(self):
        out = self.build([
            row(FORSYNING, "STR-NT-03", "2026-01-01", "2027-01-01", 0.30),
            row(FORSYNING, "STR-NT-02", "2026-01-01", "2026-12-15", 0.01),
            row(FORSYNING, "STR-NT-02", "2026-12-15", None, 0.02),
        ])
        got = [(str(s["validFrom"]), str(s["validTo"]), s["hourly"][0]) for s in out[FORSYNING]]
        self.assertEqual(got, [("2026-01-01", "2026-12-15", 0.31), ("2026-12-15", "2027-01-01", 0.32)])

    def test_a_component_missing_means_no_schedule(self):
        out = self.build([row(FORSYNING, "STR-NT-03", "2026-01-01", "2027-01-01", 0.3107)])
        self.assertNotIn(FORSYNING, out)

    def test_two_different_rows_for_one_period_abort(self):
        with self.assertRaises(ft.ValidationError):
            self.build([row(TREFOR, "C", "2026-10-01", "2027-01-01", 0.1),
                        row(TREFOR, "C", "2026-10-01", "2027-01-01", 0.2)])

    def test_exact_duplicate_rows_count_once(self):
        out = self.build([row(TREFOR, "C", "2026-10-01", "2027-01-01", 0.1)] * 2)
        self.assertEqual(len(out[TREFOR]), 1)

    def test_implausible_rate_aborts(self):
        for bad in (-0.01, 5.01, float("nan"), "0.1"):
            with self.subTest(bad=bad), self.assertRaises(ft.ValidationError):
                self.build([row(TREFOR, "C", "2026-10-01", None, bad)])


class NationalChargeTests(unittest.TestCase):
    def build(self, records, today=TODAY):
        return ft.build_national(records, ALLOWLIST, today)

    def test_energinet_tariffs_are_40000_plus_41000_per_year(self):
        out = self.build(national_records())
        got = [(str(s["validFrom"]), str(s["validTo"]), s["rate"]) for s in out["energinetTariffs"]]
        self.assertEqual(got, [("2026-01-01", "2027-01-01", 0.115), ("2027-01-01", "2028-01-01", 0.105)])

    def test_elafgift_reads_the_p1d_row_with_charge_owner_null(self):
        records = national_records()
        ea = [r for r in records if r["ChargeTypeCode"] == "EA-001"][0]
        self.assertIsNone(ea["ChargeOwner"])
        self.assertEqual(ea["ResolutionDuration"], "P1D")
        out = self.build(records)
        self.assertEqual([(str(s["validFrom"]), str(s["validTo"]), s["rate"]) for s in out["electricityTax"]],
                         [("2026-01-01", "2028-01-01", 0.008)])

    def test_other_energinet_codes_are_rejected(self):
        out = self.build(rejected_national_records())
        self.assertEqual(out, {"energinetTariffs": [], "electricityTax": []})
        # Mixed with the real rows, nothing changes (EA-003's -0.008 never cancels EA-001).
        self.assertEqual(self.build(national_records() + rejected_national_records()), self.build(national_records()))
        # And none of them become a grid company.
        self.assertEqual(ft.build_schedules(rejected_national_records(), ALLOWLIST, TODAY), {})

    def test_hourly_rows_are_not_flat_rates(self):
        self.assertEqual(self.build([row(ENERGINET, "EA-001", "2026-01-01", "2028-01-01", [0.008] * 24)]),
                         {"energinetTariffs": [], "electricityTax": []})

    def test_one_tariff_missing_means_no_energinet_tariff(self):
        out = self.build([r for r in national_records() if r["ChargeTypeCode"] != "41000"])
        self.assertEqual(out["energinetTariffs"], [])
        self.assertEqual(len(out["electricityTax"]), 1)

    def test_ended_periods_are_dropped(self):
        out = self.build(national_records() + [row(ENERGINET, "EA-001", "2025-01-01", "2026-01-01", 0.72)],
                         today=dt.date(2027, 1, 1))
        self.assertEqual([s["rate"] for s in out["energinetTariffs"]], [0.105])
        self.assertEqual([s["rate"] for s in out["electricityTax"]], [0.008])

    def test_two_different_rows_for_one_period_abort(self):
        with self.assertRaises(ft.ValidationError):
            self.build(national_records() + [row(ENERGINET, "EA-001", "2026-01-01", "2028-01-01", 0.009)])


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.output = Path(self.dir.name) / "tariffs" / "latest.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_output_matches_tariff_snapshot(self):
        records = complete_records() + [row(TREFOR, "C", "2027-01-01", "2027-04-01", [0.2] * 3 + [0.07] * 3 + [0.2] * 18)]
        self.assertEqual(run(records, self.output), 0)
        doc = json.loads(self.output.read_text())
        self.assertEqual(list(doc), ["schemaVersion", "source", "fetchedAt", "schedulesByGLN", "energinetTariffs",
                                     "electricityTax"])
        self.assertNotIn(ENERGINET, doc["schedulesByGLN"])
        self.assertEqual(doc["energinetTariffs"], [
            {"validFrom": "2026-01-01", "validTo": "2027-01-01", "rateExclVAT": 0.115},
            {"validFrom": "2027-01-01", "validTo": "2028-01-01", "rateExclVAT": 0.105}])
        self.assertEqual(doc["electricityTax"], [{"validFrom": "2026-01-01", "validTo": "2028-01-01",
                                                  "rateExclVAT": 0.008}])
        self.assertEqual(doc["schemaVersion"], 1)
        self.assertEqual(doc["source"], "Kilde: Energinet (www.energidataservice.dk)")
        dt.datetime.strptime(doc["fetchedAt"], "%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(set(doc["schedulesByGLN"]), {c["gln"] for c in ALLOWLIST["gridCompanies"]})
        for gln, schedules in doc["schedulesByGLN"].items():
            for s in schedules:
                self.assertLessEqual(set(s), {"validFrom", "validTo", "dayType", "hourlyExclVAT"})
                self.assertNotIn("dayType", s)  # all days, as the app encodes it
                dt.date.fromisoformat(s["validFrom"])
                self.assertEqual(len(s["hourlyExclVAT"]), 24)
        trefor = doc["schedulesByGLN"][TREFOR]
        self.assertEqual([s["validFrom"] for s in trefor], ["2026-10-01", "2027-01-01"])
        self.assertEqual(trefor[1]["validTo"], "2027-04-01")

    def test_open_ended_schedule_has_no_valid_to(self):
        records = [r for r in complete_records() if r["GLN_Number"] != TREFOR]
        records.append(row(TREFOR, "C", "2026-10-01", None, 0.1))
        self.assertEqual(run(records, self.output), 0)
        self.assertNotIn("validTo", json.loads(self.output.read_text())["schedulesByGLN"][TREFOR][0])

    def test_missing_company_aborts_without_overwriting(self):
        self.output.parent.mkdir(parents=True)
        self.output.write_text("good data\n")
        records = [r for r in complete_records() if r["GLN_Number"] != LAESO]
        self.assertEqual(run(records, self.output), 1)
        self.assertEqual(self.output.read_text(), "good data\n")

    def test_company_without_a_rate_today_aborts(self):
        records = [r for r in complete_records() if r["GLN_Number"] != LAESO]
        records.append(row(LAESO, "43100", "2027-01-01", None, 0.3336))  # only the future
        self.assertEqual(run(records, self.output), 1)
        self.assertFalse(self.output.exists())

    def test_implausible_value_aborts_without_overwriting(self):
        self.output.parent.mkdir(parents=True)
        self.output.write_text("good data\n")
        records = complete_records() + [row(TREFOR, "C", "2027-01-01", None, 50.0)]
        self.assertEqual(run(records, self.output), 1)
        self.assertEqual(self.output.read_text(), "good data\n")

    def test_missing_elafgift_or_energinet_tariff_aborts_without_overwriting(self):
        self.output.parent.mkdir(parents=True)
        self.output.write_text("good data\n")
        for code in ("EA-001", "40000", "41000"):
            with self.subTest(code=code):
                records = [r for r in complete_records() if r["ChargeTypeCode"] != code]
                self.assertEqual(run(records, self.output), 1)
                self.assertEqual(self.output.read_text(), "good data\n")

    def test_a_change_in_only_the_national_charges_is_published(self):
        self.assertEqual(run(complete_records(), self.output), 0)
        doc = json.loads(self.output.read_text())
        doc["fetchedAt"] = "2000-01-01T00:00:00Z"
        self.output.write_text(json.dumps(doc))
        # 2028: elafgift snaps back; the grid companies' rows are the same as before.
        records = complete_records() + [row(ENERGINET, "EA-001", "2028-01-01", None, 0.72)]
        self.assertEqual(run(records, self.output), 0)
        doc = json.loads(self.output.read_text())
        self.assertNotEqual(doc["fetchedAt"], "2000-01-01T00:00:00Z")
        self.assertEqual(doc["electricityTax"][-1], {"validFrom": "2028-01-01", "rateExclVAT": 0.72})

    def test_write_if_changed_compares_the_national_charges(self):
        base = ft.snapshot({}, "2026-12-07T08:35:00Z", {"energinetTariffs": [], "electricityTax": []})
        self.assertTrue(ft.write_if_changed(self.output, base))
        self.assertFalse(ft.write_if_changed(self.output, dict(base, fetchedAt="2026-12-08T08:35:00Z")))
        for key in ("energinetTariffs", "electricityTax"):
            changed = dict(base, **{key: [{"validFrom": "2027-01-01", "rateExclVAT": 0.1}]})
            self.assertTrue(ft.write_if_changed(self.output, changed), key)
        # An old file without the keys is rewritten once they exist.
        legacy = {k: v for k, v in base.items() if k not in ("energinetTariffs", "electricityTax")}
        self.output.write_text(json.dumps(legacy))
        self.assertTrue(ft.write_if_changed(self.output, base))

    def test_unchanged_tariffs_leave_the_file_alone(self):
        self.assertEqual(run(complete_records(), self.output), 0)
        first = self.output.read_text()
        doc = json.loads(first)
        doc["fetchedAt"] = "2000-01-01T00:00:00Z"  # make any rewrite visible
        self.output.write_text(json.dumps(doc))
        self.assertEqual(run(complete_records(), self.output), 0)
        self.assertEqual(json.loads(self.output.read_text())["fetchedAt"], "2000-01-01T00:00:00Z")
        self.assertEqual(run(complete_records(rate=0.25), self.output), 0)
        self.assertNotEqual(json.loads(self.output.read_text())["fetchedAt"], "2000-01-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
