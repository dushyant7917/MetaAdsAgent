"""The registry of apps and campaigns (metaads.accounts): the one app of .env, accounts.yaml, its checks, and the
overlay of an app's own values over settings.yaml."""
import copy

import httpx
import pytest

from metaads.accounts import (ACCOUNTS_FILE_ENV, AccountsError, adset_gaps, check_against_meta, get_account, load_accounts)
from metaads.adaccount import fetch_ads
from metaads.config import Settings, deep_merge, load_settings, with_overrides
from metaads.meta import GraphClient

_data = copy.deepcopy(load_settings().to_dict())
_data["paths"]["shared_db"] = "/tmp/shared.db"          # several apps count the daily video cap in one database
S = Settings(_data)
ENV = {"META_AD_ACCOUNT_ID": "act_111", "META_CAMPAIGN_ID_HINDI": "c-hi", "META_CAMPAIGN_ID_TAMIL": "c-ta"}

FILE = """
accounts:
  dailystory:
    env_prefix: META_
    upload_to: ask
    campaigns:
      - {key: test, template: test_cbo, id: 901, promote_to: scale, adsets: {hi: "911", ta: "912"}}
      - {key: scale, template: scale_cbo, id: 902, adsets: {hi: "921", ta: "922"}}
      - {key: old, template: per_language_abo, id: 903, language: te, status: retired}
    overrides:
      meta: {cost_per_result_goal: 10000, daily_budget: 70000}
      paths: {db: /srv/ds/jobs.db, work_dir: /srv/ds/work, hooks_dir: /srv/ds/hooks, ads_dir: /srv/ds/ads}
  other:
    env_prefix: OTHER_
    overrides:
      meta: {cost_per_result_goal: null}
      paths: {db: /srv/other/jobs.db, work_dir: /srv/other/work, hooks_dir: /srv/other/hooks, ads_dir: /srv/other/ads}
"""


def write(tmp_path, text):
    path = tmp_path / "accounts.yaml"
    path.write_text(text)
    return {**ENV, ACCOUNTS_FILE_ENV: str(path)}


def broken(tmp_path, campaigns, extra=""):
    env = write(tmp_path, f"accounts:\n  app:\n    {extra}\n    campaigns:\n{campaigns}\n")
    with pytest.raises(AccountsError) as e:
        load_accounts(S, env)
    return str(e.value)


# ---------- without accounts.yaml: the one app of .env, as before ----------
def test_without_a_file_there_is_one_app_with_the_language_campaigns_of_env():
    accounts = load_accounts(S, {**ENV, ACCOUNTS_FILE_ENV: "/nonexistent/accounts.yaml"})
    assert list(accounts) == ["default"]
    app = accounts["default"]
    assert app.env_prefix == "META_" and app.upload_to == "ask" and app.ad_account_id == "111"
    assert [(c.key, c.id, c.language, c.template, c.unit, c.raise_budget) for c in app.campaigns] == [
        ("per_language_abo_hi", "c-hi", "hi", "per_language_abo", "adset", True),
        ("per_language_abo_ta", "c-ta", "ta", "per_language_abo", "adset", True)]
    assert app.language_by_campaign() == {"c-hi": "Hindi", "c-ta": "Tamil"}


def test_an_app_without_campaigns_or_an_ad_account_says_which_env_value_is_missing():
    gone = {ACCOUNTS_FILE_ENV: "/nonexistent/accounts.yaml"}
    assert get_account(S, {**ENV, **gone}).ad_account_id == "111"                     # "act_" is dropped
    with pytest.raises(RuntimeError, match="No META_CAMPAIGN_ID_<LANGUAGE> is set in .env"):
        get_account(S, {"META_AD_ACCOUNT_ID": "1", **gone}).require_campaigns()
    with pytest.raises(RuntimeError, match="META_AD_ACCOUNT_ID is not set in .env"):
        _ = get_account(S, {"META_CAMPAIGN_ID_HINDI": "c", **gone}).ad_account_id
    assert get_account(S, gone).language_by_campaign() == {}                         # unset language campaigns are skipped


