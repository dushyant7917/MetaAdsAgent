"""metaads.promotion: moving test ads that won to their scale campaign, from the same creative."""
import json
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from metaads import jobrunner, schedule
from metaads.accounts import ACCOUNTS_FILE_ENV
from metaads.config import load_settings
from metaads.jobs import JobStore
from metaads.meta import GraphClient
from metaads.promotion import SCALE_SUFFIX, RunResult, report_text, run_job
from metaads.rules import ready_to_scale, scale_ads_needed

S = load_settings()
RULES = S.autopause
MIN_RESULTS = S.ad_planning.performing_min_results
ENV = {"META_AD_ACCOUNT_ID": "act_111", "META_CAMPAIGN_ID_HINDI": "c-hi"}
NOW = 1_800_000_000.0

ACCOUNT = """accounts:
  app:
    campaigns:
      - {key: test, template: test_cbo, id: t1, promote_to: scale, adsets: {hi: t-hi, ta: t-ta}}
      - {key: scale, template: scale_cbo, id: s1, adsets: {hi: s-hi, ta: s-ta}}
%s"""


def env_for(tmp_path, extra="", env=ENV, header=None):
    path = tmp_path / "accounts.yaml"
    path.write_text((header or ACCOUNT) % extra)
    return {**env, ACCOUNTS_FILE_ENV: str(path)}


def ad(ad_id, campaign, adset, results, cpr=100.0, creative=True, name=None):
    conv = [{"action_type": "start_trial_total", "value": str(results)}] if results else []
    out = {"id": ad_id, "name": name or f"ad {ad_id}", "campaign_id": campaign, "adset_id": adset,
           "insights": {"data": [{"spend": str(results * cpr), "conversions": conv}]}}
    if creative:
        out["creative"] = {"id": f"cr-{ad_id}", "effective_object_story_id": f"page_{ad_id}"}
    return out


def winners(n, language="hi", first=1):
    adset = {"hi": "t-hi", "ta": "t-ta"}[language]
    return [ad(f"w{i}", "t1", adset, MIN_RESULTS) for i in range(first, first + n)]


class FakeMeta:
    def __init__(self, ads, fail_create=(), refuse_creative_id=False, fail_pause=(), budgets=None):
        self.budgets = budgets or {}
        self.ads, self.fail_create, self.refuse, self.fail_pause = ads, set(fail_create), refuse_creative_id, set(fail_pause)
        self.reads, self.batches, self.created, self.paused = [], [], [], []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and "ids" in req.url.params:                      # the daily budget of campaigns
            self.reads.append({"path": req.url.path, **dict(req.url.params)})
            ids = req.url.params["ids"].split(",")
            return httpx.Response(200, json={i: ({"daily_budget": str(self.budgets[i])} if i in self.budgets else {}) for i in ids})
        if req.method == "GET":
            self.reads.append({"path": req.url.path, **dict(req.url.params)})
            return httpx.Response(200, json={"data": self.ads, "paging": {}})
        ops = json.loads(parse_qs(req.read().decode())["batch"][0])
        self.batches.append(ops)
        out = []
        for op in ops:
            if op["relative_url"].endswith("/ads"):
                body = {k: v[0] for k, v in parse_qs(op["body"]).items()}
                made = {**body, "creative": json.loads(body["creative"])}
                self.created.append(made)
                bad = (self.refuse and "creative_id" in made["creative"]) or made["name"] in self.fail_create
                out.append({"code": 400, "body": json.dumps({"error": {"message": "refused", "code": 100}})} if bad
                           else {"code": 200, "body": json.dumps({"id": f"new{len(self.created)}"})})
            elif op["relative_url"] in self.fail_pause:
                out.append({"code": 400, "body": json.dumps({"error": {"message": "nope", "code": 100}})})
            else:
                self.paused.append(op["relative_url"])
                out.append({"code": 200, "body": json.dumps({"success": True})})
        return httpx.Response(200, json=out)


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


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "t.db")


