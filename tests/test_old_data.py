import pytest

from metaads import jobrunner
from metaads.config import Settings
from metaads.old_data import OldDataCleaner, expiry, run_job
from test_diskfiles import DAY, HOUR, NOW, Disk, add_job, disk, make_file  # noqa: F401  (disk is a fixture)

class Notes:
    def __init__(self):
        self.texts: list[str] = []

    def send_report(self, chat_id, text):
        self.texts.append(text)


@pytest.fixture
def pings(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(jobrunner, "ping", lambda url, suffix="": calls.append(suffix))
    return calls


def go(d, apply, now=NOW):
    notes = Notes()
    return run_job(d.s, notes, d.store, apply, "https://hc-ping.com/x", clock=lambda: now), notes


def job(**kw):
    """A row of cleanup_jobs(): an ad that is done, was never uploaded and is not in the review loop."""
    base = {"id": "b1-1", "status": "done", "review": None, "reviewed": None, "updated": NOW - 30 * DAY,
            "upload_status": None, "upload_updated": None, "ad_id": None}
    return {**base, **kw}


CFG = Settings({"uploaded_keep_days": 2, "discarded_keep_days": 2})
UPLOADED = {"upload_status": "done", "ad_id": "a1"}


@pytest.mark.parametrize("row,pending,due", [
    # being made, uploaded right now, or with a redo plan waiting: always kept
    (job(status="queued"), set(), False), (job(status="running", **UPLOADED, upload_updated=NOW - 9 * DAY), set(), False),
    (job(upload_status="running", upload_updated=NOW - 9 * DAY), set(), False),
    (job(**UPLOADED, upload_updated=NOW - 9 * DAY), {"b1-1"}, False),
    # uploaded: 2 days after the upload, whatever the review says
    (job(**UPLOADED, upload_updated=NOW - 1.9 * DAY), set(), False), (job(**UPLOADED, upload_updated=NOW - 2 * DAY), set(), True),
    (job(**UPLOADED, upload_updated=NOW - 3 * DAY, review="approved"), set(), True),
    (job(**UPLOADED, upload_updated=NOW - 3 * DAY, review="pending"), set(), True),
    (job(upload_status="done", ad_id=None, upload_updated=NOW - 9 * DAY), set(), False),    # no ad on Meta: not uploaded
    # upload failed: 2 days after the last try; kept while the owner has not decided
    (job(upload_status="failed", upload_updated=NOW - 1.9 * DAY, review="approved"), set(), False),
    (job(upload_status="failed", upload_updated=NOW - 2.1 * DAY, review="approved"), set(), True),
    (job(upload_status="failed", upload_updated=NOW - 9 * DAY, review="pending"), set(), False),
    # dropped or redone: 2 days after the decision (the last update when no time was kept)
    (job(review="dropped", reviewed=NOW - 1.9 * DAY), set(), False), (job(review="dropped", reviewed=NOW - 2 * DAY), set(), True),
    (job(review="redone", reviewed=NOW - 2 * DAY), set(), True), (job(review="dropped", reviewed=None), set(), True),
    (job(review="dropped", reviewed=NOW - 9 * DAY), {"b1-1"}, False),
    # failed while being made: 2 days after it failed, also when it still says "pending review"
    (job(status="failed", updated=NOW - 1.9 * DAY), set(), False), (job(status="failed", updated=NOW - 2 * DAY), set(), True),
    (job(status="failed", review="pending", updated=NOW - 3 * DAY), set(), True),
    # finished, maybe approved, but not uploaded (yet), or waiting for the owner: kept however old
    (job(review="approved", updated=NOW - 90 * DAY), set(), False), (job(updated=NOW - 90 * DAY), set(), False),
    (job(review="pending", updated=NOW - 90 * DAY), set(), False),
])
def test_when_the_files_of_an_ad_may_go(row, pending, due):
    assert (expiry(row, pending, NOW, CFG) is not None) is due


def test_the_reason_says_why_it_went():
    assert expiry(job(**UPLOADED, upload_updated=NOW - 3 * DAY), set(), NOW, CFG) == "uploaded to Meta 2+ days ago"
    assert expiry(job(review="redone", reviewed=NOW - 3 * DAY), set(), NOW, CFG) == "redone 2+ days ago"
    assert expiry(job(status="failed"), set(), NOW, CFG) == "ad failed 2+ days ago"


def files_of(d, job_id):
    return [d.path("work_dir", job_id), d.path("ads_dir", "hi", f"ad_{job_id}.mp4"), d.path("ads_dir", "hi", f"ad_{job_id}.json"),
            d.path("hooks_dir", "hi", f"hook_{job_id}.mp4"), d.path("hooks_dir", "hi", f"hook_{job_id}.json")]


def exists(d, job_id):
    return [p.exists() for p in files_of(d, job_id)]


def test_everything_of_an_old_uploaded_ad_goes_and_a_recent_one_stays(pings, disk):
    add_job(disk, "b1-1", review="approved", upload="done", upload_updated=NOW - 3 * DAY)
    add_job(disk, "b1-2", review="approved", upload="done", upload_updated=NOW - 1 * DAY)
    body = make_file(disk.path("body_dir", "hi", "navy.mp4"), 77)
    code, notes = go(disk, apply=True)
    assert code == 0 and pings == ["/start", ""]
    assert exists(disk, "b1-1") == [False] * 5 and exists(disk, "b1-2") == [True] * 5 and body.exists()
    assert notes.texts[0].startswith("🧹 Old data cleanup: 5 items deleted, 0.0 MB freed\n\n1. uploaded to Meta 2+ days ago: 5 items")
    assert disk.store.get_job("b1-1")["id"] == "b1-1"                     # the row stays: its hook is never repeated


def test_dropped_failed_and_unanswered_ads(pings, disk):
    add_job(disk, "d-1", review="dropped", reviewed=NOW - 3 * DAY)
    add_job(disk, "d-2", review="dropped", reviewed=NOW - 1 * DAY)
    add_job(disk, "f-1", status="failed", review="pending", updated=NOW - 5 * DAY)
    add_job(disk, "p-1", review="pending", created=NOW - 50 * DAY)         # waits for the owner however old
    add_job(disk, "a-1", review="approved", created=NOW - 50 * DAY)        # approved, not uploaded yet
    go(disk, apply=True)
    assert [any(exists(disk, j)) for j in ("d-1", "d-2", "f-1", "p-1", "a-1")] == [False, True, False, True, True]


def test_a_redo_plan_waiting_for_an_answer_protects_the_ad_for_a_while(pings, disk):
    add_job(disk, "r-1", review="dropped", reviewed=NOW - 5 * DAY)
    add_job(disk, "r-2", review="dropped", reviewed=NOW - 5 * DAY)
    for job_id, created in (("r-1", NOW - 1 * DAY), ("r-2", NOW - 3 * DAY)):
        disk.store.create_redo_plan(f"plan-{job_id}", job_id, "{}")
        from contextlib import closing
        with closing(disk.store._conn()) as c, c:
            c.execute("UPDATE redo_plans SET created=? WHERE id=?", (created, f"plan-{job_id}"))
    go(disk, apply=True)
    assert any(exists(disk, "r-1")) and not any(exists(disk, "r-2"))      # a plan nobody answered for 3 days protects nothing


def test_a_dry_run_deletes_nothing_but_reports(pings, disk):
    add_job(disk, "b1-1", review="approved", upload="done", upload_updated=NOW - 3 * DAY)
    code, notes = go(disk, apply=False)
    assert code == 0 and all(exists(disk, "b1-1"))
    assert notes.texts[0].startswith("🧹 Old data cleanup DRY RUN: 5 items would be deleted")


def test_a_second_run_finds_nothing_and_stays_quiet(pings, disk):
    add_job(disk, "b1-1", review="approved", upload="done", upload_updated=NOW - 3 * DAY)
    go(disk, apply=True)
    code, notes = go(disk, apply=True)
    assert code == 0 and notes.texts == []


def test_the_keep_days_come_from_the_settings(tmp_path, pings):
    d = Disk(tmp_path, old_data={"uploaded_keep_days": 5, "discarded_keep_days": 1})
    add_job(d, "u-1", review="approved", upload="done", upload_updated=NOW - 3 * DAY)
    add_job(d, "d-1", review="dropped", reviewed=NOW - 1.5 * DAY)
    go(d, apply=True)
    assert all(exists(d, "u-1")) and not any(exists(d, "d-1"))
    go(d, apply=True, now=NOW + 3 * DAY)
    assert not any(exists(d, "u-1"))


def test_a_path_in_the_database_outside_the_folders_is_left_alone(pings, disk):
    add_job(disk, "b1-1", review="approved", upload="done", upload_updated=NOW - 3 * DAY)
    stray = make_file(disk.root / "elsewhere" / "ad.mp4", 5)
    body = make_file(disk.path("body_dir", "hi", "navy.mp4"), 77)
    from contextlib import closing
    with closing(disk.store._conn()) as c, c:
        c.execute("UPDATE jobs SET ad_path=?, hook_path=? WHERE id=?", (str(stray), str(body), "b1-1"))
    code, _ = go(disk, apply=True)
    assert code == 0 and stray.exists() and body.exists() and not disk.path("work_dir", "b1-1").exists()


def test_a_failed_delete_is_reported_and_fails_the_run(pings, disk, monkeypatch):
    from metaads import old_data
    add_job(disk, "b1-1", review="approved", upload="done", upload_updated=NOW - 3 * DAY)
    real = old_data.remove
    monkeypatch.setattr(old_data, "remove", lambda s, p: (_ for _ in ()).throw(PermissionError("denied"))
                        if p.name == "ad_b1-1.mp4" else real(s, p))
    code, notes = go(disk, apply=True)
    assert code == 1 and pings[-1] == "/fail" and "could not delete" in notes.texts[0]
    assert disk.path("ads_dir", "hi", "ad_b1-1.mp4").exists() and not disk.path("work_dir", "b1-1").exists()


# ---------- hook files are never copied: a later ad points to the folder of the ad that made them ----------
def reuse(disk, child, parent, stages=5):
    from contextlib import closing
    with closing(disk.store._conn()) as c, c:
        c.execute("UPDATE jobs SET redo_of=?, reused_stages=? WHERE id=?", (parent, stages, child))


def test_the_folder_a_wanted_ad_takes_its_hook_files_from_stays_but_nothing_else_of_it(pings, disk):
    add_job(disk, "root", upload="done", upload_updated=NOW - 3 * DAY)               # lost itself, but its files are reused
    add_job(disk, "kid", review="pending")                                           # waits for the owner's answer
    add_job(disk, "other", upload="done", upload_updated=NOW - 3 * DAY)              # unrelated
    reuse(disk, "kid", "root")
    make_file(disk.path("work_dir", "root", "hook.mp4"), 10, now=NOW)
    result = OldDataCleaner(disk.s, disk.store, lambda: NOW).run(apply=True)
    assert disk.path("work_dir", "root", "image.png").exists() and disk.path("work_dir", "root", "hook.mp4").exists()
    assert not disk.path("work_dir", "root", "ad.mp4").exists()                      # not hook data
    assert exists(disk, "root")[1:] == [False] * 4 and all(exists(disk, "kid"))      # root's published files go
    assert exists(disk, "other") == [False] * 5
    assert result.kept_hook_folders == 1 and result.errors == []


def test_the_chain_of_reused_folders_is_followed_to_its_start(pings, disk):
    for job_id in ("a", "b"):
        add_job(disk, job_id, upload="done", upload_updated=NOW - 3 * DAY)
    add_job(disk, "c", review="pending")
    reuse(disk, "b", "a", 3)
    reuse(disk, "c", "b", 5)
    OldDataCleaner(disk.s, disk.store, lambda: NOW).run(apply=True)
    assert [exists(disk, j)[0] for j in ("a", "b", "c")] == [True, True, True]


def test_when_nothing_wanted_reuses_it_the_folder_goes(pings, disk):
    add_job(disk, "root", upload="done", upload_updated=NOW - 3 * DAY)
    add_job(disk, "kid", upload="done", upload_updated=NOW - 3 * DAY)
    reuse(disk, "kid", "root")
    OldDataCleaner(disk.s, disk.store, lambda: NOW).run(apply=True)
    assert exists(disk, "root") == [False] * 5 and exists(disk, "kid") == [False] * 5


def test_an_image_two_ads_share_stays_while_one_of_them_is_wanted(pings, disk):
    from contextlib import closing
    add_job(disk, "old", ad_format="image", upload="done", upload_updated=NOW - 3 * DAY)
    add_job(disk, "new", ad_format="image", review="pending")                        # the redo that kept the same image
    with closing(disk.store._conn()) as c, c:
        c.execute("UPDATE jobs SET ad_path=? WHERE id='new'", (disk.store.get_job("old")["ad_path"],))
    OldDataCleaner(disk.s, disk.store, lambda: NOW).run(apply=True)
    assert disk.path("ads_dir", "hi", "ad_old.mp4").exists()
