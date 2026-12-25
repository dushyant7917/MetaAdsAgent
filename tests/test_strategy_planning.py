"""The planner and the daily plan with test and scale campaigns: fixed budgets reserved first, the ads of test campaigns
learned from, room per test campaign, and the owner's choice of campaign for each ad."""
import copy
import json
from datetime import datetime

import httpx
import pytest

from metaads.accounts import ACCOUNTS_FILE_ENV, get_account
from metaads.adplan import AdPlans
from metaads.config import Settings, load_settings
from metaads.jobs import JobStore
from metaads.meta import IST, GraphClient
from metaads.performance import Unit
from metaads.planning import FixedBudget, Inputs, Planner, Room, build_plan, room_of

BASE = copy.deepcopy(load_settings().to_dict())
BASE["ad_planning"]["monthly_budget_inr"] = 1000000
BASE["ad_planning"].pop("languages", None)
BASE["ad_planning"].pop("formats", None)
BASE["ad_planning"].pop("gst_pct", None)
NOW = datetime(2026, 11, 1, 14, 0, tzinfo=IST)
DAYS_LEFT = 29 + 10 / 24                       # from 14:00 on 1 Nov to the end of the month
ENV = {"META_AD_ACCOUNT_ID": "111", "META_CAMPAIGN_ID_HINDI": "c-hi"}

ACCOUNT = """accounts:
  app:
    upload_to: %(upload_to)s
    campaigns:
      - {key: test, template: test_cbo, id: t1, promote_to: scale, adsets: {hi: t-hi, ta: t-ta}}
      - {key: scale, template: scale_cbo, id: s1, adsets: {hi: s-hi, ta: s-ta}}
      - {key: old, template: test_cbo, id: t0, status: retired, adsets: {hi: o-hi}}
      - {key: fixed, template: test_abo, id: f1, adsets: {ta: f-ta}}
"""


def settings(**ad_planning) -> Settings:
    data = copy.deepcopy(BASE)
    data["ad_planning"].update(ad_planning)
    return Settings(data)


def app(tmp_path, upload_to="ask", s=None):
    path = tmp_path / "accounts.yaml"
    path.write_text(ACCOUNT % {"upload_to": upload_to})
    return get_account(s or settings(), {**ENV, ACCOUNTS_FILE_ENV: str(path)})


def conv(n):
    return [{"action_type": "start_trial_total", "value": str(n)}] if n else []


def unit(id, kind="adset", active=True, spend=0.0, results=0, hook=None, campaign=None, ad_format=None):
    return Unit(id, f"u {id}", "Hindi", active, 50000 if kind == "adset" else None, spend, results, None, 0.0, 0.0, None,
                hook, 0.0, ad_format, None, kind, campaign)


# ---------------- the budget model ----------------
def test_fixed_budgets_are_reserved_before_new_ads_are_affordable():
    small = settings(monthly_budget_inr=400000)                                  # not capped by max_new_per_day
    plain = build_plan(Inputs(NOW, ["Hindi"], 0.0, [], 0), small)
    reserved = build_plan(Inputs(NOW, ["Hindi"], 0.0, [], 0, fixed=[FixedBudget("test", 3000), FixedBudget("scale", 5000)]), small)
    assert reserved["committed_by_fixed_budgets_inr"] == pytest.approx(8000 * DAYS_LEFT, abs=0.01)
    assert [f["campaign"] for f in reserved["fixed_budgets"]] == ["test", "scale"] and reserved["fixed_budgets"][0]["daily_inr"] == 3000
    assert plain["free_for_new_ads_inr"] - reserved["free_for_new_ads_inr"] == pytest.approx(8000 * DAYS_LEFT, abs=0.01)
    assert reserved["new_ads_total"] < plain["new_ads_total"]


def test_fixed_budgets_that_use_the_whole_month_leave_no_new_ads_and_say_so():
    plan = build_plan(Inputs(NOW, ["Hindi"], 0.0, [], 0, fixed=[FixedBudget("scale", 40000)]), settings())
    assert plan["new_ads_total"] == 0 and any("fixed daily budgets of scale" in n for n in plan["notes"])


