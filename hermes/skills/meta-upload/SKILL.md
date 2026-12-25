---
name: meta-upload
description: Upload finished ads to Meta (ad sets and ads). Use when the owner asks to upload, publish or put ads on Meta, or asks if an ad is already there.
---

# Uploading ads to Meta

Only for ads the owner approved in the `ad-review` loop, or when the owner asks directly ("upload these", "put the
Tamil one on Meta"). It creates ACTIVE ad sets that start spending, so never do it on your own after creating ads.
`upload_ads` marks the ads approved, so they stop waiting for review.

Video ads upload as a video, image ads (a single 4:5 picture) as an image ad; `upload_ads` handles both the same way.
Meta ad text and headline are the ad's `spoken_text`.

1. Find the ads: the batch the owner replied to or named (`batch_id`), or specific ads via `list_ads` (`job_ids`).
   Every ad's caption ends with `id <job_id>`: when the owner replies to an ad, use that id as the `job_id`.
   `list_ads` shows `meta_status` / `meta_ad_id`: ads already on Meta are skipped automatically.
2. Call `upload_ads(batch_id=...)` or `upload_ads(job_ids=[...])`. Ad sets start at the next {{meta.start_hour_ist}}:00 IST by default; pass `start_time` (e.g. `2026-11-03T09:00`, IST) only when
   the owner names a start time. Add `dry_run=true` only if the owner wants to
   see what would be sent first.
   By default ad sets have **no target CPR** (lowest cost bidding). Only when the owner explicitly says to upload "with target CPR"
   (or with the cost cap), pass `cost_cap=true`. Never add it on your own and don't ask about it: no mention means no target CPR.
   Where the ads go: an app can have several campaigns for a language (a per-language campaign, a test campaign). When
   the owner says where ("to test", "to the per-language campaign"), pass that name as `campaign`. If the owner did not
   and `upload_ads` answers `started: false` asking where the ads should go, ask the owner which one: never choose
   yourself. A test campaign takes only the ad (its ad set per language already exists); a scale campaign never takes new
   ads, winners are moved there by a timer. An upload to a test campaign cannot use `cost_cap`.
3. If it returns `started: true`: one short line ("Uploading 3 ads to Meta"). The result arrives in the chat by
   itself (ad set and ad ids per ad, or the reason one failed). Use `get_upload_status(upload_id)` only when asked.
   Ads for a test campaign are not sent at once: the answer lists them as `scheduled` with `publish_at`. They are uploaded
   by a daily job at {{schedules.publish_hour_ist}}:00 IST, so they start running early in the morning. Say so ("3 ads are
   scheduled: they go to Meta at {{schedules.publish_hour_ist}}:00 IST"); the usual result message comes then. Pass
   `publish_now=true` only when the owner asks for them to go on Meta right now. Such an ad can still be dropped
   (`drop_ads`) until then.
4. If `started: false`, pass on the `error` (an unfinished ad, a language with no campaign, a missing .env value).
5. If an upload failed, tell the owner the reason and offer to try again: calling `upload_ads` again for the same
   ads continues where it stopped and creates nothing twice.

## Automatic changes after upload (not done by you)
Two timers outside Hermes change ad sets on their own by fixed rules. Auto-pause reports on Telegram only when it fails; the budget
increase reports on Telegram when it raises a budget. Do not
repeat or undo their work; if the owner asks, only explain it:
- Auto-pause, every {{schedules.autopause_every_hours}} hours: pauses an ACTIVE ad set with no results once it has spent too much, or whose cost per
  result is above the limit for its number of results.
- Budget increase, daily at {{schedules.budget_increase_hour_ist}}:00 IST: raises an ACTIVE ad set's daily budget by {{budget_increase.increase_pct}}% when {{budget_increase.min_hours_between}} hours have passed since
  its last increase, or, if never raised, once it has {{budget_increase.min_results_first_increase}} results. It never goes above the configured maximum.
