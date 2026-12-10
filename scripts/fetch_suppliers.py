#!/usr/bin/env python3
"""Publish Danish electricity suppliers' variable spot products (the supplier's tillæg on top of the spot price) as a
static file: suppliers/latest.json.

Reads elpris.dk, Forsyningstilsynet's price portal, where every elhandler must report its active products
(BEK nr. 593 af 3. juni 2024): https://elpris.dk/data/static.json (postcodes -> grid areas) and
https://elpris.dk/data/products_<gridArea>.json for each grid area, one request at a time (35 in all). The app
never calls elpris.dk; it reads this file.

Kept: household products (`private1`) of type "Variabel" whose price periods follow the spot price
(`additionalNordPoolSpot`) and leave the nettarif out (`containsNetworkTariff` false). elpris.dk's amounts are excl.
moms: `matrix[].amount` in øre/kWh, `subscription` in kr/md. The file stores kr/kWh excl. VAT for Danish local hours
0–23, like tariffs/latest.json, so the app adds moms in one place.

Each price period becomes one schedule (two when weekdays and weekends differ): the household tier
(`volumeFrom` 0), 24 hourly rates, the monthly subscription. A period is dropped when any hour is missing, ambiguous
or outside 0–1 kr/kWh excl. VAT (suppliers self-report; on 2026-12-07 NRGi Time said 227,59 øre/kWh). elpris.dk's
`validTo` is the last day of the period (most periods end on 31 Dec); the file's `validTo` is the first day after it,
as in tariffs/latest.json, and is omitted for open-ended periods (from 2099).

Grid areas map to the app's grid companies through scripts/grid-area-map.json. A product offered the same way in
every grid company is stored once with `allGridCompanies: true`; otherwise it lists `gridCompanyGLNs`. A product
whose dates differ between grid companies (EWII in DK1 and DK2) appears once per version, with disjoint GLNs, under
the same id.

Year-end carry-forward: elpris.dk only shows a product's current price period, and suppliers often publish the next
one late (on 2026-12-10, 54 of 145 products ended 31 Dec). A product that was in the previous published file (read
from --previous, by default the output file) but has no usable price on elpris.dk today is kept for
CARRY_FORWARD_DAYS after its last schedule's `validTo`, per (supplier, product, grid company), unchanged: same
schedules, same `validTo`, same `lastUpdate`. The app then keeps showing the last reported tillæg (its schedule lookup
falls back to the latest one that started) instead of losing the household's choice. A fresh price from elpris.dk
replaces it at once; open-ended products that vanish are not carried. Carried products are logged.

Never overwrites good data with bad: too few suppliers or products, a grid company without any product for today, an
implausible value, or more than MAX_DROP_RATIO of the previous file's suppliers or products gone -> exit non-zero,
existing file untouched. If only `fetchedAt` would change, the file is left alone so the Git history only records real
changes.

Standard library only.

    python3 scripts/fetch_suppliers.py                        # fetch from elpris.dk, update suppliers/latest.json
    python3 scripts/fetch_suppliers.py --input-dir saved/     # use saved static.json + products_<area>.json
    python3 scripts/fetch_suppliers.py --previous old.json    # carry forward from (and guard against) another file
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
GRID_AREA_MAP = ROOT / "scripts" / "grid-area-map.json"
OUTPUT = ROOT / "suppliers" / "latest.json"

BASE_URL = "https://elpris.dk/data"
USER_AGENT = "ElgpriserSupplierMirror/1.0 (+https://github.com/Dvinge-ApS/elgpriser)"
SCHEMA_VERSION = 1
SOURCE = "Kilde: elpris.dk (Forsyningstilsynet)"
DANISH_TIME = ZoneInfo("Europe/Copenhagen")

MAX_RATE = 1.0  # kr/kWh excl. VAT (100 øre); higher is a reporting error, not a real tillæg
MAX_SUBSCRIPTION = 1000.0  # kr/md. excl. VAT
OPEN_ENDED_FROM = dt.date(2099, 1, 1)
MIN_SUPPLIERS = 20
MIN_PRODUCTS = 50
REQUEST_DELAY_SECONDS = 1.0
CARRY_FORWARD_DAYS = 30  # keep a product this long after its last validTo while elpris.dk has no newer price
MAX_DROP_RATIO = 0.15  # more suppliers or products than this gone since the previous file -> don't publish

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WEEKDAYS, WEEKEND = range(0, 5), range(5, 7)

# Display names for suppliers whose elpris.dk name the generic cleanup can't make right (brand differs from the
# company name, or a phone number is glued on). Everything else goes through clean_supplier_name's fallback.
DISPLAY_NAMES = {
    "NorlysEnergiA/S": "Norlys",
    "AndelEnergi": "Andel Energi",
    "EWII Energi": "EWII",
    "ModstrømDanmarkA/S": "Modstrøm",
    "VindstødA/S": "Vindstød",
    "NRGi Elhandel A/S - 7011 4500": "NRGi",
    "Energi Fyn Handel A/S": "Energi Fyn",
    "GEVElhandelA/S": "GEV",
    "BornholmsEnergiA/S": "Bornholms Energi",
    "CheapEnergyDanmarkApS": "Cheap Energy",
    "TrygEnergiDanmark": "Tryg Energi",
    "goenergiA/S": "go'energi",
    "Kronborg El – Forsyning Helsingør": "Kronborg El",
    "StruerEnergiHandelA/S": "Struer Energi",
}


class ValidationError(Exception):
    """The data must not be published."""


# --- Input -----------------------------------------------------------------------------------------------------


def load_grid_area_map(path: Path = GRID_AREA_MAP) -> dict[str, str]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    areas = doc["gridAreas"]
    for area, gln in areas.items():
        if not re.fullmatch(r"\d{3}", area) or not re.fullmatch(r"\d{13}", gln):
            raise ValidationError(f"grid-area-map: bad entry {area!r} -> {gln!r}")
    return areas


def fetch(url: str, attempts: int = 3, waits: tuple[int, ...] = (10, 30)) -> bytes:
    """GET with retries on a server error, rate limit or timeout. Anything else (404) fails at once."""
    last: Exception | None = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(waits[min(attempt - 1, len(waits) - 1)])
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
    raise RuntimeError(f"{url}: {last}")


def grid_areas(static: dict) -> list[str]:
    return sorted({a["gridArea"] for z in static["zipCodes"] for a in z["distributionAreas"]})


def load_sources(input_dir: Path | None, area_map: dict[str, str]) -> dict[str, list[dict]]:
    """{gridArea: products} for every grid area in static.json that the map knows. Areas the map doesn't know are
    reported and skipped; a mapped area missing from static.json is an error (its grid company would lose its
    products)."""
    def read(name: str) -> dict:
        if input_dir is not None:
            return json.loads((input_dir / name).read_text(encoding="utf-8"))
        data = json.loads(fetch(f"{BASE_URL}/{name}"))
        time.sleep(REQUEST_DELAY_SECONDS)
        return data

    areas = grid_areas(read("static.json"))
    unknown = [a for a in areas if a not in area_map]
    if unknown:
        print(f"Skipped grid areas not in grid-area-map.json: {', '.join(unknown)}", file=sys.stderr)
    missing = sorted(set(area_map) - set(areas))
    if missing:
        raise ValidationError(f"static.json lacks mapped grid areas: {', '.join(missing)}")
    sources = {}
    for area in areas:
        if area not in area_map:
            continue
        doc = read(f"products_{area}.json")
        if doc.get("distributionAreaGridArea") not in (None, area):
            raise ValidationError(f"products_{area}.json is for grid area {doc.get('distributionAreaGridArea')}")
        sources[area] = doc["products"]
    return sources


# --- Supplier names --------------------------------------------------------------------------------------------

_LEGAL_SUFFIX = re.compile(r"\s*(?:A/S|ApS|I/S|P/S|K/S|a\.m\.b\.a\.?|amba)\s*$", re.IGNORECASE)
_PHONE_SUFFIX = re.compile(r"\s+-\s+[\d ]+$")
_LOWER, _UPPER = "a-zæøåäöü", "A-ZÆØÅÄÖÜ"
_CAMEL = re.compile(rf"(?<=[{_LOWER}])(?=[{_UPPER}])|(?<=[{_UPPER}])(?=[{_UPPER}][{_LOWER}])")


def clean_supplier_name(raw: str) -> str:
    """'NorlysEnergiA/S' -> 'Norlys' (curated); fallback 'KärnfullEnergiApS' -> 'Kärnfull Energi'."""
    name = raw.strip()
    if name in DISPLAY_NAMES:
        return DISPLAY_NAMES[name]
    name = _PHONE_SUFFIX.sub("", name)
    name = _LEGAL_SUFFIX.sub("", name)
    name = _CAMEL.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name or raw.strip()


# --- Price periods to schedules ------------------------------------------------------------------------------


def parse_date(value) -> dt.date | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def applies_on(row: dict, day: int) -> bool:
    """A matrix row's weekday flags: none set means every day."""
    flags = [bool(row.get(d)) for d in DAYS]
    return not any(flags) or flags[day]


