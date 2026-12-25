"""Uploads into the campaigns an app lists in accounts.yaml (test campaigns share one ad set per language) and
metaads.setup_adsets, which makes those ad sets."""
import copy
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest

from metaads import setup_adsets
from metaads.accounts import ACCOUNTS_FILE_ENV
from metaads.config import Settings, load_settings
from metaads.jobs import JobStore
from metaads.meta import GraphClient, build_adset_fields
from metaads.pipeline import ValidationError
from metaads.uploader import MetaUploader

BASE = load_settings()
ENV = {"META_ACCESS_TOKEN": "tok", "META_AD_ACCOUNT_ID": "111", "META_PAGE_ID": "p1", "META_APP_ID": "a1",
       "META_STORE_URL": "https://play.google.com/x", "META_CAMPAIGN_ID_HINDI": "c-hi"}
IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 11, 1, 8, 0, tzinfo=IST)

ACCOUNT = """accounts:
  app:
    upload_to: %(upload_to)s
    campaigns:
      - {key: test, template: test_cbo, id: t1, promote_to: scale, adsets: {hi: t-hi, ta: t-ta}}
      - {key: scale, template: scale_cbo, id: s1, adsets: {hi: s-hi, ta: s-ta}}
      - {key: old, template: test_cbo, id: t0, status: retired, adsets: {hi: o-hi}}
"""


class FakeMeta:
    def __init__(self, fail_names=(), strategies=None):
        self.batches, self.calls, self.fail_names = [], [], set(fail_names)
        self.strategies = strategies or {}                  # campaign id -> its bid strategy in Meta

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.split("/", 2)[2] if req.url.path.count("/") >= 2 else ""
        self.calls.append((req.method, path))
        if path.endswith("advideos"):
            return httpx.Response(200, json={"id": "vid1"})
        if path.endswith("adimages"):
            names = [p.split(b'name="')[1].split(b'"')[0].decode() for p in req.read().split(b"Content-Disposition")[1:]]
            return httpx.Response(200, json={"images": {n: {"hash": f"h-{n}"} for n in names}})
        if req.method == "GET" and "ids" in req.url.params:
            return httpx.Response(200, json={i: {"id": i, "status": {"video_status": "ready"},
                                                 "bid_strategy": self.strategies.get(i, "LOWEST_COST_WITHOUT_CAP")}
                                             for i in req.url.params["ids"].split(",")})
        if req.method == "GET" and path == "search":
            q = req.url.params["q"]
            return httpx.Response(200, json={"data": [{"key": f"key-{q}", "name": q, "country_code": "IN"}]})
        if req.method == "POST" and path == "":
            ops = json.loads(parse_qs(req.read().decode())["batch"][0])
            self.batches.append(ops)
            out = []
            for op in ops:
                name = parse_qs(op["body"])["name"][0]
                if name in self.fail_names:
                    out.append({"code": 400, "body": json.dumps({"error": {"message": "refused", "code": 100}})})
                else:
                    out.append({"code": 200, "body": json.dumps({"id": f"id-{op['name']}"})})
            return httpx.Response(200, json=out)
        return httpx.Response(404, json={"error": {"message": f"unexpected {req.method} {path}", "code": 1}})


def make(tmp_path, monkeypatch, upload_to="ask", env=ENV, goal=None):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    accounts = tmp_path / "accounts.yaml"
    accounts.write_text(ACCOUNT % {"upload_to": upload_to}
                        + (f"    overrides: {{meta: {{cost_per_result_goal: {goal}}}}}\n" if goal else ""))
    monkeypatch.setenv(ACCOUNTS_FILE_ENV, str(accounts))
    d = copy.deepcopy(BASE.to_dict())
    d["paths"]["db"] = str(tmp_path / "db.sqlite")
    d["paths"]["work_dir"] = str(tmp_path / "work")
    d["meta"]["regions_cache"] = str(tmp_path / "regions.json")
    s = Settings(d)
    store = JobStore(s.paths.db)
    _, ids = store.create_batch([{"language": "hi", "spoken_text": "Pehla", "thumbnail_text": "Pehla", "body": "teal"},
                                 {"language": "ta", "spoken_text": "Vanakkam", "thumbnail_text": "Vanakkam", "body": "teal"}])
    for jid in ids:
        (tmp_path / f"{jid}.mp4").write_bytes(b"video")
        img = tmp_path / "work" / jid / "image.png"
        img.parent.mkdir(parents=True)
        img.write_bytes(b"png")
        store.update_job(jid, status="done", ad_path=str(tmp_path / f"{jid}.mp4"))
    fake = FakeMeta()
    up = MetaUploader(s, store, client_factory=lambda tok: GraphClient.from_settings(tok, s, transport=httpx.MockTransport(fake), sleep=lambda x: None, backoff=0),
                      sleep=lambda x: None, clock=lambda: NOW)
    return up, store, fake, ids