def go(fake, store, apply, env):
    notes = Notes()
    client = lambda account: GraphClient.from_settings("tok", S, transport=httpx.MockTransport(fake), sleep=lambda x: None, backoff=0)
    return run_job(S, client, notes, env, lambda account: store, apply, "https://hc-ping.com/x", clock=lambda: NOW), notes


# ---------- the rule ----------
@pytest.mark.parametrize("results,cpr,ready", [
    (MIN_RESULTS, 100, True), (MIN_RESULTS - 1, 100, False),          # enough results
    (MIN_RESULTS, 120, True), (MIN_RESULTS, 120.5, False),            # cost per result within the band of 20+ results
    (MIN_RESULTS, 500, False)])
def test_an_ad_is_ready_with_enough_results_at_a_cost_the_pause_rules_allow(results, cpr, ready):
    assert ready_to_scale(results, results * cpr, RULES, MIN_RESULTS) is ready


# ---------- when ads are moved ----------
def test_ready_ads_wait_until_the_scale_campaign_has_enough_live_ads(pings, store, tmp_path):
    env = env_for(tmp_path)
    min_ads = S.promotion.min_scale_ads
    few = FakeMeta(winners(min_ads - 1))                                  # 2 ready, none live in scale: wait
    code, notes = go(few, store, True, env)
    assert code == 0 and few.batches == [] and notes.texts == [] and pings == ["/start", ""]
    enough = FakeMeta(winners(min_ads))                                   # 3 ready: all move together
    assert go(enough, store, True, env)[0] == 0
    assert len(enough.created) == min_ads


def test_live_ads_already_in_the_scale_campaign_count_towards_the_minimum(pings, store, tmp_path):
    scale_ads = [ad(f"s{i}", "s1", "s-ta", 40) for i in range(2)]         # 2 live in scale (other language than the winner)
    fake = FakeMeta(winners(1) + scale_ads)                               # 2 + 1 ready = 3
    assert go(fake, store, True, env_for(tmp_path))[0] == 0 and len(fake.created) == 1
    fake = FakeMeta(winners(1) + scale_ads[:1])                           # 1 + 1 = 2: still short
    assert go(fake, store, True, env_for(tmp_path))[0] == 0 and fake.created == []


def per_ad_limit(limit):
    return ACCOUNT.replace("accounts:\n  app:\n", f"accounts:\n  app:\n    overrides: {{promotion: {{max_daily_budget_per_scale_ad: {limit}}}}}\n")


@pytest.mark.parametrize("budget,min_ads,limit,needed", [
    (300000, 3, None, 3), (None, 3, 100000, 3), (0, 3, 100000, 3),       # no limit or no budget: the minimum only
    (300000, 3, 100000, 3), (300001, 3, 100000, 4), (900000, 3, 100000, 9), (100000, 3, 100000, 3)])
def test_the_ads_a_scale_campaign_needs_follow_its_budget_per_ad(budget, min_ads, limit, needed):
    assert scale_ads_needed(budget, min_ads, limit) == needed


def test_a_bigger_scale_budget_needs_more_ads_before_anything_moves(pings, store, tmp_path):
    env = env_for(tmp_path, header=per_ad_limit(100000))                   # at most Rs 1,000 a day per ad
    few = FakeMeta(winners(3), budgets={"s1": 500000})                     # Rs 5,000 a day: 5 ads needed, 3 ready
    assert go(few, store, True, env)[0] == 0
    assert few.created == [] and few.batches == [] and [r.get("ids") for r in few.reads if "ids" in r] == ["s1"]
    scale_ads = [ad(f"s{i}", "s1", "s-ta", 40) for i in range(2)]         # 2 live + 3 ready = 5
    enough = FakeMeta(winners(3) + scale_ads, budgets={"s1": 500000})
    assert go(enough, store, True, env)[0] == 0 and len(enough.created) == 3


