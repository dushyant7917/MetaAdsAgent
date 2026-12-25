"""The daily ad plan: new hooks written in the owner's language, shown as ONE message; the owner replies with the
languages each hook is to be made in.

Every ad of a plan has a new hook (a winning hook is never reused here). The LLM (Hermes) writes
ad_planning.daily_hooks hooks in ad_planning.plan_language; `propose` checks their number, video / image split, script
and duplicates. How many ads the budget affords comes from metaads.planning, never from the LLM. The plan lives in the
jobs database (table ad_plans), not in a chat, so the owner's reply is handled correctly whatever session it arrives in.

`approve` takes the owner's picks (hook number + language, one pair per ad, and the campaign when the app has several
for that language) with the LLM's translations and creates the ads through `Pipeline.submit` (in batches of at most
limits.max_batch_items, review pending). The campaign is kept on each ad for the upload. More ads than the budget
affords (per-language campaigns) or than a test campaign has room for are made only after the owner confirms. The finished ads then wait for the owner's decision as usual (see the
ad-review skill); nothing is uploaded here.
"""
from __future__ import annotations

import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable

from .accounts import UPLOAD_ASK, Account, AccountsError, Campaign
from .config import Settings, load_product
from .jobrunner import ping
from .jobs import FORMAT_IMAGE, FORMAT_VIDEO, PLAN_APPROVED, PLAN_PENDING, PLAN_REJECTED, JobStore
from .messages import PLAN, blocks, entry, headline, lines
from .meta import IST
from .pipeline import Pipeline, ValidationError


class AdPlanError(ValueError):
    """The plan or the request is not acceptable; the message says what to fix."""


def native_words(text: str, script: str) -> int:
    """Words that contain at least one letter of the given Unicode script (e.g. DEVANAGARI)."""
    return sum(any(unicodedata.name(ch, "").startswith(script) for ch in word) for word in text.split())


