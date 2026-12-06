"""Tests for fetch_prices.py. No network: a recorded DayAheadPrices response (fixtures/) and rows built here in the
API's real shape.

    python3 -m unittest discover -s scripts -v
"""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_prices as fp  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "dayaheadprices-2026-12-06.json"
TODAY = dt.date(2026, 12, 6)  # the fixture: 2026-12-06 and 12-07, 96 quarters each for DK1 and DK2
SPRING = dt.date(2026, 3, 29)  # 23 hours
AUTUMN = dt.date(2026, 10, 25)  # 25 hours


def record(time_utc: str, area: str, dkk=1000.0):
    start = dt.datetime.strptime(time_utc, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    time_dk = start.astimezone(fp.DANISH_TIME).strftime("%Y-%m-%dT%H:%M:%S")
    return {"TimeUTC": time_utc, "TimeDK": time_dk, "PriceArea": area,
            "DayAheadPriceEUR": None if dkk is None else round(dkk / 7.46, 6), "DayAheadPriceDKK": dkk}


def day_records(day: dt.date, dkk=1000.0):
    return [record(t, area, dkk) for t in fp.quarter_starts(day) for area in fp.AREAS]


def response(records):
    return json.dumps({"total": len(records), "filters": '{"PriceArea":["DK1","DK2"]}', "sort": "TimeUTC asc",
                       "limit": 0, "dataset": "DayAheadPrices", "records": records}).encode()


class NoNetwork:
    """A fetcher that records calls and returns a canned body (or fails the test when none is given)."""

    def __init__(self, body: bytes | None = None):
        self.body, self.urls = body, []

    def __call__(self, url):
        self.urls.append(url)
        if self.body is None:
            raise AssertionError("must not call Energinet")
        return self.body


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.output = Path(self.dir.name) / "prices" / "latest.json"

    def run_main(self, body: bytes | None, today=TODAY, existing=None):
        if existing is not None:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            self.output.write_text(existing if isinstance(existing, str) else json.dumps(existing))
        fetcher = NoNetwork(body)
        rc = fp.main(["--output", str(self.output), "--today", today.isoformat()], fetcher=fetcher)
        return rc, fetcher

    def published(self):
        return json.loads(self.output.read_text())


class DanishDayTests(unittest.TestCase):
    def test_quarters_per_day_follow_dst(self):
        self.assertEqual(len(fp.quarter_starts(SPRING)), 92)
        self.assertEqual(len(fp.quarter_starts(TODAY)), 96)
        self.assertEqual(len(fp.quarter_starts(AUTUMN)), 100)

    def test_quarters_start_at_danish_midnight(self):
        self.assertEqual(fp.quarter_starts(TODAY)[0], "2026-12-05T23:00:00")  # CET
        self.assertEqual(fp.quarter_starts(TODAY)[-1], "2026-12-06T22:45:00")
        self.assertEqual(fp.quarter_starts(AUTUMN)[0], "2026-10-24T22:00:00")  # CEST
        self.assertEqual(fp.quarter_starts(AUTUMN)[-1], "2026-10-25T22:45:00")  # CET again

    def test_request_is_today_and_tomorrow_for_both_areas(self):
        url = fp.request_url(TODAY)
        self.assertTrue(url.startswith("https://api.energidataservice.dk/dataset/DayAheadPrices?"))
        query = dict(fp.urllib.parse.parse_qsl(url.split("?", 1)[1]))
        self.assertEqual(query, {"start": "2026-12-06T00:00", "end": "2026-12-08T00:00",
                                 "filter": '{"PriceArea":["DK1","DK2"]}', "sort": "TimeUTC asc", "limit": "0"})


class PublishTests(Tmp):
    def test_recorded_response_is_published_unchanged_with_the_cc_by_credit(self):
        raw = FIXTURE.read_bytes()
        rc, fetcher = self.run_main(raw)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fetcher.urls), 1)
        doc = self.published()
        self.assertEqual(doc["schemaVersion"], 1)
        self.assertEqual(doc["dataset"], "DayAheadPrices")
        self.assertEqual(doc["source"], "Kilde: Energinet (www.energidataservice.dk)")
        self.assertRegex(doc["fetchedAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        expected = sorted(json.loads(raw)["records"], key=lambda r: (r["TimeUTC"], r["PriceArea"]))
        self.assertEqual(doc["records"], expected)  # every field, every value, as the API sent it
        self.assertEqual(len(doc["records"]), 384)
        self.assertEqual(oct(self.output.stat().st_mode & 0o777), "0o644")

    def test_complete_file_means_no_request(self):
        self.run_main(FIXTURE.read_bytes())
        rc, fetcher = self.run_main(None)  # NoNetwork(None) fails the test if called
        self.assertEqual(rc, 0)
        self.assertEqual(fetcher.urls, [])

    def test_file_without_tomorrow_is_refetched(self):
        self.run_main(response(day_records(TODAY)))
        self.assertFalse(fp.already_complete(self.published(), TODAY))
        rc, fetcher = self.run_main(FIXTURE.read_bytes())
        self.assertEqual((rc, len(fetcher.urls)), (0, 1))
        self.assertEqual(len(self.published()["records"]), 384)

    def test_after_midnight_yesterdays_file_is_refetched_and_rolls_over(self):
        self.run_main(FIXTURE.read_bytes())
        next_day = TODAY + dt.timedelta(days=1)
        rc, fetcher = self.run_main(response(day_records(next_day)), today=next_day)
        self.assertEqual((rc, len(fetcher.urls)), (0, 1))
        self.assertIn("start=2026-12-07T00%3A00", fetcher.urls[0])
        records = self.published()["records"]
        self.assertEqual(len(records), 192)
        self.assertEqual(records[0]["TimeDK"], "2026-12-07T00:00:00")

    def test_incomplete_tomorrow_is_left_out(self):
        tomorrow = day_records(TODAY + dt.timedelta(days=1))[:-1]
        rc, _ = self.run_main(response(day_records(TODAY) + tomorrow))
        self.assertEqual(rc, 0)
        records = self.published()["records"]
        self.assertEqual(len(records), 192)
        self.assertTrue(all(r["TimeDK"].startswith("2026-12-06") for r in records))

    def test_rows_outside_today_and_tomorrow_are_ignored(self):
        extra = day_records(TODAY + dt.timedelta(days=2), dkk=None)  # even broken ones
        rc, _ = self.run_main(response(day_records(TODAY) + extra))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.published()["records"]), 192)

    def test_negative_prices_are_published(self):
        rc, _ = self.run_main(response(day_records(TODAY, dkk=-372.5)))
        self.assertEqual(rc, 0)
        self.assertEqual(self.published()["records"][0]["DayAheadPriceDKK"], -372.5)

    def test_records_are_sorted_by_time_then_area(self):
        shuffled = list(reversed(day_records(TODAY)))
        self.run_main(response(shuffled))
        keys = [(r["TimeUTC"], r["PriceArea"]) for r in self.published()["records"]]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(keys[:2], [("2026-12-05T23:00:00", "DK1"), ("2026-12-05T23:00:00", "DK2")])

    def test_unchanged_prices_leave_the_file_alone(self):
        self.run_main(response(day_records(TODAY)))
        before = self.output.read_bytes()
        doc = json.loads(before)
        doc["fetchedAt"] = "2000-01-01T00:00:00Z"
        self.output.write_text(json.dumps(doc))
        marked = self.output.read_bytes()
        rc, _ = self.run_main(response(day_records(TODAY)))
        self.assertEqual(rc, 0)
        self.assertEqual(self.output.read_bytes(), marked)

    def test_changed_price_rewrites_the_file(self):
        self.run_main(response(day_records(TODAY)))
        changed = day_records(TODAY)
        changed[5]["DayAheadPriceDKK"] = 1234.5
        self.run_main(response(changed))
        self.assertEqual(self.published()["records"][5]["DayAheadPriceDKK"], 1234.5)


