"""The apps (ad accounts) this tool manages and the campaigns of each.

config/accounts.yaml (gitignored; see config/accounts.example.yaml) lists, per app: where its secrets are in .env
(`env_prefix`), its campaigns (each built from a `campaign_templates` entry of settings.yaml), where new ads go
(`upload_to`) and values of settings.yaml that differ for this app (`overrides`). Without the file there is one app,
`default`, whose language campaigns come from META_CAMPAIGN_ID_<LANGUAGE> in .env, exactly as before.

The ids of the campaigns and ad sets are created in Meta by the owner and written into the file. The file is read on
every call, and so are settings.yaml and an app's `overrides`: nothing needs a restart.

  python -m metaads.accounts --check [--account KEY]    reads every listed campaign and ad set from Meta and reports
                                                         what does not fit its template (a wrong id is caught here)
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

from .config import PROJECT_ROOT, Settings, require_env, with_overrides
from .meta import GraphClient, GraphError
from .rules import DEFAULT_PROFILE

ACCOUNTS_FILE = PROJECT_ROOT / "config" / "accounts.yaml"
ACCOUNTS_FILE_ENV = "METAADS_ACCOUNTS"          # another file than ACCOUNTS_FILE (tests, a second checkout)
DEFAULT_ACCOUNT_KEY = "default"
DEFAULT_ENV_PREFIX = "META_"
UNKNOWN_LANGUAGE = "?"                          # a campaign's ad set that accounts.yaml does not list
UPLOAD_ASK = "ask"                              # `upload_to`: the daily plan asks where to publish
PER_LANGUAGE_TEMPLATE = "per_language_abo"      # the template of the campaigns found as META_CAMPAIGN_ID_<LANGUAGE>
STATUS_ACTIVE, STATUS_RETIRED = "active", "retired"
STATUSES = (STATUS_ACTIVE, STATUS_RETIRED)
BUDGET_ABO, BUDGET_CBO = "abo", "cbo"
BUDGET_TYPES = (BUDGET_ABO, BUDGET_CBO)
UNIT_ADSET, UNIT_AD = "adset", "ad"             # what autopause pauses
UNITS = (UNIT_ADSET, UNIT_AD)
TEMPLATE_FIELDS = ("budget_type", "unit", "raise_budget", "rules")      # what a template sets, a campaign may override
ACCOUNT_FIELDS = {"env_prefix", "upload_to", "campaigns", "overrides"}
CAMPAIGN_FIELDS = {"key", "template", "id", "status", "promote_to", "language", "adsets", *TEMPLATE_FIELDS}


class AccountsError(RuntimeError):
    """accounts.yaml (or the .env it points at) is wrong; the message says what to fix."""


def campaign_env_var(language_name: str, prefix: str = DEFAULT_ENV_PREFIX) -> str:
    return f"{prefix}CAMPAIGN_ID_{language_name.upper()}"


@dataclass(frozen=True)
class Campaign:
    key: str                                   # unique in its app; what the owner names when choosing where ads go
    id: str                                    # Meta campaign id
    template: str
    status: str
    budget_type: str                           # abo | cbo
    unit: str                                  # adset | ad: what autopause pauses
    raise_budget: bool
    rules: str                                 # autopause rule profile
    promote_to: str | None = None              # key of the campaign this one's winners are moved to
    language: str | None = None                # language code, for a campaign that serves one language
    adsets: dict[str, str] = field(default_factory=dict)       # language code -> ad set id, for a campaign of many

    @property
    def active(self) -> bool:
        return self.status == STATUS_ACTIVE

    @property
    def shares_adsets(self) -> bool:
        """Many ads live in one ad set per language (made once, listed in `adsets`), unlike a per-language campaign
        where every ad gets an ad set of its own."""
        return self.unit == UNIT_AD

    def serves(self, language_code: str) -> bool:
        """New ads of this language can go here: its ad set is listed (shared ad sets), or it is the language's campaign."""
        return language_code in self.adsets if self.shares_adsets else self.language == language_code