def test_a_small_scale_budget_still_needs_the_minimum_ads(pings, store, tmp_path):
    env = env_for(tmp_path, header=per_ad_limit(100000))
    fake = FakeMeta(winners(2), budgets={"s1": 100000})
    assert go(fake, store, True, env)[0] == 0 and fake.created == []


def test_a_scale_campaign_without_a_daily_budget_needs_the_minimum_ads_only(pings, store, tmp_path):
    env = env_for(tmp_path, header=per_ad_limit(100000))
    fake = FakeMeta(winners(3))                                            # Meta shows no daily budget
    assert go(fake, store, True, env)[0] == 0 and len(fake.created) == 3


def test_a_scale_campaign_with_enough_ads_takes_every_new_winner_at_once(pings, store, tmp_path):
    scale_ads = [ad(f"s{i}", "s1", "s-ta", 40) for i in range(3)]
    fake = FakeMeta(winners(1) + scale_ads)
    assert go(fake, store, True, env_for(tmp_path))[0] == 0 and len(fake.created) == 1


def test_only_ready_ads_of_active_test_campaigns_count(pings, store, tmp_path):
    ads = (winners(3)
           + [ad("few", "t1", "t-hi", MIN_RESULTS - 1)]                  # not enough results
           + [ad("dear", "t1", "t-hi", MIN_RESULTS, cpr=300)]            # the pause rules would stop it
           + [ad("lang", "c-hi", "x", MIN_RESULTS)])                     # an ad of a campaign that does not promote
    fake = FakeMeta(ads)
    assert go(fake, store, True, env_for(tmp_path))[0] == 0
    assert sorted(op["relative_url"] for op in fake.batches[-1]) == ["w1", "w2", "w3"]    # the pauses: only the three


# ---------- what a move does ----------
def test_a_move_makes_a_new_ad_from_the_same_creative_in_the_ad_set_of_the_language_and_pauses_the_original(pings, store, tmp_path):
    fake = FakeMeta(winners(2, "hi") + winners(1, "ta", first=3))
    code, notes = go(fake, store, True, env_for(tmp_path))
    assert code == 0 and len(fake.reads) == 2 and len(fake.batches) == 2 and pings == ["/start", ""]   # the ads, then the scale budget
    assert fake.reads[0]["path"].endswith("/act_111/ads") and "creative{id,effective_object_story_id}" in fake.reads[0]["fields"]
    created = {c["name"]: c for c in fake.created}
    first = created["ad w1" + SCALE_SUFFIX]
    assert first["adset_id"] == "s-hi" and first["status"] == "ACTIVE" and first["creative"] == {"creative_id": "cr-w1"}
    assert created["ad w3" + SCALE_SUFFIX]["adset_id"] == "s-ta"                       # the Tamil winner goes to the Tamil ad set
    assert sorted(fake.paused) == ["w1", "w2", "w3"]
    assert store.promoted_ids() == {"w1", "w2", "w3"} and store.unpaused_promotions("app") == []
    assert "Moved to scale: 3 ads" in notes.texts[0] and "Now in scale as ad new" in notes.texts[0]
    assert f"{MIN_RESULTS} results at Rs 100 per result" in notes.texts[0]


def test_an_ad_is_never_moved_twice(pings, store, tmp_path):
    env = env_for(tmp_path)
    ads = winners(3)
    assert go(FakeMeta(ads), store, True, env)[0] == 0
    again = FakeMeta(ads)                                                  # Meta still shows them (the pause lags)
    code, notes = go(again, store, True, env)
    assert code == 0 and again.created == [] and again.batches == [] and notes.texts == []


