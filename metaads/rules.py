"""The fixed pause and raise rules, as pure functions of an ad set's numbers.

metaads.autopause and metaads.budget apply them to Meta, metaads.planning replays them to forecast spend, so the
forecast cannot drift from what the timers actually do.
"""
from __future__ import annotations

from math import ceil

from .config import Settings, deep_merge
from .money import rs

DEFAULT_PROFILE = "default"


def profile_rules(autopause, name: str) -> Settings:
    """The pause values of a campaign whose `rules` is `name`: the `autopause` values themselves ("default"), or those
    with the profile `autopause.profiles.<name>` laid over them."""
    base = {k: v for k, v in autopause.to_dict().items() if k != "profiles"}
    if name == DEFAULT_PROFILE:
        return Settings(base)
    profiles = autopause.get("profiles") or {}
    if name not in profiles:
        raise KeyError(f"autopause.profiles has no rule profile {name!r}")
    return Settings(deep_merge(base, profiles[name] or {}))


def evaluate(results: int, spend: float, rules, age_hours: float | None = None) -> str | None:
    """Reason to pause (in plain words, it goes into the alert), or None. Only the band with the highest results bound
    that matches is considered. `age_hours` (how long the ad has existed; only given for ads, which are paused one by
    one) adds one rule: an ad that is old enough but has been given almost no spend (a campaign budget Meta spread
    over other ads) is stopped after `starved_after_hours`."""
    if age_hours is not None:
        starved_after = rules.get("starved_after_hours")
        if starved_after is not None and age_hours >= starved_after and results == 0 and spend < rules.starved_below_spend:
            return (f"no results and only {rs(spend)} spent in {age_hours:.0f} hours: it is not being given any budget "
                    f"(the limit is {rs(rules.starved_below_spend)} after {starved_after} hours)")
    if results == 0:
        if spend > rules.zero_results_max_spend:
            return f"no results after spending {rs(spend)} (the limit is {rs(rules.zero_results_max_spend)})"
        return None
    cpr = spend / results
    for min_results, max_cpr in sorted(rules.cpr_bands, reverse=True):
        if results >= min_results:
            if cpr > max_cpr:
                return (f"cost per result {rs(cpr)} is above the {rs(max_cpr)} limit for ad sets with "
                        f"{min_results}+ results (this one has {results})")
            return None
    return None


def ready_to_scale(results: int, spend: float, pause_rules, min_results: int) -> bool:
    """A test ad is ready to move to a scale campaign: it reached `min_results` and the pause rules would not stop it
    (its cost per result is still within the limit of its band)."""
    return results >= min_results and evaluate(results, spend, pause_rules) is None


def scale_ads_needed(daily_budget: int | None, min_ads: int, max_budget_per_ad: int | None) -> int:
    """Live ads a scale campaign needs for its fixed daily budget: the budget divided by the most one ad should be
    given a day, never fewer than `min_ads`. Without a limit per ad, or when the campaign has no daily budget
    (all amounts in paise), only `min_ads` applies."""
    if not daily_budget or not max_budget_per_ad:
        return min_ads
    return max(min_ads, ceil(daily_budget / max_budget_per_ad))


def decide(results: int, last_increase: float | None, now: float, rules) -> str | None:
    """Reason to raise the budget (in plain words, it goes into the alert), or None."""
    if last_increase is not None:
        hours = (now - last_increase) / 3600
        if hours >= rules.min_hours_between:
            return f"{hours:.0f} hours since its last raise (it is raised again after {rules.min_hours_between} hours)"
        return None
    if results >= rules.min_results_first_increase:
        return f"{results} results and never raised before (the first raise is at {rules.min_results_first_increase} results)"
    return None


def new_budget(old: int, rules) -> int:
    """`old` raised by increase_pct, capped at max_daily_budget (paise)."""
    return min(round(old * (1 + rules.increase_pct / 100)), int(rules.max_daily_budget))
