import copy
from datetime import datetime, timedelta, timezone

import pytest

from metaads.adplan import AdPlanError, AdPlans, native_words
from metaads.config import Settings, load_settings
from metaads.jobs import JobStore
from metaads.pipeline import ValidationError

BASE = load_settings()
IST = timezone(timedelta(hours=5, minutes=30))
NOON = datetime(2026, 11, 2, 12, 0, tzinfo=IST)

HI_SPOKEN = "News reporter हो तो आज ही ये app इस्तेमाल करो!"
TA_SPOKEN = "நீங்கள் news reporter என்றால் இந்த app உங்களுக்கு தான்!"
TA_THUMB = "news reporter என்றால் இந்த app"
HI_2 = "एक और नया hook, ये app देखो"


def campaign(name, video=0, image=0):
    return {"language": name, "new_ads": video + image, "new_hook_video_ads": video, "new_hook_image_ads": image}


def plan_of(*campaigns, total=None, launch="2026-11-03"):
    return {"launch_day": launch, "budget_left_inr": 123456.0, "monthly_budget_inr": 200000.0,
            "expected_cost_per_new_ad_inr": 430.0, "format_reason": "video ads: 3 of 20 decided ad sets won; image ads: "
            "1 of 4; so 40% of new hooks are image ads", "notes": [],
            "new_ads_total": sum(c["new_ads"] for c in campaigns) if total is None else total,
            "campaigns": list(campaigns)}


class FakePipeline:
    def __init__(self, fail_for=None):
        self.submitted, self.fail_for = [], fail_for

    def submit(self, items, chat_id=None, background=True, review=True):
        if self.fail_for and any(self.fail_for in i["spoken_text"] for i in items):
            raise ValidationError("Daily video cap reached")
        self.submitted.append((items, review))
        return f"b{len(self.submitted)}"


def make(tmp_path, plan, pipeline=None, clock=NOON, **settings_changes):
    d = copy.deepcopy(BASE.to_dict())
    d["ad_planning"].update({"daily_hooks": 2, **settings_changes})
    s = Settings(d)
    store = JobStore(tmp_path / "db.sqlite")
    pipeline = pipeline or FakePipeline()
    return AdPlans(s, store, lambda: plan, pipeline, lambda: clock), store, pipeline


def hook(spoken=HI_SPOKEN, thumb=None, fmt="video"):
    return {"ad_format": fmt, "spoken_text": spoken, **({"thumbnail_text": thumb} if thumb else {})}


def two(first=HI_SPOKEN, second=HI_2):
    return [hook(first), hook(second)]


def pick(n, language="hi", **texts):
    return {"n": n, "language": language, **texts}


def tamil(n):
    return pick(n, "ta", spoken_text=TA_SPOKEN)


HINDI_3 = plan_of(campaign("Hindi", video=2), campaign("Tamil", video=1))


def test_the_heartbeat_pings_when_a_plan_is_made_and_fails_when_meta_cannot_be_read(tmp_path, monkeypatch):
    pings = []
    monkeypatch.setattr("metaads.adplan.ping", lambda url, suffix="", settings=None: pings.append((url, suffix)))
    ap, *_ = make(tmp_path, HINDI_3)
    ap.heartbeat = "https://hc.example/abc"
    assert ap.propose([])["proposed"] is False and pings == []                                    # errors: no ping
    assert ap.propose(two())["proposed"] is True and pings == [("https://hc.example/abc", "")]
    def broken():
        raise RuntimeError("Meta is down")
    ap.plan_new_ads = broken
    with pytest.raises(RuntimeError):
        ap.propose([])
    assert pings[-1] == ("https://hc.example/abc", "/fail")


def test_native_words_counts_words_with_letters_of_the_script():
    assert native_words("News reporter हो तो यह video", "DEVANAGARI") == 3          # हो, तो, यह
    assert native_words("news video app", "DEVANAGARI") == 0
    assert native_words(TA_SPOKEN, "TAMIL") >= 4 and native_words(TA_SPOKEN, "DEVANAGARI") == 0


