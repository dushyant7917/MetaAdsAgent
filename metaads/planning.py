"""How many new ads the rest of the month's budget can afford. Fixed rules only: no LLM. Read-only.

  budget left      = ad_planning.monthly_budget_inr - this month's spend of every campaign of the app (retired too)
  fixed budgets    = the daily budgets of the active test/scale campaigns (a CBO campaign's own, or the ad sets' of an ABO
                     one) x the days left: reserved FIRST, new ads in those campaigns cost nothing on top
  committed        = what the ACTIVE per-language ad sets will still spend (rest of today and onward): replayed in 2-hour steps
                     with the real pause rule (metaads.rules.evaluate) and raise rule (decide / new_budget), their
                     forward cost per result being the recent one, so a rising CPR gets them paused in the replay
  cost of a new ad = (1-p)*loser_cost + p*winner_cost, p being the smoothed share of ad sets that became winners
  new ads          = (left - committed - reserve) / cost, the reserve being a share of the budget left, spread over the launch days (from the next 06:00 IST start
                     to month end) and split per language, a language with more winning hooks getting more. Every new ad
                     has a new hook (on the default body), as a video or an image ad: the format that has been winning
                     gets more; one that has not won in ad_planning.format_give_up_after decided ad sets gets none

Meta calls per run: three reads (ad sets with lifetime insights, daily insights of the last days, this month's spend), plus,
for an app with test or scale campaigns, one read of their ads and one of their campaign budgets.
Run `python -m metaads.planning` for the JSON; the plan_new_ads MCP tool returns the same.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from .accounts import BUDGET_CBO, UNIT_AD, UNIT_ADSET, Account, Campaign, get_account
from .adaccount import (attribution_windows_param, campaign_daily_budgets, campaign_rows, fetch_ads, fetch_adsets, get_all,
                        insights_field, managed_rows, sum_action)
from .config import Settings
from .jobrunner import bootstrap
from .jobs import JobStore
from .meta import GraphClient, IST, default_start_time
from .money import paise_to_inr
from .performance import (Unit, format_reason, format_stats, hook_outcomes, image_share, is_win,
                          win_rate)
from .rules import decide, evaluate, new_budget
from .schedule import autopause_every, budget_increase_hour

log = logging.getLogger("metaads.planning")

ADSET_STATUSES = ("ACTIVE", "PAUSED")
DAY = timedelta(days=1)


class PlanningError(RuntimeError):
    pass


@dataclass
class FixedBudget:
    campaign: str                    # key
    daily_inr: float                 # what the campaign is set to spend a day, whatever its ads do


@dataclass
class Room:
    """What a test campaign can still take: None = no limit configured (ad_planning.test_campaigns)."""
    campaign: str
    by_language: dict[str, int | None]   # language code -> new ads its ad set can take
    total: int | None                    # new ads the whole campaign can take for its budget


@dataclass
class Inputs:
    now: datetime
    languages: list[str]                             # names of the per-language campaigns' languages
    spent_mtd: float
    adsets: list[Unit]                               # ad sets of per-language campaigns and ads of test/scale ones
    videos_made_today: int
    fixed: list[FixedBudget] = field(default_factory=list)
    rooms: list[Room] = field(default_factory=list)


@dataclass
class Projection:
    adset: Unit
    committed: float                # Rs still to be spent
    paused_at: datetime | None      # when the pause rule would stop it; None = runs to month end
    raises: int                     # budget raises the raise rule would make by month end


# ---------------- time ----------------

def launch_day(now: datetime, settings: Settings) -> date:
    """The day new ads start spending: the date of the uploader's next start time."""
    return datetime.fromisoformat(default_start_time(now, settings.meta.start_hour_ist)).date()


def launch_days_left(now: datetime, settings: Settings) -> int:
    """Days from the launch day through the end of the month; 0 when the launch falls in the next month."""
    day, today = launch_day(now, settings), now.astimezone(IST).date()
    if (day.year, day.month) != (today.year, today.month):
        return 0
    return (month_end(now) - datetime(day.year, day.month, day.day, tzinfo=IST)).days


def month_end(now: datetime) -> datetime:
    """Midnight IST that ends the current month."""
    ist = now.astimezone(IST)
    first = datetime(ist.year, ist.month, 1, tzinfo=IST)
    return (first + timedelta(days=32)).replace(day=1)