# ---------- accounts.yaml ----------
def test_accounts_yaml_lists_campaigns_built_from_templates(tmp_path):
    env = write(tmp_path, FILE)
    accounts = load_accounts(S, env)
    assert list(accounts) == ["dailystory", "other"]
    app = accounts["dailystory"]
    # the language campaigns of .env come first, then the listed ones (ids written as numbers become text)
    assert [c.key for c in app.campaigns] == ["per_language_abo_hi", "per_language_abo_ta", "test", "scale", "old"]
    test, scale, old = app.campaign("test"), app.campaign("scale"), app.campaign("old")
    assert (test.id, test.budget_type, test.unit, test.raise_budget, test.rules, test.promote_to) == ("901", "cbo", "ad", False, "test", "scale")
    assert test.adsets == {"hi": "911", "ta": "912"} and test.language is None
    assert (scale.template, scale.rules, scale.promote_to) == ("scale_cbo", "scale", None)
    assert [c.key for c in app.open_campaigns()] == ["per_language_abo_hi", "per_language_abo_ta", "test", "scale"]
    assert old.status == "retired" and app.campaign("nope") is None


def test_only_active_one_language_campaigns_are_what_the_current_jobs_manage(tmp_path):
    app = get_account(S, write(tmp_path, FILE), "dailystory")
    # test and scale serve many languages and retired ones nothing: the timers of one ad set per ad do not touch them yet
    assert app.language_by_campaign() == {"c-hi": "Hindi", "c-ta": "Tamil"}


def test_an_app_has_its_own_values_laid_over_settings_yaml(tmp_path):
    accounts = load_accounts(S, write(tmp_path, FILE))
    mine, other = accounts["dailystory"].settings, accounts["other"].settings
    assert mine.meta.cost_per_result_goal == 10000 and mine.meta.daily_budget == 70000
    assert mine.meta.cta == S.meta.cta                                    # untouched values stay
    assert mine.paths.work_dir == "/srv/ds/work" and mine.paths.db == "/srv/ds/jobs.db" and mine.paths.body_dir == S.paths.body_dir
    assert other.meta.cost_per_result_goal is None and other.meta.daily_budget == S.meta.daily_budget
    assert S.meta.daily_budget != 70000                                   # the shared settings were not changed


def test_the_env_prefix_picks_the_secrets_and_campaigns_of_each_app(tmp_path):
    env = {**write(tmp_path, FILE), "OTHER_AD_ACCOUNT_ID": "act_222", "OTHER_CAMPAIGN_ID_GUJARATI": "o-gu"}
    accounts = load_accounts(S, env)
    assert accounts["other"].ad_account_id == "222" and accounts["other"].language_by_campaign() == {"o-gu": "Gujarati"}
    assert accounts["dailystory"].ad_account_id == "111"


def test_several_apps_need_a_name_one_app_does_not(tmp_path):
    env = write(tmp_path, FILE)
    with pytest.raises(AccountsError, match="several apps .*dailystory, other"):
        get_account(S, env)
    with pytest.raises(AccountsError, match="Unknown app 'x'"):
        get_account(S, env, "x")
    assert get_account(S, env, "other").key == "other"
    assert get_account(S, {**ENV, ACCOUNTS_FILE_ENV: "/nonexistent"}).key == "default"


def test_upload_to_is_ask_or_a_campaign_key_or_a_template_name(tmp_path):
    assert get_account(S, write(tmp_path, FILE), "dailystory").upload_to == "ask"
    for target in ("test", "per_language_abo", "scale_cbo"):
        env = write(tmp_path, FILE.replace("upload_to: ask", f"upload_to: {target}"))
        assert get_account(S, env, "dailystory").upload_to == target
    with pytest.raises(AccountsError, match="upload_to 'nowhere'"):
        load_accounts(S, write(tmp_path, FILE.replace("upload_to: ask", "upload_to: nowhere")))


