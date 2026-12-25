"""Several apps (ad accounts) in one installation: each has its own database, folders and product file, the daily video
cap is counted across them, and the server answers for the app a tool names."""
import copy
import os
import time

import pytest
import yaml

from metaads import jobrunner, server
from metaads.accounts import ACCOUNTS_FILE_ENV
from metaads.config import Settings, load_product, load_settings
from metaads.jobs import JobStore
from metaads.autopause import RunResult as PauseResult
from metaads.old_data import RunResult as OldResult
from metaads.orphan_data import RunResult as OrphanResult
from metaads.diskfiles import Deleted

BASE = load_settings()


def with_paths(tmp_path, **changes) -> Settings:
    d = copy.deepcopy(BASE.to_dict())
    d["paths"].update({k: str(tmp_path / v) for k, v in changes.items()})
    return Settings(d)


# ---------------- the daily video cap is counted across apps ----------------
def test_apps_with_a_shared_database_count_their_videos_together(tmp_path):
    shared = tmp_path / "shared.db"
    one, two = JobStore(tmp_path / "one.db", shared), JobStore(tmp_path / "two.db", shared)
    one.record_video_made()
    two.record_video_made()
    two.record_video_made()
    assert one.videos_made_today() == 3 and two.videos_made_today() == 3


def test_without_a_shared_database_the_count_stays_in_the_apps_own_database(tmp_path):
    one, two = JobStore(tmp_path / "one.db"), JobStore(tmp_path / "two.db")
    one.record_video_made()
    assert one.videos_made_today() == 1 and two.videos_made_today() == 0
    assert JobStore(tmp_path / "one.db").videos_made_today() == 1                     # and survives a restart


def test_a_store_is_made_from_the_settings_of_its_app(tmp_path):
    s = with_paths(tmp_path, db="a.db", shared_db="s.db")
    store = JobStore.for_settings(s)
    assert (store.path, store.shared_path) == (str(tmp_path / "a.db"), str(tmp_path / "s.db"))
    assert JobStore.for_settings(with_paths(tmp_path, db="b.db")).shared_path == str(tmp_path / "b.db")


# ---------------- the product of each app ----------------
def test_each_app_has_its_own_product_file(tmp_path):
    other = tmp_path / "other.yaml"
    other.write_text("hook_brief: {sample_hooks: [], marker: other-app}\n")
    d = copy.deepcopy(BASE.to_dict())
    d["product_file"] = str(other)
    assert load_product(Settings(d))["hook_brief"]["marker"] == "other-app"
    assert "marker" not in load_product()["hook_brief"] and load_product(BASE) == load_product()


# ---------------- cleanup jobs report all apps together ----------------
def test_cleanup_results_of_several_apps_add_up_and_a_failed_app_is_an_error(tmp_path):
    item = lambda n: Deleted(tmp_path / n, 10, "old")
    old = jobrunner.combine_results(OldResult, [OldResult(checked=2, due=[item("a")], deleted=[item("a")], kept_hook_folders=1),
                       OldResult(checked=3, due=[item("b")], errors=["x"])], ["other: boom"])
    assert (old.checked, len(old.due), len(old.deleted), old.kept_hook_folders, old.errors) == (5, 2, 1, 1, ["other: boom", "x"])
    orphans = jobrunner.combine_results(OrphanResult, [OrphanResult(checked=1, orphans=[item("c")]), OrphanResult(checked=4, deleted=[item("d")])], [])
    assert (orphans.checked, len(orphans.orphans), len(orphans.deleted), orphans.errors) == (5, 1, 1, [])


def test_any_job_result_is_combined_field_by_field(tmp_path):
    first = PauseResult(checked=2, paused=["a"], errors=["x"])
    out = jobrunner.combine_results(PauseResult, [first, PauseResult(checked=3, paused=["b"])], ["app: boom"])
    assert (out.checked, out.paused, out.errors) == (5, ["a", "b"], ["app: boom", "x"]) and first.paused == ["a"]   # inputs untouched
    assert jobrunner.combine_results(PauseResult, [], []) == PauseResult()


def test_the_stores_of_the_cleanup_jobs_are_each_apps_own(tmp_path, monkeypatch):
    shared = copy.deepcopy(BASE.to_dict())
    shared["paths"]["shared_db"] = str(tmp_path / "shared.db")
    accounts = tmp_path / "accounts.yaml"
    accounts.write_text(f"""accounts:
  a:
    env_prefix: A_
    overrides: {{paths: {{db: {tmp_path}/a/jobs.db, work_dir: {tmp_path}/a/work, hooks_dir: {tmp_path}/a/h, ads_dir: {tmp_path}/a/ads}}}}
  b:
    env_prefix: B_
    overrides: {{paths: {{db: {tmp_path}/b/jobs.db, work_dir: {tmp_path}/b/work, hooks_dir: {tmp_path}/b/h, ads_dir: {tmp_path}/b/ads}}}}
""")
    apps = jobrunner.app_stores(Settings(shared), {ACCOUNTS_FILE_ENV: str(accounts)})
    assert list(apps) == ["a", "b"]
    assert [s.paths.db for s, _ in apps.values()] == [str(tmp_path / "a/jobs.db"), str(tmp_path / "b/jobs.db")]
    assert [store.path for _, store in apps.values()] == [str(tmp_path / "a/jobs.db"), str(tmp_path / "b/jobs.db")]
    assert {store.shared_path for _, store in apps.values()} == {str(tmp_path / "shared.db")}


