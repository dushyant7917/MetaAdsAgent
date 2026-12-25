#!/usr/bin/env bash
# Installs the systemd timer that runs the promotion job (metaads.promotion) every day at the hour in
# schedules.promotion_hour_ist (config/settings.yaml), IST. It moves test ads that won into their scale campaign (a new
# ad from the same creative, so the post and its comments stay) and pauses the test ad. Keep it off the auto-pause runs
# and the budget increase so their Meta calls never overlap. Safe to re-run; run it again after changing the schedule or
# switching between dry run and live.
#   scripts/install_promotion_timer.sh           dry run: reports what it would move, changes nothing
#   scripts/install_promotion_timer.sh --apply   live: really moves ads
# Code, config/settings.yaml, config/accounts.yaml and .env changes need no reinstall: every run is a fresh process that
# reads them. Re-run this script if uv moves or is upgraded (the unit stores its absolute path).
set -euo pipefail

source "$(dirname "$0")/lib.sh"
install_daily_timer metaads-promotion metaads.promotion promotion-hour \
  "promotion of winning test ads to the scale campaign" "moves ads for real" "${1:-}"