def test_the_gst_applies_to_the_fixed_budgets_too():
    taxed = settings(gst_pct=18)
    plan = build_plan(Inputs(NOW, ["Hindi"], 0.0, [], 0, fixed=[FixedBudget("test", 1000)]), taxed)
    assert plan["committed_by_fixed_budgets_inr"] == pytest.approx(1000 * DAYS_LEFT * 1.18, abs=0.01)


def test_ads_of_test_campaigns_teach_the_win_rate_but_do_not_set_the_cost_of_a_new_ad_set():
    paused_ad = unit("a1", kind="ad", active=False, spend=5000, results=3, campaign="test")      # a loser that cost 5,000
    only_ad_sets = build_plan(Inputs(NOW, ["Hindi"], 0.0, [], 0), settings())
    with_ads = build_plan(Inputs(NOW, ["Hindi"], 0.0, [paused_ad], 0), settings())
    # the loser ad is decided (so the win rate falls) but its 5,000 is not what a new ad set costs: the default stays
    assert with_ads["win_rate"] < only_ad_sets["win_rate"]
    default_loser = settings().ad_planning.default_loser_spend_inr
    p = 1.5 / 11                                         # one decided loser: (0 + 0.15 * 10) / (1 + 10)
    assert with_ads["expected_cost_per_new_ad_inr"] == pytest.approx((1 - p) * default_loser + p * 500 * 7, abs=0.01)


def test_a_running_ad_is_not_replayed_like_an_ad_set():
    running = unit("a2", kind="ad", spend=100, results=2, campaign="test")
    assert build_plan(Inputs(NOW, ["Hindi"], 0.0, [running], 0), settings())["committed_by_running_adsets_inr"] == 0


# ---------------- room in a test campaign ----------------
def test_room_follows_the_configured_limits_and_is_open_without_them(tmp_path):
    campaign = app(tmp_path).campaign("test")
    open_ended = settings(test_campaigns={"max_ads_per_adset": None, "min_daily_spend_per_ad_inr": None})
    assert room_of(campaign, {"hi": 1}, 3000, open_ended) == Room("test", {"hi": None, "ta": None}, None)
    assert room_of(campaign, {"hi": 1}, 3000, settings()).by_language == {"hi": 5, "ta": 6}      # settings.yaml: 6 ads per ad set
    limited = settings(test_campaigns={"max_ads_per_adset": 4, "min_daily_spend_per_ad_inr": 500})
    room = room_of(campaign, {"hi": 1, "ta": 4}, 3000, limited)
    assert room.by_language == {"hi": 3, "ta": 0} and room.total == 6 - 5               # 3000 / 500 = 6 ads, 5 live
    assert room_of(campaign, {"hi": 9}, 3000, limited).by_language["hi"] == 0 and room_of(campaign, {"hi": 9}, 3000, limited).total == 0


# ---------------- reading Meta with test and scale campaigns ----------------
class FakeMeta:
    def __init__(self):
        self.reads: list[dict] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        params = dict(req.url.params)
        self.reads.append({"path": req.url.path, **params})
        if "ids" in params:                                                       # daily budgets of campaigns
            return httpx.Response(200, json={"t1": {"daily_budget": "300000"}, "s1": {"daily_budget": "500000"}})
        if req.url.path.endswith("/adsets"):
            data = [{"id": "10", "name": "Hindi ad set", "campaign_id": "c-hi", "effective_status": "ACTIVE", "daily_budget": "50000",
                     "insights": {"data": [{"spend": "3000", "conversions": conv(60)}]}},
                    {"id": "f-ta", "name": "fixed Tamil", "campaign_id": "f1", "effective_status": "ACTIVE", "daily_budget": "70000"},
                    {"id": "f-hi", "name": "fixed Hindi", "campaign_id": "f1", "effective_status": "PAUSED", "daily_budget": "70000"}]
        elif req.url.path.endswith("/ads"):
            ad = lambda i, camp, adset, status, spend, n: {"id": i, "name": f"ad {i}", "campaign_id": camp, "adset_id": adset,
                                                           "effective_status": status,
                                                           "insights": {"data": [{"spend": str(spend), "conversions": conv(n)}]}}
            data = [ad("w1", "t1", "t-hi", "PAUSED", 4000, 40),        # a winner that was moved to scale, then paused
                    ad("a2", "t1", "t-hi", "ACTIVE", 100, 2),
                    ad("sc1", "s1", "s-hi", "ACTIVE", 9000, 100),      # its copy in scale: not counted again
                    ad("fx1", "f1", "f-ta", "ACTIVE", 50, 0)]
        elif params["level"] == "adset":
            data = [{"adset_id": "10", "date_start": f"2026-10-{d}", "spend": "500", "conversions": conv(5)} for d in (29, 30, 31)]
        else:
            data = [{"campaign_id": "c-hi", "spend": "4000"}, {"campaign_id": "t1", "spend": "1000"},
                    {"campaign_id": "s1", "spend": "2000"}, {"campaign_id": "t0", "spend": "500"}]
        return httpx.Response(200, json={"data": data})


