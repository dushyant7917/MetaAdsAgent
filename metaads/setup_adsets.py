"""Create the ad sets (one per language) that the ads of a test or scale campaign go into.

Ads of a campaign whose ads are managed one by one (unit `ad`) all go into one ad set per language, made once. This
makes the missing ones: for each active such campaign of an app, every language of ad_planning.languages that its
`adsets:` in config/accounts.yaml does not list yet. An ad set of a CBO campaign gets no budget (the campaign has it),
one of an ABO campaign gets meta.daily_budget. The targeting is the language's states, as for every other ad set. A CBO
campaign keeps its bid strategy (set in Meta); when that is a cost cap its ad sets get the app's target cost per result
(meta.cost_per_result_goal) as the cap, as Meta wants it on the ad set; an ABO ad set bids lowest cost.

It never edits accounts.yaml (that would lose your comments): it prints the `adsets:` lines to paste. Dry run by
default; `--apply` creates them in ONE batch call. Run it again after pasting: nothing is left to create.

  python -m metaads.setup_adsets [--account KEY] [--campaign KEY] [--languages hi,ta] [--apply]
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Callable, Mapping

from .accounts import BUDGET_CBO, Account, Campaign, get_account
from .config import Settings, resolve_path
from .meta import (GraphClient, GraphError, adset_op, build_adset_fields, build_targeting, default_start_time,
                   resolve_region_keys)
from .money import paise_to_inr, rs

log = logging.getLogger("metaads.setup_adsets")


def ad_set_label(language: str, campaign_key: str) -> str:
    return f"{language} | {campaign_key}"


def missing_languages(account: Account, campaign: Campaign, only: list[str] | None) -> list[str]:
    wanted = only or list(account.settings.ad_planning.languages)
    return [code for code in wanted if code not in campaign.adsets]


def plan(account: Account, campaign_key: str | None, only: list[str] | None) -> list[tuple[Campaign, list[str]]]:
    """(campaign, language codes that need an ad set), for the active campaigns whose ads share ad sets."""
    campaigns = [c for c in account.open_campaigns() if c.shares_adsets and campaign_key in (None, c.key)]
    if campaign_key and not campaigns:
        raise RuntimeError(f"{campaign_key!r} is not an active campaign of app {account.key!r} with one ad set per language")
    return [(c, codes) for c in campaigns if (codes := missing_languages(account, c, only))]


COST_CAP = "COST_CAP"


def cost_capped(client: GraphClient, wanted: list[tuple[Campaign, list[str]]]) -> set[str]:
    """Keys of the CBO campaigns among `wanted` whose bid strategy in Meta is a cost cap (one read)."""
    cbo = [c for c, _ in wanted if c.budget_type == BUDGET_CBO]
    if not cbo:
        return set()
    info = client.get("", ids=",".join(c.id for c in cbo), fields="bid_strategy")
    return {c.key for c in cbo if (info.get(c.id) or {}).get("bid_strategy") == COST_CAP}


def create(account: Account, client: GraphClient, wanted: list[tuple[Campaign, list[str]]],
           capped: set[str], now: datetime) -> dict[str, dict[str, str]]:
    """Make the ad sets in one batch -> campaign key -> {language code: new ad set id}. Raises RuntimeError listing every
    ad set Meta refused (the others exist: the next run makes only what is still missing). `capped`: see cost_capped."""
    missing = account.missing_env(("APP_ID", "STORE_URL"))
    if missing:
        raise RuntimeError("Missing in .env: " + ", ".join(missing))
    cfg = account.settings.meta
    start = default_start_time(now, cfg.start_hour_ist)
    groups, owners, errors = [], {}, []
    for campaign, codes in wanted:
        for code in codes:
            keys = resolve_region_keys(client, resolve_path(cfg.regions_cache), cfg.country, cfg.language_states.get(code) or [])
            fields = build_adset_fields(cfg, ad_set_label(account.settings.languages[code], campaign.key), campaign.id, start,
                                        build_targeting(cfg, keys), account.env("APP_ID"), account.env("STORE_URL"),
                                        cost_cap=campaign.key in capped, campaign_budget=campaign.budget_type == BUDGET_CBO)
            name = f"adset_{len(groups)}"
            groups.append([adset_op(name, account.ad_account_id, fields)])
            owners[name] = (campaign.key, code)
    made: dict[str, dict[str, str]] = {}
    for name, result in client.batch(groups).items():
        key, code = owners[name]
        if result.ok:
            made.setdefault(key, {})[code] = result.id
        else:
            errors.append(f"{key} / {account.settings.languages[code]}: {result.error}")
    if errors:
        raise RuntimeError("Meta refused: " + "; ".join(errors) + (f". Created: {made}" if made else ""))
    return made


def yaml_lines(made: dict[str, dict[str, str]]) -> list[str]:
    return [f"  {key}: add to adsets: " + "{" + ", ".join(f'{code}: "{ad_set}"' for code, ad_set in ids.items()) + "}"
            for key, ids in made.items()]


def run(settings: Settings, environ: Mapping[str, str], account_key: str | None, campaign_key: str | None,
        only: list[str] | None, apply: bool, make_client: Callable[[Account], GraphClient] = Account.client,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc), out: Callable[[str], None] = print) -> int:
    account = get_account(settings, environ, account_key)
    wanted = plan(account, campaign_key, only)
    if not wanted:
        out(f"{account.key}: every ad set is listed, nothing to create")
        return 0
    client = make_client(account)
    capped = cost_capped(client, wanted)
    goal = account.settings.meta.cost_per_result_goal
    if capped and not goal:
        raise RuntimeError(f"{', '.join(sorted(capped))} bids with a cost cap in Meta, so its ad sets need the app's target "
                           f"cost per result (meta.cost_per_result_goal in `overrides` of config/accounts.yaml)")
    for campaign, codes in wanted:
        cap = f", each with a cost cap of {rs(paise_to_inr(goal))}" if campaign.key in capped else ""
        out(f"{account.key} / {campaign.key} ({campaign.budget_type}): {'creating' if apply else 'would create'} an ad set for "
            f"{', '.join(account.settings.languages[c] for c in codes)}{cap}")
    if not apply:
        out("Dry run: nothing was created. Add --apply to create them.")
        return 0
    made = create(account, client, wanted, capped, clock())
    out("Created. Put these in config/accounts.yaml:")
    for line in yaml_lines(made):
        out(line)
    return 0


def main(argv: list[str] | None = None) -> int:
    from .jobrunner import bootstrap
    parser = argparse.ArgumentParser(description="Create the per-language ad sets of test and scale campaigns.")
    parser.add_argument("--account", help="one app (default: the only one)")
    parser.add_argument("--campaign", help="one campaign key (default: every active campaign with one ad set per language)")
    parser.add_argument("--languages", help="language codes, comma separated (default: ad_planning.languages)")
    parser.add_argument("--apply", action="store_true", help="really create the ad sets (default: dry run)")
    args = parser.parse_args(argv)
    try:
        return run(bootstrap(), os.environ, args.account, args.campaign,
                   [c.strip() for c in args.languages.split(",")] if args.languages else None, args.apply)
    except (RuntimeError, GraphError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
