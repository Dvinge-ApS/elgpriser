#!/usr/bin/env python3
"""Publish Danish household grid tariffs (nettarif C), Energinet's tariffs and elafgift as a static file:
tariffs/latest.json.

Reads Energinet's DatahubPricelist (https://www.energidataservice.dk, CC BY 4.0) in ONE filtered request, keeps
only the curated (GLN_Number, ChargeTypeCode) pairs in scripts/dso-allowlist.json (the grid companies, plus
Energinet's 40000 + 41000 and EA-001 under "nationalCharges"), and writes the exact JSON the Elgpriser app decodes
as `TariffSnapshot` (Dvinge-ApS/elpris, ios/Sources/ElprisCore/TariffSchedule.swift).

Never overwrites good data with bad: if any company, Energinet's tariffs or elafgift lack a rate for today, or any
value is implausible, it exits
non-zero and leaves the existing file untouched. If only `fetchedAt` would change, the file is left alone so the
Git history only records real tariff changes.

Standard library only.

    python3 scripts/fetch_tariffs.py                      # fetch from Energinet, update tariffs/latest.json
    python3 scripts/fetch_tariffs.py --input raw.json     # use a saved DatahubPricelist response instead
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
ALLOWLIST = ROOT / "scripts" / "dso-allowlist.json"
OUTPUT = ROOT / "tariffs" / "latest.json"

API_URL = "https://api.energidataservice.dk/dataset/DatahubPricelist"
USER_AGENT = "ElgpriserTariffMirror/1.0 (+https://github.com/Dvinge-ApS/elgpriser)"
SCHEMA_VERSION = 1
SOURCE = "Kilde: Energinet (www.energidataservice.dk)"
# Same bound as DatahubPricelistDecoder.maxPlausibleRate in the app (kr/kWh excl. VAT).
MAX_PLAUSIBLE_RATE = 5.0
DANISH_TIME = ZoneInfo("Europe/Copenhagen")


class ValidationError(Exception):
    """The data must not be published."""


# --- Allowlist -------------------------------------------------------------------------------------------------


def load_allowlist(path: Path = ALLOWLIST) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    companies = doc["gridCompanies"]
    excluded = {e["gln"] for e in doc.get("excludedGLNs", [])}
    glns = [c["gln"] for c in companies]
    if len(set(glns)) != len(glns):
        raise ValidationError("allowlist lists a GLN twice")
    if excluded & set(glns):
        raise ValidationError("allowlist both includes and excludes a GLN")
    if any(not c["chargeTypeCodes"] for c in companies):
        raise ValidationError("allowlist entry without chargeTypeCodes")
    national = doc.get("nationalCharges")
    if national is not None:
        if national["gln"] in glns:
            raise ValidationError("nationalCharges GLN is also a grid company")
        if not national["energinetTariffCodes"] or not national["electricityTaxCode"]:
            raise ValidationError("nationalCharges without codes")
    return doc


def national_pairs(allowlist: dict) -> dict[str, list[tuple[str, str]]]:
    """Energinet's (GLN, code) pairs: {"energinetTariffs": [40000, 41000], "electricityTax": [EA-001]}."""
    national = allowlist.get("nationalCharges")
    if national is None:
        return {}
    gln = national["gln"]
    return {"energinetTariffs": [(gln, code) for code in national["energinetTariffCodes"]],
            "electricityTax": [(gln, national["electricityTaxCode"])]}


def allowed_pairs(allowlist: dict) -> set[tuple[str, str]]:
    return {(c["gln"], code) for c in allowlist["gridCompanies"] for code in c["chargeTypeCodes"]}


def request_url(allowlist: dict) -> str:
    """One filtered GET. No `start`: a short window (-P6M, -P12M) drops long-running flat tariffs such as Læsø's
    (ValidFrom 2025-01-01). Filtering on the codes too only shrinks the response; rows are still matched by exact
    (GLN, code) pair below, because codes are reused between companies."""
    national = [pair for pairs in national_pairs(allowlist).values() for pair in pairs]
    glns = sorted({c["gln"] for c in allowlist["gridCompanies"]} | {gln for gln, _ in national})
    codes = sorted({code for c in allowlist["gridCompanies"] for code in c["chargeTypeCodes"]}
                   | {code for _, code in national})
    filt = {"ChargeType": ["D03"], "GLN_Number": glns, "ChargeTypeCode": codes}
    query = urllib.parse.urlencode({"filter": json.dumps(filt, separators=(",", ":")), "limit": "0"})
    return f"{API_URL}?{query}"