def day_hours(rows: list[dict], day: int) -> list[float] | None:
    """24 øre amounts for one weekday from the household tier (volumeFrom 0), or None if an hour is missing or two
    rows disagree about it."""
    hours: list[float | None] = [None] * 24
    for row in rows:
        if row.get("volumeFrom") != 0 or not applies_on(row, day):
            continue
        start, end, amount = row.get("hoursFrom"), row.get("hoursTo"), row.get("amount")
        if not (isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= 24 and is_number(amount)):
            return None
        for h in range(start, end):
            if hours[h] is not None and hours[h] != amount:
                return None
            hours[h] = amount
    if any(h is None for h in hours):
        return None
    return hours


def period_schedules(period: dict) -> list[dict]:
    """One elpris.dk `productPrices[]` entry as schedules ({validFrom, validTo, dayType, hourly, subscription}),
    or [] when it is not a spot product without nettarif or can't be trusted. `otherDays` entries ({days: [1..7],
    matrix}) replace the main matrix on their days (1 = Monday)."""
    if period.get("additionalNordPoolSpot") is not True or period.get("containsNetworkTariff") is not False:
        return []
    valid_from, last_day = parse_date(period.get("validFrom")), parse_date(period.get("validTo"))
    if valid_from is None or last_day is None or valid_from >= last_day:
        return []
    valid_to = None if last_day >= OPEN_ENDED_FROM else last_day + dt.timedelta(days=1)
    subscription = period.get("subscription")
    if not is_number(subscription):
        return []

    matrix_by_day = [period.get("matrix") or [] for _ in DAYS]
    for other in period.get("otherDays") or []:
        for day in other.get("days") or []:
            if isinstance(day, int) and 1 <= day <= 7:
                matrix_by_day[day - 1] = other.get("matrix") or []
    days = []
    for day, rows in enumerate(matrix_by_day):
        hours = day_hours(rows, day)
        if hours is None:
            return []
        hourly = [round(amount / 100.0, 6) for amount in hours]
        if any(not 0.0 <= rate <= MAX_RATE for rate in hourly):
            return []
        days.append(hourly)

    base = {"validFrom": valid_from, "validTo": valid_to,
            "subscription": min(max(round(float(subscription), 2), 0.0), MAX_SUBSCRIPTION)}
    if all(d == days[0] for d in days):
        return [{**base, "dayType": None, "hourly": days[0]}]
    weekday, weekend = days[0], days[5]
    if all(days[d] == weekday for d in WEEKDAYS) and all(days[d] == weekend for d in WEEKEND):
        return [{**base, "dayType": "weekday", "hourly": weekday}, {**base, "dayType": "weekend", "hourly": weekend}]
    return []  # varies within the week in a way the app's schedules can't express


