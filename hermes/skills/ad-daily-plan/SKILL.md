---
name: ad-daily-plan
description: Daily ad plan ({{schedules.daily_plan_ist}} IST cron) and the owner's reply: which hooks in which languages, change or reject. Use for the scheduled planning run and whenever the owner answers about a plan.
---

# The daily ad plan

Every day at {{schedules.daily_plan_ist}} IST a scheduled run sends the owner {{ad_planning.daily_hooks}} new hooks, written in one language only
(`{{ad_planning.plan_language}}`). Nothing is made until they reply with the languages each hook is to be made in. The picked
ads are then made, each waits for the owner's decision (`ad-review`), and approved ads go to Meta (`meta-upload`).
Every ad of a plan uses a new hook: never put a winning hook on a new body. Two parts: the scheduled run, and the
owner's reply.

## Part 1: the scheduled run ("Run the daily ad plan")
You are alone here: nobody answers questions. Your final reply is delivered to the owner on Telegram.
Never call `create_ads`, `approve_ad_plan` or `upload_ads` in this run.
If the prompt names an app ("for app dailystory"), pass `account="<that key>"` to every tool of this run; the plan you
get back says which app it is for.

1. `get_hook_brief` (the product, the style rules, the owner's sample winning hooks, the language to write in, the hooks
   already made or proposed) and `get_hook_performance` (the hooks that won and the ones that kept failing, with numbers).
2. Write `hooks_to_write` new hooks, only in the `write_in` language. Never write them in other languages and never add
   translations. A hook has two texts:
   - `spoken_text`: the dialogue (it is also the Meta ad text). `thumbnail_text`: the words on the image; leave it out
     when the image should show the spoken words. An image ad has no voice, so its thumbnail text must work alone.
   - Write in the language's own script, product words (news, video, reporter, app, phone...) in English letters, as
     in the samples. Follow the brief's rules. Learn from the evidence: take the angle and style of the winners, avoid the
     patterns of the failures, never repeat a hook already made or proposed, and give every hook a different angle.
3. `propose_ad_plan(new_hooks=[...])`, all of them video hooks. If it returns `errors`, fix exactly those and call it
   again (up to {{ad_planning.proposal_retries}} times); `expected_hooks` shows how many video and image hooks it needs. If it returns
   `error`, or still fails, your final reply says what is wrong in plain words.
4. Keep one short note of what is working in your memory (the `memory` tool): format win rates (`format_stats`) and
   the best and worst hook styles, in at most {{ad_planning.memory_note_lines}} lines starting with "Ad performance notes (date):".
   Replace the earlier note of that name, never add a second one. State only numbers and hooks the tools returned (a
   winner is a hook in `winners`; do not guess). It is only a snapshot for chats; the tools are always the truth. If the memory tool refuses, skip this step.
5. Your final reply is the `message` returned by `propose_ad_plan`, exactly as it is, nothing added.

## Part 2: the owner replies to a plan
Always call `get_ad_plan` first (the plan is stored; this works in any chat session, also after `/new`). If `plan_id` is
None tell the owner no plan is waiting and what happened to the last one (`last_plan.status`).

| The owner says | You do |
|---|---|
| hook numbers with languages ("1: ta, te; 4: all") | `approve_ad_plan(plan_id, ads=[...])`, see below. |
| change #3 to ..., drop #5 | `revise_ad_plan(plan_id, replace=[{n, spoken_text?, thumbnail_text?}], remove=[n])`, then show the returned `message`. The plan still waits. |
| reject / skip today | `reject_ad_plan(plan_id)`, one short line. Nothing is made. |

### Making the picked ads
- `ads` has one entry `{n, language, campaign?, spoken_text?, thumbnail_text?}` per hook and language the owner named, and no other.
  `campaign` is the campaign key the owner named for it ("1: ta, te -> test"; a campaign named for the whole reply goes on
  every entry). The plan message lists the campaigns under "Where the ads can go". If a language has several campaigns and
  the owner named none, the tool answers with an error that lists them: ask the owner which one, never choose yourself.
  "all" means these languages: {{ad_planning.languages}}.
- For a language other than `{{ad_planning.plan_language}}` you translate hook #n: natural spoken language in that language's own script,
  same meaning and punch, product words in English letters. Give `thumbnail_text` too when the hook's thumbnail differs
  from its dialogue.
- A plan is approved once: all picks of the reply go into one call.
- If it returns `needs_confirmation` (more ads than the budget affords or than a test campaign has room for), send its `message` and wait. Only after the
  owner says yes, call again with the same `ads` and `over_budget_ok=true`. If they give a shorter list, use that.
- Then reply with one short line ("Making 6 ads. I'll send each one for your decision."). If `errors` came back, list
  them. The ads then follow `ad-review`.

Never guess: if the reply names hooks without languages ("approve", "make 1 and 4"), or is vague ("hmm", "looks off"),
ask one short question. Silence is not approval. If the tool says the plan is stale or superseded, tell the owner to
wait for the next plan.
