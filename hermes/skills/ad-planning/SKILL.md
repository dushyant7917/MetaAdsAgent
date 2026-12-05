---
name: ad-planning
description: How many new ads to create today, from the monthly budget. Use when the owner asks how many ads to make, what the budget allows, or how the month's spend stands.
---

# Planning how many new ads to make

Read-only: `plan_new_ads` creates and changes nothing. Call it with no arguments whenever the owner asks how many
new ads to create (today, this week, "what does the budget allow"), or how the monthly budget stands.

If it returns `error`, pass the reason on in plain words (for example the monthly budget is not set in the settings).

Answer from its numbers only, never from your own estimate:
1. The headline: `new_ads_total` new ads, to be uploaded for the launch on `launch_day` (new ads start spending at
   the next {{meta.start_hour_ist}}:00 IST, so today's spending is not theirs).
2. Why, in two or three lines: `budget_left_inr` of `monthly_budget_inr`, `committed_by_running_adsets_inr` that
   the running ad sets will still spend, `reserve_inr` held back, over `launch_days_left` launch days, at about
   `expected_cost_per_new_ad_inr` per new ad. If `notes` mention a cold start or a cap, say so.
3. Per language in `campaigns` with `new_ads` above 0: that many ads, each a brand-new hook on the default body, of which
   `new_hook_video_ads` as video ads and `new_hook_image_ads` as image ads (the format that has been winning gets more:
   `format_reason`, `format_stats`). New ads always get a new hook: never suggest a winning hook on a new body.
   For an ad-hoc question you write nothing for them; the owner supplies the hook texts.
4. If asked, `at_risk_adsets` (about to be paused, with days left) and `scaling_winners` (doing well, will get
   budget raises).

The daily {{schedules.daily_plan_ist}} IST plan sends new hooks written by you, and the owner picks the languages for each: see the
`ad-daily-plan` skill, and if a plan is waiting (`get_ad_plan`) point the owner to it.

Do not create anything because of this answer. If the owner then says to go ahead, ask for the hook texts (spoken, and
thumbnail if different) and the format, then follow the `ad-creation` skill.