def next_midnight(t: datetime) -> datetime:
    ist = t.astimezone(IST)
    return datetime(ist.year, ist.month, ist.day, tzinfo=IST) + DAY


# ---------------- forecast of the ad sets already running ----------------

def project(a: Unit, now: datetime, end: datetime, settings: Settings) -> Projection:
    """Replay `a` from now to `end` in steps of the auto-pause interval, with the pause and raise rules of the timers,
    the raise being checked once a day from settings.schedules.budget_increase_hour_ist."""
    pause_rules, raise_rules = settings.autopause, settings.budget_increase
    step, raise_hour = autopause_every(settings), budget_increase_hour(settings)
    budget = a.daily_budget
    daily = paise_to_inr(budget) if budget else (a.recent_spend or paise_to_inr(settings.meta.daily_budget))
    delivery = min(1.0, a.recent_spend / daily) if a.recent_spend is not None else 1.0    # share of the budget it spends
    if a.recent_spend is None:
        recent_cpr = a.cpr                                                                  # no recent data: lifetime
    else:
        recent_cpr = a.recent_spend / a.recent_results if a.recent_results else None
    spend, results, committed, raises = a.spend, float(a.results), 0.0, 0
    last_raise = a.last_raise
    if evaluate(int(results), spend, pause_rules):
        return Projection(a, 0.0, now, 0)                                                   # the next autopause stops it
    today_end = next_midnight(now)
    today_left = max(0.0, daily * delivery - a.spend_today)
    raise_checked = now.astimezone(IST).date() if now.astimezone(IST).hour >= raise_hour else None
    t = now
    while t < end:
        nxt = min(t + step, end, next_midnight(t))
        if t < today_end:
            step_spend = today_left * ((nxt - t) / (today_end - now))
        else:
            step_spend = daily * delivery * ((nxt - t) / DAY)
        spend, committed, t = spend + step_spend, committed + step_spend, nxt
        if recent_cpr:
            results += step_spend / recent_cpr
        ist = t.astimezone(IST)
        if budget and ist.hour >= raise_hour and ist.date() != raise_checked:
            raise_checked = ist.date()
            if decide(int(results), last_raise, t.timestamp(), raise_rules):
                raised = new_budget(budget, raise_rules)
                if raised > budget:
                    budget, daily, last_raise, raises = raised, paise_to_inr(raised), t.timestamp(), raises + 1
        if evaluate(int(results), spend, pause_rules):
            return Projection(a, committed, t, raises)
    return Projection(a, committed, None, raises)


# ---------------- what a new ad costs ----------------

def cost_of_new_ad(adsets: list[Unit], launch_days: int, settings: Settings) -> tuple[float, float, int]:
    """(expected cost Rs, win rate, ad sets with a decided outcome). Decided = paused (a loser unless it won first), or a win."""
    cfg = settings.ad_planning
    p, decided = win_rate(adsets, settings)
    losers = [a.spend for a in adsets if a.kind == UNIT_ADSET and not a.active and not is_win(a, settings)]    # what a new ad set costs
    loser_cost = sum(losers) / len(losers) if losers else float(cfg.default_loser_spend_inr)
    winner_cost = paise_to_inr(settings.meta.daily_budget) * min(launch_days, cfg.winner_horizon_days)
    return (1 - p) * loser_cost + p * winner_cost, p, decided


# ---------------- who gets the new ads ----------------

def language_rank(settings: Settings) -> Callable[[str], tuple[int, str]]:
    """Sort key for language names: the configured tie_break_order first, then the rest alphabetically."""
    order = []
    for code in settings.ad_planning.tie_break_order:
        if code not in settings.languages:
            raise PlanningError(f"ad_planning.tie_break_order: unknown language code {code!r}")
        order.append(settings.languages[code])
    return lambda name: (order.index(name) if name in order else len(order), name)