def covers(schedule: dict, day: dt.date) -> bool:
    return schedule["validFrom"] <= day and (schedule["validTo"] is None or day < schedule["validTo"])


def is_household_spot(product: dict) -> bool:
    return product.get("private1") is True and (product.get("productType") or {}).get("name") == "Variabel"


def product_entry(product: dict, today: dt.date) -> dict | None:
    """A kept product with its schedules that are valid today or later, or None. Identical periods collapse; two
    different periods with the same dates and day type (AltidEnergi lists 20, one per consumption step) make the
    product ambiguous, so it is left out."""
    supplier = product.get("supplier") or {}
    pid, name = str(product.get("id") or "").strip(), (product.get("name") or "").strip()
    if not pid or not name or supplier.get("id") is None or not (supplier.get("name") or "").strip():
        return None
    schedules: list[dict] = []
    last_update: dt.date | None = None
    for period in product.get("productPrices") or []:
        found = [s for s in period_schedules(period) if s["validTo"] is None or s["validTo"] > today]
        if not found:
            continue
        stamp = parse_date(period.get("lastUpdate"))
        if stamp is not None and (last_update is None or stamp > last_update):
            last_update = stamp
        for s in found:
            same = [o for o in schedules if (o["validFrom"], o["validTo"], o["dayType"]) ==
                    (s["validFrom"], s["validTo"], s["dayType"])]
            if any(o == s for o in same):
                continue
            if same:
                return None
            schedules.append(s)
    if not schedules:
        return None
    schedules.sort(key=lambda s: (s["validFrom"], s["validTo"] or dt.date.max, s["dayType"] or ""))
    return {"supplierId": str(supplier["id"]), "supplierName": supplier["name"].strip(), "id": pid, "name": name,
            "lastUpdate": last_update, "schedules": schedules}


