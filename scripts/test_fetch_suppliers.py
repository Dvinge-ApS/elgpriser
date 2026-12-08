"""Tests for fetch_suppliers.py. No network: scripts/fixtures/elpris-dk-2026-12-08/ holds real elpris.dk records
(static.json and products_<area>.json for N1's 131 and 344 and Radius's 791, trimmed to a few products), and small
periods are built here in elpris.dk's shape.

    python3 -m unittest discover -s scripts -v
"""

import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_suppliers as fs  # noqa: E402

TODAY = dt.date(2026, 12, 8)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "elpris-dk-2026-12-08"
RADIUS, N1 = "5790000705689", "5790001089030"
FIXTURE_MAP = {"131": N1, "344": N1, "791": RADIUS}


def matrix_row(hours_from, hours_to, amount, volume_from=0, days=()):
    row = {"hoursFrom": hours_from, "hoursTo": hours_to, "volumeFrom": volume_from, "volumeTo": 999999,
           "amount": amount}
    row.update({d: d in days for d in fs.DAYS})
    return row


def period(matrix, valid_from="2026-07-01", valid_to="2026-12-31", subscription=0.0, other_days=(), **flags):
    p = {"subscription": subscription, "containsNetworkTariff": False, "additionalNordPoolSpot": True,
         "validFrom": valid_from, "validTo": valid_to, "lastUpdate": "2026-08-18", "matrix": matrix,
         "otherDays": list(other_days)}
    p.update(flags)
    return p


def product(pid, name, periods, supplier_id=4117, supplier="EWII Energi", private=True, kind="Variabel"):
    return {"id": pid, "name": name, "supplier": {"id": supplier_id, "name": supplier},
            "productType": {"name": kind}, "private1": private, "productPrices": periods}


def fixture_doc(today=TODAY):
    sources = fs.load_sources(FIXTURES, FIXTURE_MAP)
    return fs.document(fs.build_suppliers(fs.entries_by_gln(sources, FIXTURE_MAP, today), set(FIXTURE_MAP.values())),
                       "2026-12-08T06:15:00Z")


def find(doc, supplier, name):
    hits = [p for s in doc["suppliers"] if s["name"] == supplier for p in s["products"] if p["name"] == name]
    return hits


class GridAreaMapTests(unittest.TestCase):
    def test_maps_34_areas_onto_the_32_allowlisted_grid_companies(self):
        areas = fs.load_grid_area_map()
        allowlist = json.loads((fs.ROOT / "scripts" / "dso-allowlist.json").read_text(encoding="utf-8"))
        self.assertEqual(len(areas), 34)
        self.assertEqual(set(areas.values()), {c["gln"] for c in allowlist["gridCompanies"]})
        self.assertEqual({a for a, g in areas.items() if g == N1}, {"131", "344"})
        self.assertEqual({a for a, g in areas.items() if g == "5790000681327"}, {"348", "385"})
        self.assertEqual(areas["791"], RADIUS)
        self.assertEqual(areas["014"], "5790001095239")  # Aars-Hornum -> Kimbrer Elnet
        self.assertEqual(areas["331"], "5790000681358")  # Thy-Mors -> Netselskabet Elværk