def fetch(url: str, attempts: int = 2, wait_seconds: int = 65) -> bytes:
    """GET with one retry after the API's 1-request-per-minute window on a rate limit, server error or timeout."""
    last: Exception | None = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(wait_seconds)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=180) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code != 429 and e.code < 500:
                break
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
    raise RuntimeError(f"DatahubPricelist request failed: {last}")


# --- Rows to schedules -----------------------------------------------------------------------------------------


def parse_date(value: str | None) -> dt.date | None:
    if value is None:
        return None
    return dt.date.fromisoformat(value[:10])


def check_rate(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValidationError(f"{where}: not a number: {value!r}")
    if not 0.0 <= value <= MAX_PLAUSIBLE_RATE:
        raise ValidationError(f"{where}: {value} kr/kWh is outside 0–{MAX_PLAUSIBLE_RATE}")
    return float(value)


def row_schedule(record: dict) -> dict | None:
    """A DatahubPricelist row as {validFrom, validTo, hourly}, or None when it can't be used (like the app's
    DatahubPricelistDecoder.schedule(from:)). A flat tariff has only Price1 and is repeated over all 24 hours;
    a row with some but not all of Price2…Price24 is dropped. Implausible values abort the run."""
    where = f"{record.get('GLN_Number')}/{record.get('ChargeTypeCode')} from {record.get('ValidFrom')}"
    try:
        valid_from = parse_date(record["ValidFrom"])
        valid_to = parse_date(record.get("ValidTo"))
    except (KeyError, TypeError, ValueError):
        return None
    if valid_from is None or (valid_to is not None and valid_to <= valid_from):
        return None
    prices = [record.get(f"Price{h}") for h in range(1, 25)]
    if prices[0] is None:
        return None
    rest = prices[1:]
    if all(p is None for p in rest):
        hourly = [prices[0]] * 24
    elif all(p is not None for p in rest):
        hourly = prices
    else:
        return None
    hourly = [check_rate(p, f"{where}, hour {h}") for h, p in enumerate(hourly)]
    return {"validFrom": valid_from, "validTo": valid_to, "hourly": hourly}


def covers(schedule: dict, day: dt.date) -> bool:
    return schedule["validFrom"] <= day and (schedule["validTo"] is None or day < schedule["validTo"])


def rate_on(schedules: list[dict], day: dt.date) -> dict | None:
    """The schedule the app would use on `day`: the most recent start among those covering it."""
    hits = [s for s in schedules if covers(s, day)]
    return max(hits, key=lambda s: s["validFrom"]) if hits else None


def add_components(components: list[list[dict]]) -> list[dict]:
    """Adds several tariffs that a household pays together (lokal + regional nettarif) into one schedule per
    period in which every component has a rate. Periods are split wherever any component changes."""
    if len(components) == 1:
        return components[0]
    bounds = sorted({s["validFrom"] for c in components for s in c} | {s["validTo"] for c in components for s in c
                                                                        if s["validTo"] is not None})
    result: list[dict] = []
    for i, start in enumerate(bounds):
        end = bounds[i + 1] if i + 1 < len(bounds) else None
        parts = [rate_on(c, start) for c in components]
        if any(p is None for p in parts):
            continue
        if end is None and any(p["validTo"] is not None for p in parts):
            continue
        hourly = [round(sum(p["hourly"][h] for p in parts), 6) for h in range(24)]
        prev = result[-1] if result else None
        if prev and prev["validTo"] == start and prev["hourly"] == hourly:
            prev["validTo"] = end  # merge identical neighbours
        else:
            result.append({"validFrom": start, "validTo": end, "hourly": hourly})
    return result


def build_schedules(records: list[dict], allowlist: dict, today: dt.date) -> dict[str, list[dict]]:
    """Curated companies' schedules that are active today or later, keyed by GLN and sorted by start."""
    pairs = allowed_pairs(allowlist)
    excluded = {e["gln"] for e in allowlist.get("excludedGLNs", [])}
    by_pair: dict[tuple[str, str], list[dict]] = {}
    for record in records:
        if record.get("ChargeType") != "D03":
            continue
        pair = (record.get("GLN_Number"), record.get("ChargeTypeCode"))
        if pair not in pairs or pair[0] in excluded:
            continue
        schedule = row_schedule(record)
        if schedule is None:
            continue
        if schedule["validTo"] is not None and schedule["validTo"] <= today:
            continue
        found = by_pair.setdefault(pair, [])
        same = [s for s in found if (s["validFrom"], s["validTo"]) == (schedule["validFrom"], schedule["validTo"])]
        if any(s["hourly"] == schedule["hourly"] for s in same):
            continue  # an exact duplicate row
        if same:
            # Nothing in DatahubPricelist says which of two rows for the same period applies on which days, so the
            # app could not choose correctly. Keep the last good file instead.
            raise ValidationError(f"{pair[0]}/{pair[1]}: two different rows for {schedule['validFrom']}–"
                                  f"{schedule['validTo']}")
        found.append(schedule)

    result: dict[str, list[dict]] = {}
    for company in allowlist["gridCompanies"]:
        components = [by_pair.get((company["gln"], code), []) for code in company["chargeTypeCodes"]]
        if any(not c for c in components):
            continue
        schedules = add_components(components)
        if schedules:
            result[company["gln"]] = sorted(schedules, key=lambda s: s["validFrom"])
    return result


def build_national(records: list[dict], allowlist: dict, today: dt.date) -> dict[str, list[dict]]:
    """Energinet's tariffs (40000 + 41000, added and split where either changes) and elafgift (EA-001), active
    today or later, sorted by start: {"energinetTariffs": [...], "electricityTax": [...]}, each schedule with one
    `rate`. Only exact (GLN, code) pairs with ChargeType D03 and a flat row (Price1 alone, as "P1D" rows come)
    count; ChargeOwner (null for Energinet) and VATClass are not read. Two different rows for one period abort."""
    result: dict[str, list[dict]] = {}
    for key, pairs in national_pairs(allowlist).items():
        components = []
        for pair in pairs:
            found: list[dict] = []
            for record in records:
                if record.get("ChargeType") != "D03" or (record.get("GLN_Number"), record.get("ChargeTypeCode")) != pair:
                    continue
                if any(record.get(f"Price{h}") is not None for h in range(2, 25)):
                    continue  # not a flat row
                schedule = row_schedule(record)
                if schedule is None or (schedule["validTo"] is not None and schedule["validTo"] <= today):
                    continue
                same = [s for s in found if (s["validFrom"], s["validTo"]) == (schedule["validFrom"], schedule["validTo"])]
                if any(s["hourly"] == schedule["hourly"] for s in same):
                    continue
                if same:
                    raise ValidationError(f"{pair[0]}/{pair[1]}: two different rows for {schedule['validFrom']}–"
                                          f"{schedule['validTo']}")
                found.append(schedule)
            components.append(found)
        schedules = add_components(components) if all(components) else []
        result[key] = [{"validFrom": s["validFrom"], "validTo": s["validTo"], "rate": s["hourly"][0]}
                       for s in sorted(schedules, key=lambda s: s["validFrom"])]
    return result


# --- Validation and output -------------------------------------------------------------------------------------


def validate(schedules: dict[str, list[dict]], allowlist: dict, today: dt.date) -> None:
    problems = []
    for company in allowlist["gridCompanies"]:
        own = schedules.get(company["gln"], [])
        if not any(covers(s, today) for s in own):
            problems.append(f"no tariff for {today}: {company['name']} ({company['gln']})")
        for s in own:
            if len(s["hourly"]) != 24:
                problems.append(f"{company['name']}: {len(s['hourly'])} hourly values from {s['validFrom']}")
            for h, value in enumerate(s["hourly"]):
                try:
                    check_rate(value, f"{company['name']} from {s['validFrom']}, hour {h}")
                except ValidationError as e:
                    problems.append(str(e))
    unknown = set(schedules) - {c["gln"] for c in allowlist["gridCompanies"]}
    if unknown:
        problems.append(f"unexpected GLNs: {sorted(unknown)}")
    if problems:
        raise ValidationError("; ".join(problems))


def validate_national(national: dict[str, list[dict]], allowlist: dict, today: dt.date) -> None:
    """Energinet's tariffs and elafgift must both have a plausible rate for today."""
    problems = []
    for key in national_pairs(allowlist):
        own = national.get(key, [])
        if not any(covers(s, today) for s in own):
            problems.append(f"no {key} for {today}")
        for s in own:
            try:
                check_rate(s["rate"], f"{key} from {s['validFrom']}")
            except ValidationError as e:
                problems.append(str(e))
    if problems:
        raise ValidationError("; ".join(problems))


def flat_rates(items: list[dict]) -> list[dict]:
    """`FlatRateSchedule` JSON: {validFrom, validTo (omitted when open-ended), rateExclVAT}."""
    return [{"validFrom": s["validFrom"].isoformat(),
             **({"validTo": s["validTo"].isoformat()} if s["validTo"] is not None else {}),
             "rateExclVAT": s["rate"]}
            for s in items]


def snapshot(schedules: dict[str, list[dict]], fetched_at: str, national: dict[str, list[dict]] | None = None) -> dict:
    """The `TariffSnapshot` JSON. `dayType` is omitted (= all days), as the app encodes it. `energinetTariffs` and
    `electricityTax` are optional in the app, so older app builds keep decoding the file."""
    doc = {
        "schemaVersion": SCHEMA_VERSION,
        "source": SOURCE,
        "fetchedAt": fetched_at,
        "schedulesByGLN": {
            gln: [
                {"validFrom": s["validFrom"].isoformat(),
                 **({"validTo": s["validTo"].isoformat()} if s["validTo"] is not None else {}),
                 "hourlyExclVAT": s["hourly"]}
                for s in items
            ]
            for gln, items in sorted(schedules.items())
        },
    }
    for key, items in (national or {}).items():
        doc[key] = flat_rates(items)
    return doc


# Everything but `fetchedAt`: a change in any of these is a real change and is published.
COMPARED_KEYS = ("schemaVersion", "source", "schedulesByGLN", "energinetTariffs", "electricityTax")


def write_if_changed(path: Path, new: dict) -> bool:
    """Writes `new` unless the file already holds the same tariffs (ignoring `fetchedAt`). Atomic."""
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        old = None
    if old is not None and all(old.get(k) == new.get(k) for k in COMPARED_KEYS):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(new, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, help="saved DatahubPricelist response (skips the request)")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--allowlist", type=Path, default=ALLOWLIST)
    parser.add_argument("--today", type=dt.date.fromisoformat, help="Danish date to validate against (tests)")
    args = parser.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    today = args.today or now.astimezone(DANISH_TIME).date()
    try:
        allowlist = load_allowlist(args.allowlist)
        raw = args.input.read_bytes() if args.input else fetch(request_url(allowlist))
        records = json.loads(raw)["records"]
        schedules = build_schedules(records, allowlist, today)
        validate(schedules, allowlist, today)
        national = build_national(records, allowlist, today)
        validate_national(national, allowlist, today)
    except (ValidationError, RuntimeError, KeyError, ValueError) as e:
        print(f"Not published, {args.output} left as it was: {e}", file=sys.stderr)
        return 1
    fetched_at = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed = write_if_changed(args.output, snapshot(schedules, fetched_at, national))
    count = sum(len(v) for v in schedules.values())
    print(f"{len(records)} rows read, {len(schedules)} companies, {count} schedules, "
          f"{len(national.get('energinetTariffs', []))} Energinet and {len(national.get('electricityTax', []))} "
          f"elafgift periods from {today}: "
          f"{'updated' if changed else 'unchanged'} {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