def test_the_plan_lists_numbered_hindi_hooks_what_the_budget_affords_and_how_to_reply(tmp_path):
    ap, store, _ = make(tmp_path, HINDI_3)
    res = ap.propose([hook(), hook(HI_2, thumb="एक और hook")])
    assert res["proposed"] is True and store.latest_ad_plan("pending")["id"] == res["plan_id"]
    msg = res["message"]
    assert msg.startswith("📋 Ad plan for the launch on Tue 03 Nov")
    assert "2 new hooks. The budget affords 3 new ads" in msg and "Rs 123,456 of Rs 200,000" in msg
    assert "1. Video hook\n   Thumbnail and dialogue: " + HI_SPOKEN in msg
    assert f"\n\n2. Video hook\n   Thumbnail: एक और hook\n   Dialogue: {HI_2}" in msg
    assert '"1: ta, te; 4: all"' in msg and "ta (Tamil)" in msg
    assert "Image or video" not in msg and "winning" not in msg.lower()


def test_the_hooks_are_split_into_video_and_image_like_the_budget_plan(tmp_path):
    ap, *_ = make(tmp_path, plan_of(campaign("Hindi", video=1, image=1)))
    res = ap.propose(two())
    assert res["expected_hooks"] == {"video": 1, "image": 1} and "image hooks: the plan needs 1, got 0" in res["errors"]
    res = ap.propose([hook(), hook(HI_2, fmt="image")])
    assert res["proposed"] is True and "2. Image hook" in res["message"] and "Image or video:" in res["message"]


def test_hooks_are_still_sent_when_the_budget_affords_nothing(tmp_path):
    ap, *_ = make(tmp_path, {**plan_of(campaign("Hindi")), "notes": ["The budget left does not cover another ad."]})
    res = ap.propose(two())
    assert res["proposed"] is True and "affords 0 new ads" in res["message"] and "does not cover" in res["message"]
    assert ap.approve(res["plan_id"], [pick(1)])["needs_confirmation"] is True


@pytest.mark.parametrize("hooks,needle", [
    ([hook()], "video hooks: the plan needs 2, got 1"),
    (two("news video app only latin letters"), "needs at least 2 words in Devanagari"),
    (two(TA_SPOKEN), "needs at least 2 words in Devanagari"),                          # only the plan's language
    (two(HI_2, HI_2), "appears twice in the plan"),
    (two("News reporter हो तो यह video आपके लिए है! ऐसी news video बनानी सीखनी है?"), "already exists"),
    ([hook(thumb="only latin thumbnail"), hook(HI_2)], "thumbnail text needs at least 1 word"),
])
def test_a_plan_that_does_not_fit_the_rules_is_refused_with_the_reasons_and_nothing_is_stored(tmp_path, hooks, needle):
    ap, store, _ = make(tmp_path, HINDI_3)
    res = ap.propose(hooks)
    assert res["proposed"] is False and any(needle in e for e in res["errors"]), res
    assert res["expected_hooks"] == {"video": 2, "image": 0}
    assert store.latest_ad_plan() is None


def test_a_hook_already_made_or_proposed_earlier_is_refused(tmp_path):
    ap, store, _ = make(tmp_path, HINDI_3)
    store.create_batch([{"language": "hi", "spoken_text": HI_SPOKEN, "thumbnail_text": HI_SPOKEN}])
    assert any("already exists" in e for e in ap.propose(two())["errors"])
    assert ap.propose(two("पहला नया hook, ये app देखो", HI_2))["proposed"] is True
    res = ap.propose(two(HI_2, "तीसरा नया hook, ये app देखो"))                            # never picked, still not repeated
    assert any("already exists" in e for e in res["errors"])


def test_a_new_plan_supersedes_the_old_one_and_only_the_newest_can_be_decided(tmp_path):
    ap, store, _ = make(tmp_path, HINDI_3)
    old = ap.propose(two())["plan_id"]
    new = ap.propose(two("पहला नया hook, ये app देखो", "तीसरा नया hook, ये app देखो"))["plan_id"]
    assert store.get_ad_plan(old)["status"] == "superseded" and ap.current()["plan_id"] == new
    with pytest.raises(AdPlanError, match="superseded"):
        ap.approve(old, [pick(1)])
    with pytest.raises(AdPlanError, match="Unknown plan"):
        ap.reject("nope")