def allocate(total: int, weights: dict[str, float], rank: Callable[[str], object] = str) -> dict[str, int]:
    """Split `total` by weight into whole numbers that add up to `total` (largest remainder; ties go by `rank`)."""
    scale = sum(weights.values())
    raw = {k: total * w / scale for k, w in weights.items()}
    out = {k: math.floor(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: (-(raw[k] - out[k]), rank(k)))[:total - sum(out.values())]:
        out[k] += 1
    return out


def inr(x: float) -> float:
    return round(x, 2)


# ---------------- the plan ----------------

def reserve_pct(now: datetime, settings: Settings) -> float:
    """Share of the budget left that is held back: larger early in the month, smaller in the last week."""
    cfg = settings.ad_planning
    return cfg.late_reserve_pct if now.astimezone(IST).day >= cfg.late_month_from_day else cfg.reserve_pct


def require_monthly_budget(settings: Settings) -> float:
    budget = float(settings.ad_planning.get("monthly_budget_inr") or 0)
    if budget <= 0:
        raise PlanningError("ad_planning.monthly_budget_inr is not set in config/settings.yaml")
    return budget


def build_plan(inp: Inputs, settings: Settings) -> dict:
    cfg = settings.ad_planning
    monthly = require_monthly_budget(settings)
    tax = 1.0 + float(cfg.get("gst_pct", 0) or 0) / 100.0
    fresh_daily = paise_to_inr(settings.meta.daily_budget)
    notes: list[str] = []

    spent_mtd = inp.spent_mtd * tax
    remaining = monthly - spent_mtd
    days = launch_days_left(inp.now, settings)
    end = month_end(inp.now)
    projections = [project(a, inp.now, end, settings) for a in inp.adsets if a.active and a.kind == UNIT_ADSET]
    committed = sum(p.committed for p in projections) * tax
    days_left = (end - inp.now) / DAY
    fixed = [{"campaign": f.campaign, "daily_inr": inr(f.daily_inr), "committed_inr": inr(f.daily_inr * days_left * tax)}
             for f in inp.fixed]
    fixed_total = sum(f.daily_inr for f in inp.fixed) * days_left * tax
    reserve = max(0.0, remaining) * reserve_pct(inp.now, settings) / 100
    free = remaining - committed - fixed_total - reserve
    cost_net, pooled_win_rate, decided = cost_of_new_ad(inp.adsets, days, settings)
    cost = cost_net * tax

    total = 0
    if days == 0:
        notes.append("The next launch falls in next month, so it is paid from next month's budget: no new ads now.")
    elif free > 0 and cost > 0:
        affordable = free / cost
        total = min(math.ceil(affordable / days), math.floor(affordable), cfg.max_new_per_day)
    if fixed_total and remaining - fixed_total - committed < 0:
        notes.append(f"The fixed daily budgets of {', '.join(f.campaign for f in inp.fixed)} (Rs {inr(fixed_total):,.0f} "
                     f"for the rest of the month) already use more than the month's budget left.")
    if days and total == 0:
        notes.append("The budget left after the running ad sets and the reserve does not cover another ad.")
    if decided < cfg.prior_weight:
        notes.append(f"Only {decided} ad sets have a decided outcome yet, so the win rate leans on the configured "
                     f"prior ({cfg.prior_win_rate:.0%}) and will sharpen as results come in.")

    languages = inp.languages
    if "languages" in cfg:
        wanted = [settings.languages.get(c, c) for c in cfg.languages]
        languages = [l for l in languages if l in wanted]
    winning_hooks = {lang: len({a.hook for a in inp.adsets if a.language == lang and a.hook and is_win(a, settings)})
                     for lang in languages}
    rank = language_rank(settings)
    shares = allocate(total, {lang: 1 + winning_hooks[lang] for lang in languages}, rank)
    order = sorted(languages, key=lambda l: (-shares[l], rank(l)))
    # Ads come as video or image ads, split purely by win rate (a format that has not won at all is dropped:
    # image_share). Rounded once over all languages, then spread by who has the most new ads.
    stats = format_stats(inp.adsets, settings)
    share = image_share(stats, settings)
    images = (allocate(round(total * share), {lang: n for lang, n in shares.items() if n}, rank) if total else {})
    video_room = max(0, settings.limits.daily_video_cap - inp.videos_made_today)
    campaigns_out, planned = [], 0
    for lang in order:
        count = shares[lang]
        image = images.get(lang, 0)
        video = count - image
        if video > video_room and share == 0:                    # image ads do not win: fewer ads, not image ads for the sake of it
            notes.append(f"{lang}: {video - video_room} new hooks dropped, the daily video cap "
                         f"({settings.limits.daily_video_cap}) is reached and image ads have not won.")
            count, video = count - (video - video_room), video_room
        elif video > video_room:                                 # only videos cost a Veo call, and the day's cap is shared
            image, video = image + video - video_room, video_room
            notes.append(f"{lang}: some new hooks became image ads because of the daily video cap "
                         f"({settings.limits.daily_video_cap}).")
        video_room -= video
        planned += count
        campaigns_out.append({"language": lang, "new_ads": count, "new_hook_video_ads": video, "new_hook_image_ads": image})

    paused = sorted((p for p in projections if p.paused_at), key=lambda p: p.paused_at)
    return {
        "as_of": inp.now.astimezone(IST).isoformat(timespec="minutes"),
        "monthly_budget_inr": inr(monthly),
        "spent_this_month_inr": inr(spent_mtd),
        "net_spent_this_month_inr": inr(inp.spent_mtd),
        "gst_pct": float(cfg.get("gst_pct", 0) or 0),
        "budget_left_inr": inr(remaining),
        "launch_day": launch_day(inp.now, settings).isoformat(),
        "launch_days_left": days,
        "committed_by_running_adsets_inr": inr(committed),
        "fixed_budgets": fixed,
        "committed_by_fixed_budgets_inr": inr(fixed_total),
        "rooms": [{"campaign": r.campaign, "total": r.total, "by_language": r.by_language} for r in inp.rooms],
        "reserve_inr": inr(reserve),
        "free_for_new_ads_inr": inr(free),
        "new_adset_daily_budget_inr": inr(fresh_daily),
        "expected_cost_per_new_ad_inr": inr(cost),
        "win_rate": round(pooled_win_rate, 3),
        "new_ads_total": planned,
        "format_stats": stats,
        "format_reason": format_reason(stats, share),
        "campaigns": campaigns_out,
        "scaling_winners": [{"adset": p.adset.name, "language": p.adset.language, "results": p.adset.results,
                             "cpr_inr": inr(p.adset.cpr) if p.adset.cpr else None, "raises_forecast": p.raises}
                            for p in projections if p.paused_at is None and (p.raises or p.adset.last_raise)],
        "at_risk_adsets": [{"adset": p.adset.name, "language": p.adset.language, "results": p.adset.results,
                            "spend_inr": inr(p.adset.spend), "paused_in_days": round((p.paused_at - inp.now) / DAY, 1)}
                           for p in paused],
        "notes": notes,
    }


# ---------------- reading Meta and the jobs database ----------------

def room_of(campaign: Campaign, live: dict[str, int], daily_budget_inr: float | None, settings: Settings) -> Room:
    """What a test campaign can still take, from ad_planning.test_campaigns: `live` = its live ads per language code.
    A limit that is not configured (null) leaves that part open (None)."""
    cfg = settings.ad_planning.test_campaigns
    per_adset, per_ad = cfg.max_ads_per_adset, cfg.min_daily_spend_per_ad_inr
    by_language = {code: (max(0, per_adset - live.get(code, 0)) if per_adset else None) for code in campaign.adsets}
    total = max(0, math.floor(daily_budget_inr / per_ad) - sum(live.values())) if per_ad and daily_budget_inr else None
    return Room(campaign.key, by_language, total)


class Planner:
    def __init__(self, settings: Settings, client: GraphClient, account_id: str, campaigns: dict[str, str],
                 store: JobStore, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 account: Account | None = None):
        """`campaigns`: campaign id -> language name of the per-language campaigns. `account` adds the test and scale
        campaigns: their spend counts, their fixed budgets are reserved and their ads are part of what is learned."""
        self.s, self.client, self.account_id, self.campaigns, self.store, self.clock = (
            settings, client, account_id, campaigns, store, clock)
        self.account = account

    @classmethod
    def for_account(cls, account: Account, store: JobStore,
                    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> "Planner":
        """The planner of one app: its settings, its Meta client, its campaigns. RuntimeError when .env lacks a value
        or the app has no active campaign."""
        account.require_campaigns()
        return cls(account.settings, account.client(), account.ad_account_id, account.language_by_campaign(), store, clock,
                   account=account)

    def run(self) -> dict:
        require_monthly_budget(self.s)                               # before any Meta call
        return build_plan(self.collect(self.clock()), self.s)

    def hook_performance(self, language_code: str | None = None) -> dict:
        """Hooks that won and hooks that kept failing, with both texts and numbers (one read of Meta plus the jobs
        database), and how image and video ads compare. For writing new hooks from evidence."""
        adsets = self.collect(self.clock()).adsets
        name = self.s.languages[language_code] if language_code else None
        return {**hook_outcomes(adsets, self.s, name), "format_stats": format_stats(adsets, self.s)}

    def _insights(self, campaign_ids: list[str] | None = None, **params: str) -> list[dict]:
        managed = json.dumps([{"field": "campaign.id", "operator": "IN", "value": campaign_ids or list(self.campaigns)}])
        return get_all(self.client, f"act_{self.account_id}/insights", filtering=managed, **params)

    def _spend_campaign_ids(self) -> list[str]:
        """Every campaign whose spend counts for the month: the per-language ones and all the app lists, retired too."""
        listed = [c.id for c in self.account.campaigns] if self.account else []
        return list(dict.fromkeys([*self.campaigns, *listed]))

    def _adset_fields(self) -> str:
        rules = self.s.autopause
        return (f"id,name,campaign_id,effective_status,daily_budget,"
                f"{insights_field(self.s, f'spend,{rules.metric_field}')}")

    def _adset(self, language: str, row: dict, insight: dict, job: dict | None, last_raise: float | None,
               recent_spend: float | None, recent_results: float, spend_today: float) -> Unit:
        """An ad set from its Meta row, its lifetime insight, the job behind it and its delivery of the last days."""
        rules = self.s.autopause
        return Unit(
            id=str(row["id"]), name=row.get("name", ""), language=language, active=row.get("effective_status") == "ACTIVE",
            daily_budget=int(row["daily_budget"]) if str(row.get("daily_budget") or "").isdigit() else None,
            spend=float(insight.get("spend") or 0),
            results=sum_action(insight.get(rules.metric_field), rules.result_action_type),
            recent_spend=recent_spend, recent_results=recent_results, spend_today=spend_today, last_raise=last_raise,
            hook=(job["language"], job["spoken_text"], job["thumbnail_text"]) if job else None,
            made=job["created"] if job else 0.0, ad_format=job["ad_format"] if job else None,
            body=job["body"] if job else None)

    def collect(self, now: datetime) -> Inputs:
        rules = self.s.autopause
        today = now.astimezone(IST).date()
        window = {"since": (today - timedelta(days=self.s.ad_planning.trend_days)).isoformat(), "until": today.isoformat()}
        daily: dict[str, list[dict]] = {}
        for r in [] if not self.campaigns else self._insights(level="adset", time_increment="1", time_range=json.dumps(window),
                                fields=f"adset_id,spend,{rules.metric_field}",
                                action_attribution_windows=attribution_windows_param(self.s)):
            daily.setdefault(str(r["adset_id"]), []).append(r)
        month = self._insights(self._spend_campaign_ids(), level="campaign", date_preset="this_month", fields="campaign_id,spend")
        uploaded = self.store.uploaded_jobs()
        by_ad_set = {j["adset_id"]: j for j in uploaded if not self._per_ad(j.get("campaign_id"))}
        last_raise = self.store.last_budget_increases()

        adsets = []
        rows = fetch_adsets(self.client, self.account_id, self._adset_fields(), ADSET_STATUSES)
        for language, row, insight in managed_rows(rows, self.campaigns):
            adset_id = str(row["id"])
            full = [r for r in daily.get(adset_id, []) if r["date_start"] < today.isoformat()]
            spend_today = sum(float(r.get("spend") or 0) for r in daily.get(adset_id, []) if r["date_start"] == today.isoformat())
            adsets.append(self._adset(
                language, row, insight, by_ad_set.get(adset_id), last_raise.get(adset_id),
                recent_spend=sum(float(r.get("spend") or 0) for r in full) / len(full) if full else None,
                recent_results=sum(sum_action(r.get(rules.metric_field), rules.result_action_type) for r in full) / len(full)
                if full else 0.0,
                spend_today=spend_today))
        fixed, rooms = [], []
        if self.account:
            ads, live = self._ads(uploaded)
            adsets += ads
            fixed, rooms = self._fixed_budgets(rows, live)
        return Inputs(now=now, languages=sorted(set(self.campaigns.values())), spent_mtd=sum(float(r.get("spend") or 0) for r in month), adsets=adsets,
                      videos_made_today=self.store.videos_made_today(), fixed=fixed, rooms=rooms)

    def _per_ad(self, campaign_id: str | None) -> bool:
        """True when the campaign's ads share ad sets, so a job is found by its ad, not by its ad set."""
        return bool(self.account) and any(c.id == campaign_id and c.shares_adsets for c in self.account.campaigns)

    def _ads(self, uploaded: list[dict]) -> tuple[list[Unit], dict[str, dict[str, int]]]:
        """(the ads of the test and scale campaigns as units, live ads per campaign key and language code). One read."""
        account = self.account
        campaigns = [c for c in account.campaigns if c.shares_adsets and c.key not in account.promotion_targets()]
        if not campaigns:                      # a scale ad is the copy of a test ad: counting both would count a hook twice
            return [], {}
        rules = self.s.autopause
        jobs = {j["ad_id"]: j for j in uploaded if j.get("ad_id") and self._per_ad(j.get("campaign_id"))}
        fields = f"id,name,campaign_id,adset_id,effective_status,{insights_field(self.s, f'spend,{rules.metric_field}')}"
        units, live = [], {c.key: {} for c in campaigns}
        for language, campaign, row, insight in campaign_rows(account, fetch_ads(self.client, self.account_id, fields, ADSET_STATUSES),
                                                              campaigns, "adset_id"):
            active = row.get("effective_status") == "ACTIVE"
            job = jobs.get(str(row["id"]))
            if active:
                code = account.language_code(campaign, str(row.get("adset_id")))
                live[campaign.key][code] = live[campaign.key].get(code, 0) + 1
            units.append(Unit(
                id=str(row["id"]), name=row.get("name", ""), language=language, active=active, daily_budget=None,
                spend=float(insight.get("spend") or 0), results=sum_action(insight.get(rules.metric_field), rules.result_action_type),
                recent_spend=None, recent_results=0.0, spend_today=0.0, last_raise=None,
                hook=(job["language"], job["spoken_text"], job["thumbnail_text"]) if job else None,
                made=job["created"] if job else 0.0, ad_format=job["ad_format"] if job else None,
                body=job["body"] if job else None, kind=UNIT_AD, campaign=campaign.key))
        return units, live

    def _fixed_budgets(self, adset_rows: list[dict], live: dict[str, dict[str, int]]) -> tuple[list[FixedBudget], list[Room]]:
        """The daily budgets the active test/scale campaigns spend whatever their ads do, and the room test campaigns have."""
        open_ones = [c for c in self.account.open_campaigns() if c.shares_adsets]
        if not open_ones:
            return [], []
        budgets = campaign_daily_budgets(self.client, [c for c in open_ones if c.budget_type == BUDGET_CBO])
        fixed, rooms, targets = [], [], self.account.promotion_targets()
        for c in open_ones:
            if c.budget_type == BUDGET_CBO:
                daily = paise_to_inr(budgets.get(c.id, 0))
            else:                                           # ABO: each ad set has its own budget
                daily = sum(paise_to_inr(int(r["daily_budget"])) for r in adset_rows
                            if str(r.get("campaign_id")) == c.id and r.get("effective_status") == "ACTIVE"
                            and str(r.get("daily_budget") or "").isdigit())
            fixed.append(FixedBudget(c.key, daily))
            if c.key not in targets:                        # a scale campaign takes no new ads, only winners
                rooms.append(room_of(c, live.get(c.key, {}), daily, self.s))
        return fixed, rooms


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="The budget plan for new ads (JSON).")
    parser.add_argument("--account", help="the app (default: the only one)")
    args = parser.parse_args(argv)
    settings = bootstrap()
    try:
        account = get_account(settings, os.environ, args.account)
        plan = Planner.for_account(account, JobStore.for_settings(account.settings)).run()
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(plan, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
