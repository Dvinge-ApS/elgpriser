# Elgpriser – public pages

Static pages for the free iPhone app Elgpriser, served by GitHub Pages:

- https://dvinge-aps.github.io/elgpriser/ – support page
- https://dvinge-aps.github.io/elgpriser/privatliv/ – privacy policy (Danish)

Plain HTML and one stylesheet: no scripts, no analytics, no external fonts or assets. The app's code is not here.
These URLs are listed in App Store Connect and in the app; keep them stable.

## Data files

- https://dvinge-aps.github.io/elgpriser/tariffs/latest.json – household grid tariffs (nettarif C, kr/kWh excl.
  VAT, Danish local hours 0–23) for the 32 Danish grid companies in `scripts/dso-allowlist.json`, in the app's
  `TariffSnapshot` format (`schemaVersion` 1). Updated daily at 08:35 UTC by `.github/workflows/update-tariffs.yml`
  with one request to Energinet's `DatahubPricelist`; committed only when a tariff changes. If any company lacks a
  tariff for today or a value looks wrong, the job fails and the last good file stays.

Run locally (standard library only): `python3 -m unittest discover -s scripts` and `python3 scripts/fetch_tariffs.py`
(Energinet allows one request per minute). Keep `scripts/dso-allowlist.json` identical to `GridCompany.all` in the
app (`ios/Sources/ElprisCore/GridCompany.swift`).

Data: Energinet, Energi Data Service (CC BY 4.0).