class PeriodTests(unittest.TestCase):
    def test_flat_amount_is_ore_excl_vat_converted_to_kr(self):
        [s] = fs.period_schedules(period([matrix_row(0, 24, 13.2)]))
        self.assertEqual(s["hourly"], [0.132] * 24)
        self.assertIsNone(s["dayType"])
        self.assertEqual(s["subscription"], 0.0)

    def test_hour_varying_matrix(self):
        rows = [matrix_row(0, 17, 8.8), matrix_row(17, 21, 40.0), matrix_row(21, 24, 8.8)]
        [s] = fs.period_schedules(period(rows))
        self.assertEqual(s["hourly"], [0.088] * 17 + [0.4] * 4 + [0.088] * 3)

    def test_household_tier_is_volume_from_zero(self):
        rows = [matrix_row(0, 24, 7.0, volume_from=14999), matrix_row(0, 24, 0.0)]
        [s] = fs.period_schedules(period(rows))
        self.assertEqual(s["hourly"], [0.0] * 24)

    def test_valid_to_is_the_last_day_and_becomes_exclusive(self):
        [s] = fs.period_schedules(period([matrix_row(0, 24, 5)], valid_to="2026-12-31"))
        self.assertEqual(s["validTo"], dt.date(2027, 1, 1))
        [open_ended] = fs.period_schedules(period([matrix_row(0, 24, 5)], valid_to="2999-12-31"))
        self.assertIsNone(open_ended["validTo"])

    def test_rejects_outliers_gaps_and_bad_dates(self):
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 227.59)])), [])  # NRGi Time, 2026-12-07
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, -1.0)])), [])
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, float("nan"))])), [])
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 20, 5.0)])), [])  # hours 20-23 missing
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 5.0), matrix_row(12, 13, 6.0)])), [])
        self.assertEqual(fs.period_schedules(period([])), [])
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 5.0)], valid_from="2027-01-01",
                                                    valid_to="2026-12-31")), [])
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 5.0)], containsNetworkTariff=True)), [])
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 5.0)], additionalNordPoolSpot=False)), [])

    def test_one_krone_is_the_limit(self):
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 100.0)]))[0]["hourly"], [1.0] * 24)
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 100.01)])), [])

    def test_subscription_is_rounded_and_clamped(self):
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 5)], subscription=23.199))[0]["subscription"],
                         23.2)
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 5)], subscription=-3))[0]["subscription"], 0.0)
        self.assertEqual(fs.period_schedules(period([matrix_row(0, 24, 5)], subscription=5000))[0]["subscription"],
                         1000.0)

    def test_other_days_replace_an_empty_matrix(self):
        """Modstrøm NemEL and EGO: matrix [] and one otherDays entry for days 1-7 (all weekday flags true)."""
        every_day = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        p = period([], other_days=[{"days": [1, 2, 3, 4, 5, 6, 7], "matrix": [matrix_row(0, 24, 4.0, days=every_day)]}])
        [s] = fs.period_schedules(p)
        self.assertEqual(s["hourly"], [0.04] * 24)
        self.assertIsNone(s["dayType"])

    def test_weekday_and_weekend_flags(self):
        weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday")
        rows = [matrix_row(0, 24, 10.0, days=weekdays), matrix_row(0, 24, 2.0, days=("saturday", "sunday"))]
        weekday, weekend = fs.period_schedules(period(rows))
        self.assertEqual((weekday["dayType"], weekday["hourly"][0]), ("weekday", 0.1))
        self.assertEqual((weekend["dayType"], weekend["hourly"][0]), ("weekend", 0.02))

    def test_a_week_the_app_cannot_express_is_dropped(self):
        rows = [matrix_row(0, 24, 10.0, days=("monday",)), matrix_row(0, 24, 2.0, days=fs.DAYS[1:])]
        self.assertEqual(fs.period_schedules(period(rows)), [])


class ProductTests(unittest.TestCase):
    def test_expired_periods_are_dropped_and_identical_ones_collapse(self):
        p = product("1", "Basis El ", [period([matrix_row(0, 24, 9.0)], "2025-01-01", "2025-12-31"),
                                       period([matrix_row(0, 24, 13.2)]), period([matrix_row(0, 24, 13.2)])])
        entry = fs.product_entry(p, TODAY)
        self.assertEqual(entry["name"], "Basis El")
        self.assertEqual([s["hourly"][0] for s in entry["schedules"]], [0.132])

    def test_two_prices_for_one_period_make_the_product_ambiguous(self):
        """AltidEnergi 'Strøm til indkøbspris': 20 periods with the same dates, one subscription per step."""
        p = product("1", "Strøm til indkøbspris", [period([matrix_row(0, 24, 0.0)], subscription=14.4),
                                                    period([matrix_row(0, 24, 0.0)], subscription=30.4)])
        self.assertIsNone(fs.product_entry(p, TODAY))

    def test_only_household_variable_products(self):
        self.assertTrue(fs.is_household_spot(product("1", "a", [])))
        self.assertFalse(fs.is_household_spot(product("1", "a", [], private=False)))
        self.assertFalse(fs.is_household_spot(product("1", "a", [], kind="Fast")))