def test_an_ad_for_a_test_campaign_goes_into_the_existing_ad_set_of_its_language(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="test")
    assert up.submit(job_ids=[hi, ta], background=False, publish_now=True)["started"]
    assert len(fake.batches) == 1 and [op["name"] for op in fake.batches[0]] == ["ad_0", "ad_1"]      # no ad set is created
    assert not any(path == "search" for _, path in fake.calls)                  # nor are states looked up: targeting is the ad set's
    assert all(op["relative_url"].endswith("/ads") for op in fake.batches[0])
    assert [parse_qs(op["body"])["adset_id"] for op in fake.batches[0]] == [["t-hi"], ["t-ta"]]
    row = store.get_meta_upload(hi)
    assert (row["status"], row["adset_id"], row["campaign_id"], row["ad_id"]) == ("done", "t-hi", "t1", "id-ad_0")
    assert store.get_job(ta)["target_campaign"] == "test"


def test_with_several_campaigns_for_a_language_the_owner_must_choose(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch)                      # upload_to: ask; Hindi has two campaigns
    with pytest.raises(ValidationError, match=r"Where should the Hindi ads go\? Name one campaign: .*test"):
        up.submit(job_ids=[hi])
    assert not fake.calls
    assert up.submit(job_ids=[ta], background=False, publish_now=True)["started"]   # Tamil: only `test` takes it
    assert parse_qs(fake.batches[0][0]["body"])["adset_id"] == ["t-ta"]
    assert up.submit(job_ids=[hi], campaign="test", dry_run=True)["dry_run"]


def test_the_campaign_can_be_named_by_its_template(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="per_language_abo")
    res = up.submit(job_ids=[hi], dry_run=True)
    assert [op["name"] for op in res["ads"][0]["ops"]] == ["adset_0", "ad_0"]    # a per-language campaign: ad set + ad
    assert parse_qs(res["ads"][0]["ops"][0]["body"])["campaign_id"] == ["c-hi"]
    with pytest.raises(ValidationError, match="no Tamil ad set or is not an active campaign"):
        up.submit(job_ids=[ta])                                                  # no per-language campaign for Tamil here


@pytest.mark.parametrize("choice,message", [
    ("scale", "only receives ads moved from its test campaign"),
    ("old", "retired"),
    ("nowhere", "no Hindi ad set or is not an active campaign")])
def test_ads_are_never_sent_to_a_scale_retired_or_unknown_campaign(tmp_path, monkeypatch, choice, message):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch)
    with pytest.raises(ValidationError, match=message):
        up.submit(job_ids=[hi], campaign=choice)
    assert not fake.calls and store.get_meta_upload(hi) is None


def test_a_cost_cap_is_refused_for_ads_into_an_existing_ad_set(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="test", goal=10000)
    with pytest.raises(ValidationError, match="ad sets that already exist"):
        up.submit(job_ids=[hi], cost_cap=True)


def test_an_app_without_a_target_cpr_refuses_an_upload_with_one(tmp_path, monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    accounts = tmp_path / "accounts.yaml"
    accounts.write_text("accounts:\n  app:\n    overrides: {meta: {cost_per_result_goal: null}}\n")
    monkeypatch.setenv(ACCOUNTS_FILE_ENV, str(accounts))
    d = copy.deepcopy(BASE.to_dict())
    d["paths"]["db"] = str(tmp_path / "db.sqlite")
    s = Settings(d)
    store = JobStore(s.paths.db)
    _, (jid,) = store.create_batch([{"language": "hi", "spoken_text": "x", "thumbnail_text": "x", "body": "teal"}])
    (tmp_path / "a.mp4").write_bytes(b"v")
    store.update_job(jid, status="done", ad_path=str(tmp_path / "a.mp4"))
    up = MetaUploader(s, store)
    with pytest.raises(ValidationError, match="no target cost per result"):
        up.submit(job_ids=[jid], cost_cap=True)
    assert up.submit(job_ids=[jid], dry_run=True)["dry_run"]                     # without it the upload is fine


def test_an_ad_set_of_a_campaign_budget_has_no_budget_or_bid_and_a_missing_target_is_refused():
    cbo = build_adset_fields(BASE.meta, "n", "c", "2026-11-02T06:00:00+05:30", {}, "app", "url", cost_cap=False, campaign_budget=True)
    assert "daily_budget" not in cbo and "bid_strategy" not in cbo and "bid_amount" not in cbo and cbo["campaign_id"] == "c"
    abo = build_adset_fields(BASE.meta, "n", "c", "2026-11-02T06:00:00+05:30", {}, "app", "url", cost_cap=False)
    assert abo["daily_budget"] == str(BASE.meta.daily_budget)
    none = Settings({**BASE.to_dict(), "meta": {**BASE.meta.to_dict(), "cost_per_result_goal": None}})
    with pytest.raises(ValueError, match="no target cost per result"):
        build_adset_fields(none.meta, "n", "c", "2026-11-02T06:00:00+05:30", {}, "app", "url", cost_cap=True)


def test_an_old_database_gets_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, language TEXT, spoken_text TEXT)")
        c.execute("CREATE TABLE meta_uploads (job_id TEXT PRIMARY KEY, adset_id TEXT, updated REAL)")
    store = JobStore(path)
    store.upsert_meta_upload("j", campaign_id="c1")
    assert store.get_meta_upload("j")["campaign_id"] == "c1"
    with sqlite3.connect(path) as c:
        assert "target_campaign" in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}


