"""metaads.publish: the daily job that uploads the ads waiting in the database for a test or scale campaign."""
import copy
import os
from pathlib import Path

import pytest

from metaads import jobrunner
from metaads.accounts import get_account
from metaads.config import Settings
from metaads.old_data import expiry
from metaads.publish import Publisher, RunResult, report_text, run_job
from test_campaign_uploads import make


@pytest.fixture
def waiting(tmp_path, monkeypatch):
    """Two approved ads waiting for the publish job (Hindi and Tamil, for the test campaign)."""
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="test")
    up.submit(job_ids=[hi, ta], background=False)
    assert fake.calls == []
    account = get_account(up.s, os.environ)
    return Publisher(account, store, lambda a, s: up), up, store, fake, hi, ta


def test_the_waiting_ads_are_uploaded_into_the_ad_sets_of_their_language(waiting):
    publisher, up, store, fake, hi, ta = waiting
    out = publisher.run(apply=True)
    assert out.waiting == 2 and out.published == [hi, ta] and out.errors == [] and out.cancelled == []
    assert len(fake.batches) == 1 and [op["name"] for op in fake.batches[0]] == ["ad_0", "ad_1"]
    assert store.scheduled_jobs() == []
    assert store.get_meta_upload(hi)["status"] == "done" and store.get_meta_upload(hi)["adset_id"] == "t-hi"


def test_a_dry_run_lists_the_ads_and_changes_nothing(waiting):
    publisher, up, store, fake, hi, ta = waiting
    out = publisher.run(apply=False)
    assert out.due == [hi, ta] and out.published == [] and fake.calls == []
    assert [j["id"] for j in store.scheduled_jobs()] == [hi, ta]
    assert "Publish DRY RUN: 2 scheduled ad(s) would be uploaded" in report_text(out, False)


def test_an_ad_dropped_while_it_waited_is_cancelled_and_never_uploaded(waiting):
    publisher, up, store, fake, hi, ta = waiting
    store.set_review([ta], "dropped")
    out = publisher.run(apply=True)
    assert out.cancelled == [ta] and out.published == [hi]
    assert [op["name"] for op in fake.batches[0]] == ["ad_0"]
    row = store.get_meta_upload(ta)
    assert row["status"] == "cancelled" and "dropped while it waited" in row["error"]
    assert store.scheduled_jobs() == []


def test_one_ad_that_cannot_be_uploaded_does_not_hold_back_the_others(waiting):
    publisher, up, store, fake, hi, ta = waiting
    Path(store.get_job(ta)["ad_path"]).unlink()                      # the whole request is refused: an ad file is missing
    out = publisher.run(apply=True)
    assert out.published == [hi] and len(out.errors) == 1 and f"{ta} was not published: " in out.errors[0]
    assert "ad file missing" in out.errors[0]
    assert store.get_meta_upload(ta)["status"] == "failed" and store.scheduled_jobs() == []      # not retried every day
    assert store.get_meta_upload(hi)["status"] == "done"


def test_only_failures_are_alerted_the_uploader_reports_the_rest():
    assert report_text(RunResult(published=["a"]), True) is None
    assert "x was not published" in report_text(RunResult(errors=["x was not published: boom"]), True)


def test_the_job_pings_and_fails_when_an_ad_could_not_be_published(waiting, monkeypatch):
    publisher, up, store, fake, hi, ta = waiting
    pings: list[str] = []
    monkeypatch.setattr(jobrunner, "ping", lambda url, suffix="": pings.append(suffix))
    Path(store.get_job(ta)["ad_path"]).unlink()

    class Notes:
        texts: list[str] = []

        def send_report(self, chat_id, text):
            self.texts.append(text)

    notes = Notes()
    code = run_job(up.s, lambda a, s: up, notes, os.environ, lambda a: store, True, "https://hc-ping.com/x")
    assert code == 1 and pings == ["/start", "/fail"] and "was not published" in notes.texts[0]


# ---------- the cleanup jobs keep what waits ----------
CFG = Settings({"uploaded_keep_days": 2, "discarded_keep_days": 2})


def old_job(**kw):
    return {"id": "j", "status": "done", "review": "approved", "upload_status": "scheduled", "upload_updated": 1.0,
            "ad_id": None, "updated": 1.0, "reviewed": 1.0, **kw}


def test_old_data_cleanup_keeps_the_files_of_an_ad_that_waits_however_old_it_is():
    assert expiry(old_job(), set(), 10**9, CFG) is None
    assert expiry(old_job(review="dropped"), set(), 10**9, CFG) is not None     # dropped while waiting: like any dropped ad


def test_more_waiting_ads_than_one_upload_takes_go_in_several_uploads(waiting):
    publisher, up, store, fake, hi, ta = waiting
    data = copy.deepcopy(up.s.to_dict())
    data["limits"]["max_meta_upload"] = 1
    up.s = Settings(data)
    out = publisher.run(apply=True)
    assert out.published == [hi, ta] and out.errors == [] and len(fake.batches) == 2