@dataclass
class Account:
    key: str
    env_prefix: str
    settings: Settings                         # settings.yaml with this app's `overrides`
    campaigns: list[Campaign]
    upload_to: str
    environ: Mapping[str, str]

    def env(self, name: str) -> str:
        """The value of `<env_prefix><name>` in .env, or ''."""
        return (self.environ.get(self.env_prefix + name) or "").strip()

    def missing_env(self, names: tuple[str, ...]) -> list[str]:
        """The full .env names (with the prefix) among `names` that have no value."""
        return [self.env_prefix + name for name in names if not self.env(name)]

    @property
    def ad_account_id(self) -> str:
        """The ad account id without 'act_', or RuntimeError when .env lacks it."""
        value = self.env("AD_ACCOUNT_ID").removeprefix("act_")
        if not value:
            raise RuntimeError(f"{self.env_prefix}AD_ACCOUNT_ID is not set in .env")
        return value

    def client(self) -> GraphClient:
        return GraphClient.from_settings(require_env(self.env_prefix + "ACCESS_TOKEN"), self.settings)

    def open_campaigns(self) -> list[Campaign]:
        return [c for c in self.campaigns if c.active]

    def campaign(self, key: str) -> Campaign | None:
        return next((c for c in self.campaigns if c.key == key), None)

    def require_campaigns(self) -> None:
        """RuntimeError unless the app has an active campaign (a job that finds nothing to do should say so, not pass)."""
        if not self.open_campaigns():
            raise RuntimeError(f"No {self.env_prefix}CAMPAIGN_ID_<LANGUAGE> is set in .env and no active campaign is listed "
                               f"for app {self.key!r} in config/accounts.yaml")

    def promotion_targets(self) -> set[str]:
        """Keys of the campaigns that only receive ads moved from another campaign."""
        return {c.promote_to for c in self.campaigns if c.promote_to}

    def destination(self, language_code: str, choice: str | None = None) -> Campaign:
        """The active campaign a new ad of this language is uploaded to. `choice` is what the owner named (a campaign
        key or a template name); without it the app's `upload_to` is used, and when that is `ask` the language must
        have exactly one campaign to go to. AccountsError says what to do otherwise: ads are never routed by guess."""
        language = self.settings.languages[language_code]
        takers = [c for c in self.open_campaigns() if c.serves(language_code) and c.key not in self.promotion_targets()]
        named = choice or (self.upload_to if self.upload_to != UPLOAD_ASK else None)
        if named:
            known = self.campaign(named)
            if known and not known.active:
                raise AccountsError(f"Campaign {named!r} is retired: nothing new goes there")
            if known and known.key in self.promotion_targets():
                raise AccountsError(f"Campaign {named!r} only receives ads moved from its test campaign, not new ads")
            takers = [c for c in takers if named in (c.key, c.template)]
            if not takers:
                raise AccountsError(f"Campaign {named!r} has no {language} ad set or is not an active campaign of app {self.key!r}")
        if not takers:
            raise AccountsError(f"No active campaign of app {self.key!r} takes {language} ads: set "
                                f"{campaign_env_var(language, self.env_prefix)} in .env or list one in config/accounts.yaml")
        if len(takers) > 1:
            raise AccountsError(f"Where should the {language} ads go? Name one campaign: {', '.join(c.key for c in takers)}")
        return takers[0]

    @staticmethod
    def language_code(campaign: Campaign, adset_id: str) -> str | None:
        """The language an ad set of `campaign` serves: the campaign's own, or the one whose ad set it is."""
        return campaign.language or next((c for c, ad_set in campaign.adsets.items() if ad_set == adset_id), None)

    def language_name(self, campaign: Campaign, adset_id: str) -> str:
        code = self.language_code(campaign, adset_id)
        return self.settings.languages[code] if code else UNKNOWN_LANGUAGE

    def language_by_campaign(self) -> dict[str, str]:
        """Campaign id -> language name, for the active campaigns that serve one language."""
        names = self.settings.languages.to_dict()
        return {c.id: names[c.language] for c in self.open_campaigns() if c.language}


