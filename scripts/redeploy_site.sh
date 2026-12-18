#!/bin/sh
# Usage: scripts/redeploy_site.sh <file>, e.g. prices/latest.json, right after a workflow pushed a change to it.
# Rebuilds elgpriser.dk (its static pages and /api/v1 files are built from this mirror) through its Cloudflare Pages
# deploy hook, kept in the ELGPRISER_DK_DEPLOY_HOOK secret. Waits until GitHub Pages serves the new bytes first, since
# that is what the site's build reads. Only called when data changed, so ~2-4 builds a day (Pages free: 500/month).
set -eu
file="$1"
if [ -z "${DEPLOY_HOOK:-}" ]; then echo "::warning::No ELGPRISER_DK_DEPLOY_HOOK secret; elgpriser.dk not redeployed."; exit 0; fi
url="https://dvinge-aps.github.io/elgpriser/$file"
i=0
while [ "$i" -lt 60 ]; do
  i=$((i + 1))
  # The query skips GitHub Pages' 10-minute CDN cache.
  if curl -fsS --max-time 30 "$url?v=$(date +%s)" | cmp -s - "$file"; then
    id=$(curl -fsS --max-time 30 --retry 3 --retry-all-errors -X POST "$DEPLOY_HOOK" | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["id"])')
    echo "GitHub Pages serves the new $file; elgpriser.dk deployment $id started."
    exit 0
  fi
  sleep 10
done
echo "::warning::GitHub Pages did not serve the new $file within 10 minutes; elgpriser.dk not redeployed."
exit 1