# ---------- setup_adsets ----------
def setup_env(tmp_path, monkeypatch, text):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    accounts = tmp_path / "accounts.yaml"
    accounts.write_text(text)
    monkeypatch.setenv(ACCOUNTS_FILE_ENV, str(accounts))
    cache = tmp_path / "regions.json"
    d = copy.deepcopy(BASE.to_dict())
    d["meta"]["regions_cache"] = str(cache)
    d["ad_planning"]["languages"] = ["hi", "ta"]
    return Settings(d)


SETUP = """accounts:
  app:
    campaigns:
      - {key: test, template: test_cbo, id: t1, promote_to: scale, adsets: {hi: t-hi}}
      - {key: scale, template: scale_cbo, id: s1}
      - {key: fixed, template: test_abo, id: f1}
"""


def run_setup(settings, apply, fake, **kw):
    lines: list[str] = []
    code = setup_adsets.run(settings, os.environ, None, kw.get("campaign"), kw.get("only"), apply,
                            make_client=lambda a: GraphClient.from_settings("tok", settings, transport=httpx.MockTransport(fake), sleep=lambda x: None, backoff=0),
                            clock=lambda: NOW, out=lines.append)
    return code, lines


def test_a_dry_run_lists_the_missing_ad_sets_and_creates_nothing(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, SETUP)
    fake = FakeMeta()
    code, lines = run_setup(s, False, fake)
    assert code == 0 and fake.batches == [] and len(fake.calls) == 1            # the bid strategies of the CBO campaigns
    assert any("test (cbo): would create an ad set for Tamil" in l for l in lines)
    assert any("fixed (abo): would create an ad set for Hindi, Tamil" in l for l in lines) and "Dry run" in lines[-1]


def test_apply_creates_cbo_ad_sets_without_budget_and_abo_ad_sets_with_one(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, SETUP)
    fake = FakeMeta()
    code, lines = run_setup(s, True, fake, campaign=None)
    assert code == 0 and len(fake.batches) == 1
    made = {parse_qs(op["body"])["name"][0]: parse_qs(op["body"]) for op in fake.batches[0]}
    assert set(made) == {"Tamil | test", "Hindi | scale", "Tamil | scale", "Hindi | fixed", "Tamil | fixed"}
    assert "daily_budget" not in made["Tamil | test"] and made["Tamil | test"]["campaign_id"] == ["t1"]
    assert made["Hindi | fixed"]["daily_budget"] == [str(s.meta.daily_budget)] and made["Hindi | fixed"]["campaign_id"] == ["f1"]
    assert json.loads(made["Tamil | test"]["targeting"][0])["geo_locations"] == {"regions": [{"key": "key-Tamil Nadu"}]}
    assert any(l.startswith("  test: add to adsets: {ta:") for l in lines)


def test_one_campaign_and_chosen_languages_only(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, SETUP)
    fake = FakeMeta()
    assert run_setup(s, True, fake, campaign="scale", only=["ta"])[0] == 0
    assert [parse_qs(op["body"])["name"][0] for op in fake.batches[0]] == ["Tamil | scale"]
    with pytest.raises(RuntimeError, match="not an active campaign"):
        run_setup(s, False, fake, campaign="nope")


def test_nothing_is_left_to_create_once_every_ad_set_is_listed(tmp_path, monkeypatch):
    full = "accounts:\n  app:\n    campaigns:\n      - {key: test, template: test_cbo, id: t1, adsets: {hi: a, ta: b}}\n"
    s = setup_env(tmp_path, monkeypatch, full)
    fake = FakeMeta()
    code, lines = run_setup(s, True, fake)
    assert code == 0 and fake.calls == [] and "nothing to create" in lines[0]


def test_ad_sets_are_not_made_without_the_app_id_and_store_url(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, SETUP)
    monkeypatch.delenv("META_APP_ID")
    fake = FakeMeta()
    with pytest.raises(RuntimeError, match="Missing in .env: META_APP_ID"):
        run_setup(s, True, fake)
    assert fake.batches == []


