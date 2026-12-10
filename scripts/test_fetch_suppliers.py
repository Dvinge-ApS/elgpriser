"""Tests for fetch_suppliers.py. No network: scripts/fixtures/elpris-dk-2026-12-08/ holds real elpris.dk records
(static.json and products_<area>.json for N1's 131 and 344 and Radius's 791, trimmed to a few products), and small
periods are built here in elpris.dk's shape.

    python3 -m unittest discover -s scripts -v
"""

import contextlib
import datetime as dt
import io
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


FILLERS = [f"Elhandel {name}" for name in ("Alfa", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta", "Theta", "Iota",
                                           "Kappa", "Lambda", "My", "Ny", "Xi", "Omikron")]


class CarryForwardTests(unittest.TestCase):
    """The 1 Jan 2027 cliff (elpris#165): 54 products end 31 Dec 2026 on elpris.dk, which only lists the current
    period. Andel Energi FlexEnergi stays in products[] with its ended period, OK moves to productsWithNoPrice[], and
    EWII Basis El ends 1 Jan 2027 (last day) in DK2 but runs to 31 May 2028 in DK1."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.map = self.tmp / "map.json"
        self.map.write_text(json.dumps({"schemaVersion": 1, "gridAreas": FIXTURE_MAP}))
        self.output = self.tmp / "suppliers" / "latest.json"
        self.inputs = 0
        # Published on 20 Dec 2026 from the December listing: the previous file for every run below.
        self.assertEqual(self.run_main(self.listing(), dt.date(2026, 12, 20)), 0)
        self.december = self.output.read_text(encoding="utf-8")

    def listing(self, andel=True, ok=True, ok_without_price=False, andel_2027=False, ok_new_id=False, fillers=FILLERS):
        """products_<area>.json for 131, 344 (N1) and 791 (Radius)."""
        ended = [matrix_row(0, 24, 5.0)]
        fillers = [product(str(9000 + i), "Spot", [period([matrix_row(0, 24, 3.0)], "2025-01-01", "2099-12-31")],
                           supplier_id=9000 + i, supplier=name) for i, name in enumerate(fillers)]
        andel_periods = [period(ended, "2026-01-01", "2026-12-31")]
        if andel_2027:
            andel_periods.append(period([matrix_row(0, 24, 6.0)], "2027-01-01", "2027-12-31", lastUpdate="2026-12-30"))
        ok_product = product("601", "OK Lavt Forbrug",
                             [period(ended, "2026-01-01", "2026-12-31", subscription=19.2)], 200, "OK")
        if ok_new_id:  # the 2027 price comes as a new product under the same name
            ok_product = product("602", "OK Lavt Forbrug",
                                 [period(ended, "2027-01-01", "2027-12-31", subscription=19.2)], 200, "OK")
        common = list(fillers)
        if andel:
            common.append(product("501", "FlexEnergi", andel_periods, 100, "AndelEnergi"))
        if ok and not ok_without_price:
            common.append(ok_product)
        dk1 = product("701", "Basis El", [period([matrix_row(0, 24, 13.2)], "2026-01-01", "2028-05-31")])
        dk2 = product("701", "Basis El", [period([matrix_row(0, 24, 13.2)], "2026-01-01", "2027-01-01")])
        data = self.tmp / f"in{self.inputs}"
        self.inputs += 1
        data.mkdir()
        shutil.copy(FIXTURES / "static.json", data / "static.json")
        for area, ewii in (("131", dk1), ("344", dk1), ("791", dk2)):
            doc = {"distributionAreaGridArea": area, "products": common + [ewii],
                   "productsWithNoPrice": [ok_product] if ok_without_price else []}
            (data / f"products_{area}.json").write_text(json.dumps(doc))
        return data

    def run_main(self, input_dir, today, *extra):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = fs.main(["--input-dir", str(input_dir), "--output", str(self.output), "--grid-area-map",
                            str(self.map), "--today", today.isoformat(), "--min-suppliers", "3", "--min-products", "5",
                            *extra])
        self.stderr = err.getvalue()
        return code

    def published(self):
        return json.loads(self.output.read_text(encoding="utf-8"))

    def test_new_years_day_carries_ended_products_forward_unchanged(self):
        january = self.listing(ok_without_price=True)
        self.assertEqual(self.run_main(january, dt.date(2027, 1, 1)), 0)
        doc = self.published()
        [andel] = find(doc, "Andel Energi", "FlexEnergi")
        [ok] = find(doc, "OK", "OK Lavt Forbrug")
        for p in (andel, ok):
            self.assertEqual([s["validTo"] for s in p["schedules"]], ["2027-01-01"])
            self.assertEqual(p["lastUpdate"], "2026-08-18")
            self.assertTrue(p["allGridCompanies"])
        self.assertEqual(andel["schedules"][0]["hourlyExclVAT"], [0.05] * 24)
        self.assertEqual(ok["schedules"][0]["subscriptionExclVAT"], 19.2)
        self.assertIn("Carried forward from the previous file (2", self.stderr)
        self.assertIn("Andel Energi / FlexEnergi; OK / OK Lavt Forbrug", self.stderr)
        self.assertEqual(doc["suppliers"], json.loads(self.december)["suppliers"])  # nothing to publish
        self.assertEqual(doc["schemaVersion"], 1)

    def test_carries_forward_per_grid_company(self):
        """2 Jan 2027: EWII Basis El's DK2 version has ended, its DK1 version is fresh. Only DK2 is carried."""
        self.assertEqual(self.run_main(self.listing(), dt.date(2027, 1, 2)), 0)
        versions = {tuple(p["gridCompanyGLNs"]): p for p in find(self.published(), "EWII", "Basis El")}
        self.assertEqual(set(versions), {(N1,), (RADIUS,)})
        self.assertEqual(versions[(RADIUS,)]["schedules"][0]["validTo"], "2027-01-02")
        self.assertEqual(versions[(N1,)]["schedules"][0]["validTo"], "2028-06-01")
        self.assertIn("EWII / Basis El", self.stderr)

    def test_retired_thirty_days_after_validto(self):
        january = self.listing(ok=False)
        self.assertEqual(self.run_main(january, dt.date(2027, 1, 30)), 0)  # day 29 after validTo 2027-01-01
        self.assertEqual(len(find(self.published(), "OK", "OK Lavt Forbrug")), 1)
        self.assertEqual(self.run_main(january, dt.date(2027, 1, 31)), 0)  # day 30: retired
        doc = self.published()
        self.assertEqual(find(doc, "OK", "OK Lavt Forbrug"), [])
        self.assertEqual(find(doc, "Andel Energi", "FlexEnergi"), [])
        self.assertEqual(len(find(doc, "EWII", "Basis El")), 2)  # DK2 ended 2027-01-02: carried until 1 Feb
        self.assertNotIn("Andel Energi", self.stderr)
        self.assertEqual(self.run_main(january, dt.date(2027, 2, 1)), 0)
        self.assertEqual(len(find(self.published(), "EWII", "Basis El")), 1)

    def test_a_fresh_price_replaces_the_carried_one(self):
        january = self.listing(andel_2027=True, ok_new_id=True)
        self.assertEqual(self.run_main(january, dt.date(2027, 1, 1)), 0)
        doc = self.published()
        [andel] = find(doc, "Andel Energi", "FlexEnergi")
        self.assertEqual(andel["schedules"], [{"validFrom": "2027-01-01", "validTo": "2028-01-01",
                                               "hourlyExclVAT": [0.06] * 24, "subscriptionExclVAT": 0.0}])
        self.assertEqual(andel["lastUpdate"], "2026-12-30")
        [ok] = find(doc, "OK", "OK Lavt Forbrug")  # a new id under the same name: the old one is not kept beside it
        self.assertEqual(ok["id"], "602")
        self.assertNotIn("Carried forward", self.stderr)

    def test_open_ended_products_that_vanish_are_not_carried_and_a_big_drop_is_not_published(self):
        """Three of 18 suppliers (open-ended, so no grace) gone at once: more than 15 %."""
        self.assertEqual(self.run_main(self.listing(fillers=FILLERS[3:]), dt.date(2026, 12, 21)), 1)
        self.assertIn("15 suppliers, 18 in the previous file", self.stderr)
        self.assertEqual(self.output.read_text(encoding="utf-8"), self.december)
        self.assertEqual(self.run_main(self.listing(fillers=FILLERS[2:]), dt.date(2026, 12, 21)), 0)  # 2 of 18
        self.assertEqual(len(self.published()["suppliers"]), 16)

    def test_a_big_product_drop_is_not_published(self):
        doc = json.loads(self.december)
        previous = json.loads(self.december)
        for supplier in previous["suppliers"]:  # the same suppliers, twice the products
            supplier["products"] *= 2
        with self.assertRaisesRegex(fs.ValidationError, r"19 products, 38 in the previous file"):
            fs.validate(doc, set(FIXTURE_MAP.values()), dt.date(2026, 12, 21), 3, 5, previous)
        fs.validate(doc, set(FIXTURE_MAP.values()), dt.date(2026, 12, 21), 3, 5, json.loads(self.december))

    def test_previous_flag(self):
        other = self.tmp / "previous.json"
        other.write_text(self.december)
        self.output.unlink()
        self.assertEqual(self.run_main(self.listing(ok=False), dt.date(2027, 1, 1), "--previous", str(other)), 0)
        self.assertEqual(len(find(self.published(), "OK", "OK Lavt Forbrug")), 1)
        self.output.write_text("good\n")
        self.assertEqual(self.run_main(self.listing(), dt.date(2027, 1, 1), "--previous", str(self.tmp / "nope")), 1)
        self.assertEqual(self.output.read_text(), "good\n")


if __name__ == "__main__":
    unittest.main()