def test_only_the_picked_hooks_are_made_in_the_picked_languages_in_batches_with_review(tmp_path):
    ap, store, pipe = make(tmp_path, HINDI_3)
    ap.s.limits.to_dict()["max_batch_items"] = 2                                     # more ads than one batch is split
    plan_id = ap.propose([hook(thumb="छोटा hook"), hook(HI_2)])["plan_id"]
    res = ap.approve(plan_id, [pick(1, spoken_text="ignored for the plan's own language"),
                               pick(1, "ta", spoken_text=TA_SPOKEN, thumbnail_text=TA_THUMB), tamil(2)])
    assert res["approved"] is True and res["ads_started"] == 3 and res["errors"] == []
    assert [len(items) for items, _ in pipe.submitted] == [2, 1] and all(review is True for _, review in pipe.submitted)
    assert pipe.submitted[0][0] == [
        {"language": "hi", "spoken_text": HI_SPOKEN, "thumbnail_text": "छोटा hook", "ad_format": "video"},
        {"language": "ta", "spoken_text": TA_SPOKEN, "thumbnail_text": TA_THUMB, "ad_format": "video"}]
    assert pipe.submitted[1][0][0]["thumbnail_text"] == TA_SPOKEN                    # the thumbnail follows the dialogue
    assert [m["language"] for m in store.get_ad_plan(plan_id)["items"][0]["made"]] == ["hi", "ta"]
    with pytest.raises(AdPlanError, match="approved"):
        ap.approve(plan_id, [pick(1)])                                               # the approval is used once


@pytest.mark.parametrize("ads,needle", [
    ([], "No ads asked for"),
    ([pick(9)], "#9 (hi): not in the plan"),
    ([pick(1, "xx")], "unknown language"),
    ([pick(1), pick(1)], "asked for twice"),
    ([pick(1, "ta")], "needs at least 2 words in Tamil"),                            # no translation
    ([pick(1, "ta", spoken_text=HI_SPOKEN)], "needs at least 2 words in Tamil"),     # not translated
    ([pick(2, "ta", spoken_text=TA_SPOKEN)], "thumbnail text needs at least 1 word"),  # own thumbnail not translated
])
def test_picks_that_cannot_be_made_are_refused_and_nothing_starts(tmp_path, ads, needle):
    ap, store, pipe = make(tmp_path, HINDI_3)
    plan_id = ap.propose([hook(), hook(HI_2, thumb="एक और hook")])["plan_id"]
    res = ap.approve(plan_id, ads)
    assert res["approved"] is False and any(needle in e for e in res["errors"]), res
    assert pipe.submitted == [] and store.get_ad_plan(plan_id)["status"] == "pending"


def test_more_ads_than_the_budget_affords_need_the_owners_confirmation(tmp_path):
    ap, store, pipe = make(tmp_path, plan_of(campaign("Hindi", video=1)))
    plan_id = ap.propose(two())["plan_id"]
    res = ap.approve(plan_id, [pick(1), pick(2)])
    assert res["approved"] is False and res["needs_confirmation"] is True and (res["ads_asked"], res["affordable_ads"]) == (2, 1)
    assert pipe.submitted == [] and store.get_ad_plan(plan_id)["status"] == "pending"
    assert ap.approve(plan_id, [pick(1), pick(2)], over_budget_ok=True)["ads_started"] == 2


def test_one_failing_batch_does_not_stop_the_rest_and_a_plan_that_started_nothing_stays_usable(tmp_path):
    ap, store, pipe = make(tmp_path, HINDI_3, pipeline=FakePipeline(fail_for="BOOM"))
    ap.s.limits.to_dict()["max_batch_items"] = 1
    plan_id = ap.propose(two("BOOM नया hook, ये app देखो", HI_2))["plan_id"]
    res = ap.approve(plan_id, [pick(1)])
    assert res["approved"] is False and store.get_ad_plan(plan_id)["status"] == "pending"
    res = ap.approve(plan_id, [pick(1), pick(2)])
    assert res["approved"] is True and res["ads_started"] == 1 and res["errors"][0].startswith("#1 (hi)")
    assert store.get_ad_plan(plan_id)["status"] == "approved"