# ---------------- loading ----------------

def accounts_path(environ: Mapping[str, str]) -> Path:
    return Path(environ.get(ACCOUNTS_FILE_ENV) or ACCOUNTS_FILE)


def load_accounts(settings: Settings, environ: Mapping[str, str]) -> dict[str, Account]:
    """key -> Account of every app in accounts.yaml; without the file, the one app `default` from .env."""
    path = accounts_path(environ)
    if not path.is_file():
        return {DEFAULT_ACCOUNT_KEY: build_account(DEFAULT_ACCOUNT_KEY, {}, settings, environ)}
    data = yaml.safe_load(path.read_text()) or {}
    specs = data.get("accounts")
    if not isinstance(specs, dict) or not specs:
        raise AccountsError(f"{path}: needs an `accounts:` mapping with at least one app")
    accounts = {str(key): build_account(str(key), spec or {}, settings, environ) for key, spec in specs.items()}
    check_apps(accounts)
    return accounts


# What two apps must not share: the cleanup jobs delete what no ad of THEIR database points to, so a folder (or a
# database) used by two apps would have one app's files deleted as orphans of the other.
SEPARATE_PATHS = ("db", "work_dir", "hooks_dir", "ads_dir")
SHARED_PATH = "shared_db"                       # what every app must share: the daily video cap counts across apps


def check_apps(accounts: dict[str, Account]) -> None:
    """With several apps: each has its own database and folders, and the video count has one shared database."""
    if len(accounts) < 2:
        return
    for name in SEPARATE_PATHS:
        owners: dict[str, str] = {}
        for key, account in accounts.items():
            path = account.settings.paths[name]
            if path in owners:
                raise AccountsError(f"Apps {owners[path]!r} and {key!r} both use paths.{name} ({path}): give each its own "
                                    f"under `overrides: paths:` in config/accounts.yaml")
            owners[path] = key
    shared = {account.settings.paths.get(SHARED_PATH) for account in accounts.values()}
    if len(shared) != 1 or None in shared:
        raise AccountsError(f"With several apps paths.{SHARED_PATH} must be set in config/settings.yaml, the same for all "
                            f"(the daily video cap is counted across apps in that database)")


def get_account(settings: Settings, environ: Mapping[str, str], key: str | None = None) -> Account:
    """The app `key`; without a key, the only app (several apps: the caller must say which)."""
    accounts = load_accounts(settings, environ)
    if key is None:
        if len(accounts) > 1:
            raise AccountsError(f"There are several apps ({', '.join(accounts)}); name one")
        return next(iter(accounts.values()))
    if key not in accounts:
        raise AccountsError(f"Unknown app {key!r}; the apps are {', '.join(accounts)}")
    return accounts[key]


def build_account(key: str, spec: dict[str, Any], settings: Settings, environ: Mapping[str, str]) -> Account:
    where = f"app {key!r}"
    unknown = set(spec) - ACCOUNT_FIELDS
    if unknown:
        raise AccountsError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
    prefix = str(spec.get("env_prefix", DEFAULT_ENV_PREFIX))
    app_settings = with_overrides(settings, spec.get("overrides") or {})
    templates = app_settings.campaign_templates
    campaigns = language_campaigns(app_settings, prefix, environ)
    campaigns += [listed_campaign(where, c, templates) for c in spec.get("campaigns") or []]
    check_campaigns(where, campaigns, app_settings)
    upload_to = str(spec.get("upload_to", UPLOAD_ASK))
    if upload_to != UPLOAD_ASK and not any(upload_to in (c.key, c.template) for c in campaigns):
        raise AccountsError(f"{where}: upload_to {upload_to!r} is neither '{UPLOAD_ASK}', a campaign key nor a template of its campaigns")
    return Account(key, prefix, app_settings, campaigns, upload_to, environ)