def test_a_refused_ad_set_is_reported_with_the_ones_that_were_made(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, SETUP)
    with pytest.raises(RuntimeError, match=r"Meta refused: scale / Tamil: refused .*Created: "):
        run_setup(s, True, FakeMeta(fail_names=["Tamil | scale"]))


# ---------- a CBO campaign with a cost cap in Meta ----------
CAPPED = SETUP.replace("accounts:\n  app:\n", "accounts:\n  app:\n    overrides: {meta: {cost_per_result_goal: 10000}}\n")


def test_ad_sets_of_a_cost_capped_campaign_carry_the_cap_and_the_others_do_not(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, CAPPED)
    fake = FakeMeta(strategies={"t1": "COST_CAP"})
    code, lines = run_setup(s, True, fake)
    made = {parse_qs(op["body"])["name"][0]: parse_qs(op["body"]) for op in fake.batches[0]}
    assert code == 0 and made["Tamil | test"]["bid_amount"] == ["10000"] and "bid_strategy" not in made["Tamil | test"]
    assert "bid_amount" not in made["Hindi | scale"] and made["Hindi | fixed"]["bid_strategy"] == ["LOWEST_COST_WITHOUT_CAP"]
    assert any("test (cbo)" in l and "each with a cost cap of Rs 100.00" in l for l in lines)


def test_a_dry_run_says_which_ad_sets_get_a_cost_cap(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, CAPPED)
    fake = FakeMeta(strategies={"s1": "COST_CAP"})
    code, lines = run_setup(s, False, fake)
    assert code == 0 and fake.batches == [] and any("scale (cbo)" in l and "cost cap of Rs 100.00" in l for l in lines)
    assert not any("test (cbo)" in l and "cost cap" in l for l in lines)


def test_a_cost_capped_campaign_needs_the_apps_target_cost_per_result(tmp_path, monkeypatch):
    s = setup_env(tmp_path, monkeypatch, SETUP)                       # this app has no target CPR
    fake = FakeMeta(strategies={"t1": "COST_CAP"})
    with pytest.raises(RuntimeError, match="test bids with a cost cap in Meta.*meta.cost_per_result_goal"):
        run_setup(s, True, fake)
    assert fake.batches == []


# ---------- ads for a campaign whose ad sets exist wait for the publish job ----------
def test_an_ad_for_a_test_campaign_is_scheduled_not_uploaded(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="test")
    res = up.submit(job_ids=[hi, ta], background=False)
    assert res["started"] is False and res["scheduled"] == [hi, ta] and res["ads"] == 0
    assert res["publish_at"] == "2026-11-02T05:00:00+05:30"                       # NOW is 8:00 IST: tomorrow's publish hour
    assert fake.calls == [] and fake.batches == []                                 # nothing reached Meta
    row = store.get_meta_upload(hi)
    assert (row["status"], row["stage"], row["ad_id"], row["upload_id"]) == ("scheduled", "scheduled", None, res["upload_id"])
    job = store.get_job(hi)
    assert (job["review"], job["target_campaign"]) == ("approved", "test")
    assert [j["id"] for j in store.scheduled_jobs()] == [hi, ta]
    assert up.status(res["upload_id"])["counts"] == {"scheduled": 2}


def test_scheduling_again_changes_nothing_and_publish_now_uploads_at_once(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="test")
    up.submit(job_ids=[hi], background=False)
    again = up.submit(job_ids=[hi], background=False)
    assert again["scheduled"] == [hi] and [j["id"] for j in store.scheduled_jobs()] == [hi]
    assert up.submit(job_ids=[hi], background=False, publish_now=True)["started"]
    assert store.get_meta_upload(hi)["status"] == "done" and store.scheduled_jobs() == []


def test_a_dry_run_says_what_is_scheduled_and_sends_nothing(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="test")
    res = up.submit(job_ids=[hi], dry_run=True)
    assert res["dry_run"] and res["scheduled"] == [hi] and fake.calls == [] and store.get_meta_upload(hi) is None


def test_a_scheduled_hook_counts_as_launched(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="test")
    up.submit(job_ids=[hi], background=False)
    assert store.reuses_launched_hook("hi", "Pehla", "Pehla", "another-body", "teal")      # never again with another body
    assert not store.reuses_launched_hook("hi", "Pehla", "Pehla", "teal", "teal")


def test_ads_for_a_per_language_campaign_are_uploaded_at_once(tmp_path, monkeypatch):
    up, store, fake, (hi, ta) = make(tmp_path, monkeypatch, upload_to="per_language_abo")
    res = up.submit(job_ids=[hi], background=False)
    assert res["started"] and "scheduled" not in res and store.get_meta_upload(hi)["status"] == "done"