def test_a_scale_ad_an_earlier_run_made_but_did_not_record_is_recorded_not_made_again(pings, store, tmp_path):
    left_behind = ad("old9", "scale", "s-hi", 0, name="ad w1" + SCALE_SUFFIX)          # made, then the run stopped
    fake = FakeMeta([*winners(3), left_behind])
    code, notes = go(fake, store, True, env_for(tmp_path))
    assert code == 0 and sorted(c["name"] for c in fake.created) == ["ad w2" + SCALE_SUFFIX, "ad w3" + SCALE_SUFFIX]
    assert store.promoted_ids() == {"w1", "w2", "w3"} and sorted(fake.paused) == ["w1", "w2", "w3"]
    assert "Now in scale as ad old9" in notes.texts[0]


def test_a_dry_run_reports_and_changes_nothing(pings, store, tmp_path):
    fake = FakeMeta(winners(3))
    code, notes = go(fake, store, False, env_for(tmp_path))
    assert code == 0 and len(fake.reads) == 2 and fake.batches == [] and store.promoted_ids() == set()
    assert "DRY RUN: 3 ads would be moved to scale (nothing was changed)" in notes.texts[0]


def test_the_most_results_go_first_and_max_per_run_is_a_brake(pings, store, tmp_path):
    env = env_for(tmp_path, header=ACCOUNT.replace("accounts:\n  app:\n", "accounts:\n  app:\n    overrides: {promotion: {max_per_run: 2}}\n"))
    ads = [ad("a", "t1", "t-hi", MIN_RESULTS), ad("b", "t1", "t-hi", MIN_RESULTS + 9), ad("c", "t1", "t-hi", MIN_RESULTS + 4)]
    fake = FakeMeta(ads)
    assert go(fake, store, True, env)[0] == 0
    assert [c["creative"]["creative_id"] for c in fake.created] == ["cr-b", "cr-c"]


def test_the_test_ad_is_left_running_when_pause_original_is_off(pings, store, tmp_path):
    env = env_for(tmp_path, header=ACCOUNT.replace("accounts:\n  app:\n", "accounts:\n  app:\n    overrides: {promotion: {pause_original: false}}\n"))
    fake = FakeMeta(winners(3))
    assert go(fake, store, True, env)[0] == 0
    assert len(fake.created) == 3 and fake.paused == [] and len(fake.batches) == 1 and store.promoted_ids() == {"w1", "w2", "w3"}


# ---------- when Meta refuses ----------
def test_when_meta_refuses_the_creative_the_ad_is_built_from_its_post(pings, store, tmp_path):
    env = {**env_for(tmp_path), "META_IG_USER_ID": "ig9"}
    fake = FakeMeta(winners(3), refuse_creative_id=True)
    code, notes = go(fake, store, True, env)
    assert code == 0 and len(fake.created) == 6
    assert fake.created[3]["creative"] == {"object_story_id": "page_w1", "instagram_user_id": "ig9"}
    assert store.promoted_ids() == {"w1", "w2", "w3"}


def test_an_ad_that_cannot_be_made_is_not_recorded_nor_paused_and_is_reported(pings, store, tmp_path):
    fake = FakeMeta(winners(3), fail_create=["ad w2" + SCALE_SUFFIX])
    code, notes = go(fake, store, True, env_for(tmp_path))
    assert code == 1 and pings == ["/start", "/fail"]
    assert store.promoted_ids() == {"w1", "w3"} and sorted(fake.paused) == ["w1", "w3"]       # w2 is tried again tomorrow
    assert "could not move ad w2 (w2) to scale: refused (code 100)" in notes.texts[0]


def test_an_original_that_could_not_be_paused_is_paused_by_the_next_run(pings, store, tmp_path):
    env = env_for(tmp_path)
    first = FakeMeta(winners(3), fail_pause=["w2"])
    code, notes = go(first, store, True, env)
    assert code == 1 and store.promoted_ids() == {"w1", "w2", "w3"} and store.unpaused_promotions("app") == ["w2"]
    assert "moved ad w2 but could not pause the original, it is retried next run" in notes.texts[0]
    second = FakeMeta(winners(3))
    code, notes = go(second, store, True, env)
    assert code == 0 and second.created == [] and second.paused == ["w2"] and store.unpaused_promotions("app") == []