def from_template(templates: Settings, name: str, where: str) -> dict[str, Any]:
    if name not in templates:
        raise AccountsError(f"{where}: unknown template {name!r}; the templates are {', '.join(templates)}")
    return {f: templates[name][f] for f in TEMPLATE_FIELDS}


def language_campaigns(settings: Settings, prefix: str, environ: Mapping[str, str]) -> list[Campaign]:
    """The campaigns written as <prefix>CAMPAIGN_ID_<LANGUAGE> in .env, one per language that has one."""
    out = []
    for code, name in settings.languages.to_dict().items():
        cid = (environ.get(campaign_env_var(name, prefix)) or "").strip()
        if cid:
            out.append(Campaign(key=f"{PER_LANGUAGE_TEMPLATE}_{code}", id=cid, template=PER_LANGUAGE_TEMPLATE,
                                status=STATUS_ACTIVE, language=code,
                                **from_template(settings.campaign_templates, PER_LANGUAGE_TEMPLATE, "settings.yaml")))
    return out


def listed_campaign(app: str, spec: dict[str, Any], templates: Settings) -> Campaign:
    where = f"{app}, campaign {spec.get('key', '?')!r}"
    unknown = set(spec) - CAMPAIGN_FIELDS
    if unknown:
        raise AccountsError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
    for required in ("key", "template", "id"):
        if not spec.get(required):
            raise AccountsError(f"{where}: `{required}` is missing")
    values = {**from_template(templates, str(spec["template"]), where),
              **{f: spec[f] for f in TEMPLATE_FIELDS if f in spec}}
    adsets = {str(code): str(ad_set) for code, ad_set in (spec.get("adsets") or {}).items()}
    return Campaign(key=str(spec["key"]), id=str(spec["id"]), template=str(spec["template"]),
                    status=str(spec.get("status", STATUS_ACTIVE)), promote_to=spec.get("promote_to") or None,
                    language=spec.get("language") or None, adsets=adsets, **values)


def check_campaigns(app: str, campaigns: list[Campaign], settings: Settings) -> None:
    """Everything that can be wrong in the file itself (the ids are checked against Meta by --check)."""
    keys, ids = {}, {}
    for c in campaigns:
        where = f"{app}, campaign {c.key!r}"
        if c.key in keys:
            raise AccountsError(f"{where}: the key is used twice")
        if c.id in ids:
            raise AccountsError(f"{where}: the id {c.id} is also the id of {ids[c.id]!r}")
        keys[c.key], ids[c.id] = c, c.key
        if c.status not in STATUSES:
            raise AccountsError(f"{where}: status must be one of {', '.join(STATUSES)}, not {c.status!r}")
        if c.budget_type not in BUDGET_TYPES or c.unit not in UNITS:
            raise AccountsError(f"{where}: budget_type must be {'/'.join(BUDGET_TYPES)} and unit {'/'.join(UNITS)}")
        if c.rules != DEFAULT_PROFILE and c.rules not in (settings.autopause.get("profiles") or {}):
            raise AccountsError(f"{where}: rules {c.rules!r} is not a profile of autopause.profiles in settings.yaml")
        for code in [*c.adsets, *([c.language] if c.language else [])]:
            if code not in settings.languages:
                raise AccountsError(f"{where}: {code!r} is not a language in settings.yaml")
    for c in campaigns:
        if not c.promote_to:
            continue
        where = f"{app}, campaign {c.key!r}"
        target = keys.get(c.promote_to)
        if target is None:
            raise AccountsError(f"{where}: promote_to {c.promote_to!r} is not a campaign of this app")
        if target.key == c.key or target.unit != UNIT_AD:
            raise AccountsError(f"{where}: promote_to must be another campaign whose ads are managed one by one")