# ---------- mistakes in the file are caught when it is read ----------
def test_mistakes_in_the_file_are_named(tmp_path):
    ok = "      - {key: a, template: test_cbo, id: 1, adsets: {hi: '5'}}"
    assert "unknown template 'nope'" in broken(tmp_path, "      - {key: a, template: nope, id: 1}")
    assert "`id` is missing" in broken(tmp_path, "      - {key: a, template: test_cbo}")
    assert "unknown field(s) colour" in broken(tmp_path, "      - {key: a, template: test_cbo, id: 1, colour: red}")
    assert "the key is used twice" in broken(tmp_path, ok + "\n" + ok.replace("id: 1", "id: 2"))
    assert "is also the id of 'a'" in broken(tmp_path, ok + "\n" + ok.replace("key: a", "key: b"))
    assert "status must be one of active, retired" in broken(tmp_path, ok.replace("}", ", status: paused}"))
    assert "budget_type must be abo/cbo" in broken(tmp_path, ok.replace("}", ", budget_type: xyz}"))
    assert "'xx' is not a language" in broken(tmp_path, ok.replace("hi:", "xx:"))
    assert "unknown field(s) mood" in broken(tmp_path, ok, extra="mood: good")


def test_promotion_targets_must_exist_take_ads_and_have_an_ad_set_for_every_language(tmp_path):
    src = "      - {key: a, template: test_cbo, id: 1, promote_to: b, adsets: {hi: '5', ta: '6'}}"
    assert "promote_to 'b' is not a campaign" in broken(tmp_path, src)
    target = "      - {key: b, template: scale_cbo, id: 2, adsets: {hi: '7'}}"
    env = write(tmp_path, f"accounts:\n  app:\n    campaigns:\n{src}\n{target}\n")      # no error of the file: setup_adsets makes it
    gaps = adset_gaps(get_account(S, env))
    assert len(gaps) == 1 and "which has no ad set for ta" in gaps[0] and "setup_adsets --campaign b" in gaps[0]
    own = "      - {key: a, template: test_cbo, id: 1, promote_to: a, adsets: {hi: '5'}}"
    assert "must be another campaign" in broken(tmp_path, own)
    per_ad_set = "      - {key: b, template: per_language_abo, id: 2, language: hi}"
    assert "must be another campaign whose ads are managed one by one" in broken(tmp_path, src + "\n" + per_ad_set)


def test_an_empty_or_missing_accounts_mapping_is_an_error(tmp_path):
    with pytest.raises(AccountsError, match="needs an `accounts:` mapping"):
        load_accounts(S, write(tmp_path, "something: else\n"))


# ---------- overlay ----------
def test_deep_merge_merges_mappings_and_replaces_everything_else_without_touching_the_inputs():
    base = {"a": {"x": 1, "y": {"z": 2}}, "list": [1, 2], "keep": 5}
    merged = deep_merge(base, {"a": {"y": {"z": 3}}, "list": [9], "new": {"k": 1}})
    assert merged == {"a": {"x": 1, "y": {"z": 3}}, "list": [9], "keep": 5, "new": {"k": 1}}
    assert base == {"a": {"x": 1, "y": {"z": 2}}, "list": [1, 2], "keep": 5}


def test_overrides_may_set_a_value_to_none_and_resolve_relative_paths_like_the_base():
    mine = with_overrides(S, {"meta": {"cost_per_result_goal": None}, "paths": {"db": "data/other.db"}})
    assert mine.meta.cost_per_result_goal is None and mine.paths.db.endswith("/data/other.db") and mine.paths.db.startswith("/")
    assert mine.paths.ads_dir == S.paths.ads_dir


# ---------- reading Meta ----------
class Meta:
    """A Graph API answering `?ids=...&fields=...` from a dict of id -> fields."""
    def __init__(self, rows):
        self.rows, self.requests = rows, []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append({"path": req.url.path, **dict(req.url.params)})
        ids = req.url.params["ids"].split(",") if "ids" in req.url.params else []
        return httpx.Response(200, json={i: self.rows[i] for i in ids if i in self.rows})


def client(meta):
    return GraphClient.from_settings("tok", S, transport=httpx.MockTransport(meta), sleep=lambda x: None, backoff=0)


