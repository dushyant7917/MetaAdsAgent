"""Daily job that moves test ads that won into their scale campaign. Fixed rules only: no Hermes, no LLM.

A test ad (a campaign with `promote_to` in config/accounts.yaml) is READY when it has at least
ad_planning.performing_min_results results and the autopause rules would not stop it (metaads.rules.ready_to_scale).
Ready ads are moved only when the scale campaign would then have enough live ads: its daily budget divided by
promotion.max_daily_budget_per_scale_ad, never fewer than promotion.min_scale_ads (a campaign budget needs several ads
to spend on). Until then they keep running (and being checked by autopause) in the
test campaign.

"Moving" makes a NEW ad in the scale campaign's ad set of the same language from the SAME creative, so the post, its
comments and likes stay, and pauses the test ad (an ad cannot be moved between ad sets in Meta). Meta calls per app and
run: ONE read (every ACTIVE ad of the account with its lifetime results and creative) and, when something is due and
--apply is given, one batch that creates the ads (a second one for any Meta refuses to build from the creative, which
are built from the post instead) and one batch that pauses the originals. Each move is written to the `promotions`
table of the jobs database BEFORE its original is paused, so a run that stops half way never moves an ad twice and the
next run pauses the originals still running. A run that stopped after Meta made an ad but before the move was written
down finds that ad again (same name, same ad set, among the ads it reads) and records it instead of making a second one.
Run it with `python -m metaads.promotion` (dry run) or `... --apply`; scripts/install_promotion_timer.sh schedules it.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Mapping

from . import jobrunner
from .accounts import Account, Campaign, load_accounts
from .adaccount import campaign_daily_budgets, campaign_rows, fetch_ads, insights_field, sum_action
from .autopause import pause_op
from .config import Settings
from .jobs import JobStore
from .messages import PROMOTED, WARN, blocks, entry, headline
from .meta import GraphClient, ad_op
from .money import rs
from .notify import Notifier, TelegramNotifier
from .rules import profile_rules, ready_to_scale, scale_ads_needed

log = logging.getLogger("metaads.promotion")

SCALE_SUFFIX = " | scale"           # added to the name of the new ad, so Ads Manager shows where it came from


@dataclass
class Promotion:
    test_ad_id: str
    name: str
    language: str
    results: int
    spend: float
    target: Campaign                # the scale campaign
    adset_id: str                   # its ad set for this language
    creative_id: str
    post_id: str | None             # the page post of the creative, for building the ad from the post
    scale_ad_id: str | None = None
    error: str = ""                 # why Meta refused to make the ad

    @property
    def cpr(self) -> float:
        return self.spend / max(self.results, 1)


@dataclass
class RunResult:
    checked: int = 0                                                 # active ads of the campaigns that promote
    due: list[Promotion] = field(default_factory=list)               # ready ads that are to be moved now
    waiting: int = 0                                                 # ready ads kept back until the scale campaign has enough ads
    moved: list[Promotion] = field(default_factory=list)             # ads Meta confirmed in the scale campaign
    errors: list[str] = field(default_factory=list)


class Promoter:
    def __init__(self, account: Account, client: GraphClient, store: JobStore,
                 clock: Callable[[], float] = time.time):
        self.account, self.client, self.store, self.clock = account, client, store, clock
        s = account.settings
        self.rules, self.promotion = s.autopause, s.promotion
        self.min_results = s.ad_planning.performing_min_results
        self.fields = (f"id,name,campaign_id,adset_id,creative{{id,effective_object_story_id}},"
                       f"{insights_field(s, f'spend,{self.rules.metric_field}')}")

    def run(self, apply: bool) -> RunResult:
        account = self.account
        account.require_campaigns()
        account_id = account.ad_account_id
        out = RunResult()
        if apply and self.promotion.pause_original:
            self._pause_originals(self.store.unpaused_promotions(account.key), out)
        sources = [c for c in account.open_campaigns() if c.promote_to]
        if not sources:
            return out
        rows = fetch_ads(self.client, account_id, self.fields)
        live = Counter(str(r.get("campaign_id")) for r in rows)                  # live ads per campaign
        ready = self._ready(rows, sources, out)
        # the scale budgets are read only when a limit per ad is configured: without it the budget decides nothing
        budgets = (campaign_daily_budgets(self.client, [account.campaign(k) for k in ready])
                   if self.promotion.max_daily_budget_per_scale_ad else {})
        for target_key, found in ready.items():
            target = account.campaign(target_key)
            needed = scale_ads_needed(budgets.get(target.id), self.promotion.min_scale_ads,
                                      self.promotion.max_daily_budget_per_scale_ad)
            if live[target.id] + len(found) < needed:
                out.waiting += len(found)
                log.info("%s: %d ready ad(s) wait, the scale campaign has %d live ad(s) and needs %d", target.key,
                         len(found), live[target.id], needed)
            else:
                out.due += found
        out.due = sorted(out.due, key=lambda p: -p.results)[:self.promotion.max_per_run]
        for p in out.due:
            log.info("%s | %s: results=%d cost per result %s -> %s %s", p.language, p.name, p.results, rs(p.cpr),
                     "MOVE to" if apply else "DRY would move to", p.target.key)
        if apply and out.due:
            self._move(out.due, account_id, self._moved_before(rows), out)
        return out

    def _ready(self, rows: list[dict], sources: list[Campaign], out: RunResult) -> dict[str, list[Promotion]]:
        """The ads that are ready to be moved, by the key of the scale campaign they go to."""
        account, done = self.account, self.store.promoted_ids()
        ready: dict[str, list[Promotion]] = {}
        for language, campaign, row, insights in campaign_rows(account, rows, sources, "adset_id"):
            out.checked += 1
            ad_id, name = str(row["id"]), row.get("name", "")
            spend = float(insights.get("spend") or 0)
            results = sum_action(insights.get(self.rules.metric_field), self.rules.result_action_type)
            if ad_id in done or not ready_to_scale(results, spend, profile_rules(self.rules, campaign.rules), self.min_results):
                continue
            target = account.campaign(campaign.promote_to)
            code = account.language_code(campaign, str(row.get("adset_id")))
            creative = row.get("creative") or {}
            adset_id = target.adsets.get(code) if target and target.active and code else None
            if not adset_id or not creative.get("id"):
                out.errors.append(f"{name} ({ad_id}) is ready to scale but cannot be moved: "
                                  + ("its ad set is not listed in config/accounts.yaml" if not code else
                                     f"{campaign.promote_to} is not active or has no ad set for {language}" if not adset_id
                                     else "Meta gave no creative for it"))
                continue
            ready.setdefault(target.key, []).append(
                Promotion(ad_id, name, language, results, spend, target, adset_id, str(creative["id"]),
                          creative.get("effective_object_story_id")))
        return ready

    @staticmethod
    def _moved_before(rows: list[dict]) -> dict[tuple[str, str], str]:
        """(ad set id, name) -> id of the ads that are already running: a scale ad that an earlier run made but did not
        get to record is found here, so it is recorded and not made a second time."""
        return {(str(r.get("adset_id")), r.get("name", "")): str(r["id"]) for r in rows}

    def _move(self, due: list[Promotion], account_id: str, existing: dict[tuple[str, str], str], out: RunResult) -> None:
        """Make the ads (the same creative), record each move, then pause the originals."""
        def create(items: list[Promotion], creative_of: Callable[[Promotion], dict]) -> list[Promotion]:
            res = self.client.batch([[ad_op(f"move_{i}", account_id, p.name + SCALE_SUFFIX, creative_of(p), p.adset_id, "")]
                                     for i, p in enumerate(items)])
            failed = []
            for i, p in enumerate(items):
                r = res.get(f"move_{i}")
                if r and r.ok:
                    p.scale_ad_id = r.id
                else:
                    p.error = r.error if r else "no result"
                    failed.append(p)
            return failed

        for p in due:
            p.scale_ad_id = existing.get((p.adset_id, p.name + SCALE_SUFFIX))
            if p.scale_ad_id:
                log.warning("%s: its scale ad %s already exists (an earlier run did not record it); recording it", p.name, p.scale_ad_id)
        todo = [p for p in due if not p.scale_ad_id]
        failed = create(todo, lambda p: {"creative_id": p.creative_id}) if todo else []
        retry = [p for p in failed if p.post_id]                      # Meta refused the creative: build the ad from its post
        if retry:
            ig = self.account.env("IG_USER_ID")
            failed = [p for p in failed if not p.post_id] + create(
                retry, lambda p: {"object_story_id": p.post_id, **({"instagram_user_id": ig} if ig else {})})
        for p in failed:
            out.errors.append(f"could not move {p.name} ({p.test_ad_id}) to {p.target.key}: {p.error}")
        for p in due:
            if p.scale_ad_id:
                try:
                    self.store.record_promotion(p.test_ad_id, p.scale_ad_id, self.account.key, p.results, p.spend, self.clock())
                except Exception as e:                                # the ad exists in Meta: do not hide that
                    out.errors.append(f"moved {p.name} ({p.test_ad_id}) as {p.scale_ad_id} but could not record it, "
                                      f"it may be moved again: {e}")
                    continue
                out.moved.append(p)
        if self.promotion.pause_original:
            self._pause_originals([p.test_ad_id for p in out.moved], out)

    def _pause_originals(self, test_ad_ids: list[str], out: RunResult) -> None:
        if not test_ad_ids:
            return
        res = self.client.batch([[pause_op(f"pause_{i}", ad_id)] for i, ad_id in enumerate(test_ad_ids)])
        for i, ad_id in enumerate(test_ad_ids):
            r = res.get(f"pause_{i}")
            if r and r.ok:
                self.store.mark_original_paused(ad_id)
            else:
                out.errors.append(f"moved ad {ad_id} but could not pause the original, it is retried next run: "
                                  f"{r.error if r else 'no result'}")


def report_text(result: RunResult, apply: bool) -> str | None:
    """The alert: which ads were moved to scale and why. Nothing moved and nothing failed: no alert (ads waiting for
    the scale campaign to have enough ads are only in the journal). A dry run reports what it would move."""
    shown = result.moved if apply else result.due
    if not shown and not result.errors:
        return None
    count = f"{len(shown)} ad{'s' if len(shown) != 1 else ''}"
    head = (headline(PROMOTED, f"Moved to scale: {count}") if apply
            else headline(PROMOTED, f"Promotion DRY RUN: {count} would be moved to scale (nothing was changed)"))
    items = [entry(f"{p.language} · {p.name}", f"{p.results} results at Rs {p.cpr:.0f} per result",
                   f"Now in {p.target.key}" + (f" as ad {p.scale_ad_id}" if p.scale_ad_id else ""), n=i)
             for i, p in enumerate(shown, 1)]
    return blocks(head if shown else None, *items, *[headline(WARN, e) for e in result.errors])


def run_job(settings: Settings, make_client: Callable[[Account], GraphClient], notifier: Notifier,
            environ: Mapping[str, str], make_store: Callable[[Account], JobStore], apply: bool, heartbeat: str,
            clock: Callable[[], float] = time.time) -> int:
    def execute() -> RunResult:
        accounts = load_accounts(settings, environ)
        return jobrunner.run_each(RunResult, accounts,
                                  lambda a: Promoter(a, make_client(a), make_store(a), clock).run(apply))

    return jobrunner.run_job(
        "Promotion", heartbeat, notifier, execute,
        summary=lambda r: f"checked {r.checked} active test ads, due {len(r.due)}, waiting {r.waiting}, "
                          f"moved {len(r.moved)}, errors {len(r.errors)}",
        report=lambda r: report_text(r, apply))


def main(argv: list[str] | None = None) -> int:
    return jobrunner.run_cli(
        argv, label="promotion", description="Move winning test ads to their scale campaign by fixed rules.",
        apply_help="really move ads (default: dry run, only report)", lock_name="promotion.lock",
        heartbeat_env="HEALTHCHECK_URL_PROMOTION",
        run=lambda settings, apply, heartbeat: run_job(settings, Account.client, TelegramNotifier.from_env(),
                                                       os.environ, lambda a: JobStore.for_settings(a.settings), apply, heartbeat))


if __name__ == "__main__":
    sys.exit(main())