class SupplierNameTests(unittest.TestCase):
    def test_curated_names(self):
        for raw, clean in [("NorlysEnergiA/S", "Norlys"), ("AndelEnergi", "Andel Energi"), ("EWII Energi", "EWII"),
                           ("ModstrømDanmarkA/S", "Modstrøm"), ("VindstødA/S", "Vindstød"),
                           ("NRGi Elhandel A/S - 7011 4500", "NRGi"), ("Energi Fyn Handel A/S", "Energi Fyn"),
                           ("GEVElhandelA/S", "GEV"), ("BornholmsEnergiA/S", "Bornholms Energi")]:
            self.assertEqual(fs.clean_supplier_name(raw), clean)

    def test_fallback_strips_legal_suffix_and_phone_and_splits_camel_case(self):
        for raw, clean in [("KärnfullEnergiApS", "Kärnfull Energi"), ("DCCEnergiA/S", "DCC Energi"),
                           ("SKEnergiA/S", "SK Energi"), ("ØrstedErhverv", "Ørsted Erhverv"), ("ENLY", "ENLY"),
                           ("Energy Nordic ", "Energy Nordic"), ("Ø/strøm", "Ø/strøm"),
                           ("Ny Strøm A/S - 70 11 22 33", "Ny Strøm"), ("Lokal Energi ApS", "Lokal Energi"),
                           ("Aal El-net a.m.b.a", "Aal El-net")]:
            self.assertEqual(fs.clean_supplier_name(raw), clean)


