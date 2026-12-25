import copy
import json
from urllib.parse import parse_qs

import httpx
import pytest

from metaads import jobrunner
from metaads.autopause import run_job
from metaads.rules import evaluate
from metaads.config import Settings, load_settings
from metaads.meta import GraphClient

S = load_settings()
_shared = copy.deepcopy(S.to_dict())
_shared["paths"]["shared_db"] = "/tmp/shared.db"      # several apps count the video cap in one database
S = Settings(_shared)
RULES = S.autopause
ENV = {"META_AD_ACCOUNT_ID": "act_111", "META_CAMPAIGN_ID_HINDI": "c-hi", "META_CAMPAIGN_ID_TAMIL": "c-ta"}


@pytest.mark.parametrize("results,spend,pause", [
    (20, 20 * 120, False), (20, 20 * 120.2, True),            # >=20 results: cpr limit 120
    (19, 19 * 130, False), (19, 19 * 130.2, True),            # 10-19: 130
    (10, 10 * 130, False), (10, 10 * 130.2, True),
    (9, 9 * 200, False), (9, 9 * 200.2, True),                # 6-9: 200
    (6, 6 * 200, False), (6, 6 * 200.2, True),
    (5, 5 * 225, False), (5, 5 * 225.2, True),                # 3-5: 225
    (3, 3 * 225, False), (3, 3 * 225.2, True),
    (2, 2 * 250, False), (2, 2 * 250.2, True),                # 1-2: 250
    (1, 250, False), (1, 250.5, True),
    (0, 150, False), (0, 150.01, True), (0, 0, False),        # no results: spend limit 150
])
def test_pause_rules_at_every_band_edge(results, spend, pause):
    assert (evaluate(results, spend, RULES) is not None) is pause


def test_only_the_matching_band_counts():
    # 12 results at cpr 125 is over the >=20 limit (120) but that band does not apply: the 10-19 limit is 130
    assert evaluate(12, 12 * 125, RULES) is None


def row(adset_id, campaign, spend, results, name=None, action="start_trial_total"):
    conv = [{"action_type": action, "value": str(results)}] if results else []
    insights = {"data": [{"spend": str(spend), "conversions": conv}]} if spend is not None else None
    return {"id": adset_id, "name": name or f"as {adset_id}", "campaign_id": campaign,
            **({"insights": insights} if insights else {})}


class FakeMeta:
    def __init__(self, pages, fail_pause=(), fail_read=False):
        self.pages, self.fail_pause, self.fail_read = pages, set(fail_pause), fail_read
        self.reads: list[dict] = []
        self.batches: list[list[dict]] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            if self.fail_read:
                return httpx.Response(400, json={"error": {"message": "token expired", "code": 190}})
            self.reads.append({"path": req.url.path, **dict(req.url.params)})
            after = req.url.params.get("after")
            i = int(after) if after else 0
            paging = {"next": "https://x", "cursors": {"after": str(i + 1)}} if i + 1 < len(self.pages) else {}
            return httpx.Response(200, json={"data": self.pages[i], "paging": paging})
        ops = json.loads(parse_qs(req.read().decode())["batch"][0])
        self.batches.append(ops)
        out = []
        for op in ops:
            if op["relative_url"] in self.fail_pause:
                out.append({"code": 400, "body": json.dumps({"error": {"message": "nope", "code": 100}})})
            else:
                out.append({"code": 200, "body": json.dumps({"success": True})})
        return httpx.Response(200, json=out)