def newest_key(entry: dict, today: dt.date) -> tuple:
    """Which of two entries to keep: the one whose price for today (else its first price) started last, then the
    latest lastUpdate, then the highest id."""
    current = [s["validFrom"] for s in entry["schedules"] if covers(s, today)]
    start = max(current) if current else min(s["validFrom"] for s in entry["schedules"])
    pid = int(entry["id"]) if entry["id"].isdigit() else -1
    return (bool(current), start, entry["lastUpdate"] or dt.date.min, pid, entry["id"])


def entries_by_gln(sources: dict[str, list[dict]], area_map: dict[str, str], today: dt.date,
                   dropped: set[str] | None = None) -> dict[str, list[dict]]:
    """Each grid company's products. Per company, one entry per product id and one per (supplier, name): Energi Fyn
    lists 'SpotEl' four times (2020–2025), only the newest is sold. Household spot products without a usable price
    from today (outliers, gaps, ambiguity, ended) are added to `dropped` for the log."""
    result: dict[str, list[dict]] = {}
    for gln in sorted(set(area_map.values())):
        by_id: dict[str, dict] = {}
        for area in sorted(a for a, g in area_map.items() if g == gln and a in sources):
            for product in sources[area]:
                if not is_household_spot(product):
                    continue
                entry = product_entry(product, today)
                if entry is None:
                    if dropped is not None:
                        dropped.add(f"{(product.get('supplier') or {}).get('name')} / {product.get('name')}")
                    continue
                old = by_id.get(entry["id"])
                if old is None or newest_key(entry, today) > newest_key(old, today):
                    by_id[entry["id"]] = entry
        by_name: dict[tuple[str, str], dict] = {}
        for entry in by_id.values():
            key = (entry["supplierId"], entry["name"].casefold())
            old = by_name.get(key)
            if old is None or newest_key(entry, today) > newest_key(old, today):
                by_name[key] = entry
        result[gln] = list(by_name.values())
    return result


# --- Carry-forward from the previous file ----------------------------------------------------------------------


def load_previous(path: Path, required: bool) -> dict | None:
    """The previously published document, or None when there is none to use. A missing or unreadable default file
    (first run) is fine; an explicit --previous that can't be read is an error."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("schemaVersion") != SCHEMA_VERSION or not isinstance(doc.get("suppliers"), list):
            raise ValueError("not a schemaVersion 1 suppliers file")
        previous_entries(doc, set())  # parses every product, so a bad file fails here and not halfway
        return doc
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        if required:
            raise ValidationError(f"--previous {path}: {e}") from e
        print(f"No previous file to carry forward from ({path}: {e})", file=sys.stderr)
        return None


def parse_schedule(s: dict) -> dict:
    """A published schedule back in entries_by_gln's shape (the inverse of schedule_json)."""
    hourly = s["hourlyExclVAT"]
    if not isinstance(hourly, list) or len(hourly) != 24 or not all(is_number(r) for r in hourly):
        raise ValueError(f"bad hourlyExclVAT from {s.get('validFrom')}")
    if not is_number(s["subscriptionExclVAT"]):
        raise ValueError(f"bad subscriptionExclVAT from {s.get('validFrom')}")
    return {"validFrom": dt.date.fromisoformat(s["validFrom"]),
            "validTo": dt.date.fromisoformat(s["validTo"]) if "validTo" in s else None,
            "dayType": s.get("dayType"), "hourly": hourly, "subscription": s["subscriptionExclVAT"]}


