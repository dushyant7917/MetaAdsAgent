"""Reading the ad account: which campaigns this tool manages, the Meta client, ad sets with their insights.

Shared by the timers (metaads.autopause, metaads.budget), the planner (metaads.planning) and the uploader.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Iterator

from .accounts import Account, Campaign
from .config import Settings
from .meta import GraphClient, attribution_window

PAGE_SIZE = "100"


def insights_field(settings: Settings, metrics: str) -> str:
    """The `insights` field of an ad set read: lifetime `metrics`, conversions counted in the click window that new ad
    sets are attributed with (settings.meta.attribution_click_days). With one window requested Meta's `value` of a
    conversion is the count in exactly that window, which is what sum_action reads."""
    return f"insights.date_preset(maximum).action_attribution_windows([\"{attribution_window(settings.meta)}\"]){{{metrics}}}"


def attribution_windows_param(settings: Settings) -> str:
    """The `action_attribution_windows` parameter of an /insights request, the same window as insights_field."""
    return json.dumps([attribution_window(settings.meta)])


def sum_action(actions: list[dict] | None, action_type: str) -> int:
    """Total of one action type in a Graph `actions`/`conversions` list."""
    total = 0.0
    for a in actions or []:
        if a.get("action_type") == action_type:
            try:
                total += float(a.get("value"))
            except (TypeError, ValueError):
                continue
    return round(total)


def get_all(client: GraphClient, path: str, **params: str) -> list[dict]:
    """Every row of a Graph list endpoint: one call, more only when it has more than PAGE_SIZE rows."""
    params = {"limit": PAGE_SIZE, **params}
    rows: list[dict] = []
    while True:
        data = client.get(path, **params)
        rows += data.get("data") or []
        paging = data.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not (paging.get("next") and after):
            return rows
        params["after"] = after


def effective_status_filter(statuses: tuple[str, ...]) -> str:
    return json.dumps([{"field": "effective_status", "operator": "IN", "value": list(statuses)}])


def fetch_adsets(client: GraphClient, account_id: str, fields: str, statuses: tuple[str, ...] = ("ACTIVE",)) -> list[dict]:
    """Account-level ad set read for the given effective statuses."""
    return get_all(client, f"act_{account_id}/adsets", fields=fields, filtering=effective_status_filter(statuses))


def fetch_ads(client: GraphClient, account_id: str, fields: str, statuses: tuple[str, ...] = ("ACTIVE",)) -> list[dict]:
    """Account-level ad read for the given effective statuses (the ads, where fetch_adsets reads the ad sets)."""
    return get_all(client, f"act_{account_id}/ads", fields=fields, filtering=effective_status_filter(statuses))


def campaign_daily_budgets(client: GraphClient, campaigns: list[Campaign]) -> dict[str, int]:
    """Campaign id -> daily budget in paise of the campaigns that have one (one read; none without campaigns)."""
    if not campaigns:
        return {}
    info = client.get("", ids=",".join(c.id for c in campaigns), fields="daily_budget")
    return {c.id: int(info[c.id]["daily_budget"]) for c in campaigns
            if str((info.get(c.id) or {}).get("daily_budget") or "").isdigit()}


def first_insight(row: dict) -> dict:
    """The single nested `insights` row of an ad set (empty when it has no delivery yet)."""
    return ((row.get("insights") or {}).get("data") or [{}])[0]


def campaign_rows(account: Account, rows: list[dict], campaigns: list[Campaign],
                  adset_field: str) -> Iterator[tuple[str, Campaign, dict, dict]]:
    """(language name, campaign, row, its insight) for the ad sets or ads that are in one of `campaigns`; rows of other
    campaigns are skipped. `adset_field` is where a row has its ad set's id: "id" for an ad set, "adset_id" for an ad."""
    by_id = {c.id: c for c in campaigns}
    for row in rows:
        campaign = by_id.get(str(row.get("campaign_id")))
        if campaign is not None:
            yield account.language_name(campaign, str(row.get(adset_field))), campaign, row, first_insight(row)


def age_hours(row: dict, now: float) -> float | None:
    """Hours since the row's `created_time` (Graph writes it like 2026-12-18T10:20:30+0530); None when it has none."""
    created = row.get("created_time")
    if not created:
        return None
    return (now - datetime.strptime(created, "%Y-%m-%dT%H:%M:%S%z").timestamp()) / 3600


def managed_rows(rows: list[dict], campaigns: dict[str, str]) -> Iterator[tuple[str, dict, dict]]:
    """(language, ad set row, its insight) for the ad sets of managed campaigns; other campaigns are skipped."""
    for row in rows:
        language = campaigns.get(str(row.get("campaign_id")))
        if language is not None:
            yield language, row, first_insight(row)
