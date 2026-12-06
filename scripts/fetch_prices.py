#!/usr/bin/env python3
"""Publish Danish day-ahead spot prices (DK1 + DK2, today + tomorrow) as a static file: prices/latest.json.

Reads Energinet's DayAheadPrices (https://www.energidataservice.dk, CC BY 4.0) in ONE request and writes the
records unchanged (`TimeUTC`, `TimeDK`, `PriceArea`, `DayAheadPriceEUR`, `DayAheadPriceDKK`), so the Elgpriser app
decodes the file with the same decoder it uses for the API (Dvinge-ApS/elpris, `PriceClient.decode`). Public users
then read GitHub Pages instead of all sharing Energinet's limit of one request per minute per IP.

- No request at all when prices/latest.json already holds every quarter of today and tomorrow for both areas.
- Never overwrites good data with bad: if today is incomplete for either area, or any row is broken or implausible,
  it exits non-zero and leaves the existing file untouched.
- Tomorrow is published only when it is complete for both areas (before ~13:00 it is simply absent).
- If only `fetchedAt` would change, the file is left alone so the Git history only records real price changes.

Days are Danish calendar days (Europe/Copenhagen): 92, 96 or 100 quarters (DST days have 23 or 25 hours).

Standard library only.

    python3 scripts/fetch_prices.py                     # fetch from Energinet if needed, update prices/latest.json
    python3 scripts/fetch_prices.py --input raw.json    # use a saved DayAheadPrices response instead
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "prices" / "latest.json"

API_URL = "https://api.energidataservice.dk/dataset/DayAheadPrices"
DATASET = "DayAheadPrices"
USER_AGENT = "ElgpriserPriceMirror/1.0 (+https://github.com/Dvinge-ApS/elgpriser)"
SCHEMA_VERSION = 1
SOURCE = "Kilde: Energinet (www.energidataservice.dk)"
AREAS = ("DK1", "DK2")
# DKK/MWh. Wider than any price seen so far (the market cap is 4,000 EUR/MWh; the floor -500 EUR/MWh), but
# catches unit mix-ups and garbage.
MIN_PRICE, MAX_PRICE = -10_000.0, 100_000.0
QUARTER = dt.timedelta(minutes=15)
DANISH_TIME = ZoneInfo("Europe/Copenhagen")
UTC = dt.timezone.utc
RECORD_FIELDS = ("TimeUTC", "TimeDK", "PriceArea", "DayAheadPriceEUR", "DayAheadPriceDKK")


class ValidationError(Exception):
    """The data must not be published."""


# --- Danish days -----------------------------------------------------------------------------------------------


def midnight_utc(day: dt.date) -> dt.datetime:
    """Danish midnight at the start of `day`, in UTC."""
    return dt.datetime.combine(day, dt.time(0), tzinfo=DANISH_TIME).astimezone(UTC)


def quarter_starts(day: dt.date) -> list[str]:
    """Every quarter of the Danish `day` as the API's `TimeUTC` strings: 92, 96 or 100 of them."""
    start, end = midnight_utc(day), midnight_utc(day + dt.timedelta(days=1))
    out = []
    t = start
    while t < end:
        out.append(t.strftime("%Y-%m-%dT%H:%M:%S"))
        t += QUARTER
    return out


def is_complete(records: list[dict], day: dt.date) -> bool:
    """True when `records` hold a price for every quarter of `day` in both areas."""
    have = {(r.get("TimeUTC"), r.get("PriceArea")) for r in records}
    return all((t, area) in have for t in quarter_starts(day) for area in AREAS)


# --- Request ---------------------------------------------------------------------------------------------------


def request_url(today: dt.date) -> str:
    """Today and tomorrow for both areas. The API filters `start`/`end` on Danish local time, minute precision."""
    query = urllib.parse.urlencode({
        "start": f"{today.isoformat()}T00:00",
        "end": f"{(today + dt.timedelta(days=2)).isoformat()}T00:00",
        "filter": json.dumps({"PriceArea": list(AREAS)}, separators=(",", ":")),
        "sort": "TimeUTC asc",
        "limit": "0",
    })
    return f"{API_URL}?{query}"


def fetch(url: str, attempts: int = 2, wait_seconds: int = 65) -> bytes:
    """GET with one retry after the API's 1-request-per-minute window on a rate limit, server error or timeout."""
    last: Exception | None = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(wait_seconds)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code != 429 and e.code < 500:
                break
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
    raise RuntimeError(f"DayAheadPrices request failed: {last}")


# --- Validation ------------------------------------------------------------------------------------------------