# ---------- things that cannot be moved ----------
def test_a_ready_ad_whose_ad_set_or_scale_ad_set_is_unknown_is_reported_not_moved(pings, store, tmp_path):
    env = env_for(tmp_path)
    ads = winners(3) + [ad("lost", "t1", "t-xx", MIN_RESULTS)]                 # an ad set accounts.yaml does not list
    fake = FakeMeta(ads)
    code, notes = go(fake, store, True, env)
    assert code == 1 and len(fake.created) == 3
    assert "ad lost (lost) is ready to scale but cannot be moved: its ad set is not listed in config/accounts.yaml" in notes.texts[0]


def test_a_retired_scale_campaign_receives_nothing(pings, store, tmp_path):
    env = env_for(tmp_path)
    accounts_file = Path(env[ACCOUNTS_FILE_ENV])
    accounts_file.write_text(accounts_file.read_text().replace("id: s1,", "id: s1, status: retired,"))
    fake = FakeMeta(winners(3))
    code, notes = go(fake, store, True, env)
    assert code == 1 and fake.created == [] and "scale is not active or has no ad set for Hindi" in notes.texts[0]


def test_an_app_without_a_campaign_that_promotes_reads_nothing(pings, store, tmp_path):
    fake = FakeMeta(winners(3))
    code, notes = go(fake, store, True, ENV)                                    # only the language campaigns of .env
    assert code == 0 and fake.reads == [] and notes.texts == []


def test_a_failed_read_alerts_and_fails(pings, store, tmp_path):
    down = lambda req: httpx.Response(400, json={"error": {"message": "token expired", "code": 190}})
    client = lambda account: GraphClient.from_settings("tok", S, transport=httpx.MockTransport(down), sleep=lambda x: None, backoff=0)
    notes = Notes()
    code = run_job(S, client, notes, env_for(tmp_path), lambda account: store, True, "https://hc-ping.com/x", clock=lambda: NOW)
    assert code == 1 and pings == ["/start", "/fail"] and "Promotion failed" in notes.texts[0] and "token expired" in notes.texts[0]


# ---------- the table, the report and the schedule ----------
def test_the_promotions_table_remembers_moves_and_what_is_still_to_pause(tmp_path):
    store = JobStore(tmp_path / "t.db")
    store.record_promotion("a", "a2", "app", 30, 3000.0)
    store.record_promotion("b", "b2", "app", 31, 3100.0)
    store.record_promotion("c", "c2", "other", 32, 3200.0)
    assert store.promoted_ids() == {"a", "b", "c"} and store.unpaused_promotions("app") == ["a", "b"]
    store.mark_original_paused("a")
    assert store.unpaused_promotions("app") == ["b"] and store.unpaused_promotions("other") == ["c"]
    with pytest.raises(sqlite3.IntegrityError):
        store.record_promotion("a", "again", "app", 30, 3000.0)                 # one move per test ad


def test_nothing_moved_and_nothing_failed_is_not_reported():
    assert report_text(RunResult(checked=9, waiting=2), True) is None and report_text(RunResult(), False) is None
    assert "⚠️ boom" in report_text(RunResult(errors=["boom"]), True)
    assert jobrunner.combine_results(RunResult, [RunResult(checked=1, waiting=1), RunResult(checked=2)], ["x: boom"]).errors == ["x: boom"]


def test_the_promotion_hour_comes_from_the_settings(capsys):
    assert schedule.main(["promotion-hour"]) == 0 and capsys.readouterr().out.strip() == str(S.schedules.promotion_hour_ist)
    assert S.schedules.promotion_hour_ist not in (S.schedules.budget_increase_hour_ist,)