def test_a_plan_cannot_be_approved_once_its_launch_has_started(tmp_path):
    ap, store, pipe = make(tmp_path, HINDI_3, clock=datetime(2026, 11, 3, 6, 0, tzinfo=IST))
    plan_id = ap.propose(two())["plan_id"]
    with pytest.raises(AdPlanError, match="launch of 2026-11-03, which has started"):
        ap.approve(plan_id, [pick(1)])
    assert pipe.submitted == [] and store.get_ad_plan(plan_id)["status"] == "pending"
    ap.clock = lambda: datetime(2026, 11, 3, 5, 59, tzinfo=IST)
    assert ap.approve(plan_id, [pick(1)])["approved"] is True


def test_revise_changes_texts_and_drops_hooks_keeping_the_numbers(tmp_path):
    ap, store, _ = make(tmp_path, HINDI_3, daily_hooks=3)
    plan_id = ap.propose([hook(), hook(HI_2), hook("तीसरा नया hook, ये app देखो")])["plan_id"]
    res = ap.revise(plan_id, replace=[{"n": 3, "spoken_text": "बदला हुआ hook, ये app देखो"}], remove=[1])
    assert res["revised"] is True
    items = store.get_ad_plan(plan_id)["items"]
    assert [i["n"] for i in items] == [2, 3] and items[1]["spoken_text"] == "बदला हुआ hook, ये app देखो"
    assert items[1]["thumbnail_text"] == items[1]["spoken_text"]                 # it followed the dialogue before, still does
    assert "3. Video hook\n   Thumbnail and dialogue: बदला हुआ hook" in res["message"] and "\n1. " not in res["message"]
    assert ap.revise(plan_id, replace=[{"n": 2, "spoken_text": "x y"}])["errors"][0].startswith("#2: the spoken text needs")
    assert "appears twice in the plan" in ap.revise(plan_id, replace=[{"n": 3, "spoken_text": HI_2}])["errors"][0]
    assert "not in the plan" in ap.revise(plan_id, remove=[42])["errors"][0]
    assert "Nothing would be left" in ap.revise(plan_id, remove=[2, 3])["errors"][0]


def test_reject_and_the_current_plan_view(tmp_path):
    ap, store, pipe = make(tmp_path, HINDI_3)
    assert ap.current()["plan_id"] is None and ap.current()["last_plan"] is None
    plan_id = ap.propose(two())["plan_id"]
    cur = ap.current()
    assert cur["plan_id"] == plan_id and cur["message"].startswith("📋 Ad plan") and cur["items"][0]["n"] == 1
    assert cur["affordable_ads"] == 3
    assert ap.reject(plan_id) == {"rejected": True, "plan_id": plan_id}
    after = ap.current()
    assert after["plan_id"] is None and after["last_plan"]["status"] == "rejected" and pipe.submitted == []


def test_the_hook_brief_has_the_samples_the_language_to_write_in_and_the_used_hooks(tmp_path):
    ap, store, _ = make(tmp_path, HINDI_3)
    store.create_batch([{"language": "hi", "spoken_text": "पुराना hook", "thumbnail_text": "पुराना"}])
    ap.propose(two())
    brief = ap.hook_brief()
    assert len(brief["brief"]["sample_hooks"]) == 18 and brief["min_native_words"] == 2
    assert brief["write_in"] == {"language": "hi", "name": "Hindi", "script": "DEVANAGARI"} and brief["hooks_to_write"] == 2
    assert brief["already_made"] == [{"language": "hi", "spoken_text": "पुराना hook", "thumbnail_text": "पुराना"}]
    assert brief["already_proposed"] == [HI_SPOKEN, HI_2]