@dataclass
class AdPlans:
    s: Settings
    store: JobStore
    plan_new_ads: Callable[[], dict]            # metaads.planning's plan (raises RuntimeError when Meta is unreachable)
    pipeline: Pipeline
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    heartbeat: str = ""                         # healthchecks.io URL: pinged when a plan was made, /fail when Meta failed
    account: Account | None = None              # the app's campaigns: where each ad can go (None: one campaign per language)
    label: str = ""                             # the app's name in the plan message, when the owner has several apps

    # ---------- for the hook writer ----------
    def hook_brief(self) -> dict[str, Any]:
        """What to write and what already exists: the brief and sample hooks, the plan's language and script, and the
        hooks already made or proposed (newest first)."""
        cfg = self.s.ad_planning
        code = cfg.plan_language
        return {
            "brief": load_product(self.s)["hook_brief"],
            "write_in": {"language": code, "name": self.s.languages[code], "script": self.s.language_scripts[code]},
            "hooks_to_write": cfg.daily_hooks,
            "min_native_words": cfg.min_native_words,
            "already_made": self.store.known_hooks(code, cfg.recent_hooks_limit),
            "already_proposed": self.store.proposed_hooks()[:cfg.recent_hooks_limit],
        }

    # ---------- propose ----------
    def propose(self, new_hooks: list[dict]) -> dict[str, Any]:
        """Check the written hooks, store the plan and return the message for the owner.

        new_hooks: [{spoken_text, thumbnail_text?, ad_format?}] in the plan's language, exactly ad_planning.daily_hooks
        of them, split into video and image as the budget plan splits its new ads.
        """
        try:
            plan = self.plan_new_ads()
        except RuntimeError:
            ping(self.heartbeat, "/fail", self.s)
            raise
        wanted = self._format_split(plan)
        errors: list[str] = []
        items: list[dict] = []
        for h in new_hooks:
            item, problems = self._new_hook(h)
            errors += problems
            if item:
                items.append(item)
        supplied = {fmt: sum((h.get("ad_format") or FORMAT_VIDEO) == fmt for h in new_hooks) for fmt in wanted}
        errors += [f"{fmt} hooks: the plan needs {n}, got {supplied[fmt]}" for fmt, n in wanted.items() if supplied[fmt] != n]
        errors += self._duplicates(items, earlier=self.store.proposed_hooks())
        if errors:
            return {"proposed": False, "errors": sorted(set(errors)), "expected_hooks": wanted}

        for n, item in enumerate(items, 1):
            item["n"] = n
        plan_id = "p" + uuid.uuid4().hex[:6]
        summary = {k: plan[k] for k in ("launch_day", "budget_left_inr", "monthly_budget_inr",
                                        "expected_cost_per_new_ad_inr", "format_reason", "notes")}
        summary["affordable_ads"] = plan["new_ads_total"]
        summary["rooms"] = plan.get("rooms", [])
        summary["fixed_budgets"] = plan.get("fixed_budgets", [])
        self.store.create_ad_plan(plan_id, plan["launch_day"], items, summary)
        ping(self.heartbeat, settings=self.s)
        return {"proposed": True, "plan_id": plan_id, "message": self.render(self.store.get_ad_plan(plan_id))}

    def _format_split(self, plan: dict) -> dict[str, int]:
        """How many of the daily hooks are video and image ads: the shares of the budget plan's new hooks, or the first
        of ad_planning.formats when it plans none."""
        count = self.s.ad_planning.daily_hooks
        video, image = (sum(c[key] for c in plan["campaigns"]) for key in ("new_hook_video_ads", "new_hook_image_ads"))
        if video + image:
            images = round(count * image / (video + image))
        else:
            images = count if self.s.ad_planning.get("formats", [FORMAT_VIDEO])[0] == FORMAT_IMAGE else 0
        return {FORMAT_VIDEO: count - images, FORMAT_IMAGE: images}

    def _new_hook(self, h: dict) -> tuple[dict | None, list[str]]:
        fmt = h.get("ad_format") or FORMAT_VIDEO
        spoken = (h.get("spoken_text") or "").strip()
        thumbnail = (h.get("thumbnail_text") or "").strip() or spoken
        label = f"{fmt} hook {spoken[:self.s.messages.hook_label_chars]!r}"
        errors = []
        if fmt not in (FORMAT_VIDEO, FORMAT_IMAGE):
            errors.append(f"{label}: ad_format must be video or image")
        if not spoken:
            return None, errors + [f"{label}: spoken_text is empty"]
        item = {"ad_format": fmt, "spoken_text": spoken, "thumbnail_text": thumbnail}
        errors += self._script_problems(item, self.s.ad_planning.plan_language, label)
        return (item if not errors else None), errors

    def _script_problems(self, texts: dict, language: str, label: str) -> list[str]:
        script, need = self.s.language_scripts[language], self.s.ad_planning.min_native_words
        errors = []
        if native_words(texts["spoken_text"], script) < need:
            errors.append(f"{label}: the spoken text needs at least {need} words in {script.title()} script")
        if native_words(texts["thumbnail_text"], script) < 1:
            errors.append(f"{label}: the thumbnail text needs at least 1 word in {script.title()} script")
        return errors

    def _duplicates(self, items: list[dict], earlier: list[str] = ()) -> list[str]:
        """Exact repeats of another hook in the plan, of an ad already made, of a hook of an `earlier` plan or of a
        sample hook."""
        used = {h["spoken_text"] for h in load_product(self.s)["hook_brief"]["sample_hooks"]}
        used |= {h["spoken_text"] for h in self.store.known_hooks(self.s.ad_planning.plan_language)}
        used |= set(earlier)
        errors, seen, n = [], set(), self.s.messages.hook_label_chars
        for i in items:
            text = i["spoken_text"]
            if text in seen:
                errors.append(f"hook {text[:n]!r} appears twice in the plan")
            elif text in used:
                errors.append(f"hook {text[:n]!r} already exists (made or proposed earlier, or a sample)")
            seen.add(text)
        return errors

    # ---------- read, change, decide ----------
    def current(self) -> dict[str, Any]:
        """The pending plan with its message, or what happened to the latest one."""
        plan = self.store.latest_ad_plan(PLAN_PENDING)
        if plan:
            return {"plan_id": plan["id"], "status": plan["status"], "message": self.render(plan),
                    "items": plan["items"], "affordable_ads": plan["summary"]["affordable_ads"]}
        last = self.store.latest_ad_plan()
        return {"plan_id": None, "status": None,
                "last_plan": {"plan_id": last["id"], "status": last["status"], "launch_day": last["launch_day"]} if last else None,
                "message": "No ad plan is waiting for a decision."}

    def revise(self, plan_id: str, replace: list[dict] | None = None, remove: list[int] | None = None) -> dict[str, Any]:
        """Change texts of hooks or drop hooks."""
        plan = self._pending(plan_id)
        items = {i["n"]: i for i in plan["items"]}
        errors = []
        for n in remove or []:
            if items.pop(n, None) is None:
                errors.append(f"#{n} is not in the plan")
        for r in replace or []:
            item = items.get(r.get("n"))
            if item is None:
                errors.append(f"#{r.get('n')} is not in the plan")
                continue
            spoken = (r.get("spoken_text") or item["spoken_text"]).strip()
            if (r.get("thumbnail_text") or "").strip():
                thumbnail = r["thumbnail_text"].strip()
            else:                                              # it followed the dialogue, or it keeps its own words
                thumbnail = spoken if item["thumbnail_text"] == item["spoken_text"] else item["thumbnail_text"]
            changed = {**item, "spoken_text": spoken, "thumbnail_text": thumbnail}
            errors += self._script_problems(changed, self.s.ad_planning.plan_language, f"#{item['n']}")
            items[item["n"]] = changed
        errors += self._duplicates(list(items.values()))
        if errors:
            return {"revised": False, "errors": sorted(set(errors))}
        if not items:
            return {"revised": False, "errors": ["Nothing would be left in the plan; reject it instead."]}
        self.store.update_ad_plan_items(plan_id, sorted(items.values(), key=lambda i: i["n"]))
        return {"revised": True, "plan_id": plan_id, "message": self.render(self.store.get_ad_plan(plan_id))}

    def reject(self, plan_id: str) -> dict[str, Any]:
        self._pending(plan_id)
        if not self.store.set_ad_plan_status(plan_id, PLAN_PENDING, PLAN_REJECTED):
            raise AdPlanError(f"Plan {plan_id} was already decided.")
        return {"rejected": True, "plan_id": plan_id}

    def approve(self, plan_id: str, ads: list[dict], over_budget_ok: bool = False) -> dict[str, Any]:
        """Create the ads the owner picked. Only the newest pending plan whose launch has not started can be approved.

        ads: [{n, language, spoken_text?, thumbnail_text?}], one per ad. The texts are the translation of hook #n into
          that language; for the plan's own language they are ignored and the hook's texts are used.
        over_budget_ok: the owner confirmed making more ads than the budget affords.
        """
        plan = self._pending(plan_id)
        if self.clock() >= datetime.combine(date.fromisoformat(plan["launch_day"]), datetime.min.time(),
                                            tzinfo=IST).replace(hour=self.s.meta.start_hour_ist):
            raise AdPlanError(f"Plan {plan_id} was for the launch of {plan['launch_day']}, which has started. "
                              "Wait for the next plan.")
        hooks = {i["n"]: i for i in plan["items"]}
        picked, errors = self._picked(hooks, ads)
        if errors:
            return {"approved": False, "errors": errors}
        affordable = plan["summary"]["affordable_ads"]
        over = self._over_capacity(picked, plan["summary"])
        if over and not over_budget_ok:
            return {"approved": False, "needs_confirmation": True, "ads_asked": len(picked), "affordable_ads": affordable,
                    "message": f"{' '.join(over)} Nothing is made yet. Make all {len(picked)} anyway?"}
        if not self.store.set_ad_plan_status(plan_id, PLAN_PENDING, PLAN_APPROVED):
            raise AdPlanError(f"Plan {plan_id} was already decided.")
        started, size = 0, self.s.limits.max_batch_items
        for chunk in (picked[k:k + size] for k in range(0, len(picked), size)):
            try:
                batch_id = self.pipeline.submit([{k: a[k] for k in ("language", "spoken_text", "thumbnail_text", "ad_format",
                                                                     "target_campaign") if a.get(k)} for a in chunk], review=True)
            except ValidationError as exc:
                errors += [f"#{a['n']} ({a['language']}): {exc}" for a in chunk]
                continue
            started += len(chunk)
            for a in chunk:
                hooks[a["n"]].setdefault("made", []).append({"language": a["language"], "batch_id": batch_id})
        self.store.update_ad_plan_items(plan_id, plan["items"])
        if started == 0:                                           # nothing began: the plan stays usable
            self.store.set_ad_plan_status(plan_id, PLAN_APPROVED, PLAN_PENDING)
        return {"approved": started > 0, "plan_id": plan_id, "ads_started": started, "errors": errors,
                "message": (f"Making {started} ads. They arrive here one by one, then each waits for your decision."
                            if started else "Nothing could be started; the plan is still waiting.")}

    def _picked(self, hooks: dict[int, dict], ads: list[dict]) -> tuple[list[dict], list[str]]:
        """-> (the ads to create, what is wrong with the request)."""
        own = self.s.ad_planning.plan_language
        picked, errors, seen = [], [], set()
        for a in ads:
            hook = hooks.get(a.get("n"))
            code = (a.get("language") or "").strip().lower()
            label = f"#{a.get('n')} ({code or '?'})"
            if hook is None:
                errors.append(f"{label}: not in the plan")
            elif code not in self.s.languages:
                errors.append(f"{label}: unknown language {code!r}")
            elif (hook["n"], code) in seen:
                errors.append(f"{label}: asked for twice")
            else:
                seen.add((hook["n"], code))
                if code == own:
                    spoken, thumbnail = hook["spoken_text"], hook["thumbnail_text"]
                else:
                    spoken = (a.get("spoken_text") or "").strip()
                    thumbnail = (a.get("thumbnail_text") or "").strip()
                    if not thumbnail and hook["thumbnail_text"] == hook["spoken_text"]:
                        thumbnail = spoken
                ad = {"n": hook["n"], "language": code, "ad_format": hook["ad_format"], "spoken_text": spoken,
                      "thumbnail_text": thumbnail}
                problems = [] if code == own else self._script_problems(ad, code, label)
                try:
                    if self.account:                        # the owner's campaign, or the only one that takes this language
                        ad["target_campaign"] = self.account.destination(code, a.get("campaign")).key
                except AccountsError as exc:
                    problems.append(f"{label}: {exc}")
                errors += problems
                if not problems:
                    picked.append(ad)
        if not ads:
            errors.append("No ads asked for: give the hook numbers and their languages.")
        return picked, errors

    def _over_capacity(self, picked: list[dict], summary: dict) -> list[str]:
        """Sentences for every place the picks exceed what it can take: the budget for ads that get an ad set of their
        own (per-language campaigns), the room of a test campaign (per language and in all)."""
        account = self.account
        shared = {c.key: c for c in account.campaigns if c.shares_adsets} if account else {}
        own = [a for a in picked if a.get("target_campaign") not in shared]
        out = []
        if len(own) > summary["affordable_ads"]:
            out.append(f"You asked for {len(own)} ads that get an ad set of their own, but the budget affords "
                       f"{summary['affordable_ads']} for this launch.")
        for room in summary.get("rooms", []):
            mine = [a for a in picked if a.get("target_campaign") == room["campaign"]]
            for code in sorted({a["language"] for a in mine}):
                limit, asked = room["by_language"].get(code), sum(a["language"] == code for a in mine)
                if limit is not None and asked > limit:
                    out.append(f"{room['campaign']} has room for {limit} more {self.s.languages[code]} ads, you asked for {asked}.")
            if room["total"] is not None and len(mine) > room["total"]:
                out.append(f"{room['campaign']} has room for {room['total']} more ads in all, you asked for {len(mine)}.")
        return out

    def _where(self, summary: dict) -> str | None:
        """The part of the message that says where ads can go and what the fixed budgets are, only when the app has a
        test or scale campaign (otherwise every ad gets an ad set of its own and there is nothing to choose)."""
        account = self.account
        if not account or not any(c.shares_adsets for c in account.open_campaigns()):
            return None
        rooms = {r["campaign"]: r for r in summary.get("rooms", [])}
        takers = [c for c in account.open_campaigns() if c.key not in account.promotion_targets()]

        def line(c: Campaign) -> str:
            r = rooms.get(c.key) or {"by_language": {}, "total": None}
            parts = [f"{self.s.languages[code]} {n}" for code, n in r["by_language"].items() if n is not None]
            return (f"{c.key}: fixed budget, no extra cost; room for " + (", ".join(parts) if parts else "any number")
                    + (f" (at most {r['total']} in all)" if r["total"] is not None else ""))
        fixed = ", ".join(f"{f['campaign']} Rs {f['daily_inr']:,.0f}/day" for f in summary.get("fixed_budgets", []))
        asked = account.upload_to == UPLOAD_ASK
        own = list(dict.fromkeys(c.template for c in takers if not c.shares_adsets))     # one line for all the language campaigns
        return lines("Where the ads can go:",
                     *(f"{template}: a new ad set per ad, paid from the budget above" for template in own),
                     *(line(c) for c in takers if c.shares_adsets),
                     *([f"Fixed daily budgets already reserved: {fixed}."] if fixed else []),
                     f'Say the campaign with your picks, e.g. "1: ta, te → {next(c.key for c in takers if c.shares_adsets)}".' if asked
                     else f"New ads go to {account.upload_to} unless you name another campaign.")

    def _pending(self, plan_id: str) -> dict[str, Any]:
        plan = self.store.get_ad_plan(plan_id)
        if plan is None:
            raise AdPlanError(f"Unknown plan '{plan_id}'. Call get_ad_plan for the current one.")
        if plan["status"] != PLAN_PENDING:
            raise AdPlanError(f"Plan {plan_id} is {plan['status']}, not waiting for a decision.")
        newest = self.store.latest_ad_plan(PLAN_PENDING)
        if newest["id"] != plan_id:
            raise AdPlanError(f"Plan {plan_id} is not the newest. Call get_ad_plan for the current one.")
        return plan

    # ---------- the message the owner reads ----------
    def render(self, plan: dict) -> str:
        """The Telegram text: the budget, then the numbered hooks and how to reply."""
        items, summary = plan["items"], plan["summary"]
        day = date.fromisoformat(plan["launch_day"]).strftime("%a %d %b")
        affordable = summary["affordable_ads"]
        images = any(i["ad_format"] == FORMAT_IMAGE for i in items)
        totals = lines(
            f"{len(items)} new hooks. The budget affords {affordable} new ad{'s' if affordable != 1 else ''} "
            "(one hook in one language = one ad).",
            f"Budget left Rs {summary['budget_left_inr']:,.0f} of Rs {summary['monthly_budget_inr']:,.0f}; about "
            f"Rs {summary['expected_cost_per_new_ad_inr']:,.0f} per new ad.",
            *([f"Image or video: {summary['format_reason']}."] if images else []), *summary["notes"])
        languages = ", ".join(f"{c} ({self.s.languages[c]})" for c in self.s.ad_planning.get("languages", self.s.languages))
        where = self._where(summary)
        app = f" of {self.label}" if self.label else ""
        return blocks(headline(PLAN, f"Ad plan{app} for the launch on {day} (ads start {self.s.meta.start_hour_ist}:00 IST)"),
                      totals, *([where] if where else []), *(self._item(i) for i in items),
                      lines('Reply once with all your picks, e.g. "1: ta, te; 4: all".', f"Languages: {languages}.",
                            "Also: change #n to <new text>, drop #n, or reject."))

    @staticmethod
    def _item(i: dict) -> str:
        title = f"{i['ad_format'].title()} hook"
        if i["thumbnail_text"] == i["spoken_text"]:
            return entry(title, f"Thumbnail and dialogue: {i['spoken_text']}", n=i["n"])
        return entry(title, f"Thumbnail: {i['thumbnail_text']}", f"Dialogue: {i['spoken_text']}", n=i["n"])