def planner(tmp_path, s=None, upload_to="ask"):
    s = s or settings()
    acct = app(tmp_path, upload_to, s)
    store = JobStore(tmp_path / "jobs.db")
    _, (job,) = store.create_batch([{"language": "hi", "spoken_text": "moved hook", "thumbnail_text": "moved hook", "body": None}])
    store.upsert_meta_upload(job, adset_id="t-hi", ad_id="w1", campaign_id="t1", status="done")
    fake = FakeMeta()
    client = GraphClient.from_settings("tok", s, transport=httpx.MockTransport(fake), sleep=lambda x: None, backoff=0)
    return Planner(s, client, "111", acct.language_by_campaign(), store, clock=lambda: NOW, account=acct), fake


def test_the_month_counts_every_campaign_of_the_app_retired_ones_too(tmp_path):
    p, fake = planner(tmp_path)
    plan = p.run()
    assert plan["spent_this_month_inr"] == 7500                                # c-hi 4000 + test 1000 + scale 2000 + old 500
    month = next(r for r in fake.reads if "insights" in r["path"] and r.get("level") == "campaign")
    assert json.loads(month["filtering"])[0]["value"] == ["c-hi", "t1", "s1", "t0", "f1"]
    daily = next(r for r in fake.reads if r.get("level") == "adset")
    assert json.loads(daily["filtering"])[0]["value"] == ["c-hi"]              # only per-language ad sets are replayed


def test_fixed_budgets_come_from_the_campaign_or_from_its_active_ad_sets(tmp_path):
    plan = planner(tmp_path)[0].run()
    by = {f["campaign"]: f["daily_inr"] for f in plan["fixed_budgets"]}
    assert by == {"test": 3000, "scale": 5000, "fixed": 700}                   # the paused fixed ad set does not count
    assert plan["committed_by_fixed_budgets_inr"] == pytest.approx(8700 * DAYS_LEFT, abs=0.1)


def test_ads_are_read_once_and_a_moved_winner_is_a_win_of_its_hook_without_counting_its_scale_copy(tmp_path):
    p, fake = planner(tmp_path)
    plan = p.run()
    assert sum(r["path"].endswith("/ads") for r in fake.reads) == 1
    assert [w["spoken_text"] for w in p.hook_performance("hi")["winners"]] == ["moved hook"]
    # win rate: the ad set (60 results) and the moved test ad (40, paused) won, ad a2 and fx1 are undecided: 2 of 2 decided
    assert plan["win_rate"] == pytest.approx((2 + 0.15 * 10) / (2 + 10), abs=1e-3)


def test_rooms_are_listed_for_test_campaigns_and_never_for_the_scale_campaign(tmp_path):
    plan = planner(tmp_path)[0].run()
    assert {r["campaign"] for r in plan["rooms"]} == {"test", "fixed"} and all(r["total"] is None for r in plan["rooms"])
    limited = settings(test_campaigns={"max_ads_per_adset": 4, "min_daily_spend_per_ad_inr": 500})
    rooms = {r["campaign"]: r for r in planner(tmp_path, limited)[0].run()["rooms"]}
    assert rooms["test"]["by_language"] == {"hi": 3, "ta": 4} and rooms["test"]["total"] == 6 - 1     # one live ad (a2)
    assert rooms["fixed"]["by_language"] == {"ta": 3}                                                   # fx1 is live there


