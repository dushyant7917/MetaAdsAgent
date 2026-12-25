#!/usr/bin/env bash
# Installs the systemd timer that runs the publish job (metaads.publish) every day at the hour in
# schedules.publish_hour_ist (config/settings.yaml), IST. It uploads the ads that wait in the database: ads for a
# campaign whose ad sets exist already (test and scale campaigns) are not put on Meta when the owner approves them but
# at this hour, so they start running early in the morning, like the ad sets that are made new at 6:00. Safe to re-run;
# run it again after changing the hour or switching between dry run and live.
#   scripts/install_publish_timer.sh           dry run: reports what it would upload, changes nothing (ads keep waiting!)
#   scripts/install_publish_timer.sh --apply   live: really uploads them
# Code, config/settings.yaml, config/accounts.yaml and .env changes need no reinstall: every run is a fresh process that
# reads them. Re-run this script if uv moves or is upgraded (the unit stores its absolute path).
set -euo pipefail

source "$(dirname "$0")/lib.sh"
# An upload waits up to meta.video_ready_timeout (15 min) for Meta to process the videos, so the default 10 minutes
# systemd gives a job would kill a big one half way: one hour.
START_TIMEOUT_SEC=3600 install_daily_timer metaads-publish metaads.publish publish-hour \
  "publishing of the ads that wait in the database" "uploads ads for real" "${1:-}"