# ---------------- --check ----------------

def adset_gaps(account: Account) -> list[str]:
    """A campaign whose winners are moved to another needs that one to have an ad set for each of its languages. Not an
    error of the file: setup_adsets makes the missing ones, so this is reported by --check and by the promotion job."""
    out = []
    for c in account.campaigns:
        target = account.campaign(c.promote_to) if c.promote_to else None
        missing = sorted(set(c.adsets) - set(target.adsets)) if target else []
        if missing:
            out.append(f"{c.key}: its winners go to {target.key!r}, which has no ad set for {', '.join(missing)} "
                       f"(python -m metaads.setup_adsets --campaign {target.key})")
    return out


def check_against_meta(account: Account, client: GraphClient) -> list[str]:
    """Problems found by reading the account's campaigns and ad sets from Meta (empty: all fits)."""
    listed = account.campaigns
    if not listed:
        return []
    problems = adset_gaps(account)
    try:
        found = client.get("", ids=",".join(c.id for c in listed), fields="name,account_id,effective_status,daily_budget,lifetime_budget")
    except GraphError as exc:
        return [f"Meta could not read the campaigns: {exc}"]
    for c in listed:
        info = found.get(c.id)
        if not info:
            problems.append(f"{c.key}: campaign {c.id} was not found")
            continue
        if str(info.get("account_id", "")) != account.ad_account_id:
            problems.append(f"{c.key}: campaign {c.id} belongs to ad account {info.get('account_id')}, not {account.ad_account_id}")
        has_budget = bool(info.get("daily_budget"))
        if info.get("lifetime_budget"):       # the planner reserves and the promotion gate divides a DAILY budget
            problems.append(f"{c.key}: campaign {c.id} has a lifetime budget; only daily budgets are supported")
        elif c.budget_type == BUDGET_CBO and not has_budget:
            problems.append(f"{c.key}: template says CBO but campaign {c.id} has no daily campaign budget")
        elif c.budget_type == BUDGET_ABO and has_budget:
            problems.append(f"{c.key}: template says ABO but campaign {c.id} has a campaign budget")
        if c.active and info.get("effective_status") in ("ARCHIVED", "DELETED"):
            problems.append(f"{c.key}: campaign {c.id} is {info['effective_status']} in Meta but active here")
    adsets = {ad_set: (c, code) for c in listed for code, ad_set in c.adsets.items()}
    if adsets:
        try:
            ad_set_rows = client.get("", ids=",".join(adsets), fields="campaign_id")
        except GraphError as exc:
            return problems + [f"Meta could not read the ad sets: {exc}"]
        for ad_set, (c, code) in adsets.items():
            row = ad_set_rows.get(ad_set)
            if not row:
                problems.append(f"{c.key}: the {code} ad set {ad_set} was not found")
            elif str(row.get("campaign_id")) != c.id:
                problems.append(f"{c.key}: the {code} ad set {ad_set} is in campaign {row.get('campaign_id')}, not {c.id}")
    return problems


def main(argv: list[str] | None = None) -> int:
    from .jobrunner import bootstrap
    parser = argparse.ArgumentParser(description="Check the apps and campaigns in config/accounts.yaml against Meta.")
    parser.add_argument("--check", action="store_true", required=True, help="read the campaigns and ad sets from Meta")
    parser.add_argument("--account", help="one app (default: every app)")
    args = parser.parse_args(argv)
    settings = bootstrap()
    try:
        accounts = ([get_account(settings, os.environ, args.account)] if args.account
                    else list(load_accounts(settings, os.environ).values()))
        failed = False
        for account in accounts:
            problems = check_against_meta(account, account.client())
            print(f"{account.key}: {len(account.campaigns)} campaigns ({len(account.open_campaigns())} active), "
                  f"upload_to {account.upload_to}")
            for problem in problems:
                print(f"  PROBLEM {problem}")
            failed = failed or bool(problems)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