def previous_entries(doc: dict, all_glns: set[str]) -> dict[str, list[dict]]:
    """{gln: entries} from a published document, one entry per (supplier, product, grid company)."""
    result: dict[str, list[dict]] = {}
    for supplier in doc["suppliers"]:
        for p in supplier["products"]:
            glns = all_glns if p["allGridCompanies"] else set(p.get("gridCompanyGLNs", [])) & all_glns
            entry = {"supplierId": str(supplier["id"]), "supplierName": supplier["name"], "id": str(p["id"]),
                     "name": p["name"], "lastUpdate": parse_date(p.get("lastUpdate")),
                     "schedules": [parse_schedule(s) for s in p["schedules"]]}
            if not entry["schedules"]:
                raise ValueError(f"{supplier['name']} / {p['name']}: no schedules")
            for gln in glns:
                result.setdefault(gln, []).append(entry)
    return result


def grace_end(schedules: list[dict]) -> dt.date | None:
    """The first day a product without a newer price is no longer carried, or None if it ends open."""
    if any(s["validTo"] is None for s in schedules):
        return None
    return max(s["validTo"] for s in schedules) + dt.timedelta(days=CARRY_FORWARD_DAYS)


def carry_forward(by_gln: dict[str, list[dict]], previous: dict, all_glns: set[str], today: dt.date) -> list[str]:
    """Adds to `by_gln` every (supplier, product, grid company) of the previous file that elpris.dk no longer prices
    from today (ended, or moved to productsWithNoPrice), while today is before its grace end. A fresh entry with the
    same id, or the same supplier and name, wins. Returns 'Supplier / Product' for the log."""
    carried: set[str] = set()
    for gln, old_entries in previous_entries(previous, all_glns).items():
        fresh = by_gln.setdefault(gln, [])
        ids = {(e["supplierId"], e["id"]) for e in fresh}
        names = {(e["supplierId"], e["name"].casefold()) for e in fresh}
        for old in old_entries:
            if (old["supplierId"], old["id"]) in ids or (old["supplierId"], old["name"].casefold()) in names:
                continue
            end = grace_end(old["schedules"])
            if end is None or today >= end:
                continue
            fresh.append(old)
            ids.add((old["supplierId"], old["id"]))
            names.add((old["supplierId"], old["name"].casefold()))
            carried.add(f"{old['supplierName']} / {old['name']}")
    return sorted(carried, key=sort_key)


# --- Output ----------------------------------------------------------------------------------------------------


def schedule_json(s: dict) -> dict:
    return {"validFrom": s["validFrom"].isoformat(),
            **({"validTo": s["validTo"].isoformat()} if s["validTo"] is not None else {}),
            **({"dayType": s["dayType"]} if s["dayType"] else {}),
            "hourlyExclVAT": s["hourly"],
            "subscriptionExclVAT": s["subscription"]}


def sort_key(text: str) -> tuple:
    """Danish order: æ, ø, å after z."""
    order = {"æ": "z\u0001", "ø": "z\u0002", "å": "z\u0003", "ä": "a", "ö": "o", "ü": "u"}
    return ("".join(order.get(c, c) for c in text.casefold()), text)