def test_without_an_account_the_planner_reads_as_before(tmp_path):
    s = settings()
    store = JobStore(tmp_path / "j.db")
    fake = FakeMeta()
    client = GraphClient.from_settings("tok", s, transport=httpx.MockTransport(fake), sleep=lambda x: None, backoff=0)
    plan = Planner(s, client, "111", {"c-hi": "Hindi"}, store, clock=lambda: NOW).run()
    assert len(fake.reads) == 3 and plan["fixed_budgets"] == [] and plan["rooms"] == []


# ---------------- the daily plan: where ads go ----------------
HI_SPOKEN = "News reporter हो तो आज ही ये app इस्तेमाल करो!"
HI_2 = "एक और नया hook, ये app देखो"
TA_SPOKEN = "நீங்கள் news reporter என்றால் இந்த app உங்களுக்கு தான்!"
LAUNCH_CLOCK = datetime(2026, 11, 2, 12, 0, tzinfo=IST)


class FakePipeline:
    def __init__(self):
        self.submitted = []

    def submit(self, items, chat_id=None, background=True, review=True):
        self.submitted.append(items)
        return f"b{len(self.submitted)}"


def plans(tmp_path, upload_to="ask", rooms=None, affordable=5):
    s = settings(daily_hooks=2)
    acct = app(tmp_path, upload_to, s)
    plan = {"launch_day": "2026-11-03", "budget_left_inr": 123456.0, "monthly_budget_inr": 200000.0,
            "expected_cost_per_new_ad_inr": 430.0, "format_reason": "x", "notes": [], "new_ads_total": affordable,
            "campaigns": [{"language": "Hindi", "new_ads": affordable, "new_hook_video_ads": affordable, "new_hook_image_ads": 0}],
            "rooms": rooms if rooms is not None else [
                {"campaign": "test", "total": None, "by_language": {"hi": None, "ta": None}},
                {"campaign": "fixed", "total": None, "by_language": {"ta": None}}],
            "fixed_budgets": [{"campaign": "test", "daily_inr": 3000.0, "committed_inr": 88000.0}]}
    pipeline = FakePipeline()
    ap = AdPlans(s, JobStore(tmp_path / "db.sqlite"), lambda: plan, pipeline, lambda: LAUNCH_CLOCK, account=acct)
    proposed = ap.propose([{"ad_format": "video", "spoken_text": HI_SPOKEN}, {"ad_format": "video", "spoken_text": HI_2}])
    return ap, proposed["plan_id"], pipeline, proposed["message"]


def test_the_plan_message_says_where_ads_can_go_and_which_budgets_are_reserved(tmp_path):
    ap, plan_id, pipeline, message = plans(tmp_path)
    assert "Where the ads can go:" in message and "test: fixed budget, no extra cost; room for any number" in message
    assert "scale" not in message.split("Where the ads can go:")[1].split("Fixed daily budgets")[0]      # scale takes no new ads
    assert "Fixed daily budgets already reserved: test Rs 3,000/day." in message and "→ test" in message
    assert "per_language_abo: a new ad set per ad, paid from the budget above" in message      # one line for all language campaigns
    (tmp_path / "fixed_upload").mkdir()
    assert "New ads go to test unless you name another campaign." in plans(tmp_path / "fixed_upload", upload_to="test")[3]