def check_record(record) -> dict:
    """The record with only the API's fields, or ValidationError when it must not be published."""
    if not isinstance(record, dict):
        raise ValidationError(f"not a record: {record!r}")
    where = f"{record.get('PriceArea')} {record.get('TimeUTC')}"
    if record.get("PriceArea") not in AREAS:
        raise ValidationError(f"{where}: unknown area")
    for key in ("TimeUTC", "TimeDK"):
        try:
            dt.datetime.strptime(record.get(key) or "", "%Y-%m-%dT%H:%M:%S")
        except (TypeError, ValueError):
            raise ValidationError(f"{where}: bad {key} {record.get(key)!r}") from None
    price = record.get("DayAheadPriceDKK")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price):
        raise ValidationError(f"{where}: DayAheadPriceDKK is not a number: {price!r}")
    if not MIN_PRICE <= price <= MAX_PRICE:
        raise ValidationError(f"{where}: {price} DKK/MWh is outside {MIN_PRICE:,.0f}…{MAX_PRICE:,.0f}")
    eur = record.get("DayAheadPriceEUR")
    if eur is not None and (isinstance(eur, bool) or not isinstance(eur, (int, float)) or not math.isfinite(eur)):
        raise ValidationError(f"{where}: DayAheadPriceEUR is not a number: {eur!r}")
    return {k: record.get(k) for k in RECORD_FIELDS}


def select_records(raw: list, today: dt.date) -> tuple[list[dict], bool]:
    """Validated records for today, plus tomorrow when it is complete. Returns (records, has_tomorrow).

    Raises ValidationError when today is incomplete for either area, a row is broken, or a quarter appears twice."""
    if not isinstance(raw, list):
        raise ValidationError("records is not a list")
    tomorrow = today + dt.timedelta(days=1)
    days = {t: d for d in (today, tomorrow) for t in quarter_starts(d)}
    kept: dict[tuple[str, str], dict] = {}
    for item in raw:
        if isinstance(item, dict) and item.get("TimeUTC") not in days:
            continue  # outside today + tomorrow, or not on a quarter (hourly rows are from before Oct 2025)
        record = check_record(item)
        key = (record["TimeUTC"], record["PriceArea"])
        if key in kept:
            raise ValidationError(f"{key[1]} {key[0]}: two rows for one quarter")
        kept[key] = record
    records = list(kept.values())
    if not is_complete(records, today):
        missing = {area: sum((t, area) not in kept for t in quarter_starts(today)) for area in AREAS}
        raise ValidationError(f"today ({today}) is incomplete, missing quarters: {missing}")
    has_tomorrow = is_complete(records, tomorrow)
    if not has_tomorrow:
        records = [r for r in records if days[r["TimeUTC"]] == today]
    records.sort(key=lambda r: (r["TimeUTC"], r["PriceArea"]))
    return records, has_tomorrow


# --- Output ----------------------------------------------------------------------------------------------------


def read_existing(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def already_complete(existing: dict | None, today: dt.date) -> bool:
    """The published file already has every quarter of today and tomorrow: nothing to fetch."""
    if existing is None or not isinstance(existing.get("records"), list):
        return False
    records = [r for r in existing["records"] if isinstance(r, dict)]
    return is_complete(records, today) and is_complete(records, today + dt.timedelta(days=1))


def document(records: list[dict], fetched_at: str) -> dict:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "dataset": DATASET,
        "source": SOURCE,
        "fetchedAt": fetched_at,
        "records": records,
    }


def write_if_changed(path: Path, new: dict) -> bool:
    """Writes `new` unless the file already holds the same prices (ignoring `fetchedAt`). Atomic."""
    old = read_existing(path)
    if old is not None and all(old.get(k) == new[k] for k in ("schemaVersion", "dataset", "source", "records")):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(new, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


def main(argv: list[str] | None = None, fetcher=fetch) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, help="saved DayAheadPrices response (skips the request)")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--today", type=dt.date.fromisoformat, help="Danish date to publish (tests)")
    args = parser.parse_args(argv)

    now = dt.datetime.now(UTC)
    today = args.today or now.astimezone(DANISH_TIME).date()
    if not args.input and already_complete(read_existing(args.output), today):
        print(f"{args.output} already has today ({today}) and tomorrow for DK1 and DK2: no request.")
        return 0
    try:
        raw = args.input.read_bytes() if args.input else fetcher(request_url(today))
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValidationError("response is not a JSON object")
        records, has_tomorrow = select_records(doc.get("records"), today)
    except (ValidationError, RuntimeError, ValueError) as e:
        print(f"Not published, {args.output} left as it was: {e}", file=sys.stderr)
        return 1
    fetched_at = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed = write_if_changed(args.output, document(records, fetched_at))
    print(f"{len(records)} quarters for {today}{' and tomorrow' if has_tomorrow else ' (tomorrow not published yet)'}: "
          f"{'updated' if changed else 'unchanged'} {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