def good_rows():
    return {"c-hi": {"account_id": "111", "effective_status": "ACTIVE"}, "c-ta": {"account_id": "111", "effective_status": "ACTIVE"},
            "901": {"account_id": "111", "effective_status": "ACTIVE", "daily_budget": "100000"},
            "902": {"account_id": "111", "effective_status": "ACTIVE", "daily_budget": "500000"},
            "911": {"campaign_id": "901"}, "912": {"campaign_id": "901"}, "921": {"campaign_id": "902"}, "922": {"campaign_id": "902"}}


def test_check_refuses_a_lifetime_budget(tmp_path):
    app = get_account(S, write(tmp_path, FILE.replace("      - {key: old, template: per_language_abo, id: 903, language: te, status: retired}\n", "")), "dailystory")
    rows = good_rows()
    rows["902"] = {"account_id": "111", "effective_status": "ACTIVE", "lifetime_budget": "5000000"}
    assert check_against_meta(app, client(Meta(rows))) == ["scale: campaign 902 has a lifetime budget; only daily budgets are supported"]


def test_check_reads_the_campaigns_and_ad_sets_in_two_calls_and_finds_nothing_wrong(tmp_path):
    app = get_account(S, write(tmp_path, FILE.replace("      - {key: old, template: per_language_abo, id: 903, language: te, status: retired}\n", "")), "dailystory")
    meta = Meta(good_rows())
    assert check_against_meta(app, client(meta)) == []
    assert len(meta.requests) == 2 and meta.requests[0]["ids"] == "c-hi,c-ta,901,902"
    assert meta.requests[1]["ids"] == "911,912,921,922"


def test_check_names_every_mismatch(tmp_path):
    app = get_account(S, write(tmp_path, FILE.replace("      - {key: old, template: per_language_abo, id: 903, language: te, status: retired}\n", "")), "dailystory")
    rows = good_rows()
    rows["901"] = {"account_id": "999", "effective_status": "ACTIVE"}                  # other account, and no budget for a CBO
    rows["c-hi"]["daily_budget"] = "5000"                                               # a budget on an ABO campaign
    rows["c-ta"]["effective_status"] = "ARCHIVED"
    del rows["902"]                                                                     # not found
    rows["921"] = {"campaign_id": "901"}                                                # ad set of another campaign
    del rows["922"]
    problems = check_against_meta(app, client(Meta(rows)))
    assert problems == [
        "per_language_abo_hi: template says ABO but campaign c-hi has a campaign budget",
        "per_language_abo_ta: campaign c-ta is ARCHIVED in Meta but active here",
        "test: campaign 901 belongs to ad account 999, not 111",
        "test: template says CBO but campaign 901 has no daily campaign budget",
        "scale: campaign 902 was not found",
        "scale: the hi ad set 921 is in campaign 901, not 902",
        "scale: the ta ad set 922 was not found"]


def test_check_reports_a_meta_error_instead_of_crashing(tmp_path):
    app = get_account(S, write(tmp_path, FILE), "dailystory")
    down = lambda req: httpx.Response(400, json={"error": {"message": "bad token", "code": 190}})
    assert check_against_meta(app, GraphClient.from_settings("t", S, transport=httpx.MockTransport(down), sleep=lambda x: None)) == [
        "Meta could not read the campaigns: bad token (code 190)"]


def test_fetch_ads_reads_the_account_level_ads_edge_with_the_status_filter():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, dict(req.url.params)))
        return httpx.Response(200, json={"data": [{"id": "9"}]})
    rows = fetch_ads(client(handler), "111", "id,adset_id", ("ACTIVE", "PAUSED"))
    assert rows == [{"id": "9"}]
    path, params = seen[0]
    assert path.endswith("/act_111/ads") and params["fields"] == "id,adset_id" and params["limit"] == "100"
    assert '"value": ["ACTIVE", "PAUSED"]' in params["filtering"]


