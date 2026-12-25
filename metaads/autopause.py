"""Every-2-hours job that pauses losing ad sets and ads. Fixed rules only: no Hermes, no LLM.

Per app, what is paused follows each campaign's `unit` (campaign_templates in settings.yaml): the ad sets of a
per-language campaign, the single ads of a test or scale campaign. Meta calls per app and run: ONE read for each unit in
use (every ACTIVE ad set, and/or every ACTIVE ad, of the account with its lifetime spend and results nested in) and,
only when something is flagged and --apply is given, ONE batch write that pauses everything flagged.
Run it with `python -m metaads.autopause` (dry run) or `... --apply` (pauses for real); scripts/install_autopause_timer.sh
schedules it. Only ever pauses, never reactivates.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping

from . import jobrunner
from .accounts import UNIT_AD, UNIT_ADSET, Account, load_accounts
from .adaccount import age_hours, campaign_rows, fetch_adsets, fetch_ads, insights_field, sum_action
from .config import Settings
from .meta import GraphClient
from .messages import WARN, blocks, headline
from .notify import Notifier, TelegramNotifier
from .rules import evaluate, profile_rules

log = logging.getLogger("metaads.autopause")

# what each unit is read with: (reader, field of a row that holds its ad set's id, extra fields to read)
READS = {UNIT_ADSET: (fetch_adsets, "id", ""), UNIT_AD: (fetch_ads, "adset_id", "adset_id,created_time,")}


@dataclass
class UnitStat:
    id: str
    name: str
    spend: float
    results: int


@dataclass
class RunResult:
    checked: int = 0
    flagged: list[tuple[UnitStat, str]] = field(default_factory=list)   # (ad set or ad, reason)
    paused: list[str] = field(default_factory=list)                     # ids Meta confirmed paused
    errors: list[str] = field(default_factory=list)


def pause_op(name: str, entity_id: str) -> dict:
    return {"method": "POST", "name": name, "relative_url": entity_id, "body": "status=PAUSED"}


class AutoPauser:
    def __init__(self, account: Account, client: GraphClient, clock: Callable[[], float] = time.time):
        self.account, self.client, self.clock = account, client, clock
        rules = account.settings.autopause
        self.insights = insights_field(account.settings, f"spend,{rules.metric_field}")

    def run(self, apply: bool) -> RunResult:
        account, settings = self.account, self.account.settings
        account.require_campaigns()
        account_id = account.ad_account_id
        rules = settings.autopause
        out, now = RunResult(), self.clock()
        for unit, (read, adset_field, extra) in READS.items():
            campaigns = [c for c in account.open_campaigns() if c.unit == unit]
            if not campaigns:
                continue
            rows = read(self.client, account_id, f"id,name,campaign_id,{extra}{self.insights}")
            for language, campaign, row, insights in campaign_rows(account, rows, campaigns, adset_field):
                stat = UnitStat(str(row["id"]), row.get("name", ""), float(insights.get("spend") or 0),
                                sum_action(insights.get(rules.metric_field), rules.result_action_type))
                out.checked += 1
                reason = evaluate(stat.results, stat.spend, profile_rules(rules, campaign.rules),
                                  age_hours(row, now) if unit == UNIT_AD else None)
                log.info("%s | %s: spend=%.2f results=%d%s", language, stat.name, stat.spend, stat.results,
                         f" -> {'PAUSE' if apply else 'DRY would pause'}: {reason}" if reason else "")
                if reason:
                    out.flagged.append((stat, reason))
        if apply and out.flagged:
            results = self.client.batch([[pause_op(f"pause_{i}", s.id)] for i, (s, _) in enumerate(out.flagged)])
            for i, (stat, _) in enumerate(out.flagged):
                res = results.get(f"pause_{i}")
                if res and res.ok:
                    out.paused.append(stat.id)
                else:
                    out.errors.append(f"could not pause {stat.name} ({stat.id}): {res.error if res else 'no result'}")
        return out


def failure_text(result: RunResult) -> str | None:
    """The Telegram alert: only failures (an ad set that could not be paused). Which ad sets were paused is not sent
    (every 2 hours it is too much); it is in the journal."""
    return blocks(*[headline(WARN, e) for e in result.errors]) if result.errors else None


def run_job(settings: Settings, make_client: Callable[[Account], GraphClient], notifier: Notifier,
            environ: Mapping[str, str], apply: bool, heartbeat: str) -> int:
    def execute() -> RunResult:
        accounts = load_accounts(settings, environ)
        return jobrunner.run_each(RunResult, accounts, lambda a: AutoPauser(a, make_client(a)).run(apply))

    return jobrunner.run_job(
        "Auto-pause", heartbeat, notifier, execute,
        summary=lambda r: f"checked {r.checked} active ad sets and ads, flagged {len(r.flagged)}, paused {len(r.paused)}, "
                          f"errors {len(r.errors)}",
        report=failure_text)


def main(argv: list[str] | None = None) -> int:
    return jobrunner.run_cli(
        argv, label="auto-pause", description="Pause losing Meta ad sets by fixed rules.",
        apply_help="really pause (default: dry run, only report)", lock_name="autopause.lock",
        heartbeat_env="HEALTHCHECK_URL_AUTOPAUSE",
        run=lambda settings, apply, heartbeat: run_job(settings, Account.client, TelegramNotifier.from_env(),
                                                       os.environ, apply, heartbeat))


if __name__ == "__main__":
    sys.exit(main())