def build_suppliers(by_gln: dict[str, list[dict]], all_glns: set[str]) -> list[dict]:
    """Merge identical products across grid companies; one entry per version of a product."""
    versions: dict[tuple, dict] = {}
    raw_names: dict[str, Counter] = {}
    for gln, entries in by_gln.items():
        for e in entries:
            body = [schedule_json(s) for s in e["schedules"]]
            key = (e["supplierId"], e["id"], e["name"], json.dumps(body, sort_keys=True))
            version = versions.setdefault(key, {"supplierId": e["supplierId"], "id": e["id"], "name": e["name"],
                                                "lastUpdate": None, "schedules": body, "glns": set()})
            version["glns"].add(gln)
            if e["lastUpdate"] and (version["lastUpdate"] is None or e["lastUpdate"] > version["lastUpdate"]):
                version["lastUpdate"] = e["lastUpdate"]
            raw_names.setdefault(e["supplierId"], Counter())[e["supplierName"]] += 1

    suppliers: dict[str, dict] = {}
    for v in versions.values():
        supplier = suppliers.setdefault(v["supplierId"], {
            "id": v["supplierId"],
            "name": clean_supplier_name(raw_names[v["supplierId"]].most_common(1)[0][0]),
            "products": []})
        everywhere = v["glns"] == all_glns
        supplier["products"].append({
            "id": v["id"],
            "name": v["name"],
            **({"lastUpdate": v["lastUpdate"].isoformat()} if v["lastUpdate"] else {}),
            "allGridCompanies": everywhere,
            **({} if everywhere else {"gridCompanyGLNs": sorted(v["glns"])}),
            "schedules": v["schedules"]})
    for supplier in suppliers.values():
        supplier["products"].sort(key=lambda p: (*sort_key(p["name"]), p["id"], p.get("gridCompanyGLNs", [])))
    return sorted(suppliers.values(), key=lambda s: (*sort_key(s["name"]), s["id"]))


def document(suppliers: list[dict], fetched_at: str) -> dict:
    return {"schemaVersion": SCHEMA_VERSION, "source": SOURCE, "fetchedAt": fetched_at, "suppliers": suppliers}


def json_in_grace(schedule: dict, day: dt.date) -> bool:
    """Covers `day`, or ended less than CARRY_FORWARD_DAYS before it (a carried-forward product still counts)."""
    start = dt.date.fromisoformat(schedule["validFrom"])
    end = dt.date.fromisoformat(schedule["validTo"]) if "validTo" in schedule else None
    return start <= day and (end is None or day < end + dt.timedelta(days=CARRY_FORWARD_DAYS))


def product_count(doc: dict) -> int:
    return sum(len(s["products"]) for s in doc["suppliers"])


def validate(doc: dict, all_glns: set[str], today: dt.date,
             min_suppliers: int = MIN_SUPPLIERS, min_products: int = MIN_PRODUCTS,
             previous: dict | None = None) -> None:
    problems = []
    offered: set[str] = set()
    current_products = 0
    current_suppliers = 0
    seen: set[tuple[str, str]] = set()
    for supplier in doc["suppliers"]:
        if not supplier["name"] or not supplier["products"]:
            problems.append(f"supplier {supplier['id']}: no name or no products")
        supplier_current = False
        for p in supplier["products"]:
            where = f"{supplier['name']} / {p['name']} ({p['id']})"
            glns = all_glns if p["allGridCompanies"] else set(p.get("gridCompanyGLNs", []))
            if not glns or not glns <= all_glns:
                problems.append(f"{where}: grid companies {sorted(glns - all_glns) or 'none'}")
            for gln in glns:
                if (p["id"], gln) in seen:
                    problems.append(f"{where}: listed twice for {gln}")
                seen.add((p["id"], gln))
            if not p["schedules"]:
                problems.append(f"{where}: no schedules")
            for s in p["schedules"]:
                rates = s["hourlyExclVAT"]
                if len(rates) != 24:
                    problems.append(f"{where}: {len(rates)} hourly values from {s['validFrom']}")
                if any(not is_number(r) or not 0.0 <= r <= MAX_RATE for r in rates):
                    problems.append(f"{where}: rate outside 0–{MAX_RATE} kr/kWh from {s['validFrom']}")
                if not is_number(s["subscriptionExclVAT"]) or not 0 <= s["subscriptionExclVAT"] <= MAX_SUBSCRIPTION:
                    problems.append(f"{where}: subscription {s['subscriptionExclVAT']!r}")
            if any(json_in_grace(s, today) for s in p["schedules"]):
                current_products += 1
                supplier_current = True
                offered |= glns
        current_suppliers += supplier_current
    if current_suppliers < min_suppliers:
        problems.append(f"only {current_suppliers} suppliers with a product for {today} (need {min_suppliers})")
    if current_products < min_products:
        problems.append(f"only {current_products} products for {today} (need {min_products})")
    if all_glns - offered:
        problems.append(f"no product for {today} in grid companies {sorted(all_glns - offered)}")
    if previous is not None:
        floor = 1.0 - MAX_DROP_RATIO
        before, after = len(previous["suppliers"]), len(doc["suppliers"])
        if after < before * floor:
            problems.append(f"{after} suppliers, {before} in the previous file (more than {MAX_DROP_RATIO:.0%} gone)")
        before, after = product_count(previous), product_count(doc)
        if after < before * floor:
            problems.append(f"{after} products, {before} in the previous file (more than {MAX_DROP_RATIO:.0%} gone)")
    if problems:
        raise ValidationError("; ".join(problems))


