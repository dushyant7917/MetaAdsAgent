"""Daily job that puts the ads waiting in the database on Meta. Fixed rules only: no Hermes, no LLM.

An ad for a campaign whose ad sets exist already (a test or scale campaign) cannot be given a start time: an ad is
active as soon as Meta has reviewed it. So metaads.uploader does not upload it when the owner approves it but marks it
`scheduled` in the jobs database, and this job uploads all of them once a day, at schedules.publish_hour_ist (IST). Meta
reviews them in the next hour or so and they start running early in the morning, like the ad sets that are made new.
The files of a scheduled ad stay (the cleanup jobs keep an approved ad that is not on Meta yet), and an ad that was
dropped or redone while it waited is cancelled here and never uploaded.
Per app the job reads nothing from Meta itself: the uploader does the upload and sends its usual report to the chat the
ads were made in. Run it with `python -m metaads.publish` (dry run: lists what it would upload) or `... --apply`;
scripts/install_publish_timer.sh schedules it.
"""
from __future__ import annotations

import logging
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Mapping

from . import jobrunner
from .accounts import Account, load_accounts
from .config import Settings
from .jobs import REVIEW_APPROVED, UPLOAD_CANCELLED, JobStore
from .messages import PLAN, WARN, blocks, headline
from .notify import Notifier, TelegramNotifier
from .pipeline import ValidationError
from .uploader import MetaUploader

log = logging.getLogger("metaads.publish")

MakeUploader = Callable[[Account, JobStore], MetaUploader]


@dataclass
class RunResult:
    waiting: int = 0                                                    # ads marked scheduled
    due: list[str] = field(default_factory=list)                        # job ids to upload now
    published: list[str] = field(default_factory=list)                  # job ids Meta has an ad for
    cancelled: list[str] = field(default_factory=list)                  # dropped or redone while waiting
    errors: list[str] = field(default_factory=list)


class Publisher:
    def __init__(self, account: Account, store: JobStore, make_uploader: MakeUploader):
        self.account, self.store = account, store
        self.uploader = make_uploader(account, store)

    def run(self, apply: bool) -> RunResult:
        out = RunResult()
        jobs = self.store.scheduled_jobs()
        out.waiting = len(jobs)
        for job in jobs:
            if job["review"] != REVIEW_APPROVED:
                out.cancelled.append(job["id"])
                if apply:
                    self.store.upsert_meta_upload(job["id"], status=UPLOAD_CANCELLED, stage=UPLOAD_CANCELLED,
                                                  error=f"{job['review']} while it waited to be published")
            else:
                out.due.append(job["id"])
        if not apply:
            return out
        by_chat: dict[str | None, list[str]] = defaultdict(list)
        for job in jobs:
            if job["id"] in out.due:
                by_chat[self.store.batch_chat_id(job["batch_id"])].append(job["id"])
        most = self.uploader.s.limits.max_meta_upload                  # an upload request takes at most this many ads
        for chat_id, ids in by_chat.items():
            for i in range(0, len(ids), most):
                self._publish(ids[i:i + most], chat_id, out)
        return out

    def _publish(self, ids: list[str], chat_id: str | None, out: RunResult) -> None:
        """One upload for the ads of a chat; when the uploader refuses the lot (all or nothing), each ad alone, so one
        bad ad (its campaign retired meanwhile, its file gone) does not hold back the others."""
        try:
            self.uploader.submit(job_ids=ids, chat_id=chat_id, background=False, publish_now=True)
        except ValidationError as exc:
            if len(ids) == 1:
                self.store.upsert_meta_upload(ids[0], status="failed", stage="publish", error=str(exc))
                out.errors.append(f"{ids[0]} was not published: {exc}")
                return
            log.warning("the upload of %d ads was refused (%s); trying each alone", len(ids), exc)
            for job_id in ids:
                self._publish([job_id], chat_id, out)
            return
        for job_id in ids:
            row = self.store.get_meta_upload(job_id) or {}
            if row.get("status") == "done":
                out.published.append(job_id)
            else:
                out.errors.append(f"{job_id} was not published: {row.get('error') or row.get('status')}")


def report_text(result: RunResult, apply: bool) -> str | None:
    """The alert: only failures (the uploader already tells the chat what it uploaded). A dry run says what it would
    upload."""
    problems = [headline(WARN, e) for e in result.errors]
    if not apply and result.due:
        return blocks(headline(PLAN, f"Publish DRY RUN: {len(result.due)} scheduled ad(s) would be uploaded (nothing was changed)"),
                      *problems)
    return blocks(*problems) if problems else None


def run_job(settings: Settings, make_uploader: MakeUploader, notifier: Notifier, environ: Mapping[str, str],
            make_store: Callable[[Account], JobStore], apply: bool, heartbeat: str) -> int:
    def execute() -> RunResult:
        accounts = load_accounts(settings, environ)
        return jobrunner.run_each(RunResult, accounts, lambda a: Publisher(a, make_store(a), make_uploader).run(apply))

    return jobrunner.run_job(
        "Publish", heartbeat, notifier, execute,
        summary=lambda r: f"waiting {r.waiting}, due {len(r.due)}, published {len(r.published)}, "
                          f"cancelled {len(r.cancelled)}, errors {len(r.errors)}",
        report=lambda r: report_text(r, apply))


def default_uploader(account: Account, store: JobStore) -> MetaUploader:
    return MetaUploader(account.settings, store, notifier=TelegramNotifier.from_env(), account=account)


def main(argv: list[str] | None = None) -> int:
    return jobrunner.run_cli(
        argv, label="publish", description="Upload the ads that wait in the database for the daily publish.",
        apply_help="really upload them (default: dry run, only report)", lock_name="publish.lock",
        heartbeat_env="HEALTHCHECK_URL_PUBLISH",
        run=lambda settings, apply, heartbeat: run_job(settings, default_uploader, TelegramNotifier.from_env(), os.environ,
                                                       lambda a: JobStore.for_settings(a.settings), apply, heartbeat))


if __name__ == "__main__":
    sys.exit(main())