# ---------------- the server answers for the app a tool names ----------------
@pytest.fixture
def two_apps(tmp_path, monkeypatch):
    base = copy.deepcopy(BASE.to_dict())
    base["paths"]["shared_db"] = str(tmp_path / "shared.db")
    settings_file = tmp_path / "settings.yaml"
    settings_file.write_text(yaml.safe_dump(base))
    monkeypatch.setenv("METAADS_SETTINGS", str(settings_file))
    monkeypatch.setattr(server, "_runtimes", {})
    accounts = tmp_path / "accounts.yaml"
    accounts.write_text(f"""accounts:
  a:
    env_prefix: A_
    overrides: {{paths: {{db: {tmp_path}/a/jobs.db, work_dir: {tmp_path}/a/work, hooks_dir: {tmp_path}/a/h, ads_dir: {tmp_path}/a/ads}}}}
  b:
    env_prefix: B_
    overrides:
      languages: {{en: English}}
      paths: {{db: {tmp_path}/b/jobs.db, work_dir: {tmp_path}/b/work, hooks_dir: {tmp_path}/b/h, ads_dir: {tmp_path}/b/ads}}
""")
    monkeypatch.setenv(ACCOUNTS_FILE_ENV, str(accounts))
    return tmp_path


def test_with_several_apps_a_tool_must_name_one(two_apps):
    answer = server.list_ads()
    assert "several apps (a, b); name one" in answer["error"]
    assert "Unknown app 'zzz'" in server.list_ads(account="zzz")["error"]
    assert server.list_ads(account="a") == {"ads": []}


def test_each_app_has_its_own_ads_and_languages(two_apps):
    store_a = server.pipeline("a").store
    _, (job,) = store_a.create_batch([{"language": "hi", "spoken_text": "x", "thumbnail_text": "x", "body": None}])
    assert [a["job_id"] for a in server.list_ads(account="a")["ads"]] == [job]
    assert server.list_ads(account="b") == {"ads": []}
    assert "en" not in server.list_languages(account="a")["languages"] and server.list_languages(account="b")["languages"]["en"] == "English"
    assert server.pipeline("a") is server.pipeline("a") and server.pipeline("a") is not server.pipeline("b")


def test_list_apps_names_every_app_and_its_campaigns(two_apps):
    apps = server.list_apps()["apps"]
    assert [a["key"] for a in apps] == ["a", "b"] and all(a["upload_to"] == "ask" for a in apps)


def test_a_tool_tells_the_caller_about_the_account_argument():
    assert "account: the app" in server.list_ads.__doc__ and "account: the app" in server.merge_ad.__doc__


# ---------------- config edits need no restart ----------------
def test_edits_to_settings_yaml_and_to_an_apps_overrides_apply_to_the_running_server(two_apps):
    pipeline_a, uploader_a = server.pipeline("a"), server.uploader("a")
    assert server.runtime("a").settings.meta.cost_per_result_goal is None
    accounts = two_apps / "accounts.yaml"
    accounts.write_text(accounts.read_text().replace("    overrides: {paths: {db: " + str(two_apps) + "/a/",
                                                     "    overrides: {meta: {cost_per_result_goal: 7700}, paths: {db: " + str(two_apps) + "/a/", 1))
    assert server.pipeline("a") is pipeline_a and server.uploader("a") is uploader_a      # the same objects, new values
    assert pipeline_a.s.meta.cost_per_result_goal == 7700 and uploader_a.s.meta.cost_per_result_goal == 7700
    assert server.runtime("b").settings.meta.cost_per_result_goal is None                 # another app is not touched

    settings_file = two_apps / "settings.yaml"
    data = yaml.safe_load(settings_file.read_text())
    data["limits"]["daily_video_cap"] += 1
    settings_file.write_text(yaml.safe_dump(data))
    later = time.time_ns() + 10**9
    os.utime(settings_file, ns=(later, later))                                              # not the same clock tick as before
    assert pipeline_a.s.limits.daily_video_cap != data["limits"]["daily_video_cap"]
    assert server.pipeline("a").s.limits.daily_video_cap == data["limits"]["daily_video_cap"]


def test_an_approved_ad_that_waits_for_the_publish_job_can_still_be_dropped(two_apps):
    store = server.pipeline("a").store
    _, (job,) = store.create_batch([{"language": "hi", "spoken_text": "x", "thumbnail_text": "x", "body": None}])
    store.update_job(job, status="done")
    store.set_review([job], "approved")
    store.upsert_meta_upload(job, status="scheduled", stage="scheduled")
    assert server.drop_ads([job], account="a") == {"dropped": [job]}
    assert store.get_job(job)["review"] == "dropped"