_NUMBER_LIST = re.compile(r"\[\s+(-?[\d.eE+-]+(?:,\s+-?[\d.eE+-]+)*)\s+\]")


def dumps(doc: dict) -> str:
    """Indented JSON with each list of numbers (24 hourly rates) on one line: small, and diffs stay readable."""
    text = json.dumps(doc, ensure_ascii=False, indent=1)
    return _NUMBER_LIST.sub(lambda m: "[" + ", ".join(v.strip() for v in m.group(1).split(",")) + "]", text) + "\n"


# Everything but `fetchedAt`: a change in any of these is a real change and is published.
COMPARED_KEYS = ("schemaVersion", "source", "suppliers")


def write_if_changed(path: Path, new: dict) -> bool:
    """Writes `new` unless the file already holds the same products (ignoring `fetchedAt`). Atomic."""
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        old = None
    if old is not None and all(old.get(k) == new.get(k) for k in COMPARED_KEYS):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(dumps(new))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input-dir", type=Path, help="saved static.json and products_<area>.json (no requests)")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--previous", type=Path,
                        help="published file to carry forward from and guard drops against (default: --output)")
    parser.add_argument("--grid-area-map", type=Path, default=GRID_AREA_MAP)
    parser.add_argument("--today", type=dt.date.fromisoformat, help="Danish date to validate against (tests)")
    parser.add_argument("--min-suppliers", type=int, default=MIN_SUPPLIERS, help=argparse.SUPPRESS)
    parser.add_argument("--min-products", type=int, default=MIN_PRODUCTS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    today = args.today or now.astimezone(DANISH_TIME).date()
    fetched_at = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        area_map = load_grid_area_map(args.grid_area_map)
        all_glns = set(area_map.values())
        previous = load_previous(args.previous or args.output, required=args.previous is not None)
        sources = load_sources(args.input_dir, area_map)
        dropped: set[str] = set()
        by_gln = entries_by_gln(sources, area_map, today, dropped)
        carried = carry_forward(by_gln, previous, all_glns, today) if previous is not None else []
        doc = document(build_suppliers(by_gln, all_glns), fetched_at)
        validate(doc, all_glns, today, args.min_suppliers, args.min_products, previous)
    except (ValidationError, RuntimeError, KeyError, TypeError, ValueError, OSError) as e:
        print(f"Not published, {args.output} left as it was: {e}", file=sys.stderr)
        return 1
    if dropped:
        print(f"Left out (no usable price from {today}: outside 0–{MAX_RATE} kr/kWh, incomplete, ambiguous or "
              f"ended): {'; '.join(sorted(dropped))}", file=sys.stderr)
    if carried:
        print(f"Carried forward from the previous file ({len(carried)}, no newer price on elpris.dk yet, kept until "
              f"{CARRY_FORWARD_DAYS} days after their validTo): {'; '.join(carried)}", file=sys.stderr)
    changed = write_if_changed(args.output, doc)
    products = sum(len(s["products"]) for s in doc["suppliers"])
    print(f"{len(sources)} grid areas read, {len(doc['suppliers'])} suppliers, {products} products from {today}: "
          f"{'updated' if changed else 'unchanged'} {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