class FixtureTests(unittest.TestCase):
    """The recorded elpris.dk files, end to end (minus the request)."""

    @classmethod
    def setUpClass(cls):
        cls.doc = fixture_doc()

    def test_ewii_basis_el_and_plus_el(self):
        basis, plus = find(self.doc, "EWII", "Basis El"), find(self.doc, "EWII", "Plus El")
        self.assertEqual((len(basis), len(plus)), (2, 2))  # DK1 (N1) and DK2 (Radius) versions
        self.assertEqual({tuple(s["hourlyExclVAT"]) for p in basis for s in p["schedules"]}, {(0.132,) * 24})
        self.assertEqual({s["subscriptionExclVAT"] for p in basis for s in p["schedules"]}, {0.0})
        self.assertEqual({tuple(s["hourlyExclVAT"]) for p in plus for s in p["schedules"]}, {(0.052,) * 24})
        self.assertEqual({s["subscriptionExclVAT"] for p in plus for s in p["schedules"]}, {23.2})
        radius = next(p for p in basis if p["gridCompanyGLNs"] == [RADIUS])
        self.assertEqual(radius["schedules"][0]["validTo"], "2027-01-02")  # elpris.dk: last day 2027-01-01

    def test_modstrom_spotel_premium_is_hour_varying(self):
        [p] = find(self.doc, "Modstrøm", "SpotEL Premium")
        rates = p["schedules"][0]["hourlyExclVAT"]
        self.assertEqual(rates[16:22], [0.088, 0.4, 0.4, 0.4, 0.4, 0.088])
        self.assertTrue(p["allGridCompanies"])
        self.assertNotIn("gridCompanyGLNs", p)

    def test_outliers_and_ambiguous_products_are_left_out(self):
        self.assertEqual(find(self.doc, "NRGi", "NRGi Time"), [])
        self.assertEqual(find(self.doc, "Altid Energi", "Strøm til indkøbspris"), [])
        for s in self.doc["suppliers"]:
            for p in s["products"]:
                for sch in p["schedules"]:
                    self.assertTrue(all(0.0 <= r <= 1.0 for r in sch["hourlyExclVAT"]))

    def test_volume_tier(self):
        [p] = find(self.doc, "Energi Fyn", "FleksibEl højt forbrug")
        self.assertEqual(p["schedules"][0]["hourlyExclVAT"], [0.0] * 24)
        self.assertEqual(p["schedules"][0]["subscriptionExclVAT"], 47.2)

    def test_energi_fyn_spotel_listed_once_newest_kept(self):
        """elpris.dk lists SpotEl four times (ids 564 and 5119 from 2020/21 at 8 øre, 655 and 656 from 2025)."""
        [p] = find(self.doc, "Energi Fyn", "SpotEl")
        self.assertEqual(p["id"], "656")
        self.assertEqual(p["schedules"][0]["validFrom"], "2025-08-01")
        self.assertEqual(p["schedules"][0]["hourlyExclVAT"], [0.112] * 24)

    def test_otherdays_product(self):
        [p] = find(self.doc, "Modstrøm", "NemEL")
        self.assertEqual(p["schedules"][0]["hourlyExclVAT"], [0.04] * 24)

    def test_no_business_or_fixed_price_products_and_clean_names(self):
        names = {s["name"] for s in self.doc["suppliers"]}
        self.assertNotIn("go'energi", names)  # its business product is in the fixture
        for s in self.doc["suppliers"]:
            self.assertNotRegex(s["name"], r"A/S|ApS|\d")
        ids = {p["id"] for s in self.doc["suppliers"] for p in s["products"]}
        self.assertNotIn("625", ids)

    def test_a_product_that_differs_between_grid_companies_is_listed_per_version(self):
        """EWII's DK2 periods end on other dates than its DK1 periods."""
        doc = fixture_doc()
        versions = find(doc, "EWII", "Plus El")
        self.assertEqual(sorted(tuple(p["gridCompanyGLNs"]) for p in versions), [(RADIUS,), (N1,)])
        self.assertTrue(all(not p["allGridCompanies"] for p in versions))
        fs.validate(doc, set(FIXTURE_MAP.values()), TODAY, min_suppliers=3, min_products=5)

    def test_schedule_json_shape(self):
        [p] = find(self.doc, "Norlys", "FlexEl")
        self.assertEqual(p["schedules"], [{"validFrom": "2025-09-01", "validTo": "2030-10-01",
                                           "hourlyExclVAT": [0.0776] * 24, "subscriptionExclVAT": 23.2}])
        self.assertEqual(p["lastUpdate"], "2026-07-01")
        self.assertEqual(self.doc["source"], "Kilde: elpris.dk (Forsyningstilsynet)")
        self.assertEqual(self.doc["schemaVersion"], 1)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.map = self.tmp / "map.json"
        self.map.write_text(json.dumps({"schemaVersion": 1, "gridAreas": FIXTURE_MAP}))
        self.output = self.tmp / "suppliers" / "latest.json"

    def run_main(self, input_dir=FIXTURES, minimum=("3", "5"), today=TODAY):
        return fs.main(["--input-dir", str(input_dir), "--output", str(self.output), "--grid-area-map", str(self.map),
                        "--today", today.isoformat(), "--min-suppliers", minimum[0], "--min-products", minimum[1]])

    def test_writes_then_ignores_a_fetched_at_only_change(self):
        self.assertEqual(self.run_main(), 0)
        first = json.loads(self.output.read_text(encoding="utf-8"))
        first["fetchedAt"] = "2000-01-01T00:00:00Z"
        self.output.write_text(json.dumps(first))
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8"))["fetchedAt"], "2000-01-01T00:00:00Z")

    def test_output_keeps_hourly_rates_on_one_line(self):
        self.assertEqual(self.run_main(), 0)
        text = self.output.read_text(encoding="utf-8")
        self.assertIn('"hourlyExclVAT": [0.132, 0.132,', text)
        json.loads(text)

    def test_never_overwrites_on_validation_failure(self):
        self.output.parent.mkdir(parents=True)
        self.output.write_text("good\n")
        self.assertEqual(self.run_main(minimum=("20", "50")), 1)  # the fixture has fewer suppliers
        self.assertEqual(self.output.read_text(), "good\n")

    def test_fails_when_a_grid_company_has_no_product_today(self):
        self.output.parent.mkdir(parents=True)
        self.output.write_text("good\n")
        self.assertEqual(self.run_main(today=dt.date(2099, 6, 1)), 1)
        self.assertEqual(self.output.read_text(), "good\n")

    def test_fails_when_a_mapped_area_is_missing_and_skips_unknown_ones(self):
        data = self.tmp / "in"
        shutil.copytree(FIXTURES, data)
        static = json.loads((data / "static.json").read_text(encoding="utf-8"))
        static["zipCodes"].append({"zipCode": 9999, "city": "Nyby", "distributionAreas": [
            {"gridArea": "999", "name": "Nyt Net", "gridCompanyName": "Nyt Net", "gridCompanyLogo": ""}]})
        (data / "static.json").write_text(json.dumps(static))
        self.assertEqual(self.run_main(input_dir=data), 0)  # 999 isn't mapped: skipped
        static["zipCodes"] = [z for z in static["zipCodes"]
                              if all(a["gridArea"] != "344" for a in z["distributionAreas"])]
        (data / "static.json").write_text(json.dumps(static))
        self.output.write_text("good\n")
        self.assertEqual(self.run_main(input_dir=data), 1)
        self.assertEqual(self.output.read_text(), "good\n")

    def test_corrupt_input_is_not_published(self):
        data = self.tmp / "in"
        shutil.copytree(FIXTURES, data)
        (data / "products_791.json").write_text("{not json")
        self.assertEqual(self.run_main(input_dir=data), 1)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