@pytest.fixture
def pings(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(jobrunner, "ping", lambda url, suffix="": calls.append(suffix))
    return calls


class Notes:
    def __init__(self):
        self.texts: list[str] = []

    def send_report(self, chat_id, text):
        self.texts.append(text)


def go(fake, apply, notes, env=ENV):
    client = lambda account: GraphClient.from_settings("tok", load_settings(), transport=httpx.MockTransport(fake), sleep=lambda x: None, backoff=0)
    return run_job(S, client, notes, env, apply, "https://hc-ping.com/x")


def test_one_read_and_one_batch_pause_only_the_losers(pings):
    fake = FakeMeta([[row("1", "c-hi", 200, 0),              # no results, spend 200 > 150: pause
                      row("2", "c-hi", 100, 0),              # no results, spend 100: keep
                      row("3", "c-ta", 1400, 10),            # cpr 140 > 130: pause
                      row("4", "c-ta", 1000, 10),            # cpr 100: keep
                      row("5", "c-other", 9999, 0),          # a campaign not in .env: ignored
                      row("6", "c-hi", None, 0)]])           # never delivered: no insights, keep
    notes = Notes()
    code = go(fake, True, notes)
    assert code == 0 and len(fake.reads) == 1 and len(fake.batches) == 1
    assert fake.reads[0]["path"].endswith("/act_111/adsets")
    assert json.loads(fake.reads[0]["filtering"]) == [{"field": "effective_status", "operator": "IN", "value": ["ACTIVE"]}]
    assert "date_preset(maximum)" in fake.reads[0]["fields"]
    assert 'action_attribution_windows(["7d_click"])' in fake.reads[0]["fields"]            # the same click window as the ad sets
    assert [(op["relative_url"], op["body"]) for op in fake.batches[0]] == [("1", "status=PAUSED"), ("3", "status=PAUSED")]
    assert pings == ["/start", ""]
    assert notes.texts == []                                                                         # paused ad sets are not reported


def test_dry_run_reads_once_and_never_writes(pings):
    fake = FakeMeta([[row("1", "c-hi", 200, 0)]])
    notes = Notes()
    code = go(fake, False, notes)
    assert code == 0 and len(fake.reads) == 1 and fake.batches == [] and notes.texts == []


def test_nothing_flagged_means_no_write_and_no_telegram(pings):
    fake = FakeMeta([[row("1", "c-hi", 100, 0), row("2", "c-ta", 500, 5)]])
    notes = Notes()
    code = go(fake, True, notes)
    assert code == 0 and fake.batches == [] and notes.texts == [] and pings == ["/start", ""]


def test_results_use_the_configured_action_type_only(pings):
    fake = FakeMeta([[row("1", "c-hi", 200, 3, action="link_click_total")]])      # not a trial start: still 0 results
    go(fake, True, Notes())
    assert len(fake.batches) == 1


def test_pagination_follows_the_cursor(pings):
    fake = FakeMeta([[row("1", "c-hi", 200, 0)], [row("2", "c-ta", 300, 0)]])
    go(fake, True, Notes())
    assert len(fake.reads) == 2 and [op["relative_url"] for op in fake.batches[0]] == ["1", "2"]


def test_failed_pause_is_reported_without_listing_the_paused(pings):
    fake = FakeMeta([[row("1", "c-hi", 200, 0), row("2", "c-hi", 300, 0)]], fail_pause=["1"])
    notes = Notes()
    code = go(fake, True, notes)
    assert code == 1 and pings == ["/start", "/fail"]
    assert len(notes.texts) == 1 and "⚠️ could not pause as 1" in notes.texts[0]
    assert "Auto-pause:" not in notes.texts[0] and "as 2" not in notes.texts[0]                         # no list of paused ad sets


def test_failed_read_alerts_and_fails(pings):
    notes = Notes()
    code = go(FakeMeta([[]], fail_read=True), True, notes)
    assert code == 1 and pings == ["/start", "/fail"] and "Auto-pause failed" in notes.texts[0] and "token expired" in notes.texts[0]


def test_no_campaign_ids_fails_instead_of_silently_doing_nothing(pings):
    fake = FakeMeta([[]])
    notes = Notes()
    code = go(fake, True, notes, env={"META_AD_ACCOUNT_ID": "111"})
    assert code == 1 and fake.reads == [] and "META_CAMPAIGN_ID" in notes.texts[0] and pings == ["/start", "/fail"]


# ---------- ads, strategies and several apps ----------
import time
from datetime import datetime, timezone

from metaads.accounts import ACCOUNTS_FILE_ENV
from metaads.config import Settings, deep_merge
from metaads.rules import profile_rules


class PerEdge(FakeMeta):
    """Answers each read by the edge it asks (act_111/adsets, act_111/ads) and keeps the batch behaviour of FakeMeta."""
    def __init__(self, edges, **kw):
        super().__init__([[]], **kw)
        self.edges = edges

    def __call__(self, req):
        if req.method != "GET":
            return super().__call__(req)
        self.reads.append({"path": req.url.path, **dict(req.url.params)})
        return httpx.Response(200, json={"data": self.edges.get(req.url.path.rsplit("/", 1)[-1], []), "paging": {}})


def ad_row(ad_id, campaign, adset, spend, results, hours_old=100, name=None):
    created = datetime.fromtimestamp(time.time() - hours_old * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")
    return {**row(ad_id, campaign, spend, results, name=name or f"ad {ad_id}"), "adset_id": adset, "created_time": created}


def apps(tmp_path, campaigns, upload_to="ask"):
    path = tmp_path / "accounts.yaml"
    path.write_text(f"accounts:\n  app:\n    upload_to: {upload_to}\n    campaigns:\n{campaigns}\n")
    return {**ENV, ACCOUNTS_FILE_ENV: str(path)}


TEST_AND_SCALE = """      - {key: test, template: test_cbo, id: t1, promote_to: scale, adsets: {hi: t-hi, ta: t-ta}}
      - {key: scale, template: scale_cbo, id: s1, adsets: {hi: s-hi, ta: s-ta}}
      - {key: old, template: test_cbo, id: t0, status: retired, adsets: {hi: o-hi}}"""


def test_ads_of_a_test_campaign_are_paused_one_by_one_by_the_same_rules(pings, tmp_path):
    fake = PerEdge({"ads": [ad_row("a1", "t1", "t-hi", 200, 0),             # no results, spend 200 > 150: pause
                            ad_row("a2", "t1", "t-hi", 100, 0),             # keep
                            ad_row("a3", "t1", "t-ta", 1400, 10),           # cpr 140 > 130: pause
                            ad_row("a4", "t0", "o-hi", 999, 0),             # a retired campaign: not looked at
                            ad_row("a5", "other", "x", 999, 0)]})           # a campaign of nobody
    code = go(fake, True, Notes(), env=apps(tmp_path, TEST_AND_SCALE))
    assert code == 0
    ad_reads = [r for r in fake.reads if r["path"].endswith("/ads")]
    assert len(fake.reads) == len(ad_reads) + 1                              # one read of the ad sets (the language campaigns of .env), one of the ads
    assert "adset_id,created_time," in ad_reads[0]["fields"] and "date_preset(maximum)" in ad_reads[0]["fields"]
    assert [(op["relative_url"], op["body"]) for op in fake.batches[0]] == [("a1", "status=PAUSED"), ("a3", "status=PAUSED")]


def test_ad_sets_and_ads_flagged_in_one_run_go_in_one_batch(pings, tmp_path):
    fake = PerEdge({"adsets": [row("1", "c-hi", 200, 0)], "ads": [ad_row("a1", "t1", "t-hi", 200, 0)]})
    assert go(fake, True, Notes(), env=apps(tmp_path, TEST_AND_SCALE)) == 0
    assert len(fake.reads) == 2 and len(fake.batches) == 1
    assert [op["relative_url"] for op in fake.batches[0]] == ["1", "a1"]


def test_an_app_with_only_ad_campaigns_does_not_read_ad_sets(pings, tmp_path):
    env = {"META_AD_ACCOUNT_ID": "111", ACCOUNTS_FILE_ENV: apps(tmp_path, TEST_AND_SCALE)[ACCOUNTS_FILE_ENV]}
    fake = PerEdge({"ads": [ad_row("a1", "t1", "t-hi", 200, 0)]})
    assert go(fake, True, Notes(), env=env) == 0
    assert [r["path"].rsplit("/", 1)[-1] for r in fake.reads] == ["ads"] and len(fake.batches) == 1


def test_ads_in_a_scale_campaign_are_paused_by_the_same_thresholds_as_everything_else(pings, tmp_path):
    fake = PerEdge({"ads": [ad_row("s-bad", "s1", "s-hi", 200, 0, hours_old=1),         # no results, spend 200 > 150: pause, however new
                            ad_row("s-ok", "s1", "s-hi", 100, 0, hours_old=1),
                            ad_row("s-cpr", "s1", "s-ta", 1400, 10),                    # cpr 140 > 130: pause
                            ad_row("t-bad", "t1", "t-hi", 200, 0, hours_old=1)]})       # the same in a test campaign
    assert go(fake, True, Notes(), env=apps(tmp_path, TEST_AND_SCALE)) == 0
    assert [op["relative_url"] for op in fake.batches[0]] == ["s-bad", "s-cpr", "t-bad"]


def test_rule_profiles_are_the_autopause_values_with_the_profile_laid_over_them():
    default = profile_rules(RULES, "default")
    assert "profiles" not in default.to_dict() and default.cpr_bands == RULES.cpr_bands
    assert profile_rules(RULES, "test").to_dict() == default.to_dict() == profile_rules(RULES, "scale").to_dict()
    own = Settings(deep_merge(RULES.to_dict(), {"profiles": {"scale": {"zero_results_max_spend": 400}}}))
    assert profile_rules(own, "scale").zero_results_max_spend == 400 and profile_rules(own, "scale").cpr_bands == RULES.cpr_bands
    assert profile_rules(own, "default").zero_results_max_spend == 150
    with pytest.raises(KeyError, match="no rule profile 'nope'"):
        profile_rules(RULES, "nope")


def test_the_starved_rule_applies_only_to_ads_that_have_an_age():
    rules = Settings(deep_merge(RULES.to_dict(), {"starved_after_hours": 72, "starved_below_spend": 30}))
    assert evaluate(0, 500, rules) is not None                                    # an ad set (no age): the plain limit
    assert evaluate(0, 500, rules, age_hours=1) is not None                       # a new ad over the limit is paused too
    assert evaluate(0, 20, rules, age_hours=71) is None                           # starved, but not for long enough
    assert "not being given any budget" in evaluate(0, 20, rules, age_hours=72)   # given nothing for 72 hours
    assert evaluate(0, 30, rules, age_hours=72) is None                           # spent enough
    assert evaluate(1, 20, rules, age_hours=72) is None                           # it has a result: not starved
    assert evaluate(0, 20, RULES, age_hours=1000) is None                         # starved rule is off unless configured


def apps_file(tmp_path, apps: dict[str, str]):
    """accounts.yaml of several apps (key -> extra fields), each with its own database and folders as the registry requires."""
    path = tmp_path / "accounts.yaml"
    path.write_text("accounts:\n" + "".join(
        f"  {key}:\n    {extra}\n    overrides: {{paths: {{db: {tmp_path}/{key}/db, work_dir: {tmp_path}/{key}/w, "
        f"hooks_dir: {tmp_path}/{key}/h, ads_dir: {tmp_path}/{key}/a}}}}\n" for key, extra in apps.items()))
    return path


def test_each_app_is_paused_with_its_own_token_and_one_failing_app_does_not_stop_the_others(pings, tmp_path):
    path = apps_file(tmp_path, {"good": "env_prefix: META_", "bad": "env_prefix: BAD_"})
    env = {**ENV, "BAD_AD_ACCOUNT_ID": "9", "BAD_CAMPAIGN_ID_HINDI": "b-hi", ACCOUNTS_FILE_ENV: str(path)}
    fake = FakeMeta([[row("1", "c-hi", 200, 0)]])
    notes = Notes()
    tokens = []

    def client(account):
        tokens.append(account.key)
        if account.key == "bad":
            raise RuntimeError("BAD_ACCESS_TOKEN is not set")
        return GraphClient.from_settings("tok", S, transport=httpx.MockTransport(fake), sleep=lambda x: None, backoff=0)
    code = run_job(S, client, notes, env, True, "https://hc-ping.com/x")
    assert code == 1 and tokens == ["good", "bad"] and pings == ["/start", "/fail"]
    assert [op["relative_url"] for op in fake.batches[0]] == ["1"]                 # the good app was still paused
    assert notes.texts == ["⚠️ bad: BAD_ACCESS_TOKEN is not set"]


def test_when_every_app_fails_the_run_fails_with_all_their_messages(pings, tmp_path):
    path = apps_file(tmp_path, {"a": "env_prefix: META_", "b": "env_prefix: B_"})
    notes = Notes()
    code = run_job(S, lambda account: (_ for _ in ()).throw(RuntimeError(f"no token for {account.key}")), notes,
                   {**ENV, ACCOUNTS_FILE_ENV: str(path)}, True, "https://hc-ping.com/x")
    assert code == 1 and pings == ["/start", "/fail"]
    assert "Auto-pause failed" in notes.texts[0] and "a: no token for a" in notes.texts[0] and "b: no token for b" in notes.texts[0]