class DSTTests(Tmp):
    def check_day(self, day, quarters):
        rc, _ = self.run_main(response(day_records(day) + day_records(day + dt.timedelta(days=1))), today=day)
        self.assertEqual(rc, 0)
        records = self.published()["records"]
        on_day = [r for r in records if r["TimeDK"].startswith(day.isoformat())]
        self.assertEqual(len(on_day), quarters * 2)
        self.assertTrue(fp.already_complete(self.published(), day))

    def test_spring_day_has_92_quarters(self):
        self.check_day(SPRING, 92)

    def test_normal_day_has_96_quarters(self):
        self.check_day(TODAY, 96)

    def test_autumn_day_has_100_quarters(self):
        # 02:00–02:45 Danish time happens twice; TimeUTC tells them apart.
        self.check_day(AUTUMN, 100)

    def test_autumn_day_with_96_quarters_is_incomplete(self):
        first_96 = set(fp.quarter_starts(AUTUMN)[:96])  # as if the day had 24 hours
        records = [r for r in day_records(AUTUMN) if r["TimeUTC"] in first_96]
        self.assertEqual(len(records), 96 * 2)
        rc, _ = self.run_main(response(records), today=AUTUMN)
        self.assertEqual(rc, 1)


class RejectTests(Tmp):
    """Bad data never replaces the published file."""

    def setUp(self):
        super().setUp()
        self.run_main(response(day_records(TODAY)))
        self.good = self.output.read_bytes()

    def assert_rejected(self, body: bytes):
        rc, _ = self.run_main(body)
        self.assertEqual(rc, 1)
        self.assertEqual(self.output.read_bytes(), self.good)

    def test_empty_records(self):
        self.assert_rejected(response([]))

    def test_corrupt_json(self):
        self.assert_rejected(b'{"records": [')

    def test_not_an_object(self):
        self.assert_rejected(b"[]")

    def test_records_missing(self):
        self.assert_rejected(b'{"total": 0}')

    def test_html_error_page(self):
        self.assert_rejected(b"<html><body>502 Bad Gateway</body></html>")

    def test_today_missing_a_quarter_in_one_area(self):
        records = day_records(TODAY)
        del records[-1]
        self.assert_rejected(response(records))

    def test_only_one_area(self):
        self.assert_rejected(response([r for r in day_records(TODAY) if r["PriceArea"] == "DK1"]))

    def test_price_above_bound(self):
        records = day_records(TODAY)
        records[10]["DayAheadPriceDKK"] = 100_001
        self.assert_rejected(response(records))

    def test_price_below_bound(self):
        records = day_records(TODAY)
        records[10]["DayAheadPriceDKK"] = -10_001
        self.assert_rejected(response(records))

    def test_null_price(self):
        records = day_records(TODAY)
        records[10]["DayAheadPriceDKK"] = None
        self.assert_rejected(response(records))

    def test_price_as_string(self):
        records = day_records(TODAY)
        records[10]["DayAheadPriceDKK"] = "1000"
        self.assert_rejected(response(records))

    def test_non_finite_price(self):
        records = day_records(TODAY)
        records[10]["DayAheadPriceDKK"] = float("nan")
        self.assert_rejected(response(records))  # json.dumps writes NaN; json.loads reads it back

    def test_unknown_area_in_window(self):
        records = day_records(TODAY)
        records[10]["PriceArea"] = "SE4"
        self.assert_rejected(response(records))

    def test_duplicate_quarter(self):
        records = day_records(TODAY)
        self.assert_rejected(response(records + [dict(records[0], DayAheadPriceDKK=1.0)]))

    def test_broken_time_dk(self):
        records = day_records(TODAY)
        records[10]["TimeDK"] = None
        self.assert_rejected(response(records))

    def test_request_failure(self):
        def failing(url):
            raise RuntimeError("DayAheadPrices request failed: HTTP Error 429")
        rc = fp.main(["--output", str(self.output), "--today", TODAY.isoformat()], fetcher=failing)
        self.assertEqual(rc, 1)
        self.assertEqual(self.output.read_bytes(), self.good)

    def test_broken_existing_file_is_replaced_by_good_data(self):
        rc, fetcher = self.run_main(response(day_records(TODAY)), existing="{not json")
        self.assertEqual((rc, len(fetcher.urls)), (0, 1))
        self.assertEqual(len(self.published()["records"]), 192)


if __name__ == "__main__":
    unittest.main()
