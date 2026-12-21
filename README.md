# Elgpriser – public pages

Static pages for the free iPhone app Elgpriser, served by GitHub Pages:

- https://dvinge-aps.github.io/elgpriser/ – support page
- https://dvinge-aps.github.io/elgpriser/privatliv/ – redirects to the privacy policy at https://elgpriser.dk/privatliv/

Plain HTML and one stylesheet: no scripts, no analytics, no external fonts or assets. The app's code is not here.
These URLs are listed in App Store Connect and in the app; keep them stable.

## Data files

- https://dvinge-aps.github.io/elgpriser/prices/latest.json – day-ahead spot prices for DK1 and DK2, today and
  (from ~13:00 Danish time) tomorrow, in 15-minute rows, DKK and EUR per MWh excl. VAT and tariffs. The `records`
  are Energinet's `DayAheadPrices` rows unchanged (`TimeUTC`, `TimeDK`, `PriceArea`, `DayAheadPriceEUR`,
  `DayAheadPriceDKK`), sorted by `TimeUTC` then `PriceArea`, next to `schemaVersion` 1, `dataset`, `source` and
  `fetchedAt`. Updated by `.github/workflows/update-prices.yml` after Danish midnight and around 13:00; the script
  makes no request when the file already has today and tomorrow. Today must be complete (92/96/100 quarters for
  both areas) and every price plausible, or the job fails and the last good file stays; tomorrow appears only when
  it is complete. Committed only when a price changes.
- https://dvinge-aps.github.io/elgpriser/tariffs/latest.json – household grid tariffs (nettarif C, kr/kWh excl.
  VAT, Danish local hours 0–23) for the 32 Danish grid companies in `scripts/dso-allowlist.json`, in the app's
  `TariffSnapshot` format (`schemaVersion` 1), plus Energinet's own per-kWh charges, the same everywhere:
  `energinetTariffs` (transmissions nettarif 40000 + systemtarif 41000) and `electricityTax` (elafgift EA-001), each
  a list of `{validFrom, validTo, rateExclVAT}`. Updated daily at 08:35 UTC by `.github/workflows/update-tariffs.yml`
  with one request to Energinet's `DatahubPricelist`; committed only when a tariff changes. If any company, Energinet's
  tariffs or elafgift lack a rate for today or a value looks wrong, the job fails and the last good file stays.
- https://dvinge-aps.github.io/elgpriser/suppliers/latest.json – electricity suppliers' household variable spot
  products and their tillæg, from elpris.dk (Forsyningstilsynet's price portal, where every elhandler must report
  its products). Only `private1` products of type "Variabel" whose price periods follow the spot price and leave the
  nettarif out. `schemaVersion` 1, `source`, `fetchedAt`, `suppliers: [{id, name, products: [{id, name, lastUpdate,
  allGridCompanies, gridCompanyGLNs (only when not all), schedules: [{validFrom, validTo (exclusive, omitted when
  open-ended), dayType (omitted = all days; else weekday/weekend), hourlyExclVAT (24 × kr/kWh excl. VAT, Danish
  local hours 0–23), subscriptionExclVAT (kr/md. excl. VAT)}]}]}]`. elpris.dk's amounts are excl. moms (øre/kWh and
  kr/md.); its `validTo` is a period's last day. Household tier only (`volumeFrom` 0). A period with any hour
  outside 0–1 kr/kWh, missing or ambiguous is dropped. A product's `id` is unique per grid company: when its periods
  differ between grid companies (EWII in DK1 and DK2) it appears once per version, with disjoint GLNs. Supplier
  names are cleaned for display (`NorlysEnergiA/S` → `Norlys`). Grid areas map to the grid companies through
  `scripts/grid-area-map.json` (34 areas → the 32 GLNs). Updated daily at 06:15 UTC by
  `.github/workflows/update-suppliers.yml` with 35 sequential requests; committed only when a product changes. Too
  few suppliers (< 20) or products (< 50) for today, a grid company with no product, or an implausible value → the
  job fails and the last good file stays.

Run locally (standard library only): `python3 -m unittest discover -s scripts`, `python3 scripts/fetch_prices.py`,
`python3 scripts/fetch_tariffs.py` (Energinet allows one request per minute) and `python3 scripts/fetch_suppliers.py`
(`--input-dir <dir>` reads saved `static.json` and `products_<area>.json` instead). Keep
`scripts/dso-allowlist.json` identical to `GridCompany.all` in the app (`ios/Sources/ElprisCore/GridCompany.swift`).

Data: Energinet, Energi Data Service (CC BY 4.0); elpris.dk, Forsyningstilsynet.