def test_an_app_with_only_per_language_campaigns_sees_no_where_block(tmp_path):
    s = settings(daily_hooks=2)
    path = tmp_path / "accounts.yaml"
    path.write_text("accounts:\n  app:\n    upload_to: ask\n")
    acct = get_account(s, {**ENV, ACCOUNTS_FILE_ENV: str(path)})
    plan = {"launch_day": "2026-11-03", "budget_left_inr": 1.0, "monthly_budget_inr": 2.0, "expected_cost_per_new_ad_inr": 3.0,
            "format_reason": "x", "notes": [], "new_ads_total": 2,
            "campaigns": [{"language": "Hindi", "new_ads": 2, "new_hook_video_ads": 2, "new_hook_image_ads": 0}]}
    ap = AdPlans(s, JobStore(tmp_path / "db.sqlite"), lambda: plan, FakePipeline(), lambda: LAUNCH_CLOCK, account=acct)
    assert "Where the ads can go" not in ap.propose([{"spoken_text": HI_SPOKEN}, {"spoken_text": HI_2}])["message"]


def test_a_language_with_several_campaigns_needs_the_owners_choice(tmp_path):
    ap, plan_id, pipeline, _ = plans(tmp_path)
    res = ap.approve(plan_id, [{"n": 1, "language": "ta", "spoken_text": TA_SPOKEN}])
    assert res["approved"] is False and "Where should the Tamil ads go?" in res["errors"][0] and pipeline.submitted == []
    ok = ap.approve(plan_id, [{"n": 1, "language": "ta", "campaign": "test", "spoken_text": TA_SPOKEN}])
    assert ok["approved"] and pipeline.submitted[0][0]["target_campaign"] == "test"


def test_a_fixed_upload_to_needs_no_answer_and_the_owner_can_still_name_another(tmp_path):
    ap, plan_id, pipeline, _ = plans(tmp_path, upload_to="test")
    assert ap.approve(plan_id, [{"n": 1, "language": "hi"}, {"n": 2, "language": "ta", "campaign": "fixed", "spoken_text": TA_SPOKEN}])["approved"]
    assert [i["target_campaign"] for i in pipeline.submitted[0]] == ["test", "fixed"]


def test_ads_may_not_be_picked_for_a_scale_or_retired_campaign(tmp_path):
    ap, plan_id, pipeline, _ = plans(tmp_path)
    scale = ap.approve(plan_id, [{"n": 1, "language": "hi", "campaign": "scale"}])
    old = ap.approve(plan_id, [{"n": 1, "language": "hi", "campaign": "old"}])
    assert "only receives ads moved" in scale["errors"][0] and "retired" in old["errors"][0]


def test_picks_beyond_the_room_of_a_test_campaign_or_the_budget_ask_for_confirmation(tmp_path):
    rooms = [{"campaign": "test", "total": 1, "by_language": {"hi": 1, "ta": 0}}, {"campaign": "fixed", "total": None, "by_language": {"ta": None}}]
    ap, plan_id, pipeline, _ = plans(tmp_path, upload_to="test", rooms=rooms)
    ads = [{"n": 1, "language": "hi"}, {"n": 2, "language": "hi"}, {"n": 1, "language": "ta", "spoken_text": TA_SPOKEN}]
    res = ap.approve(plan_id, ads)
    assert res["needs_confirmation"] and "test has room for 1 more Hindi ads, you asked for 2." in res["message"]
    assert "test has room for 0 more Tamil ads" in res["message"] and "room for 1 more ads in all, you asked for 3" in res["message"]
    assert pipeline.submitted == []
    assert ap.approve(plan_id, ads, over_budget_ok=True)["approved"]


def test_ads_for_test_campaigns_do_not_count_against_the_budget_of_per_language_ad_sets(tmp_path):
    ap, plan_id, pipeline, _ = plans(tmp_path, upload_to="test", affordable=0)
    assert ap.approve(plan_id, [{"n": 1, "language": "hi"}, {"n": 2, "language": "hi"}])["approved"]      # budget affords 0 own ad sets
    (tmp_path / "own").mkdir()
    ap2, plan2, _, _ = plans(tmp_path / "own", upload_to="per_language_abo", affordable=1)
    res = ap2.approve(plan2, [{"n": 1, "language": "hi"}, {"n": 2, "language": "hi"}])
    assert res["needs_confirmation"] and "2 ads that get an ad set of their own, but the budget affords 1" in res["message"]