# ---------- what jobs need from an app ----------
def test_a_campaign_may_only_name_a_rule_profile_that_exists(tmp_path):
    assert "rules 'harsh' is not a profile of autopause.profiles" in broken(
        tmp_path, "      - {key: a, template: test_cbo, id: 1, rules: harsh}")
    app = get_account(S, write(tmp_path, "accounts:\n  app:\n    campaigns:\n      - {key: a, template: test_cbo, id: 1, rules: scale}\n"), "app")
    assert app.campaign("a").rules == "scale"                         # a campaign may use another profile than its template


def test_the_language_of_an_ad_set_comes_from_its_campaign_or_from_the_ad_set_lists(tmp_path):
    app = get_account(S, write(tmp_path, FILE), "dailystory")
    test, per_language = app.campaign("test"), app.campaign("per_language_abo_hi")
    assert app.language_name(test, "912") == "Tamil" and app.language_name(test, "911") == "Hindi"
    assert app.language_name(test, "999") == "?"                      # an ad set the file does not list
    assert app.language_name(per_language, "anything") == "Hindi"


def test_a_job_has_nothing_to_do_for_an_app_without_active_campaigns(tmp_path):
    with pytest.raises(RuntimeError, match="No OTHER_CAMPAIGN_ID_<LANGUAGE> is set in .env and no active campaign"):
        get_account(S, write(tmp_path, FILE), "other").require_campaigns()
    get_account(S, write(tmp_path, FILE), "dailystory").require_campaigns()


def test_for_each_account_keeps_going_after_a_failure_and_names_the_failed_app(tmp_path):
    from metaads.jobrunner import for_each_account
    accounts = load_accounts(S, write(tmp_path, FILE))

    def run_one(account):
        if account.key == "dailystory":
            raise ValueError("boom")
        return account.key
    assert for_each_account(accounts, run_one) == (["other"], ["dailystory: boom"])
    with pytest.raises(RuntimeError, match="dailystory: boom\nother: boom"):
        for_each_account(accounts, lambda a: (_ for _ in ()).throw(ValueError("boom")))
    one = {"default": accounts["other"]}
    with pytest.raises(ValueError, match="^boom$"):                  # one app: its own error, as before
        for_each_account(one, lambda a: (_ for _ in ()).throw(ValueError("boom")))
    assert for_each_account(one, lambda a: 1) == ([1], [])


# ---------------- several apps must not share folders or databases ----------------
def two_apps(tmp_path, other_paths, settings=S):
    text = FILE.split("  other:")[0] + "  other:\n    env_prefix: OTHER_\n    overrides:\n      paths: " + other_paths + "\n"
    return load_accounts(settings, write(tmp_path, text))


@pytest.mark.parametrize("name", ["db", "work_dir", "hooks_dir", "ads_dir"])
def test_two_apps_may_not_use_the_same_database_or_folder(tmp_path, name):
    own = {"db": "/srv/o/jobs.db", "work_dir": "/srv/o/work", "hooks_dir": "/srv/o/hooks", "ads_dir": "/srv/o/ads"}
    own[name] = {"db": "/srv/ds/jobs.db", "work_dir": "/srv/ds/work", "hooks_dir": "/srv/ds/hooks", "ads_dir": "/srv/ds/ads"}[name]
    with pytest.raises(AccountsError, match=f"both use paths.{name}"):
        two_apps(tmp_path, "{" + ", ".join(f"{k}: {v}" for k, v in own.items()) + "}")


def test_several_apps_need_a_shared_database_for_the_video_cap(tmp_path):
    own = "{db: /srv/o/jobs.db, work_dir: /srv/o/work, hooks_dir: /srv/o/hooks, ads_dir: /srv/o/ads}"
    with pytest.raises(AccountsError, match="paths.shared_db must be set"):
        two_apps(tmp_path, own, settings=load_settings())
    assert list(two_apps(tmp_path, own)) == ["dailystory", "other"]
    # a different shared database per app would not count across apps
    with pytest.raises(AccountsError, match="paths.shared_db must be set"):
        two_apps(tmp_path, own.replace("}", ", shared_db: /srv/o/shared.db}"))


def test_one_app_needs_no_shared_database(tmp_path):
    env = write(tmp_path, "accounts:\n  only:\n    env_prefix: META_\n")
    assert list(load_accounts(load_settings(), env)) == ["only"]
