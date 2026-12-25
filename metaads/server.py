"""MCP server (stdio) exposing the Meta ads tools to Hermes or any MCP client.

Run: uv run python -m metaads.server
Logs go to stderr; stdout is the protocol channel.
"""
from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import media
from .accounts import DEFAULT_ENV_PREFIX, Account, AccountsError, get_account, load_accounts
from .adplan import AdPlanError, AdPlans
from .bodies import available_bodies
from .config import Settings, load_env_file, load_settings
from .jobs import REVIEW_DROPPED
from .notify import TelegramNotifier
from .pipeline import Pipeline, ValidationError
from .planning import Planner
from .redo import RedoPlanner
from .uploader import MetaUploader

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

load_env_file()          # keys live in the Hermes profile's .env (METAADS_ENV_FILE), never in the repo
mcp = FastMCP("metaads")
ACCOUNT_DOC = ("\n    account: the app (key from list_apps) this is for. Leave it out when there is only one app; with several the "
               "call is refused until you name one.")


@dataclass
class Runtime:
    """What the server keeps per app: its settings, its pipeline (own database and folders) and its uploader."""
    settings: Settings
    pipeline: Pipeline
    uploader: MetaUploader

    def use(self, settings: Settings) -> None:
        """Follow a change of settings.yaml or of the app's `overrides` without a restart."""
        self.pipeline.apply_settings(settings)
        self.uploader.apply_settings(settings, self.pipeline.store)
        self.settings = settings


_runtimes: dict[str, Runtime] = {}
_runtimes_lock = threading.Lock()


def _account(key: str | None = None) -> Account:
    """The app `key` (the only one when no key is given), read from accounts.yaml on every call. Raises AccountsError."""
    return get_account(load_settings(), os.environ, key)


def runtime(key: str | None = None) -> Runtime:
    acct = _account(key)
    with _runtimes_lock:
        rt = _runtimes.get(acct.key)
        if rt is None:
            p = Pipeline(acct.settings, notifier=TelegramNotifier.from_env())
            up = MetaUploader(acct.settings, p.store, notifier=p.notifier, account_loader=lambda k=acct.key: _account(k))
            rt = _runtimes[acct.key] = Runtime(acct.settings, p, up)
        else:
            rt.use(acct.settings)
    return rt


def pipeline(account: str | None = None) -> Pipeline:
    return runtime(account).pipeline


def uploader(account: str | None = None) -> MetaUploader:
    return runtime(account).uploader


def redo(account: str | None = None) -> RedoPlanner:
    return RedoPlanner(pipeline(account))


def _planner(account: str | None = None) -> Planner:
    """Raises RuntimeError (a missing .env value)."""
    return Planner.for_account(_account(account), pipeline(account).store)


def _new_ads_plan(account: str | None = None) -> dict:
    """The budget plan for new ads (raises RuntimeError: PlanningError, GraphError, a missing .env value)."""
    return _planner(account).run()


def ad_plans(account: str | None = None) -> AdPlans:
    acct = _account(account)
    heartbeat = acct.env("HEALTHCHECK_URL_DAILY_PLAN") or (
        os.environ.get("HEALTHCHECK_URL_DAILY_PLAN", "") if acct.env_prefix == DEFAULT_ENV_PREFIX else "")
    return AdPlans(acct.settings, pipeline(account).store, lambda: _new_ads_plan(account), pipeline(account),
                   heartbeat=heartbeat.strip(), account=acct,
                   label=acct.key if len(load_accounts(load_settings(), os.environ)) > 1 else "")


def per_app(fn):
    """A tool that works for one app: an unknown app, or none named while there are several, is an `error` answer, and
    the docstring tells the caller about the `account` argument."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except AccountsError as exc:
            return {"error": str(exc)}

    @functools.wraps(fn)
    async def async_wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except AccountsError as exc:
            return {"error": str(exc)}

    chosen = async_wrapper if inspect.iscoroutinefunction(fn) else wrapper
    chosen.__doc__ = (fn.__doc__ or "").rstrip() + "\n" + ACCOUNT_DOC + "\n"
    return chosen


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _adhoc(name: str) -> Path:
    d = Path(load_settings().paths.work_dir) / "adhoc"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{_stamp()}_{name}"


async def _blocking(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


# ---------------- main entry points ----------------

@mcp.tool()
@per_app
def create_ads(items: list[dict[str, Any]], chat_id: str | None = None, review: bool = True, account: str | None = None) -> dict:
    """Create one complete ad for EACH item, in the background: a video ad (hook + body, cross-faded) or an image ad.

    items: list of {language, spoken_text, thumbnail_text?, ad_format?, body?, duration?}.
      language: code from list_languages (hi, bn, gu, kn, mr, ta, te).
      spoken_text: the dialogue the reporter speaks (as the user wrote it). It is also the Meta ad text.
      thumbnail_text: optional words written on the thumbnail image; when omitted the image shows the spoken_text.
      ad_format: "video" (default) or "image" (one 4:5 image with the thumbnail text, no video; cheaper). Use "image"
        only when the owner asked for an image ad.
      body: optional body video name or unique part of it (e.g. "teal"); default navy-darkyellow-yellowbox.
      duration: optional clip length 4, 6 or 8 seconds; by default chosen from the spoken text length and language.
    review: True (default) = the finished ads wait for the owner to approve, drop or give feedback before anything
      goes to Meta (the summary on Telegram asks them to; follow the ad-review skill). False only when the owner
      says to just make the ads and not upload them.
    Returns immediately with a batch_id. Each finished ad is sent to Telegram on its own, and a summary
    follows at the end. Use get_batch_status to check progress. The whole request is refused up front
    (nothing runs) if any item is invalid or a limit would be exceeded.
    """
    try:
        batch_id = pipeline(account).submit(items, chat_id=chat_id, review=review)
    except ValidationError as exc:
        return {"started": False, "error": str(exc)}
    return {"started": True, "batch_id": batch_id, "ads": len(items),
            "note": "Each ad is delivered to Telegram as it finishes."}


@mcp.tool()
@per_app
def get_batch_status(batch_id: str, account: str | None = None) -> dict:
    """Progress of a create_ads batch: counts, and per-ad status, stage, file paths and errors."""
    try:
        return pipeline(account).status(batch_id)
    except KeyError:
        return {"error": f"Unknown batch {batch_id}"}


@mcp.tool()
@per_app
def list_ads(limit: int | None = None, awaiting_review: bool = False, account: str | None = None) -> dict:
    """Recent ads, newest first: job_id, language, spoken_text, thumbnail_text, ad_format (video or image),
    status, file paths, the owner's decision (`review`:
    pending, approved, dropped, redone or none) and whether the ad is on Meta (meta_status, meta_ad_id).
    Use it to find which ad the owner means. awaiting_review=True lists only the ads still waiting for the owner's
    decision (review pending, including ones still being made), oldest first; `limit` is ignored then."""
    rt = runtime(account)
    store, app = rt.pipeline.store, rt.settings
    ads = []
    jobs = store.awaiting_review_jobs() if awaiting_review else store.recent_jobs(max(1, min(limit or app.limits.list_ads_default, app.limits.list_ads_max)))
    for j in jobs:
        meta = store.get_meta_upload(j["id"]) or {}
        ads.append({"job_id": j["id"], "language": j["language"], "spoken_text": j["spoken_text"][:app.messages.tool_text_chars],
                    "thumbnail_text": j["thumbnail_text"][:app.messages.tool_text_chars], "ad_format": j["ad_format"],
                    "status": j["status"],
                    "body": j["body"], "ad_path": j["ad_path"], "redo_of": j["redo_of"], "review": j["review"],
                    "meta_status": meta.get("status"), "meta_ad_id": meta.get("ad_id")})
    return {"ads": ads}


@mcp.tool()
@per_app
def upload_ads(job_ids: list[str] | None = None, batch_id: str | None = None, chat_id: str | None = None,
               dry_run: bool = False, start_time: str | None = None, cost_cap: bool = False,
               campaign: str | None = None, publish_now: bool = False,
               account: str | None = None) -> dict:
    """Upload finished ads to Meta: in a per-language campaign a new ACTIVE ad set (own budget, the language's
    states) and ad for EACH ad; in a test campaign only the ad, into that language's existing ad set.
    Spends money, so call it only when the owner approved these ads (or asked to upload them).

    Give job_ids (from list_ads / get_batch_status) OR a batch_id to upload every finished ad of that batch.
    Returns at once with an upload_id; the result (ad set and ad ids, or the reason it failed) arrives in the chat.
    Ads already on Meta are skipped, and asking again for failed ones continues where they stopped. The whole
    request is refused up front if an ad is unfinished or a .env value is missing.
    The ad sets start at the next 6:00 IST. Pass start_time (ISO 8601, e.g. "2026-11-03T09:00", read as IST when no
    offset is given) ONLY when the owner names a start time.
    By default new ad sets have NO target cost per result (lowest cost bidding). Pass cost_cap=True ONLY when the owner
    explicitly says to upload with the target CPR / cost cap.
    campaign: the campaign key (or template name) the owner chose for these ads. Leave it out when the app has only one
    campaign per language or the owner already chose; if more than one fits, the request is refused and lists them: ask
    the owner, never guess. Ads of a test campaign cannot be uploaded with cost_cap (the ad set already exists).
    Ads for a test or scale campaign are NOT sent to Meta now: they wait in the database (`scheduled`) and are uploaded by
    the daily publish job at the hour in `scheduled`/`publish_at` of the answer, so they start running early in the
    morning. Tell the owner when. Pass publish_now=True ONLY when the owner asks to upload such ads right now.
    dry_run=True only shows the exact requests that would be sent, nothing is sent to Meta.
    """
    try:
        return uploader(account).submit(job_ids=job_ids, batch_id=batch_id, chat_id=chat_id, dry_run=dry_run,
                                       start_time=start_time, cost_cap=cost_cap, campaign=campaign, publish_now=publish_now)
    except ValidationError as exc:
        return {"started": False, "error": str(exc)}


@mcp.tool()
@per_app
def drop_ads(job_ids: list[str], account: str | None = None) -> dict:
    """Drop ads the owner explicitly said to drop (delete, discard): they will not be uploaded or asked about again.
    Also works for an approved ad that is still waiting for the daily publish. Never use it for an ad the owner only
    criticised without saying drop. Spends nothing and deletes no files."""
    store = pipeline(account).store
    ids = list(dict.fromkeys(job_ids))
    waiting = {j["id"] for j in [*store.awaiting_review_jobs(), *store.scheduled_jobs()]}
    unknown = [j for j in ids if j not in waiting]
    if unknown:
        return {"dropped": [], "error": f"Not waiting for a decision: {', '.join(unknown)}. Check list_ads."}
    store.set_review(ids, REVIEW_DROPPED)
    return {"dropped": ids}


@mcp.tool()
@per_app
def get_upload_status(upload_id: str, account: str | None = None) -> dict:
    """Progress of an upload_ads request: per-ad status, stage, Meta video/ad set/ad ids and errors."""
    try:
        return uploader(account).status(upload_id)
    except KeyError:
        return {"error": f"Unknown upload {upload_id}"}


@mcp.tool()
@per_app
def get_ad_details(job_id: str, account: str | None = None) -> dict:
    """What a finished ad is made of and what is stored for it: text, body, clip length, the words actually spoken
    with the time the speech ends, whether the voice may be cut off, and when/why the poster appears.
    Read this before proposing a redo."""
    try:
        return redo(account).details(job_id)
    except ValidationError as exc:
        return {"error": str(exc)}


@mcp.tool()
@per_app
def plan_redo(job_id: str, changes: list[str], new_spoken_text: str | None = None,
              new_thumbnail_text: str | None = None, new_body: str | None = None, duration: int | None = None,
              poster_start: float | None = None, poster_end: float | None = None,
              poster_feedback: str | None = None,
               account: str | None = None) -> dict:
    """Plan a redo of part of a finished ad. NOTHING runs and nothing is spent: it returns what will be redone,
    what will be reused from the old ad, and the costs. Show that to the owner and call approve_redo only after
    they agree.

    changes (one or more): "image" (new reporter image; this also needs a new Veo clip and everything after),
    "video" (same image, new Veo clip: new voice and picture), "duration" (new clip length 4/6/8 s, needs
    `duration`; new Veo clip), "poster_timing" (same clip, different moment for the poster; reuses image, Veo clip
    and Whisper), "body" (different body video, needs `new_body`; only re-joins), "thumbnail_text" (new words on the
    image, needs `new_thumbnail_text`; a new image, so redoes everything), "spoken_text" (new dialogue, needs
    `new_spoken_text`; keeps the image, makes a new Veo clip). Give the smallest set that fixes what the owner said is
    wrong. An image ad (see list_ads ad_format) can only redo "thumbnail_text", "image" and "spoken_text" and stays an
    image ad; any other change makes it a video ad.
    Poster timing: pass poster_start/poster_end (seconds in the hook) for an exact window, or poster_feedback
    (the owner's words, e.g. "show it when she says the app name") to let the planner choose again.
    """
    try:
        return redo(account).plan(job_id, changes, new_spoken_text, new_thumbnail_text, new_body, duration, poster_start,
                           poster_end, poster_feedback)
    except ValidationError as exc:
        return {"error": str(exc)}


@mcp.tool()
@per_app
def approve_redo(plan_id: str, account: str | None = None) -> dict:
    """Run a redo plan from plan_redo. Call this ONLY after the owner has approved that plan. Makes a new ad
    (the old one is kept) and sends it to the chat when finished."""
    try:
        return redo(account).approve(plan_id)
    except ValidationError as exc:
        return {"error": str(exc), "started": False}


@mcp.tool()
@per_app
def plan_new_ads(account: str | None = None) -> dict:
    """How many NEW ads to create now, from what is left of this month's budget (read-only, creates nothing).

    Use it when the owner asks how many new ads to make today, or how the monthly budget stands. It looks at the
    running ad sets (how much they will still spend before the pause rule stops them, which are winning and will be
    raised) and returns, per language campaign: `new_ads` (a count of ads, each with a brand-new hook on the default body), split into
    `new_hook_video_ads` and `new_hook_image_ads` by which format has been winning (`format_stats`,
    `format_reason`). Also returns the budget figures, `at_risk_adsets`, `scaling_winners` and `notes`. Report these
    numbers; do not make up others.
    """
    try:
        return _new_ads_plan(account)
    except RuntimeError as e:                    # PlanningError, GraphError and missing .env values
        return {"error": str(e)}


@mcp.tool()
@per_app
def get_hook_performance(language: str | None = None, account: str | None = None) -> dict:
    """Which hooks won and which kept failing, to write better new hooks from evidence (read-only).

    language: optional code from list_languages; all languages when omitted. Returns `winners` (hooks whose ad set
    reached the win bar, lowest cost per result first) and `losers` (paused before winning, newest first), each with
    `spoken_text`, `thumbnail_text`, `ad_format`, `body`, `results`, `spend_inr`, `cpr_inr`, plus `format_stats`
    (decided ad sets, wins and win rate of video ads against image ads). Report these numbers; do not make up others.
    """
    if language is not None and language not in (languages := load_settings().languages):
        return {"error": f"Unsupported language '{language}'. Supported: {', '.join(languages)}"}
    try:
        return _planner(account).hook_performance(language)
    except RuntimeError as e:                    # GraphError and missing .env values
        return {"error": str(e)}


# ---------------- the daily ad plan (see the ad-daily-plan skill) ----------------

@mcp.tool()
@per_app
def get_hook_brief(account: str | None = None) -> dict:
    """What to know before writing new hooks (read-only): the product and style rules, the owner's sample winning hooks
    (`thumbnail_text` and `spoken_text` each), the language to write in (`write_in`), how many hooks, and the hooks
    already made or proposed (do not repeat them)."""
    return ad_plans(account).hook_brief()


@mcp.tool()
@per_app
def propose_ad_plan(new_hooks: list[dict[str, Any]], account: str | None = None) -> dict:
    """Store today's ad plan and get the message to send the owner. Creates no ads, spends nothing.

    new_hooks: [{spoken_text, thumbnail_text?, ad_format? ("video" default | "image")}], as many as `get_hook_brief`
      says in `hooks_to_write`, all new, written only in the `write_in` language (English product words stay in Latin
      letters). thumbnail_text defaults to spoken_text. Do not translate them: the owner picks the languages later.
    Returns {proposed: true, plan_id, message}: send `message` to the owner exactly as it is. If proposed is false and
    `errors` is given, fix those hooks and call again; `expected_hooks` shows how many video and image hooks are needed.
    """
    try:
        return ad_plans(account).propose(new_hooks)
    except RuntimeError as e:                    # PlanningError, GraphError and missing .env values
        return {"proposed": False, "error": str(e)}


@mcp.tool()
@per_app
def get_ad_plan(account: str | None = None) -> dict:
    """The ad plan waiting for the owner's decision, with the message to show (read-only). Call it first whenever the
    owner answers about a plan, also in a new chat session. `plan_id` is None when none is waiting."""
    return ad_plans(account).current()


@mcp.tool()
@per_app
def revise_ad_plan(plan_id: str, replace: list[dict[str, Any]] | None = None, remove: list[int] | None = None, account: str | None = None) -> dict:
    """Change a waiting plan as the owner asked, then show them the returned `message` (the plan still waits).

    replace: [{n, spoken_text?, thumbnail_text?}] new texts for hook #n, in the plan's language.
    remove: hook numbers to drop."""
    try:
        return ad_plans(account).revise(plan_id, replace, remove)
    except (AdPlanError, RuntimeError) as e:
        return {"revised": False, "errors": [str(e)]}


@mcp.tool()
@per_app
def approve_ad_plan(plan_id: str, ads: list[dict[str, Any]], over_budget_ok: bool = False, account: str | None = None) -> dict:
    """Make the ads the owner picked from the plan. Call this ONLY after the owner said which hooks in which languages.
    It costs money (image and Veo calls) but uploads nothing: each finished ad then waits for the owner's own decision
    (ad-review skill).

    ads: [{n, language, campaign?, spoken_text?, thumbnail_text?}], one per hook and language, only those the owner named.
      `campaign`: the campaign key the owner chose for this ad (the plan message lists them). Needed only when the app
      has more than one campaign for that language and the owner has not fixed one; if it is needed and missing the
      answer says so: ask the owner, never choose. For a
      language other than the plan's give your translation of hook #n in that language's own script (thumbnail_text
      too when the hook's thumbnail differs from its dialogue).
    over_budget_ok: true only after this returned `needs_confirmation` and the owner then said yes.
    """
    try:
        return ad_plans(account).approve(plan_id, ads, over_budget_ok)
    except (AdPlanError, RuntimeError) as e:
        return {"approved": False, "error": str(e)}


@mcp.tool()
@per_app
def reject_ad_plan(plan_id: str, account: str | None = None) -> dict:
    """The owner rejected the plan: nothing is made. Call it only when they clearly said so."""
    try:
        return ad_plans(account).reject(plan_id)
    except AdPlanError as e:
        return {"rejected": False, "error": str(e)}


@mcp.tool()
@per_app
def list_languages(account: str | None = None) -> dict:
    """Supported language codes with names, and the available body videos per language."""
    app = runtime(account).settings
    bodies = {code: available_bodies(app, code) for code in app.languages}
    return {"languages": app.to_dict()["languages"], "default_body": app.default_body, "bodies": bodies}


# ---------------- reusable building blocks ----------------

@mcp.tool()
async def generate_image(thumbnail_text: str, image_ad: bool = False) -> dict:
    """Generate the news-reporter thumbnail image (gpt-image-2, high quality) with `thumbnail_text` on it: 9:16 (the
    image a hook video is made from), or 4:5 when image_ad is true (the image of an image ad)."""
    from .imagegen import IMAGE_AD, IMAGE_REPORTER, generate_image as gen
    out = await _blocking(gen, thumbnail_text, _adhoc("image.png"), load_settings(), None, IMAGE_AD if image_ad else IMAGE_REPORTER)
    return {"image_path": str(out)}


@mcp.tool()
async def generate_video(image_path: str, spoken_text: str, language: str, duration: int | None = None) -> dict:
    """Turn the reporter image into a 9:16 720p Veo video where she speaks `spoken_text` in `language` (code).

    duration (4, 6 or 8 seconds) is chosen from the text length and language when omitted.
    """
    from .durations import pick_durations
    from .videogen import generate_video as gen
    if duration is None:
        pick = (await _blocking(pick_durations, [{"language": language, "spoken_text": spoken_text}], load_settings()))[0]
        duration = pick["clip_seconds"]
    out = await _blocking(gen, spoken_text, language, _adhoc("video.mp4"), duration, image_path, load_settings())
    return {"video_path": str(out), "seconds": media.probe(out, load_settings()).duration}


@mcp.tool()
async def transcribe_words(media_path: str, language: str) -> dict:
    """Word-level timestamps of the speech in a video/audio file (faster-whisper medium; audio is extracted internally)."""
    from .transcribe import transcribe_words as tw
    words = await _blocking(tw, media_path, language, load_settings())
    return {"words": words}


@mcp.tool()
@per_app
async def plan_poster_window(spoken_text: str, language: str, words: list[dict], clip_seconds: float,
                             account: str | None = None) -> dict:
    """Choose when the poster demo is shown (it depends on the app's product): returns start/end seconds plus the spoken
    phrase it covers."""
    from .planner import plan_poster_window as plan
    res = await _blocking(plan, spoken_text, language, words, clip_seconds, runtime(account).settings)
    return {"start": res.window.start, "end": res.window.end, "phrase": res.phrase, "method": res.method,
            "start_idx": res.start_idx, "end_idx": res.end_idx, "notes": res.notes}


@mcp.tool()
@per_app
async def render_hook(video_path: str, language: str, start: float, end: float, out_path: str | None = None, account: str | None = None) -> dict:
    """Overlay the language's poster demo full-frame on the hook video between start and end seconds
    (poster is muted, the voice-over keeps playing). Saves to the Hooks folder unless out_path is given."""
    app = runtime(account).settings
    poster = Path(app.paths.poster_dir) / language / "poster_demo.mp4"
    out = Path(out_path) if out_path else Path(app.paths.hooks_dir) / language / f"hook_{_stamp()}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    from .locks import CPU_LOCK

    def run():
        with CPU_LOCK:
            return media.render_hook(video_path, poster, media.PosterWindow(start, end), out, app)

    await _blocking(run)
    return {"hook_path": str(out)}


@mcp.tool()
@per_app
async def merge_ad(hook_path: str, language: str, body: str | None = None, out_path: str | None = None, account: str | None = None) -> dict:
    """Join a hook video and the language's body video with a cross-fade. Saves to the Ads folder unless out_path is given."""
    rt = runtime(account)
    body_file = rt.pipeline._find_body(language, body)
    out = Path(out_path) if out_path else Path(rt.settings.paths.ads_dir) / language / f"ad_{_stamp()}_{body_file.stem}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    from .locks import CPU_LOCK

    def run():
        with CPU_LOCK:
            return media.merge_ad(hook_path, body_file, out, rt.settings)

    await _blocking(run)
    return {"ad_path": str(out)}


@mcp.tool()
def list_apps() -> dict:
    """The apps (ad accounts) this server works for, with their campaigns and where new ads go. Use the `key` as the
    `account` argument of the other tools; it can be left out while there is only one app."""
    try:
        accounts = load_accounts(load_settings(), os.environ)
    except AccountsError as exc:
        return {"error": str(exc)}
    return {"apps": [{"key": a.key, "upload_to": a.upload_to,
                      "campaigns": [{"key": c.key, "template": c.template, "status": c.status} for c in a.campaigns]}
                     for a in accounts.values()]}


def main() -> None:
    for key in load_accounts(load_settings(), os.environ):
        pipeline(key).start_watchdog()      # resumes jobs left by a previous server and reports stuck ones
    mcp.run()


if __name__ == "__main__":
    main()
