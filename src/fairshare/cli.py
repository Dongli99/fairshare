"""fairshare CLI: status | capture | run (the default) | prefer | full-reset | pickup | handoff |
switch | transcript | trust | worker | checkpoint | watch | setup | join | leave | aliases | uninstall |
doctor."""
from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import os
import re
import shlex
import select
import shutil
import signal
import subprocess
import sys

if sys.platform == "win32":   # termios, tty and POSIX job control below: macOS and Linux only
    sys.exit("fairshare runs on macOS and Linux; Windows is not supported")

import termios
import time
import tomllib
import tty
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import browser
from . import hub as hub_mod
from . import __version__, providers, session, shell, store
from .model import (ACCOUNT_ID, DEFAULT_HUB, EFFORT_NONE, KIND_BACKGROUND, KIND_INTERACTIVE,
                    NOTE_THINKING, NOTE_WRITING, RETIRED_POLICY, ROLE_WORKER, USAGE_MODEL_TURN,
                    Account, Alias,
                    AccountStatus, ConfigError, LiveSession, Request, SessionRecord, SessionSeen,
                    Snapshot, Tuning, Window, Worker,
                    load_accounts, load_plan, window_model, with_account, with_hub,
                    without_account)
from .policy import (HANDOFF_ROOM, HOUR, Verdict, can_take, handoff_due, prefer, rank,
                     reset_due, room, spread, versus)


def _load():
    path = store.config_path()
    if not path.exists():
        raise SystemExit(f"fairshare: no config at {path} (run `fairshare setup`)")
    try:
        accounts, tuning, hub = load_accounts(path)
    except ConfigError as e:
        raise SystemExit(f"fairshare: {path}: {e}")
    plans = store.active_full_resets(_now())
    return [_refilled(a, a.id in plans) for a in accounts], tuning, hub


FULL_RESET_PCT = 100.0   # of the week, refilled by a planned full reset (decisions 29 and 42)


def _refilled(a: Account, planned: bool) -> Account:
    """`a` with the refill of an active planned full reset, or with none."""
    return replace(a, refill=FULL_RESET_PCT if planned else 0.0)


def _now() -> float:
    return time.time()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _probe(accounts: list[Account]) -> list[AccountStatus | None]:
    """Ask every account's provider who is signed in, all at once."""
    if not accounts:
        return []
    with ThreadPoolExecutor(len(accounts)) as pool:
        return list(pool.map(lambda a: providers.get(a.provider).account_status(a), accounts))


def _check(accounts: list[Account], now: float
           ) -> list[tuple[AccountStatus | None, dict[str, Window] | str | None]]:
    """Ask every account's provider who is signed in and what it has used, all at once: the wait
    is the slowest answer, not their sum. Per account: its status, and its usage (windows, a
    reason it could not be read, or None when the account turned the probe off)."""
    if not accounts:
        return []
    with ThreadPoolExecutor(2 * len(accounts)) as pool:
        asked = [(pool.submit(providers.get(a.provider).account_status, a),
                  pool.submit(providers.get(a.provider).read_usage, a, now)) for a in accounts]
        return [(st.result(), use.result()) for st, use in asked]


def _record_usage(acct: Account, use: dict[str, Window] | str | None, now: float) -> str | None:
    """Record a probe's windows in the account's snapshot (same lock and merge as capture). Why
    its numbers did not come from the probe, or None when they did (or the probe is off)."""
    if not isinstance(use, dict):
        return use
    try:
        store.record(acct.id, use, now, probe=True)
    except OSError as e:
        return f"not recorded: {e.strerror or type(e).__name__}"
    return None


@dataclass
class Survey:
    verdicts: list[Verdict]                  # ranked, one per quota
    out: list[tuple[Account, str]]           # left out of the ranking, and why
    twins: list[tuple[Account, str]]         # folders sharing a login, and the id ranked for them
    notes: dict[str, list[str]]              # remarks per account id
    failed: list[str]                        # ids whose sign-in check could not be answered
    snaps: dict[str, Snapshot]
    tuning: Tuning
    now: float
    preference: tuple[str, float] | None = None   # the user's (account id, until), if any
    usage: dict[str, str | None] = field(default_factory=dict)   # probed ids: None = answered,
                                                                 # else why it failed
    expires: dict[str, float] = field(default_factory=dict)      # signed-in ids: sign-in's end


def _with_detected_plan(a: Account, plan_name: str) -> Account:
    """`a` on the plan the provider reported, keeping the account's own capacity override."""
    return replace(a, plan=load_plan(plan_name, a.capacity))


def _unconfirmed(a: Account) -> str | None:
    """Why an account whose sign-in check failed cannot be used, or None when it can: the last
    successful check must have said "subscription". A login never confirmed as one might be
    billed per use. (A login file is no evidence: a sign-in may store none.)"""
    seen = store.subscription_seen(a.id)
    if not (seen and seen[0]):
        return f"sign-in check failed and {a.id} was never confirmed as a subscription login"
    return None


NOT_SIGNED_IN = "not signed in"
NO_ACCOUNTS = "no accounts yet: `fairshare join <name>` signs one in"
FALLBACK = "went by its last confirmation as a subscription login and the plan in accounts.toml"


def _no_hub(hub: Path) -> str:
    return f"no hub at {hub}; if you moved it, run `fairshare doctor --fix`"


def _require_hub(hub: Path) -> None:
    """Stop before anything runs against a hub that is not there (a sign-in check would create
    folders at the old path)."""
    if not hub_mod.present(hub):
        raise SystemExit(f"fairshare: {_no_hub(hub)}")


def _survey() -> Survey:
    """Check every account once, then rank those that can take work."""
    accounts, tuning, hub = _load()
    if not accounts:                         # before the hub: none to start, nothing to create
        raise SystemExit(f"fairshare: {NO_ACCOUNTS}")
    _require_hub(hub)
    now = _now()
    live, twins, notes, failed, usage, expires = [], [], {}, [], {}, {}
    out = [(a, a.plan_error) for a in accounts if a.plan is None]     # no plan file: not ranked
    planned = [a for a in accounts if a.plan is not None]
    for a, (st, use) in zip(planned, _check(planned, now)):
        if use is not None:
            usage[a.id] = _record_usage(a, use, now)
        if st is None:
            failed.append(a.id)
            if why := _unconfirmed(a):
                out.append((a, why))
            else:
                when = time.strftime("%Y-%m-%d", time.localtime(store.subscription_seen(a.id)[1]))
                notes[a.id] = [f"sign-in check failed; last confirmed as a subscription login "
                               f"on {when}; plan {a.plan.name} from config"]
                live.append((a, None))
            continue
        store.record_subscription(a.id, st.logged_in and st.usable, now)
        if not st.logged_in:
            out.append((a, NOT_SIGNED_IN))
        elif not st.usable:
            out.append((a, "not a subscription login"))
        else:
            if st.plan and st.plan != a.plan.name:
                notes[a.id] = [f"plan {a.plan.name} in config, detected {st.plan}"]
                a = _with_detected_plan(a, st.plan)
            if st.expires_at is not None:
                expires[a.id] = st.expires_at
            live.append((a, st))
    snaps = {a.id: s for a in accounts if (s := store.load(a.id))}    # with this run's probes
    # One login in several folders is one quota: rank it once, by its freshest snapshot, with a
    # full reset planned on any of them. The plans are read again here: a probe above may have
    # seen one used.
    plans = store.active_full_resets(now)
    ranked, seen = [], {}
    for a, st in sorted(live, key=lambda x: x[0].id):
        if st is None or st.identity is None:
            ranked.append(_refilled(a, a.id in plans))
            continue
        key = (a.provider, st.identity)
        same = [m for m, ms in live if ms and (m.provider, ms.identity) == key]
        rep = max(sorted(same, key=lambda m: m.id),
                  key=lambda m: snaps[m.id].captured_at if m.id in snaps else -1.0)
        if seen.setdefault(key, rep).id == a.id:
            ranked.append(_refilled(a, any(m.id in plans for m in same)))
        else:
            twins.append((a, seen[key].id))
    return Survey(_ranking(ranked, snaps, now, tuning), out, twins, notes, failed, snaps, tuning,
                  now, store.preference(now), usage, expires)


CLOSE_SCORE = 0.10     # a second-best account within this fraction of the best score is close


def _ranking(accounts: list[Account], snaps: dict[str, Snapshot], now: float,
             t: Tuning) -> list[Verdict]:
    """The start ranking: best first (`rank`), close accounts spread by their running sessions
    (`spread`), the user's preferred account first while it can take work (`prefer`)."""
    verdicts = spread(rank(accounts, snaps, now, t), _running(store.sessions(), now), CLOSE_SCORE)
    if pref := store.preference(now):
        verdicts = prefer(verdicts, pref[0])
    return verdicts


def _local_survey(accounts: list[Account], t: Tuning, now: float) -> Survey:
    """The start ranking from the local snapshots alone (no sign-in check, no probe): for what
    asks on every event (the hooks, `watch`, the status bar)."""
    planned = [a for a in accounts if a.plan is not None]
    snaps = {a.id: s for a in planned if (s := store.load(a.id))}
    return Survey(_ranking(planned, snaps, now, t), [], [], {}, [], snaps, t, now)


def _targets(s: Survey, current: str | None, model: str | None,
             folder: str | Path | None = None) -> list[Account]:
    """Where a session on `current` may move (a pickup, the hook: decision 36), best first: the
    accounts of the start ranking that can take work with `model` (`_having_model`), less
    `current` and the login it shares, that pass `policy.can_take`. The first is the target.
    `current` None leaves no account out: a handoff starts a fresh session, so its own account
    is judged like any other (decision 40)."""
    here = _verdict(s, current) if current else None
    rep = here.account.id if here else current
    return [v.account for v in _having_model(s, model, folder)
            if v.account.id != rep and can_take(v.account, s.snaps.get(v.account.id), s.now)]


def _why_none(s: Survey, model: str | None, folder: str | Path | None) -> str:
    """Why no account can take a session's work, one clause per account, for a handoff that
    found none: its verdict's reason when it cannot work, its spent `model` week, too little
    room until its reset (`policy.can_take`), left out, or the login it shares."""
    having = {v.account.id for v in _having_model(s, model, folder)}
    why = []
    for v in s.verdicts:
        a = v.account.id
        if not v.eligible:
            why.append(f"{a}: {v.reason}, {_usable(v, s.now)}")
        elif a not in having:
            why.append(f"{a}: no {model or 'default model'} left this week")
        else:
            why.append(f"{a}: too little room until its reset ({v.reason})")
    why += [f"{a.id}: {w}" for a, w in s.out]
    why += [f"{a.id}: same login as {rep}" for a, rep in s.twins]
    return "; ".join(why)


def _stage(acct: Account, snap: Snapshot | None, now: float) -> str:
    """The account's stage (decision 36): "handoff" when `policy.handoff_due`, else
    "continue"."""
    return "handoff" if handoff_due(acct, snap, now) else "continue"


def _in(h: float | None) -> str:
    return "-" if h is None else f"{int(h)}h{int(h % 1 * 60):02d}m"


def _clock(t: float, now: float) -> str:
    """A local clock time, with the day name when it is not today. Unlike "in 2h", it stays true
    on a line that is not redrawn."""
    lt = time.localtime(t)
    return time.strftime("%H:%M" if lt[:3] == time.localtime(now)[:3] else "%a %H:%M", lt)


def _day_clock(t: float) -> str:
    """A local clock time, always with the day name."""
    return time.strftime("%a %H:%M", time.localtime(t))


LOGIN_WARN_DAYS = 3        # a sign-in ending this soon is named at every run and status


def _expiry_lines(expires: dict[str, float], now: float) -> dict[str, str]:
    """For each account whose sign-in ends within LOGIN_WARN_DAYS: one line saying when, and the
    fix."""
    return {i: f"{i}: sign-in ends {_day_clock(t)}; `fairshare join {i}` signs it in again"
            for i, t in expires.items() if t - now < LOGIN_WARN_DAYS * 24 * HOUR}


def _probe_line(acct_id: str, reason: str, snap: Snapshot | None, now: float) -> str:
    """What a failed usage probe means for the ranking. A probe that ran as a model turn spent
    usage, so it says so loudly, every time, with the way to stop it."""
    where = (f"using its snapshot from {_clock(snap.captured_at, now)}" if snap
             else "no snapshot; ranked as a fresh window")
    if reason == USAGE_MODEL_TURN:
        return (f"warning: the usage probe for {acct_id} ran as a model turn and may spend usage "
                f"at every launch; its answer is not used, {where}; set `usage_args = []` in "
                f"{acct_id}'s accounts.toml table to stop it")
    return f"usage probe failed for {acct_id} ({reason}); {where}"


def _probe_lines(s: Survey) -> dict[str, str]:
    """A line for each ranked account whose usage probe failed."""
    return {v.account.id: _probe_line(v.account.id, why, s.snaps.get(v.account.id), s.now)
            for v in s.verdicts if (why := s.usage.get(v.account.id))}


def _age(s: Survey, acct_id: str) -> str:
    """For a row whose numbers did not come from this run's probe: how old they are."""
    snap = s.snaps.get(acct_id)
    if not snap or (acct_id in s.usage and s.usage[acct_id] is None):
        return ""
    return f"  (usage as of {_clock(snap.captured_at, s.now)})"


def _spent_models(acct_id: str, snap: Snapshot | None, t: Tuning, now: float) -> list[str]:
    """A warning for each per-model week of the account that is spent and not yet reset. It
    changes nothing in the ranking: model choice is the user's."""
    return [f"warning: {acct_id}'s {model} week is spent until {_clock(w.resets_at, now)}; "
            "other models are unaffected"
            for k, w in sorted((snap.windows if snap else {}).items())
            if (model := window_model(k)) and w.used_pct >= t.long_exhausted_pct
            and w.resets_at > now]


def _top(verdicts: list[Verdict]) -> Verdict:
    """The account a launch starts on: the first that can take work, else the top-ranked. A
    nearly full short window can outscore an account that can work; it still takes no session."""
    return next((v for v in verdicts if v.eligible), verdicts[0])


def _usable(v: Verdict, now: float) -> str:
    """When a spent account can take work again."""
    return f"usable at {_clock(now + v.usable_in * HOUR, now)}"


def _honoured(s: Survey) -> bool:
    return bool(s.preference and s.verdicts and s.verdicts[0].account.id == s.preference[0])


def _preference_note(s: Survey) -> str | None:
    if not s.preference:
        return None
    who, until = s.preference
    note = f"preferring {who} until {_clock(until, s.now)}"
    if not _honoured(s):
        note += "; it cannot take work now, so the best account is used"
    return note


LIVE_S = 600           # a session seen this recently is live (status, and spreading launches)
SESSIONS_SHOWN = 5     # status shows at most this many sessions per account


def _role(rec: SessionRecord) -> str:
    """main, or a worker's name."""
    if rec.role != ROLE_WORKER:
        return "main"
    return w.name if (w := _worker_of(rec.id)) else ROLE_WORKER


def _about(rec: SessionRecord) -> tuple[str | None, str | None]:
    """A session's model (display name) and folder (its last part), None when unknown."""
    return rec.model_name or rec.model, (Path(rec.cwd).name if rec.cwd else "") or None


def _live(rec: SessionRecord, now: float) -> bool:
    """Seen within LIVE_S, not gone on under a new id, and not ended since it was last seen (its
    SessionEnd hook): an exited session leaves at once, one that crashed after LIVE_S."""
    return (now - rec.seen <= LIVE_S and not rec.moved_to
            and (rec.ended is None or rec.ended < rec.seen))


def _running(recs: list[SessionRecord], now: float) -> dict[str, int]:
    """How many live sessions each account has."""
    return Counter(r.account for r in recs if _live(r, now))


def _sessions_data(acct_id: str, recs: list[SessionRecord], now: float
                   ) -> tuple[list[dict], int]:
    """An account's live sessions, most recently seen first, at most SESSIONS_SHOWN, and how
    many more there are: per session its id, model, folder and role. A session that went on
    under a new id (`moved_to`) is not listed."""
    live = sorted((r for r in recs if r.account == acct_id and _live(r, now)),
                  key=lambda r: (-r.seen, r.id))
    rows = []
    for r in live[:SESSIONS_SHOWN]:
        model, folder = _about(r)
        rows.append({"id": r.id, "model": model, "folder": folder, "role": _role(r)})
    return rows, max(0, len(live) - SESSIONS_SHOWN)


def _sessions_block(rows: list[dict], more: int) -> list[str]:
    """status's lines for `_sessions_data`: id start, model, folder, role; then `+N more`."""
    lines = [f"session {r['id'][:8]} · {r['model'] or '-'} · {r['folder'] or '-'} · {r['role']}"
             for r in rows]
    return lines + ([f"+{more} more"] if more else [])


@dataclass
class _Row:
    """One account as `status` shows it: the data text and `--json` both print."""
    account: Account
    state: str                       # "ranked", "left_out" or "same_login"
    verdict: Verdict | None = None   # ranked only
    rank: int | None = None          # ranked only, from 1
    why: str | None = None           # left out: why; same login: the id ranked for it
    notes: list[str] = field(default_factory=list)   # except sessions
    sessions: list[dict] = field(default_factory=list)   # `_sessions_data`
    more: int = 0                    # live sessions beyond those listed


def _status_rows(s: Survey, recs: list[SessionRecord]) -> list[_Row]:
    """Every account `status` shows, in order: ranked, left out, then the same-login twins."""
    probes, expiring = _probe_lines(s), _expiry_lines(s.expires, s.now)

    def row(a: Account, state: str, notes: list[str], **kw) -> _Row:
        sessions, more = _sessions_data(a.id, recs, s.now)
        return _Row(a, state, notes=notes, sessions=sessions, more=more, **kw)

    rows = [row(v.account, "ranked",
                [*s.notes.get(v.account.id, []), *_plan_note(v.account, s),
                 *([probes[v.account.id]] if v.account.id in probes else []),
                 *_spent_models(v.account.id, s.snaps.get(v.account.id), s.tuning, s.now),
                 *([expiring[v.account.id]] if v.account.id in expiring else [])],
                verdict=v, rank=i)
            for i, v in enumerate(s.verdicts, 1)]
    rows += [row(a, "left_out", [*s.notes.get(a.id, []), *_plan_note(a, s)], why=why)
             for a, why in s.out]
    rows += [row(a, "same_login", [*_plan_note(a, s), *([expiring[a.id]] if a.id in expiring
                                                        else [])], why=rep)
             for a, rep in s.twins]
    return rows


def _plan_note(acct: Account, s: Survey) -> list[str]:
    """status's line for an account's active full reset, if it has one: what it adds and until
    when, and once it is due (`policy.reset_due`) how to use it."""
    if not acct.refill or (week := store.active_full_resets(s.now).get(acct.id)) is None:
        return []
    prov = providers.REGISTRY.get(acct.provider)
    if reset_due(acct, s.snaps.get(acct.id), s.now, s.tuning) and prov and prov.full_reset:
        return [f"full reset planned and due: work on to the limit, then use it "
                f"({prov.full_reset}); `fairshare full-reset {acct.id} --cancel` drops it"]
    return [f"full reset planned: +{acct.refill:.0f}% until it is used or the week resets "
            f"({_clock(week, s.now)}); `fairshare full-reset {acct.id} --cancel` drops it"]


def _status_json(s: Survey, rows: list[_Row]) -> dict:
    """The data of `status --json` (schema 3, documented in docs/usage.md): every key always
    present, absent = None, times in epoch seconds, numbers as the data has them."""
    top = _top(s.verdicts) if s.verdicts else None

    def account(r: _Row) -> dict:
        a, v, snap = r.account, r.verdict, s.snaps.get(r.account.id)
        return {
            "id": a.id, "plan": a.plan.name if a.plan else None, "state": r.state,
            "rank": r.rank, "eligible": v.eligible if v else None,
            "score": v.score if v else None, "usable_in_hours": v.usable_in if v else None,
            "reason": v.reason if v else None,
            "stage": _stage(a, snap, s.now) if v else None,
            "left_out": r.why if r.state == "left_out" else None,
            "same_login_as": r.why if r.state == "same_login" else None,
            "windows": {k: {"used_pct": w.used_pct, "resets_at": w.resets_at}
                        for k, w in snap.windows.items()} if snap else None,
            "usage_as_of": snap.captured_at if snap else None,
            "sign_in_ends": s.expires.get(a.id),
            "notes": r.notes, "sessions": r.sessions, "sessions_more": r.more}

    pref = s.preference
    return {"schema": 3, "now": s.now, "top": top.account.id if top else None,
            "why": versus(top, s.verdicts) or None if top and top.eligible else None,
            "preference": {"account": pref[0], "until": pref[1], "honoured": _honoured(s)}
            if pref else None,
            "accounts": [account(r) for r in rows]}


def cmd_status(a) -> int:
    s = _survey()
    rows = _status_rows(s, store.sessions())
    if a.json:
        print(json.dumps(_status_json(s, rows), indent=2))
        return 0
    if s.preference and not _honoured(s):
        print(_preference_note(s))
    top = _top(s.verdicts) if s.verdicts else None
    for r in rows:
        acct, v = r.account, r.verdict
        if v:
            flag = "" if v.eligible else f"  [avoid] {_usable(v, s.now)}"
            if r.rank == 1 and _honoured(s):
                flag = f"  [preferred until {_clock(s.preference[1], s.now)}]"
            print(f"{'>' if v is top else ' '} {acct.id:<12} {acct.plan.name:<14} "
                  f"score {v.score:6.2f}  {v.reason} · "
                  f"{_stage(acct, s.snaps.get(acct.id), s.now)}{_age(s, acct.id)}{flag}")
        elif r.state == "left_out":
            print(f"  {acct.id:<12} {acct.plan.name if acct.plan else '-':<14} "
                  f"left out: {r.why}")
        else:
            print(f"  {acct.id:<12} {acct.plan.name:<14} same login as {r.why}")
        for note in [*r.notes, *_sessions_block(r.sessions, r.more)]:
            print(f"    {note}")
    if top and top.eligible and (why := versus(top, s.verdicts)):
        print(f"why {top.account.id}: {why}")
    return 0


def _nothing_to_rank(s: Survey) -> None:
    if not s.verdicts:
        why = "; ".join(f"{a.id}: {w}" for a, w in s.out)
        raise SystemExit(f"fairshare: no account can take work ({why})")


def _session_account(accounts: list[Account]) -> Account | None:
    """The account whose hub folder this process's session runs in, else None (a session started
    some other way, outside the hub)."""
    for a in accounts:
        prov = providers.REGISTRY.get(a.provider)
        d = prov and prov.session_dir()
        if d and os.path.realpath(d) == os.path.realpath(a.config_dir):
            return a
    return None


TIGHT, SPENT, PLAIN = "\033[33m", "\033[31m", "\033[0m"   # yellow, red, reset


def _span(hours: float) -> str:
    return f"{hours / 24:g}d" if hours % 24 == 0 else f"{hours:g}h"


def _stale(snap: Snapshot | None, t: Tuning, now: float) -> bool:
    """Whether an account's usage is old enough to ask for again (or unknown)."""
    return snap is None or now - snap.captured_at > t.refresh_minutes * 60


def _status_line(acct: Account, snap: Snapshot | None, now: float, live: bool,
                 t: Tuning) -> str:
    """The account and its windows, shortest first, named by their length (`5h 23%`). A window
    at the hot mark turns yellow, red once spent, and shows when it resets: a tight account
    about to reset is still worth using. A window the plan has but whose usage is unknown (none
    seen yet, or reset since: nothing is known until the next exchange) shows `-`, so the line
    keeps its shape. A per-model week shows only once hot, named by its model (`Fable 96%`). A
    session's first redraws carry no usage yet, so the saved snapshot stands in, marked with
    when it was taken; so are numbers older than `refresh_minutes` (an idle session redraws
    them unchanged). An account in its handoff stage (decision 36) says `handoff`, after its
    windows. A week with a planned full reset still to use says so: `+reset`, or `use reset`
    once it is due (`policy.reset_due`, decision 42)."""
    p = acct.plan
    hours = {p.short_name: p.short_hours, p.long_name: p.long_hours} if p else {}
    known = {k: w for k, w in (snap.windows if snap else {}).items() if w.resets_at > now}
    names = [k for k in hours if k] + [k for k in known if k not in hours and (
        not window_model(k) or known[k].used_pct >= t.short_hot_pct)]
    parts = [acct.id]
    for k in sorted(names, key=lambda k: (bool(window_model(k)), hours.get(k) or 0)):
        label = _span(hours[k]) if hours.get(k) else window_model(k) or k
        w = known.get(k)
        if w is None:
            parts.append(f"{label} -")
            continue
        text = f"{label} {w.used_pct:.0f}%"
        mark = (" use reset" if reset_due(acct, snap, now, t) else " +reset") \
            if p and acct.refill and k == p.long_name else ""
        if w.used_pct >= t.short_hot_pct:
            colour = SPENT if w.used_pct >= t.long_exhausted_pct else TIGHT
            text = f"{colour}{text} ({_clock(w.resets_at, now)}){mark}{PLAIN}"
        else:
            text += mark
        parts.append(text)
    if p and handoff_due(acct, snap, now):
        parts.append(f"{TIGHT}handoff{PLAIN}")
    if known and (not live or _stale(snap, t, now)):
        parts.append(f"as of {_clock(snap.captured_at, now)}")
    return " · ".join(parts)


def cmd_capture(a) -> int:
    """Runs as the provider's usage hook. Must never raise or print noise. The account is the
    session's own folder in the hub; a session outside the hub records nothing. With --then, the
    user's own command for that hook gets the same stdin and prints the line. An account id after
    `capture` (the form before the hub) is ignored. When the session was stopped by its
    account's limit and that account still cannot take work, the line ends in the pickup hint
    (on a line of its own after the user's)."""
    raw = sys.stdin.buffer.read()
    out = None
    try:
        accounts, tuning, _ = _load()
        acct = _session_account(accounts)
        prov = acct and providers.get(acct.provider)
        payload = json.loads(raw)
        fresh = acct and prov.parse_capture(payload)
        now = _now()
        seen = acct and prov.session_of(payload)
        if fresh and seen:
            fresh = store.drawn_news(seen, acct.id, fresh, now)
        snap = store.record(acct.id, fresh, now) if fresh else acct and store.load(acct.id)
        if seen:
            with contextlib.suppress(OSError):
                out = _stranded(acct, seen, snap, accounts, tuning, now)
        if acct and _stale(snap, tuning, now):
            _start_probe(acct, seen and seen.cwd, now)
        if acct and not a.then:
            print(_status_line(acct, snap, now, bool(fresh), tuning) + (f" · {out}" if out else ""))
    except (Exception, SystemExit):      # whatever is wrong, the user's own line must still run
        pass
    if a.then:
        sys.stdout.flush()
        code = subprocess.run(a.then, shell=True, input=raw).returncode
        if out:
            print(out)
        return code
    return 0


PICKUP_MARK = f"{SPENT}out · ! fairshare pickup{PLAIN}"


def _pickup_mark(rec: SessionRecord, acct: Account, snap: Snapshot | None,
                 accounts: list[Account], t: Tuning, now: float) -> str:
    """The bar's mark for a stranded session: when it waits for the provider's own resume,
    which limit, when that is and where a pickup would move it now (`_targets`)."""
    if rec.waiting_until is None or rec.waiting_until <= now:
        return PICKUP_MARK
    lim = _limit(acct, snap, t, now)
    best = next(iter(_targets(_local_survey(accounts, t, now), acct.id, rec.model)), None)
    return (f"{SPENT}out · {f'{lim[0]} limit · ' if lim else ''}resumes "
            f"{_clock(rec.waiting_until, now)} · "
            + (f"! fairshare pickup moves it to {best.id} now" if best
               else "no account can take work now") + PLAIN)


def _full(acct: Account, snap: Snapshot | None, t: Tuning, now: float
          ) -> list[tuple[str, float]]:
    """The account's plan windows at their limit (a week at `long_exhausted_pct`, a short window
    at `short_hot_pct`) and still running, each as (its span for people, `5h`, or its name; its
    reset)."""
    p = acct.plan
    return [(_span(hours) if hours else name, w.resets_at)
            for name, hours, full in ((p.long_name, p.long_hours, t.long_exhausted_pct),
                                      (p.short_name, p.short_hours, t.short_hot_pct))
            if name and snap and (w := snap.windows.get(name)) and w.used_pct >= full
            and w.resets_at > now] if p else []


def _limit(acct: Account, snap: Snapshot | None, t: Tuning, now: float
           ) -> tuple[str, float] | None:
    """Which limit holds the account and when it lifts: of its full windows (`_full`), the one
    that resets last; None when no window says."""
    return max(_full(acct, snap, t, now), key=lambda x: x[1], default=None)


def _stranded(acct: Account, seen, snap: Snapshot | None, accounts: list[Account], t: Tuning,
              now: float) -> str | None:
    """Record the session; the pickup hint when its limit stopped it and its account still
    cannot take work by the policy. Numbers newer than the stop that say it can work again (a
    window reset) clear the mark, and any wait for the provider's own resume with it."""
    _continuation(seen, acct, now)
    rec = store.note_session(seen, acct.id, now)
    if rec is None or rec.stranded_at is None or acct.plan is None:
        return None
    if not rank([acct], {acct.id: snap} if snap else {}, now, t)[0].eligible:
        return _pickup_mark(rec, acct, snap, accounts, t, now)
    if snap and snap.captured_at > rec.stranded_at:
        store.note_session(seen, acct.id, now, stranded=False)
    return None


def _fairshare_argv() -> list[str]:
    """This very fairshare, as a command a child process can run (not through PATH; `-P`: not
    from the folder it runs in)."""
    return [sys.executable, "-P", "-m", "fairshare.cli"]


def _start_probe(acct: Account, cwd: str | None, now: float) -> bool:
    """Start one detached `fairshare probe <id>` and never wait for it: its own session, stdin
    and output on /dev/null, in the session's folder (as the launch probe runs in the launch's).
    At most one per account at a time (`store.claim_probe`). True when one was started."""
    try:
        if not store.claim_probe(acct.id, now, 2 * providers.get(acct.provider).usage_timeout):
            return False
        subprocess.Popen([*_fairshare_argv(), "probe", acct.id],
                         cwd=cwd if cwd and os.path.isdir(cwd) else None,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def _quietly(work) -> int:
    """Run `work()` printing nothing and raising nothing; exit 0. For what the provider runs on
    its own (hooks) and what runs detached (the background probe)."""
    with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), \
            contextlib.redirect_stderr(quiet):
        try:
            work()
        except (Exception, SystemExit):
            pass
    return 0


def cmd_probe(a) -> int:
    """Hidden, started by capture: ask the provider for one account's usage now and record it
    as a probe. A probe that fails records nothing, so the bar ages honestly."""
    def work():
        accounts, _, hub = _load()
        acct = next(x for x in accounts if x.id == a.id)
        if not hub_mod.present(hub, acct.id):        # it would create folders at the old path
            return
        now = _now()
        if (use := providers.get(acct.provider).read_usage(acct, now)) and isinstance(use, dict):
            store.record(acct.id, use, now, probe=True)
    return _quietly(work)


def cmd_hook(a) -> int:
    """Runs as one of fairshare's own hooks in the provider's settings (`hook <name>`), with the
    hook's input on stdin. Never raises and exits 0. It prints only what a handler gives (the
    provider's own answer that puts a line in the model's context), else nothing."""
    said: list[str | None] = []

    def work():
        raw = json.loads(sys.stdin.buffer.read())
        if handle := HOOKS.get(a.name):
            said.append(handle(a.name, raw))
    _quietly(work)
    if said and said[0]:
        print(said[0])
    return 0


LAUNCHER_ENV = "FAIRSHARE_LAUNCHER"   # set by the launcher for its child: its own process id


def _ancestors() -> set[int]:
    """The process ids above this one, up to (not including) init. Empty when `ps` cannot say."""
    try:
        r = subprocess.run([shutil.which("ps", path="/bin:/usr/bin") or "ps", "-A", "-o",
                            "pid=,ppid="], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return set()
    parent = {int(a): int(b) for a, b in (line.split() for line in r.stdout.splitlines()
                                          if len(line.split()) == 2) if a.isdigit() and b.isdigit()}
    found, p = set(), os.getppid()
    while p > 1 and p not in found:
        found.add(p)
        p = parent.get(p, 0)
    return found


def _launcher() -> int | None:
    """The fairshare launcher this process runs under: LAUNCHER_ENV, when it names one of this
    process's ancestors (so a stale or inherited value never signals a stranger)."""
    try:
        pid = int(os.environ.get(LAUNCHER_ENV, ""))
    except ValueError:
        return None
    return pid if pid > 1 and pid in _ancestors() else None


CONTINUES_ENV = "FAIRSHARE_CONTINUES"   # set by the launcher for a resume or a handoff's fresh
                                        # session: "<its pid>:<old id>"


def _continuation(seen: SessionSeen, acct: Account, now: float) -> None:
    """Called before a session is recorded from inside it: when the launcher resumed a session
    and it goes on under a new id (another account: decision 23), or started a handoff's fresh
    session in its place, link the two (`store.link_session`). Only when CONTINUES_ENV names one
    of this process's ancestors (a value leaked into a nested session never links a stranger),
    its old id is not `seen`'s, and `seen` has no record or one not yet linked. Never raises."""
    try:
        pid, _, old = os.environ.get(CONTINUES_ENV, "").partition(":")
        if not old or old == seen.id or ((rec := store.session(seen.id)) and rec.continues):
            return
        if int(pid) > 1 and int(pid) in _ancestors():
            store.link_session(old, seen, acct.id, now)
    except (Exception, SystemExit):
        pass


# What a request asks the launcher to do after it stopped its child: resume the same session on
# the best account; start a fresh one that reads the checkpoint (written, or to be written by
# the launcher first); start a fresh one with nothing (a switch).
PICKUP, HANDOFF, HANDOFF_NOTE, SWITCH = "pickup", "handoff", "handoff-note", "switch"
STOP = "stop"   # the launcher's own: the same limit stopped the session again; end, saying how
                # to resume it later (`_pickup_request`)


def _request(launcher: int, req: Request) -> None:
    """Ask the launcher to stop its child and act on its session."""
    store.save_request(launcher, req)
    os.kill(launcher, signal.SIGUSR1)


def _stop_failure(name: str, raw: object) -> None:
    """`hook stop-failure`: the account's limit ended a turn. Mark the session stranded, ask for
    the account's usage in the background (the bar's mark and the launcher's check need it), and
    when a launcher started this session, ask it for a pickup. Says nothing."""
    accounts, _, _ = _load()
    if (acct := _session_account(accounts)) is None:
        return
    prov = providers.get(acct.provider)
    if (seen := prov.hook_session(name, raw)) is None:
        return
    now = _now()
    _continuation(seen, acct, now)
    store.note_session(seen, acct.id, now, stranded=True)
    _start_probe(acct, seen.cwd, now)
    if launcher := _launcher():
        _request(launcher, Request(seen.id, False, prov.session_pid()))


# --- What the hooks say (decision 36): a main session hears only the handoff stage (its own
# account's, and that of the accounts its workers run on) and when that stage ends; a worker hears
# only its main session (a checkpoint it asked for, and its new id).

def _said(mark: object, resets_at: float) -> bool:
    """Whether a session's warned mark for a window (the reset it was warned in; older records
    hold [reset, level]) is for the window instance resetting at `resets_at`."""
    if isinstance(mark, list) and mark:
        mark = mark[0]
    try:
        return abs(float(mark) - resets_at) <= store.SAME_WINDOW_S
    except (TypeError, ValueError):
        return False


HANDOFF_MARK = "handoff"   # `warned` key of the handoff stage a main session was told: [the
                           # reset of the window that binds, the account, whether a target was
                           # named]
WORKER_MARK = "worker:"    # + a worker's session id: [that reset, the account it runs on]


def _fresh_stage(acct: Account, t: Tuning, now: float
                 ) -> tuple[bool, float, float | None] | None:
    """Whether the account is in its handoff stage (`policy.handoff_due`), its room now and
    when the window that binds it resets (`policy.room`); None when its numbers are missing or
    older than twice `refresh_minutes` (stale numbers must not move anyone), and the background
    probe is started, as capture does."""
    snap = store.load(acct.id)
    if snap is None or now - snap.captured_at > 2 * t.refresh_minutes * 60:
        _start_probe(acct, None, now)
        return None
    return (handoff_due(acct, snap, now), *room(acct, snap, now))


def _keep_working(acct: Account, at: float | None, now: float, launched: bool = False) -> str:
    """What a session on `acct` is told when no account can take its work: a checkpoint, then
    work on into the limit, which stops it until its reset (`at`, when known). `launched`: the
    session runs under fairshare's launcher, so it hands off all the same and the launcher waits
    for the first account to reset (decision 41)."""
    if launched:
        return ("no account can take the work now: write your checkpoint and hand off all the "
                'same with fairshare handoff "<what is done, what is next, open decisions, files '
                'touched>"; the launcher stops this session and your workers on this account, '
                "waits until the first account resets and continues the work there")
    prov = providers.get(acct.provider)
    tail = "" if at is None else (
        f"; when the limit stops this session, {prov.tool} resumes it at {_clock(at, now)}"
        if prov.resumes_at_reset else f"; the limit lifts at {_clock(at, now)}")
    return ('no account can take the work now: write your checkpoint now (fairshare checkpoint '
            f'"<what is done, what is next>"), then keep working{tail}')


HANDOFF_LINE = ('fairshare: account {acct} is in its handoff stage: write your checkpoint and '
                'hand off now with fairshare handoff "<what is done, what is next, open '
                'decisions, files touched>"; it moves this session\'s workers on {acct} and '
                'continues the work on {target}.')
STAGE_OVER_LINE = "fairshare: the handoff stage on account {acct} is over: keep working here."
STAGE_LIFTS_LINE = ("fairshare: account {acct}'s limit lifts at {clock}: keep working here; if it "
                    "stops this session first, {tool} resumes it then.")
WORKER_STAGE_LINE = ("fairshare: account {acct}, where worker {name} runs, is in its handoff "
                     "stage: run fairshare pickup {sid} to continue the worker on {target}.")
WORKER_STAGE_OVER = ("fairshare: the handoff stage on account {acct}, where worker {name} runs, "
                     "is over: no pickup needed.")
WORKER_STAGE_LIFTS = ("fairshare: account {acct}'s limit, where worker {name} runs, lifts at "
                      "{clock}: no pickup needed.")


def _stage_lines(rec: SessionRecord, acct: Account, accounts: list[Account], t: Tuning,
                 now: float) -> list[str]:
    """What the main session `rec` on `acct` is told (decision 36), each once, marked in its
    `warned` in the same locked step (a hook and `watch` both ask: whichever comes first says
    it):
    - its account entered the handoff stage: hand off to the target (`_targets`), or with none,
      checkpoint and keep working; once per instance of the window that binds, and once more,
      as a handoff, when a target appears after the no-target form was said;
    - that stage ended while it is still on that account: keep working here, because room came
      back (a reset, usage credited back), or because the limit lifts within RESET_SOON_S (the
      room is as small as before: the limit may still stop the session, and is waited out);
    - an account where a worker of its own runs (another account; the worker not stopped by its
      limit, ended or removed) entered the stage and a target exists: the pickup that moves the
      worker; and when that stage ended, that no pickup is needed, in the same two forms.
    An account whose numbers are stale says nothing (`_fresh_stage`)."""
    by_id = {a.id: a for a in accounts if a.plan is not None}
    local: list[Survey] = []
    news: dict[str, tuple[list | None, str | None]] = {}   # key -> (its new mark, its line)

    def target(acct_id: str, model: str | None) -> Account | None:
        if not local:
            local.append(_local_survey(accounts, t, now))
        return next(iter(_targets(local[0], acct_id, model)), None)

    def check(key: str, a: Account, enter, over: str, lifts: str) -> None:
        """`enter(at, later)`: the line when `a` entered the stage and what the mark adds, or
        (None, None) to say nothing yet; `later`: only a target appearing since is news. `over`
        and `lifts` (with `{clock}`): the lines when the stage ends."""
        if (st := _fresh_stage(a, t, now)) is None:
            return
        (due, left, at), mark = st, rec.warned.get(key)
        mine = isinstance(mark, list) and len(mark) >= 2 and mark[1] == a.id
        text = None
        if due and not (mine and _said(mark, at)):
            text, more = enter(at, False)
        elif due and mark[2:] == [False]:        # said with no target, in this instance
            text, more = enter(at, True)
        elif not due and mine:
            news[key] = None, (lifts.format(clock=_clock(at, now)) if left <= HANDOFF_ROOM
                               and at is not None else over)
        elif mark is not None and not mine:      # said for an account it has left: drop it
            news[key] = None, None
        if text:
            news[key] = [at, a.id, *more], text

    def own(at: float | None, later: bool) -> tuple[str | None, list | None]:
        if to := target(acct.id, rec.model):
            return HANDOFF_LINE.format(acct=acct.id, target=to.id), [True]
        return (None, None) if later else (
            f"fairshare: account {acct.id} is in its handoff stage and "
            f"{_keep_working(acct, at, now, _launcher() is not None)}.", [False])
    check(HANDOFF_MARK, acct, own, STAGE_OVER_LINE.format(acct=acct.id),
          STAGE_LIFTS_LINE.replace("{acct}", acct.id).replace(
              "{tool}", providers.get(acct.provider).tool))
    for w in _watched(rec.id):
        wr = store.session(w.session) if w.session else None
        if (wr is None or wr.account == acct.id or wr.account not in by_id or wr.moved_to
                or wr.stranded_at is not None or rec.reported.get(f"ended:{w.session}")):
            continue

        def worker(at: float | None, later: bool, w: Worker = w, wr: SessionRecord = wr
                   ) -> tuple[str | None, list | None]:
            to = target(wr.account, wr.model or w.model)    # none: it works on into its limit
            return (WORKER_STAGE_LINE.format(acct=wr.account, name=w.name, sid=w.session[:8],
                                             target=to.id), []) if to else (None, None)
        check(WORKER_MARK + w.session, by_id[wr.account], worker,
              WORKER_STAGE_OVER.format(acct=wr.account, name=w.name),
              WORKER_STAGE_LIFTS.replace("{acct}", wr.account).replace("{name}", w.name))
    if not news:
        return []
    said: list[str] = []

    def change(old: SessionRecord | None) -> SessionRecord | None:
        if old is None:
            return None
        warned = dict(old.warned)
        for key, (mark, text) in news.items():
            if warned.get(key) != rec.warned.get(key):
                continue                         # said meanwhile, by a hook or `watch`
            if mark is None:
                warned.pop(key, None)
            else:
                warned[key] = mark
            said.extend([text] if text else [])
        return replace(old, warned=warned)
    store.update_session(rec.id, change)
    return said


CHECKPOINT_ASK = ("fairshare: your main session asks for a checkpoint now: finish your current "
                  'step and run fairshare checkpoint "<what is done, what is next>".')


def _ask_checkpoint(session_id: str) -> bool:
    """Whether a worker's pending checkpoint request is to be passed on now: once per request,
    marked in the same locked step."""
    got = []

    def change(old: SessionRecord | None) -> SessionRecord | None:
        if (old is None or old.role != ROLE_WORKER or old.checkpoint_requested is None
                or old.request_said == old.checkpoint_requested):
            return None
        got.append(True)
        return replace(old, request_said=old.checkpoint_requested)
    store.update_session(session_id, change)
    return bool(got)


def _tell_parent(session_id: str, accounts: list[Account]) -> str | None:
    """For a worker whose main session continued under a new id (`store.link_session`
    re-parents it) since it was last told: the line that says so, once, marked in the same
    locked step. The new id's name (the provider's list, by which its messages are addressed)
    when listed; the id alone otherwise."""
    got: list[SessionRecord] = []

    def change(old: SessionRecord | None) -> SessionRecord | None:
        if (old is None or old.role != ROLE_WORKER or not old.parent or not old.parent_said
                or old.parent == old.parent_said):
            return None
        got.append(old)
        return replace(old, parent_said=old.parent)
    store.update_session(session_id, change)
    if not got:
        return None
    new, was = got[0].parent, got[0].parent_said
    name = None
    try:
        main = store.session(new)
        acct = next((a for a in accounts if main and a.id == main.account), None)
        if acct:
            name = next((x.name for x in providers.get(acct.provider).list_sessions(acct) or []
                         if x.id == new), None)
    except Exception:       # the notice is said, with the id alone
        name = None
    return (f"fairshare: your main session is now {new}" + (f" ({name})" if name else "")
            + f": it continued {was}. Reach it there.")


def _speak(name: str, raw: object) -> str | None:
    """`hook post-tool` and `hook prompt`: what to put in the session's context, as the
    provider's hook answer, or None. Silent inside a subagent. A worker hears only its main
    session: that session's new id (once, after a continuation under one) and a checkpoint it
    asked for; never anything about usage. A main session hears only the handoff stage
    (`_stage_lines`). Reads only local files, except that the prompt hook looks pending workers
    up by name and a worker's notice of a new main session looks that session's name up."""
    accounts, tuning, _ = _load()
    if (acct := _session_account(accounts)) is None or acct.plan is None:
        return None
    prov = providers.get(acct.provider)
    if (seen := prov.hook_session(name, raw)) is None:
        return None
    now = _now()
    _continuation(seen, acct, now)
    rec = store.session(seen.id)
    if name == PROMPT_HOOK and (rec is None or rec.role is None):
        if _join_pending(store.workers(), accounts, now):
            rec = store.session(seen.id)
    rec = rec or store.note_session(seen, acct.id, now)
    if rec is None:
        return None
    if rec.role == ROLE_WORKER:
        said = [x for x in (_tell_parent(rec.id, accounts),
                            _ask_checkpoint(rec.id) and CHECKPOINT_ASK) if x]
    else:
        if name == PROMPT_HOOK:
            _measure_still(store.workers(rec.id), now)
        said = _stage_lines(rec, acct, accounts, tuning, now)
    return prov.hook_output(name, "\n".join(said)) if said else None


def _turn_end(name: str, raw: object) -> None:
    """`hook stop`: the session ended its turn. On a worker's record, stamp the time and the
    background tasks it left running, for its main session's `watch`. Says nothing; a main
    session's turn end costs a read of its record (and a listing only while a worker waits to be
    joined, as in the prompt hook)."""
    accounts, _, _ = _load()
    if (acct := _session_account(accounts)) is None:
        return
    prov = providers.get(acct.provider)
    if (seen := prov.hook_session(name, raw)) is None:
        return
    now = _now()
    _continuation(seen, acct, now)
    rec = store.session(seen.id)
    if (rec is None or rec.role is None) and _join_pending(store.workers(), accounts, now):
        rec = store.session(seen.id)
    if rec and rec.role == ROLE_WORKER:
        store.update_session(seen.id, lambda old: old and replace(
            old, stopped=[now, prov.hook_background(raw)]))


def _session_end(name: str, raw: object) -> None:
    """`hook end`: the session ended; stamp its record so it leaves `status` and the spread at
    once (`_live`). No record: none is made. Says nothing; one local write, no listing (the
    provider bounds the hook's time)."""
    accounts, _, _ = _load()
    if (acct := _session_account(accounts)) is None:
        return
    if (seen := providers.get(acct.provider).hook_session(name, raw)) is None:
        return
    now = _now()
    store.update_session(seen.id, lambda old: old and replace(old, ended=now))


STOP_FAILURE, POST_TOOL_HOOK, PROMPT_HOOK = "stop-failure", "post-tool", "prompt"
STOP_HOOK, END_HOOK = "stop", "end"
HOOKS = {STOP_FAILURE: _stop_failure,   # fairshare's hook name -> handler(name, input): what to
         POST_TOOL_HOOK: _speak,        # print, or None
         PROMPT_HOOK: _speak,
         STOP_HOOK: _turn_end,
         END_HOOK: _session_end}


def _say(text: str) -> None:
    print(f"fairshare: {text}", file=sys.stderr)


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


def _choose(prompt: str, valid: set[str]) -> str | None:
    """One of `valid`, asked until given: there is no default. None at end of input."""
    while True:
        try:
            answer = input(prompt).strip().lower()
        except EOFError:
            print(file=sys.stderr)
            return None
        if answer in valid:
            return answer


def _offer_trust(start: Account, explicit: bool) -> bool:
    """On a terminal, before the start check: offer to trust this folder for the accounts that
    lack it, as the provider's own dialog would. False when the user says no (exit 1, nothing
    written). Never in HOME (the provider keeps trust there per session), never without a
    terminal (the provider then asks for itself). `run -a` asks about its account only; a plain
    launch asks about every account, unless the starting one is trusted and an earlier "only"
    answer for this folder stands."""
    if not _interactive():
        return True
    here = Path(os.getcwd())
    accounts, _, hub = _load()
    pool = [start] if explicit else [a for a in accounts if a.plan is not None]
    lacking = [a for a in pool if providers.get(a.provider).trusts(a.config_dir, here) is not True]
    if not lacking:
        return True
    tool = providers.get(start.provider).tool
    if here == Path.home().resolve():
        _say(f"In HOME, fairshare does not ask; {tool}'s own per-session question applies")
        return True
    starts = start.id in {a.id for a in lacking}
    if not explicit and not starts and store.trust_only(here):
        return True
    _say(f"{tool} will be able to read, edit and execute files in {here}.")
    if explicit:
        options = {"y": [start]}
        print(f"  [y] trust it for {start.id}\n  [n] no, exit", file=sys.stderr)
    else:
        options = {"a": lacking, "o": [start] if starts else []}
        print(f"  [a] trust it for all accounts lacking it ({', '.join(a.id for a in lacking)})\n"
              + (f"  [o] only {start.id}\n  [n] no, exit" if starts
                 else "  [o] only the accounts that already trust it"), file=sys.stderr)
    keys = [*options, *(["n"] if starts else [])]
    answer = _choose(f"Trust {here}? [{'/'.join(keys)}] ", set(keys))
    if answer in (None, "n"):
        if not starts:
            return True                  # nothing to trust for the account starting: it starts
        _say(f"{start.id} not started; nothing written")
        return False
    if answer == "o" and not explicit:
        store.remember_trust_only(here)
    for a in options[answer]:
        try:
            key = providers.get(a.provider).trust(a.config_dir, here,
                                                  hub_mod.backup_dir(hub, f"trust-{a.id}"))
            _say(f"{a.id} now trusts {key}")
        except (OSError, UnicodeDecodeError, ValueError) as e:
            _say(f"{a.id}: trust not written ({e}); {tool} will ask for itself")
    return True


def _args_for(args, acct: Account) -> list[str]:
    """A session's arguments: a list, or built once its account is known (a function of it)."""
    return args(acct) if callable(args) else args


def _launch(v: Verdict, args, explicit: bool = False, continues: str | None = None) -> int:
    """Check the hub is there, offer folder trust, run the start check on the account's hub
    folder, then start the provider as a child, in its clean environment (with the account's
    browser and LAUNCHER_ENV naming this process), and return its exit code. `args`: a list, or
    a function of the account that builds them now. `continues`: the id of the session this
    start resumes or hands off from, passed as CONTINUES_ENV (with this process's id) so a new
    id links to it; any inherited value is dropped otherwise; a resume on an account whose
    limit stopped that session is refused until the limit lifts (`_held`), whatever chose it.
    A request (SIGUSR1, `_pickup_request`) stops the child and acts on its session
    (`_continue`), with this process still the parent, so a later limit picks up again."""
    prov, acct = providers.get(v.account.provider), v.account
    hub = acct.config_dir.parent.parent
    rec = continues and store.session(continues)
    if until := _held(rec, acct.id, now := _now()):
        _say(f"{acct.id}'s limit stopped this session and lifts at {_clock(until, now)}; not "
             f"resuming it there before then. To resume it later: {_resume_line(rec)}")
        return 75
    if not hub_mod.present(hub, acct.id):
        _say(_no_hub(hub))
        return 1
    print(f"fairshare -> {acct.id} ({v.reason})", file=sys.stderr)
    if not _offer_trust(acct, explicit):
        return 1
    try:
        for note in hub_mod.check(hub, acct.id, prov):
            _say(note)
    except OSError as e:
        _say(f"cannot prepare {acct.id}'s folder in the hub ({e}); not started")
        return 1
    cmd, env = prov.launch(acct)
    env = {**{k: x for k, x in env.items() if k != CONTINUES_ENV}, **_browser_env(hub, acct),
           LAUNCHER_ENV: str(os.getpid())}
    if continues:
        env[CONTINUES_ENV] = f"{os.getpid()}:{continues}"
    if dropped := prov.dropped_login_vars():
        _say(f"ignoring {', '.join(dropped)} from the environment; the account's own login is used")
    if passed := prov.passed_session_vars():
        _say(f"passing {', '.join(passed)} through from the surrounding session")
    asked: list[tuple[SessionRecord, Survey | None, Request]] = []

    def requested(child: int) -> bool:
        if got := _pickup_request(child):
            asked.append(got)
        return bool(got)
    code = session.run_child(cmd + _args_for(args, acct), env, requested)
    if code != session.PICKUP:
        return code
    return _continue(*asked[-1])


COUNTDOWN_S = 10       # seconds the launcher shows before an automatic pickup starts


def _verdict(s: Survey, acct_id: str) -> Verdict | None:
    """The account's verdict in the survey (the twin ranked for its login's), or None."""
    rep = next((r for a, r in s.twins if a.id == acct_id), acct_id)
    return next((v for v in s.verdicts if v.account.id == rep), None)


def _can_work(s: Survey, acct_id: str) -> bool:
    """Whether the account (or the twin ranked for its login) can take work in the survey."""
    v = _verdict(s, acct_id)
    return v is not None and v.eligible


def _survey_limit(s: Survey, acct_id: str) -> tuple[str, float] | None:
    """`_limit` for the account in the survey."""
    v = _verdict(s, acct_id)
    return v and _limit(v.account, s.snaps.get(v.account.id), s.tuning, s.now)


def _held(rec: SessionRecord | None, acct_id: str, now: float) -> float | None:
    """When the limit that stopped `rec` on the account lifts, while it has not yet: no resume
    there before then. None otherwise, and when a full reset lifted it early: the account's
    numbers show no window that resets then and is full, by the marks the limit was written
    with (`_full`)."""
    until = rec.limits.get(acct_id) if rec else None
    if until is None or until <= now:
        return None
    accounts, tuning, _ = _load()
    acct, snap = next((a for a in accounts if a.id == acct_id), None), store.load(acct_id)
    return until if acct is None or snap is None or any(
        abs(at - until) <= store.SAME_WINDOW_S for _, at in _full(acct, snap, tuning, now)
    ) else None


def _hold(session_id: str, acct_id: str, until: float, now: float) -> None:
    """Write the limit that stopped the session on its record (`limits`); lifted ones go."""
    store.update_session(session_id, lambda old: old and replace(old, limits={
        **{k: x for k, x in old.limits.items() if x > now}, acct_id: until}))


def _pickup_request(child: int) -> tuple[SessionRecord, Survey | None, Request] | None:
    """Called in the launcher's wait on SIGUSR1. The request for this launcher, when it is for
    its own child's session and stands: a manual one (`fairshare pickup`, `handoff`, a switch)
    as it is; an automatic one only when the session is marked stranded and a fresh survey
    (probes included) confirms its account cannot take work. That limit is then written on the
    record (`_hold`). By default the session is left for the provider's own resume at the reset
    (`_waits`): the wait is written as `waiting_until`, said once per limit (`_wait_text`), and
    the child runs on. A move (opted in with `resume_wait_minutes`) when the same limit stopped
    the session before and has not lifted: a STOP request, so the launcher ends with the resume
    line instead of trying again. Otherwise None: back to waiting, nothing printed."""
    try:
        got = store.take_request(os.getpid())
        if got is None or (got.pid is not None and got.pid != child):
            return None
        rec = store.session(got.session)
        if rec is None or got.manual:
            return (rec, None, _kept_name(got, rec)) if rec else None
        if rec.stranded_at is None:
            return None
        s = _survey()
        if _can_work(s, rec.account):
            return None
        lim, before = _survey_limit(s, rec.account), _held(rec, rec.account, s.now)
        if lim:
            _hold(rec.id, rec.account, lim[1], s.now)
        if (until := _waits(s, rec, got, lim)) is not None:
            store.update_session(rec.id, lambda old: old and replace(old, waiting_until=until))
            if before is None or abs(before - until) > store.SAME_WINDOW_S:
                _say(_wait_text(s, rec.account, lim))
            return None
        return rec, s, replace(got, kind=STOP) if before is not None else _kept_name(got, rec)
    except (Exception, SystemExit):
        return None


def _waits(s: Survey, rec: SessionRecord, req: Request, lim: tuple[str, float] | None
           ) -> float | None:
    """The reset to leave a stopped session waiting for, or None to move it. Waiting is the
    default whenever the provider resumes such a session by itself and the reset is known: it
    keeps its whole context, and costs no re-read only when the reset comes within the cache's
    life (an hour, for one provider); past that a resume reads it again, as a move would.
    `resume_wait_minutes` N opts in to a move when the reset is more than N minutes away
    (0: always), and only to an account that can take work with the session's model; with none,
    it waits."""
    v = _verdict(s, rec.account)
    if v is None or lim is None or not providers.get(v.account.provider).resumes_at_reset:
        return None
    wait = s.tuning.resume_wait_minutes
    if wait is None or lim[1] - s.now <= wait * 60 or not _having_model(
            s, _carry(rec, req)[0], rec.cwd or os.getcwd()):
        return lim[1]
    return None


def _wait_text(s: Survey, acct_id: str, lim: tuple[str, float]) -> str:
    """The launcher's one line when it leaves a stopped session for the provider's own resume:
    which limit, when, and where a pickup would move it now (`_targets`; or the soonest
    account)."""
    v = _verdict(s, acct_id)
    tool = providers.get(v.account.provider).tool
    best = next((x for x in _targets(s, acct_id, None)), None)
    soon = min((x for x in s.verdicts if x is not v), key=lambda x: (x.usable_in, x.account.id),
               default=None)
    where = (f"! fairshare pickup moves it to {best.id} now" if best
             else "no account can take work now"
             + (f" (the soonest: {soon.account.id}, {_usable(soon, s.now)})" if soon else ""))
    return (f"{acct_id} is out ({lim[0]} limit) · {tool} resumes this session at "
            f"{_clock(lim[1], s.now)} · {where}")


def _limit_text(s: Survey, acct_id: str) -> str:
    """Which window stopped the account and when it resets, for the countdown line."""
    v = _verdict(s, acct_id)
    if v is None:
        return next((why for a, why in s.out if a.id == acct_id), "no usage known")
    if lim := _survey_limit(s, acct_id):
        return f"{lim[0]} resets {_clock(lim[1], s.now)}"
    return _usable(v, s.now)


def _read_key(text, seconds: int, keys: bytes) -> bytes | None:
    """On the terminal: `text(seconds left)` on one line, counting down, until Enter (b"\\n"),
    one of `keys` (that key, lower case) or the time is up (None). Keys are read one by one
    (cbreak mode, what was typed before is dropped) and the terminal is always restored."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        termios.tcflush(fd, termios.TCIFLUSH)
        for left in range(seconds, 0, -1):
            print(f"\r{text(left)}", end="", file=sys.stderr, flush=True)
            end = time.monotonic() + 1
            while (wait := end - time.monotonic()) > 0:
                if select.select([fd], [], [], wait)[0]:
                    key = os.read(fd, 1)
                    if key in (b"\r", b"\n"):
                        return b"\n"
                    if key.lower() in [bytes([k]) for k in keys]:
                        return key.lower()
        return None
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        print(file=sys.stderr)


def _countdown(text, seconds: int = COUNTDOWN_S) -> bool:
    """`_read_key` for a pickup: False when the user types `c`; True on Enter or when the time
    is up."""
    return _read_key(text, seconds, b"c") != b"c"


PICKUP_LEAD = "This session continues session "


def _pickup_prompt(rec: SessionRecord, now: float, handed: bool = False) -> str:
    """The first prompt of the session that continues `rec`. Provider-neutral. `first` is the
    one place a step that comes before the rest goes. `handed`: `rec` handed over with nothing
    to stop it (no launcher), so it may still run."""
    if handed:
        why = f"which handed over at {_clock(now, now)} and may still be running"
    elif rec.stranded_at is not None:
        why = (f"which stopped at {_clock(rec.stranded_at, now)} because account {rec.account} "
               "hit its usage limit")
    else:
        why = f"which was stopped at {_clock(now, now)} on account {rec.account} to hand off"
    note = store.checkpoint_path(rec.id)
    first = [f"Read its checkpoint note {note} first; it is the session's own account of where "
             "it stood."] if note and note.is_file() else []
    return " ".join([
        f"{PICKUP_LEAD}{rec.id}, {why}. Its folder: {rec.cwd}.", *first,
        f"Run `fairshare transcript {rec.id} --tail 40` to see where it "
        f"{'left off' if handed else 'stopped'}; read the full "
        f"transcript at {rec.transcript} only if something is unclear. Then continue the work. "
        "First say in one line what you are picking up."])


MOVED_PROMPT = ("fairshare moved this session from account {old} to account {new} because "
                "{why}. Continue where you left off.")
RESTARTED_PROMPT = ("fairshare restarted this session on account {new} because {why}; it is still "
                    "the best account. Continue where you left off.")


def _moved_prompt(rec: SessionRecord, new: str) -> str:
    """The first prompt of a session resumed on another account, or on the same one when that
    is still the best. Provider-neutral."""
    why = (f"{rec.account} hit its usage limit" if rec.stranded_at is not None
           else "a move was asked for")
    text = RESTARTED_PROMPT if new == rec.account else MOVED_PROMPT
    return text.format(old=rec.account, new=new, why=why)


def _resumed(rec: SessionRecord, name: str | None = None):
    """The arguments that resume `rec` on the chosen account, with the moved prompt (`_start`
    passes `continues` with them), named `name` when given. Building them, just before the
    start, clears its stranded mark and wait; the account stays: the first capture writes it
    under the same id, and a new id (another account) is linked to this one (`_continuation`)."""
    def build(acct: Account) -> list[str]:
        prompt = _moved_prompt(rec, acct.id)
        store.update_session(rec.id, lambda old: old and replace(
            old, stranded_at=None, waiting_until=None))
        prov = providers.get(acct.provider)
        return [*(prov.name_args(name) if name else ()), *prov.resume_args(rec.id), prompt]
    return build


def _worker_of(session_id: str) -> Worker | None:
    return next((w for w in store.workers() if w.session == session_id), None)


def _carry(rec: SessionRecord | None, req: Request) -> tuple[str | None, str | None]:
    """The model and effort a session started in place of `rec` keeps: the latest a usage hook
    recorded, else (a worker no usage hook saw) what its main session chose for it, else none
    (the account's default). The request's flags override each."""
    model = effort = None
    if rec and rec.model:
        model, effort = rec.model, rec.effort
    elif rec and (w := _worker_of(rec.id)):
        model, effort = w.model, w.effort
    return req.model or model, req.effort or effort


def _with_model(args, model: str | None, effort: str | None):
    """`args` after the provider's arguments for `model` and `effort` (a function of the
    account, as `_launch` takes it); `args` itself when there are none."""
    if not model and not effort:
        return args
    return lambda acct: [*providers.get(acct.provider).model_args(model, effort),
                         *_args_for(args, acct)]


def _model_back(acct: Account, snap: Snapshot | None, model: str, t: Tuning,
                now: float) -> float | None:
    """When the account's own week for `model` resets, if it is spent and not yet reset (stage
    4's model weeks, as `_spent_models` reads them); None when it is not spent."""
    prov = providers.get(acct.provider)
    return max((w.resets_at for k, w in (snap.windows if snap else {}).items()
                if (wm := window_model(k)) and prov.uses_week(model, wm)
                and w.used_pct >= t.long_exhausted_pct and w.resets_at > now), default=None)


def _lacks_model(acct: Account, snap: Snapshot | None, model: str, t: Tuning,
                 now: float) -> bool:
    """Whether the account's own week for `model` is spent (`_model_back`)."""
    return _model_back(acct, snap, model, t, now) is not None


def _having_model(s: Survey, model: str | None, folder: str | Path | None = None
                  ) -> list[Verdict]:
    """The eligible verdicts, less those whose account has `model`'s week spent. With no `model`,
    the model a session started in `folder` would run on without one (the provider's
    `default_model`; it is never passed on), and softly: when no eligible account has its week,
    all of them."""
    eligible = [v for v in s.verdicts if v.eligible]
    if model:
        return [v for v in eligible
                if not _lacks_model(v.account, s.snaps.get(v.account.id), model, s.tuning, s.now)]
    if folder is None or not eligible:
        return eligible
    shared = hub_mod.shared_dir(_load()[2])
    defaults = {p: providers.get(p).default_model(Path(folder), shared)
                for p in {v.account.provider for v in eligible}}
    return [v for v in eligible if not (
        (m := defaults[v.account.provider])
        and _lacks_model(v.account, s.snaps.get(v.account.id), m, s.tuning, s.now))] or eligible


def _no_model_line(model: str) -> str:
    return f"no account that can take work has {model} left this week"


def _start(rec: SessionRecord, req: Request, args, continues: str | None = None) -> int:
    """Start a session in place of `rec`, in the current folder, with `args` (a list or a
    function of the account), keeping its model and effort (`_carry`): on the request's account
    (`-a`, or the target a handoff or pickup chose: no ranking, the trust check kept) or on the
    best one. `continues` as `_launch` takes it."""
    model, effort = _carry(rec, req)
    if req.account:
        return _run_account(req.account, args, model, effort, continues)
    return _route(args, model=model, effort=effort, continues=continues)


def _to_folder(rec: SessionRecord) -> None:
    if rec.cwd and os.path.isdir(rec.cwd):
        os.chdir(rec.cwd)


def _resume_line(rec: SessionRecord) -> str:
    """How to resume `rec` later, on its own account (the countdown's cancel, a switch)."""
    prov = next((providers.get(a.provider) for a in _load()[0] if a.id == rec.account),
                _provider())
    return f"fairshare run -a {rec.account} -- {shlex.join(prov.resume_args(rec.id))}"


def _continue(rec: SessionRecord, s: Survey | None, req: Request) -> int:
    """After the launcher stopped its child, in the session's folder, by the request's kind:
    - a switch: one line to resume the old session, then a fresh session;
    - a handoff: a fresh session with the pickup prompt, which reads the checkpoint first and
      is linked to this one in its place (`continues`, as a resume under a new id is); for
      HANDOFF_NOTE the launcher has the stopped session write that note first, and anything
      wrong there is a pickup instead (one line why). One with no account waits for one first
      (`_handoff_waits`), and starts fresh even with no note: the transcript is there to read;
    - a pickup: for an automatic one on a terminal, a countdown (cancel says how to resume
      later); then the same session resumed on the best account (`_resumed`).
    - a STOP: one line saying the same limit stopped it again, and how to resume it later.
    First one line says what is happening (`_notice`), so the terminal is never blank."""
    if req.kind == STOP:
        _say(f"{rec.account} stopped this session again before its limit lifted "
             f"({_limit_text(s, rec.account)}); not trying again. To resume it later: "
             f"{_resume_line(rec)}")
        return 75
    _notice(rec, req)
    if req.kind == SWITCH:
        _say(f"to resume the old session: {_resume_line(rec)}")
        _to_folder(rec)
        return _start(rec, req, [])
    if req.kind == HANDOFF or (req.kind == HANDOFF_NOTE
                               and (_write_note(rec, req) or not req.account)):
        _to_folder(rec)
        prompt = _pickup_prompt(rec, _now())
        if not req.account and (req := _handoff_waits(rec, req)) is None:
            return 130
        return _start(rec, req, lambda acct: [
            *(providers.get(acct.provider).name_args(req.name) if req.name else ()), prompt],
            continues=rec.id)
    if s is not None and _interactive():
        best = next((v.account.id for v in s.verdicts if v.eligible), None)
        where = f"on {best}" if best else "(no account can take work now)"
        if not _countdown(lambda left: f"{rec.account} hit its limit ({_limit_text(s, rec.account)}"
                          f"). Continuing {where} in {left} s · Enter = now · c = cancel"):
            _say(f"not continued; to resume it later: {_resume_line(rec)}")
            return 0
    _to_folder(rec)
    return _start(rec, req, _resumed(rec, name=req.name), continues=rec.id)


def _handoff_waits(rec: SessionRecord, req: Request) -> Request | None:
    """A handoff that found no account to go to (decision 41), in its stages: stop the session's
    workers, wait for an account, continue them there. `req` with that account; None on Ctrl-C
    in any stage, after saying how to go on by hand."""
    parked: list[str] = []
    try:
        _park_workers(rec, parked)
        req = _wait_for_target(rec, req)
        _resume_parked(rec, parked, req.account)
        return req
    except KeyboardInterrupt:
        print(file=sys.stderr)
        _say(f"not handed off{_note_at(rec)}")
        _say(f"to resume the session itself later: {_resume_line(rec)}")
        for sid in parked:
            _say(f"to continue its stopped worker {sid[:8]}: fairshare pickup {sid}")
        return None


def _note_at(rec: SessionRecord) -> str:
    """Where the note of a handoff that waits is, when it has one, to end a clause with."""
    note = store.checkpoint_path(rec.id)
    return f" · the handoff note: {note}" if note and note.is_file() else ""


def _park_workers(rec: SessionRecord, parked: list[str]) -> None:
    """The stop stage: each worker of `rec` on its own account that the account lists running is
    stopped (`_stop`), so it spends nothing more there and the tool's own resume at the reset
    cannot run it as well. `parked` holds the ids stopped, each from before its stop, so that an
    interrupted one is named too. One that cannot be stopped is said and left as it is: its
    limit stops it and the tool resumes it at the reset."""
    mine = [w for w in _watched(rec.id)
            if w.session and (r := store.session(w.session)) and r.account == rec.account]
    acct, live = _own_listing(rec) if mine else (None, None)
    for w in mine:
        if acct is None or live is None:
            _say(f"worker {w.name} not stopped: {rec.account}'s list of running sessions cannot "
                 "be had")
        elif (x := _running_as(w.session, live)) is not None:
            parked.append(w.session)
            if isinstance(_stop(store.session(w.session), Request(w.session, True), acct, x), int):
                parked.remove(w.session)


def _wait_for_target(rec: SessionRecord, req: Request) -> Request:
    """The wait stage: survey until an account can take the work (`_targets`, its own included,
    as the handoff judges it), sleeping until the soonest one may (`_next_lift`; with none known,
    `refresh_minutes`) or a planned full reset is used, with or without a terminal, saying each
    new time once. `req` with that account."""
    model, said = _carry(rec, req)[0], None
    while not (found := _targets(s := _survey(), None, model, rec.cwd)):
        at = _next_lift(s, model)
        when = (f"the first account resets at {_clock(at, s.now)}" if at else
                f"no reset is known; checking again every {s.tuning.refresh_minutes:g} min")
        if due := [v.account.id for v in s.verdicts
                   if reset_due(v.account, s.snaps.get(v.account.id), s.now, s.tuning)]:
            when += f", or once the full reset planned on {' or '.join(due)} is used"
        if when != said:
            _say(f"no account can take the work now; waiting: {when}{_note_at(rec)} · Ctrl-C "
                 "stops waiting")
            said = when
        _wait_until(at + LIFT_SLACK_S if at else s.now + s.tuning.refresh_minutes * 60)
    return replace(req, account=found[0].id)


LIFT_SLACK_S = 60.0    # seconds past a window's reset before the wait surveys again (a usage
                       # probe's reset minute is approximate)


def _next_lift(s: Survey, model: str | None) -> float | None:
    """When the first ranked account may take work with `model`, after `s.now`: for each, when
    the last thing that holds it back lifts (`Verdict.usable_in`, `model`'s spent week, the
    window that leaves it too little room); None when none is known."""
    def lifts(v: Verdict) -> float:
        acct, snap = v.account, s.snaps.get(v.account.id)
        return max(filter(None, (
            s.now + v.usable_in * HOUR,
            _model_back(acct, snap, model, s.tuning, s.now) if model else None,
            None if can_take(acct, snap, s.now) else room(acct, snap, s.now)[1])))
    return min((t for v in s.verdicts if (t := lifts(v)) > s.now), default=None)


def _resume_parked(rec: SessionRecord, parked: list[str], target: str) -> None:
    """The resume stage: each worker `_park_workers` stopped is continued on `target` through
    the pickup path (`_pickup_background`: resumed in place on its own account, else a fresh
    session reading its checkpoint note), and leaves `parked`. One that runs again meanwhile (the
    user picked it up) is left as it is."""
    live = _own_listing(rec)[1] if parked else None
    for sid in list(parked):
        if live is not None and _running_as(sid, live):
            _say(f"worker {sid[:8]} runs again on {rec.account}; left there")
        elif (wr := store.session(sid)) is not None:
            _pickup_background(wr, Request(sid, True, account=target))
        parked.remove(sid)


VERBS = {PICKUP: "picking up", HANDOFF: "handing off", HANDOFF_NOTE: "handing off",
         SWITCH: "switching from"}


def _notice(rec: SessionRecord, req: Request) -> None:
    """The launcher's first line after it stopped its child for `req`: the verb, the session's
    first 8 characters, and the model's display name and effort it keeps, when known. Ends in
    `…`, except for a note to write, whose phases follow on their own line."""
    model, effort = _carry(rec, req)
    name = rec.model_name if model and model == rec.model and rec.model_name else model
    what = " · ".join(x for x in (name, effort if effort != EFFORT_NONE else None) if x)
    print(f"fairshare · {VERBS.get(req.kind, req.kind)} {rec.id[:8]}"
          f"{f' ({what})' if what else ''}{'' if req.kind == HANDOFF_NOTE else '…'}",
          file=sys.stderr, flush=True)


def _browser_env(hub: Path, acct: Account) -> dict[str, str]:
    """BROWSER for the account's sign-in and sessions: its launcher, rewritten when missing."""
    try:
        return browser.env(hub, acct.id, acct.browser)
    except OSError as e:
        _say(f"cannot write {acct.id}'s browser launcher ({e}); links open in the default browser")
        return {}


def _wait_until(t: float) -> None:
    """Sleep until `t`, or until a planned full reset is used or dropped (decision 42): it can
    free its account any time. Only a probe shows it used, so while one is planned its account's
    usage is asked for every `refresh_minutes`."""
    planned, asked = set(), _now()
    while (left := t - _now()) > 0:
        _sleep(min(left, 60.0))      # short naps: a sleeping laptop must not oversleep the target
        plans = set(store.active_full_resets(now := _now()))
        if planned - plans:
            return
        planned = plans
        if plans:
            accounts, tuning, _ = _load()
            if now - asked >= tuning.refresh_minutes * 60:
                asked = now
                for a in accounts:
                    if a.id in plans:
                        _record_usage(a, providers.get(a.provider).read_usage(a, now), now)


def _run_account(account_id: str, args, model: str | None = None,
                 effort: str | None = None, continues: str | None = None) -> int:
    """The user's explicit choice: no ranking, no refusal, no model filter. Only an account that
    is not signed in with a subscription is stopped; a signed-out one is offered a sign-in on a
    terminal. `args` as `_launch` takes them, after the arguments for `model` and `effort`;
    `continues` as `_launch` takes it."""
    accounts, tuning, hub = _load()
    acct = next((x for x in accounts if x.id == account_id), None)
    if acct is None:
        _say(f"no account '{account_id}' (configured: {', '.join(x.id for x in accounts)})")
        return 2
    if acct.plan is None:
        _say(f"{acct.id}: {acct.plan_error}")
        return 1
    _require_hub(hub)
    prov = providers.get(acct.provider)
    ((st, use),) = _check([acct], _now())
    if st is None:
        if why := _unconfirmed(acct):
            _say(f"{acct.id}: {why}")
            return 1
        _say(f"sign-in check failed for {acct.id}; {FALLBACK}")
    else:
        store.record_subscription(acct.id, st.logged_in and st.usable, _now())
        if not st.logged_in:
            asked = _interactive() and _ask_yes(f"{acct.id} is signed out. Sign in now?")
            if not asked:
                _say(f"{acct.id} is not signed in; `fairshare join {acct.id}` signs it in again")
                return 1
            if (st := _resign(acct, accounts, hub)) is None:
                return 1
            use = prov.read_usage(acct, _now())           # the first answer was signed out
        if not st.usable:
            _say(f"{acct.id} is not a subscription login")
            return 1
        if st.plan and st.plan != acct.plan.name:
            acct = _with_detected_plan(acct, st.plan)
        if line := _expiry_lines({acct.id: st.expires_at} if st.expires_at else {},
                                 _now()).get(acct.id):
            _say(line)
    now = _now()
    why = _record_usage(acct, use, now)
    snaps = {acct.id: s} if (s := store.load(acct.id)) else {}
    if why:
        _say(_probe_line(acct.id, why, snaps.get(acct.id), now))
    v = rank([acct], snaps, now, tuning)[0]
    if not v.eligible:
        _say(f"warning: {acct.id} is near a limit: {v.reason}; {_usable(v, now)}")
    for line in _spent_models(acct.id, snaps.get(acct.id), tuning, now):
        _say(line)
    return _launch(v, _with_model(args, model, effort), explicit=True, continues=continues)


def _no_tool(then: str = "try again") -> bool:
    """Whether the provider's command is missing from PATH (said, ending with `then`): checked
    first by every command that starts a session or signs one in, before any sign-in check,
    probe or folder, so the cause is the one line shown."""
    prov = _provider()
    if prov.find_binary() is not None:
        return False
    _say(f"no {prov.tool} command found on PATH; install it, then {then}")
    return True


def cmd_run(a) -> int:
    if _no_tool():
        return 1
    if a.args[:1] and a.args[0] in _provider().subcommands:
        return _pass_through(a.account, a.args)
    if a.account:
        return _run_account(a.account, a.args)
    return _route(a.args)


def _pass_through(account_id: str | None, args: list[str]) -> int:
    """`run -a ID <subcommand> ...`: the provider's own subcommand (`Provider.subcommands`), run
    on that account's hub folder as a per-account alias ran it before the hub. No launcher: no
    sign-in check, ranking, warning or session record; the arguments, stdout and the exit status
    are the provider's. Without an account it refuses: a subcommand is about one account's folder,
    and the best account's answer would look right and be about an arbitrary one."""
    prov = _provider()
    if account_id is None:
        _say(f"`{prov.command} {args[0]}` is about one account's folder; name the account: "
             f"fairshare run -a ID {shlex.join(args)}")
        return 2
    accounts, _, hub = _load()
    acct = next((x for x in accounts if x.id == account_id), None)
    if acct is None:
        _say(f"no account '{account_id}' (configured: {', '.join(x.id for x in accounts)})")
        return 2
    _require_hub(hub)
    cmd, env = providers.get(acct.provider).launch(acct)
    return session.run_child([*cmd, *args], env)


def _route(args, model: str | None = None, effort: str | None = None,
           continues: str | None = None) -> int:
    """Start a session with `args` (as `_launch` takes them) on the best account (decision 11).
    `model`, `effort`: the session keeps them; an eligible account whose
    week for that model is spent is skipped, and when every eligible one is, a terminal asks
    whether to start the top one on its default model, and no terminal refuses. With no
    `model`, the same skip applies to the default model the session would start on, and when
    every eligible account has its week spent, the ranking stands (`_having_model`).
    `continues` as `_launch` takes it."""
    try:
        while True:
            s = _survey()
            if s.out:
                _say("skipped " + ", ".join(f"{x.id} ({why})" for x, why in s.out))
            if signed_out := [x.id for x, why in s.out if why == NOT_SIGNED_IN]:
                _say("; ".join(f"`fairshare join {i}`" for i in signed_out)
                     + " signs " + ("it" if len(signed_out) == 1 else "them") + " in again")
            if fallback := [v.account.id for v in s.verdicts if v.account.id in s.failed]:
                _say(f"sign-in check failed for {', '.join(fallback)}; {FALLBACK}")
            for line in [*_probe_lines(s).values(), *_expiry_lines(s.expires, s.now).values()]:
                _say(line)
            if note := _preference_note(s):
                _say(note)
            _nothing_to_rank(s)
            if any(v.eligible for v in s.verdicts):
                having = _having_model(s, model, os.getcwd())
                if having:
                    s = replace(s, verdicts=[v for v in s.verdicts
                                             if v in having or not v.eligible])
                elif not _interactive():
                    _say(f"{_no_model_line(model)}; name another with --model")
                    return 1
                elif (_say(_no_model_line(model)) or _choose(
                        f"[d] start on {_top(s.verdicts).account.id} with its default model, "
                        "[q] quit: ", {"d", "q"})) != "d":
                    _say("not started")
                    return 0
                else:
                    model = effort = None
            top = _top(s.verdicts)
            spent = _spent_models(top.account.id, s.snaps.get(top.account.id), s.tuning, s.now)
            if top.eligible:
                for line in spent:
                    _say(line)
                return _launch(top, _with_model(args, model, effort), continues=continues)
            _say("no account is eligible:")
            for v in s.verdicts:
                print(f"  {v.account.id:<12} {v.reason}; {_usable(v, s.now)} (in {_in(v.usable_in)})"
                      f"{_age(s, v.account.id)}", file=sys.stderr)
            if not _interactive():
                return 75
            soon = min(s.verdicts, key=lambda v: (v.usable_in, v.account.id))
            print(f"[w]ait for {soon.account.id} ({_usable(soon, s.now)}), "
                  f"[s]tart on {top.account.id} now, [q]uit [q]: ", end="", file=sys.stderr)
            try:
                choice = input().strip().lower()[:1]
            except EOFError:
                choice = "q"
            if choice == "s":
                _say(f"starting on {top.account.id}, which is near a limit")
                for line in spent:
                    _say(line)
                return _launch(top, _with_model(args, model, effort), continues=continues)
            if choice != "w":
                return 75
            _say(f"waiting for {soon.account.id}, {_usable(soon, s.now)} (Ctrl-C to quit)")
            _wait_until(s.now + soon.usable_in * HOUR + 1)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


def _find_session(text: str) -> SessionRecord | None:
    """The session record whose id is `text`, or the only one it starts, each taken at the end of
    its chain (`store.latest`: a session that went on under a new id is that one); None (said
    why, with the matches) otherwise."""
    recs = store.sessions()
    found = [r for r in recs if r.id == text] or [r for r in recs if r.id.startswith(text)]
    ends = dict.fromkeys(store.latest(r.id) for r in found)
    found = [r for i in ends if (r := store.session(i))]
    if len(found) == 1:
        return found[0]
    if not found:
        _say(f"no session recorded starts with {text!r}")
    else:
        _say(f"{text!r} matches {len(found)} sessions; give more of the id:")
        now = _now()
        for r in found:
            print(f"  {r.id}  {r.account:<12} {r.cwd}  (seen {_clock(r.seen, now)})",
                  file=sys.stderr)
    return None


def _unknown_account(account_id: str | None) -> bool:
    """Whether `-a` names no configured account (said, with the configured ids). Checked before
    a request goes to the launcher, which would otherwise stop the session for nothing."""
    if account_id is None:
        return False
    accounts = _load()[0]
    if any(x.id == account_id for x in accounts):
        return False
    _say(f"no account '{account_id}' (configured: {', '.join(x.id for x in accounts)})")
    return True


def _move_to(rec: SessionRecord, req: Request) -> Request | None:
    """`req` with the account a session moved on request goes to: its `-a`, else the target
    (`_targets`: the first account of the start ranking, not its own, that can take the work);
    None, said, when there is none (naming its model when only that is missing)."""
    if req.account:
        return req
    s, model = _survey(), _carry(rec, req)[0]
    if not (found := _targets(s, rec.account, model, rec.cwd)):
        soon = min(s.verdicts, key=lambda v: (v.usable_in, v.account.id), default=None)
        _say(f"{_no_model_line(model)}; name another with --model" if model
             and _targets(s, rec.account, None) else "no account can take the work now"
             + (f"; the soonest is {soon.account.id}, {_usable(soon, s.now)}"
                if soon and soon.usable_in > 0 else "") + "; nothing done")
        return None
    return replace(req, account=found[0].id)


def cmd_pickup(a) -> int:
    """Continue a session under its own id on the target (`_move_to`), or on `-a`, with its
    model and effort (`--model`, `--effort` override them). Inside a session with no SESSION:
    this one, which its launcher stops and resumes; without a launcher it refuses, as nothing can
    stop it. A SESSION (full id or unique prefix), or one picked from the list (`_pick`) from a
    terminal outside a session, resumes in the foreground in its folder; inside a session or
    with --bg, in the background. One its account still lists running is resumed only once it
    stops (`_stopped`). With no target it says so and does nothing, before any launcher is asked
    or session stopped."""
    prov = _provider()
    if _no_tool():
        return 1
    if _unknown_account(a.account):
        return 2
    here = prov.current_session()
    if a.session is None and here:
        if (rec := store.session(here)) is None:
            _say(f"no record of this session ({here}) yet; it appears once its status line ran")
            return 1
        if launcher := _launcher():
            req = _move_to(rec, Request(rec.id, True, prov.session_pid(), PICKUP, a.model,
                                        a.effort, a.account))
            if req is None:
                return 1
            _request(launcher, req)
            print(f"the launcher will stop this session and continue it on {req.account}")
            return 0
        _say("this session was not started by fairshare, so nothing can stop it to resume it "
             "under its own id; for a fresh session that reads your note: fairshare handoff "
             "\"<note>\"")
        return 1
    if isinstance(rec := _target(a.session), int):
        return rec
    req = Request(rec.id, True, None, PICKUP, a.model, a.effort, a.account)
    if here or a.bg or not _interactive():
        return _pickup_background(rec, req)
    if not _ready(rec) or (req := _move_to(rec, req)) is None:
        return 1
    if isinstance(req := _stopped(rec, req), int):
        return req
    os.chdir(rec.cwd)
    return _start(rec, req, _resumed(rec, name=req.name), continues=rec.id)


def _ready(rec: SessionRecord) -> bool:
    """Whether a session can start in place of `rec` in the foreground: its folder is there
    (said when not)."""
    if not (rec.cwd and os.path.isdir(rec.cwd)):
        _say(f"the session's folder {rec.cwd} is gone; nothing done")
        return False
    return True


STOP_WAIT = 5.0        # seconds a pickup waits for a session it stopped to leave the list


def _running_as(session_id: str, live: list[LiveSession]) -> LiveSession | None:
    """The session as a listing shows it running: listed, but not as a background session with
    no process (the provider still lists one whose process ended)."""
    return next((x for x in live if x.id == session_id
                 and not (x.kind == KIND_BACKGROUND and x.pid is None)), None)


def _own_listing(rec: SessionRecord) -> tuple[Account | None, list[LiveSession] | None]:
    """`rec`'s account and the sessions running as listed through it (a background session is
    listed only through its own account); None when the list cannot be had."""
    acct = next((x for x in _load()[0] if x.id == rec.account), None)
    return acct, providers.get(acct.provider).list_sessions(acct) if acct else None


def _own_worker(rec: SessionRecord) -> Worker | None:
    """The worker `rec` is, when the session this command runs in is that worker's main session
    (following continuations both ways: either may have gone on under a new id)."""
    here = _provider().current_session()
    w = _worker_of(rec.id)
    return w if w and here and store.latest(w.parent) == store.latest(here) else None


def _stopped(rec: SessionRecord, req: Request) -> Request | int:
    """Before a pickup outside the launcher: `req` when `rec` does not run (its account does not
    list it running), else what is done about it. A background session is stopped (the
    provider's stop, through its account): without asking when it is a worker of the session
    this runs in (fairshare started it, and its main session manages it), else from a terminal
    when the user says yes; when it has left the list within STOP_WAIT seconds, `req` carrying
    its listed name, which the resume keeps. One open in a terminal is never stopped. Anyone
    else with no terminal, or no list, stops nothing. Each refusal is said, naming the ways
    out, and is exit 1."""
    acct, live = _own_listing(rec)
    x = _running_as(rec.id, live) if live is not None else None
    if live is not None and x is None:
        return req
    sid = rec.id[:8]
    if x and x.kind == KIND_BACKGROUND and (w := _own_worker(rec)):
        if x.busy and rec.stranded_at is None:
            _say(f"stopping worker {w.name} ({sid}) in the middle of a turn: that turn is lost "
                 "(its conversation is kept)")
        return _stop(rec, req, acct, x)
    if x and x.kind == KIND_INTERACTIVE:
        _say(f"{sid} is open in a terminal; not picked up. Exit it there, then pick it up (it "
             "resumes in place)")
        return 1
    if x is None or x.kind != KIND_BACKGROUND or not _interactive():
        why = "may still be running (its account's list of running sessions cannot be had)" \
            if x is None else "is still running"
        _say(f"{sid} {why}; not picked up. If it is yours, stop it first (fairshare run -a "
             f"{rec.account} stop {rec.id}), then pick it up")
        return 1
    if x.busy:
        _say(f"{sid} is in the middle of a turn: stopping it loses that turn (its conversation "
             "is kept)")
    try:
        print(f"fairshare: {sid} is still running in the background. Stop it and continue it "
              "here? [Y/n] ", end="", file=sys.stderr, flush=True)
        yes = input().strip().lower() in ("", "y", "yes")
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        yes = False
    if not yes:
        _say("nothing done")
        return 1
    return _stop(rec, req, acct, x)


def _stop(rec: SessionRecord, req: Request, acct: Account, x: LiveSession) -> Request | int:
    """Stop the background session `rec` (listed as `x`) through its account and wait up to
    STOP_WAIT seconds for it to leave the list: `req` carrying its listed name; exit 1, said,
    when the stop fails or it stays."""
    sid = rec.id[:8]
    prov = providers.get(acct.provider)
    if not prov.stop_session(acct, x.handle or rec.id):
        _say(f"{prov.tool} did not stop {sid}; nothing done")
        return 1
    end = _now() + STOP_WAIT
    while (live := prov.list_sessions(acct)) is None or _running_as(rec.id, live):
        if _now() >= end:
            _say(f"{sid} is still listed running {STOP_WAIT:.0f} s after it was stopped; "
                 "nothing done")
            return 1
        _sleep(JOIN_POLL)
    _say(f"stopped {sid}")
    return replace(req, name=req.name or x.name)


# --- The session list: bare `pickup` from a terminal outside a session.

LIST_ROWS = 8          # the session list shows at most this many
PROMPT_SHOWN = 50      # characters of a session's last prompt it shows


def _target(text: str | None) -> SessionRecord | int:
    """The session a pickup acts on: the one `text` names (`_find_session`), or with no text the
    one picked from the list (`_pick`); the exit code when there is none."""
    if text is not None:
        return _find_session(text) or 2
    return _pick()


def _offered(recs: list[SessionRecord], here: Path) -> list[SessionRecord]:
    """The sessions the list offers, in its order, at most LIST_ROWS: main sessions only (a
    worker is managed by its main session), each at the end of its chain; those whose folder is
    `here` or inside it first, then each group stopped by their limit first, then the most
    recently seen."""
    ids = {r.id for r in recs}

    def inside(r: SessionRecord) -> bool:
        p = Path(r.cwd).resolve() if r.cwd else None
        return p is not None and (p == here or here in p.parents)
    ends = [r for r in recs if r.role != ROLE_WORKER and not (r.moved_to and r.moved_to in ids)]
    return sorted(ends, key=lambda r: (not inside(r), r.stranded_at is None, -r.seen, r.id)
                  )[:LIST_ROWS]


def _row_state(rec: SessionRecord, live: list[LiveSession] | None, now: float) -> str:
    """A list row's state: at its limit (with the reset when known) or waiting for its reset,
    then running (in the background, or in a terminal) or stopped. A running row says what
    picking it does."""
    parts = []
    if rec.waiting_until is not None and rec.waiting_until > now:
        parts.append(f"waiting for its reset at {_clock(rec.waiting_until, now)}")
    elif rec.stranded_at is not None:
        until = rec.limits.get(rec.account)
        parts.append("at its limit" + (f", resets {_clock(until, now)}"
                                       if until is not None and until > now else ""))
    x = _running_as(rec.id, live) if live is not None else None
    if live is None:
        parts.append("may be running (no list)")
    elif x and x.kind == KIND_INTERACTIVE:
        parts.append("open in a terminal")
    elif x:
        parts.append("running in the background, asks to stop it")
    elif not parts:
        parts.append("stopped")
    return " · ".join(parts)


def _quoted(text: str | None) -> str:
    """A last prompt on one line, at most PROMPT_SHOWN characters, quoted; "" for none."""
    if not text:
        return ""
    line = " ".join(text.split())
    return '"' + (line if len(line) <= PROMPT_SHOWN else line[:PROMPT_SHOWN - 1] + "…") + '"'


def _session_rows(recs: list[SessionRecord], live: dict[str, list | None],
                  prompts: dict[str, str | None], now: float) -> list[str]:
    """The list's lines, numbered from 1: id start, folder, account, state, when last seen and
    the last prompt, in aligned columns."""
    cells = [[str(n), r.id[:8], _about(r)[1] or "-", r.account,
              _row_state(r, live.get(r.account), now), f"seen {_clock(r.seen, now)}"]
             for n, r in enumerate(recs, 1)]
    widths = [max(len(c[i]) for c in cells) for i in range(len(cells[0]))] if cells else []
    return [("  " + "  ".join(c.rjust(widths[0]) if i == 0 else c.ljust(widths[i])
                              for i, c in enumerate(row)) + f"  {_quoted(prompts.get(r.id))}"
             ).rstrip() for row, r in zip(cells, recs)]


def _own_prompts() -> tuple[str, ...]:
    """The fixed leading text of every prompt fairshare itself sends a session (a resume's,
    a handoff's and a worker's first prompt, the handoff note's turn), which the list's last
    prompt skips: matched by the template's text up to its first value, never by a bare
    "fairshare"."""
    return tuple(t.split("{", 1)[0] for t in (MOVED_PROMPT, RESTARTED_PROMPT, PICKUP_LEAD,
                                              WORKER_LINE, HANDOFF_NOTE_ASK))


LIST_FOOTER = ("workers are not listed (their main session manages them); fairshare pickup <id> "
               "still takes one by id")


def _pick() -> SessionRecord | int:
    """The session chosen from the list of recorded sessions (`_offered`, whose folder is
    still there), each row's state from one listing per account and its last prompt from the
    end of its transcript (shown only here, never kept). On a terminal: asked by number, Enter
    for the first; end of input or Ctrl-C does nothing. Without one: the list on stderr and
    exit 2."""
    accounts = _load()[0]
    now = _now()
    recs = _offered([r for r in store.sessions() if r.cwd and os.path.isdir(r.cwd)],
                       Path(os.getcwd()).resolve())
    if not recs:
        _say("no recorded session to pick up")
        return 2
    live = _listings({r.account for r in recs}, accounts)
    provs = {a.id: providers.get(a.provider) for a in accounts}
    own = _own_prompts()
    prompts = {r.id: (provs.get(r.account) or _provider()).last_prompt(Path(r.transcript), own)
               for r in recs if r.transcript}
    for line in _session_rows(recs, live, prompts, now):
        print(line, file=sys.stderr)
    _say(LIST_FOOTER)
    if not _interactive():
        _say("no terminal to ask which; name one: fairshare pickup SESSION")
        return 2
    while True:
        try:
            answer = input("Pick up which? [1]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            _say("nothing done")
            return 1
        if not answer:
            return recs[0]
        if answer.isdigit() and 1 <= int(answer) <= len(recs):
            return recs[int(answer) - 1]


def _pickup_background(rec: SessionRecord, req: Request) -> int:
    """Continue `rec` with no terminal, in its folder, on the request's account or the target
    (`_move_to`), which must trust that folder or get its trust by copy (nothing can ask); the
    tool's own output passes through. By the request's kind: a pickup resumes the session under
    its own id (once it does not run: `_stopped`); a handoff starts a new session with the
    pickup prompt, joined by name and linked in this one's place, as it was told to stop. So
    does a pickup onto another account, once the session is stopped: no background session can
    continue another account's session (the tool holds it at a dialog only a person answers;
    observed 2026-12-14, a fork too), while a terminal's pickup can."""
    if not (rec.cwd and os.path.isdir(rec.cwd)):
        _say(f"the session's folder {rec.cwd} is gone; nothing done")
        return 1
    if req.kind == PICKUP and rec.moved_to:
        _say(f"{rec.id[:8]} already continues as {rec.moved_to[:8]}; nothing done")
        return 1
    if (req := _move_to(rec, req)) is None:
        return 1
    here = Path(rec.cwd).resolve()
    accounts, _, hub = _load()
    model, effort = _carry(rec, req)
    acct = _start_here([x for x in accounts if x.id == req.account], here, accounts, hub)
    if acct is None:
        _say(f"{req.account} cannot take it in the background: it does not trust {here} "
             f"({_why_untrusted(here, accounts)}); or use `fairshare pickup {rec.id}` from a "
             "terminal")
        return 1
    prov, w = providers.get(acct.provider), _worker_of(rec.id)
    bare = req.kind == PICKUP and acct.id == rec.account and prov.resume_bare \
        and _ran_in_background(rec, acct, w)
    if bare and (req.model or req.effort):
        flags = " ".join(f"--{k} {x}" for k, x in (("model", req.model), ("effort", req.effort))
                         if x)
        _say(f"{rec.id[:8]} resumes in the background on its own account {acct.id} only as it "
             f"was, with its own model and effort, so {flags} cannot apply in place; nothing "
             "done")
        return 1
    if req.kind == PICKUP and isinstance(req := _stopped(rec, req), int):
        return req
    handed, fresh = req.kind == HANDOFF, req.kind == HANDOFF or acct.id != rec.account
    if handed:
        _say(f"handing off {rec.id[:8]} to a fresh session on {acct.id}, in the background")
    elif fresh:
        _say(f"{rec.id[:8]} runs on {rec.account}, so in the background it continues on "
             f"{acct.id} as a fresh session that reads its transcript ({prov.tool} would wait "
             "for a person to approve the account); to keep its whole context, pick it up from "
             f"a terminal: fairshare pickup {rec.id}")
    else:
        _say(f"picking up {rec.id} on {acct.id}, in the background")
    name = req.name if handed \
        else (w.name if w else None) or req.name or (None if bare else f"pickup-{rec.id[:8]}")
    extra = [] if bare else prov.model_args(model, effort)
    before = _live_named(acct, name) if name else None
    if fresh:
        if code := _start_background(acct, name, _pickup_prompt(rec, _now(), handed=handed),
                                     rec.cwd, extra):
            return code
        if new := _named_session(acct, name, before):
            _copied(rec, new, acct, model, effort, w)
        if not handed:
            print(f"continued as session {new} on {acct.id}" if new
                  else "the new session's id is not known yet")
        return 0
    errors: list[str] = []
    if code := _start_background(acct, None if bare else name, _moved_prompt(rec, acct.id),
                                 rec.cwd, [*prov.resume_args(rec.id), *extra], errors):
        return code
    note = prov.copy_note("".join(errors))
    new = _named_session(acct, name, before)
    if new == rec.id:                       # it went on under its own id
        new = None
    if new is None and note is None:        # in place
        store.move_session(rec.id, acct.id)
        return 0
    _say(f"{prov.tool} did not continue {rec.id[:8]} in place but started a copy under a new "
         f"id{f' ({note})' if note else ''}")
    if new is None:
        print("the copy's session id is not known yet")
        return 0
    _copied(rec, new, acct, model, effort, w)
    print(f"continued as session {new} on {acct.id}")
    return 0


def _ran_in_background(rec: SessionRecord, acct: Account, w: Worker | None) -> bool:
    """Whether `rec` is known to be a background session of `acct` (its own account): a worker,
    or listed with that kind among the account's sessions, ended ones included. A list that
    cannot be had: not known."""
    return bool(w) or any(x.id == rec.id and x.kind == KIND_BACKGROUND for x in
                          providers.get(acct.provider).list_sessions(acct, ended=True) or ())


def _live_named(acct: Account, name: str) -> set[str] | None:
    """The ids of the sessions running under `name` now, taken before a background start that
    is joined by that name (`_named_session`); None when the list cannot be had."""
    live = providers.get(acct.provider).list_sessions(acct)
    return None if live is None else {x.id for x in live if x.name == name}


def _named_session(acct: Account, name: str, before: set[str] | None) -> str | None:
    """The id of the session that a background start named `name` began: one listed under
    that name that was not among `before` (`_live_named`, taken before the start), looked for
    in the provider's list of running sessions for up to JOIN_WAIT seconds. None when nothing
    new is found, or when `before` could not be had: an earlier session of that name (an
    earlier pickup of the same session, a worker picked up twice) is never taken."""
    if before is None:
        return None
    end = _now() + JOIN_WAIT
    prov = providers.get(acct.provider)
    while True:
        live = prov.list_sessions(acct) or []
        if found := next((x.id for x in live if x.name == name and x.id not in before), None):
            return found
        if _now() >= end:
            return None
        _sleep(JOIN_POLL)


def _copied(rec: SessionRecord, new: str, acct: Account, model: str | None,
            effort: str | None, w: Worker | None) -> None:
    """A copy of `rec` (or a handoff's fresh session) runs as `new` on `acct`: link the two
    (`store.link_session`: role, parent, model and effort as carried, the checkpoint note
    copied, workers re-parented), and a worker's name now joins it."""
    store.link_session(rec.id, SessionSeen(
        new, rec.cwd, None, model, rec.model_name if model and model == rec.model else None,
        effort), acct.id, _now())
    if w:
        store.join_worker(w.name, new)


# --- Handoff: a checkpoint, then a fresh session that reads it first (decision 23).

HANDOFF_NOTE_ASK = ("fairshare is handing this session over to a fresh session, which reads your "
                    "note first. Write that note now, as plain text: what was done, what is "
                    "next, the open decisions, and the files touched; if this project's own "
                    "instructions set a form for a handoff, follow that form. Use no tools; "
                    "answer with the note alone.")
HANDOFF_WAIT_S = 300   # seconds the launcher waits for the handoff note before a pickup instead


def _write_checkpoint(session_id: str, text: str) -> Path:
    """Append `text` to the session's checkpoint note, dated, and clear its pending request."""
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(_now()))
    path = store.append_checkpoint(session_id, f"## {stamp}\n{text}\n")
    store.update_session(session_id, lambda old: old and old.checkpoint_requested is not None
                         and replace(old, checkpoint_requested=None, request_said=None) or None)
    return path


HANDED = re.compile(r"(.*)-h(\d+)")   # a name that carries a handoff number


def _handed_name(name: str) -> str:
    """The name after `name` in a line of handoffs: `x` -> `x-h2`, `x-h2` -> `x-h3`."""
    m = HANDED.fullmatch(name)
    return f"{m[1]}-h{int(m[2]) + 1}" if m else f"{name}-h2"


def _live_name(rec: SessionRecord) -> str | None:
    """`rec`'s name as its own account lists it now; None when it is not listed (it no longer
    runs), has no name, or the list cannot be had. Never raises: a pickup never fails on it."""
    try:
        acct = next((x for x in _load()[0] if x.id == rec.account), None)
        live = acct and providers.get(acct.provider).list_sessions(acct)
    except (Exception, SystemExit):
        return None
    return next((x.name for x in live or () if x.id == rec.id), None)


def _handoff_name(rec: SessionRecord) -> str:
    """What a handoff names the fresh session that continues `rec`: a worker's name as it is
    (workers are joined by name); else the next handoff number of `rec`'s name as its own
    account lists it, or, when that cannot be had, of its folder's name, else of `session`.
    Read here, while `rec` still runs: the launcher acts after it stopped."""
    if w := _worker_of(rec.id):
        return w.name
    return _handed_name(_live_name(rec) or (rec.cwd and Path(rec.cwd).name) or "session")


def _kept_name(req: Request, rec: SessionRecord) -> Request:
    """In the launcher, while its child still runs: a pickup request carrying the session's
    listed name, which the resume keeps (the child is stopped first, so the name is free)."""
    return replace(req, name=_live_name(rec)) if req.kind == PICKUP and not req.name else req


def _move_workers(rec: SessionRecord, target: str) -> None:
    """Before `rec` hands off to `target`: each worker of its own that its account lists
    running there is picked up onto `target` (`_pickup_background`: stopped, then resumed in
    place), saying what happened. One that cannot be moved stays: its limit stops it and it is
    resumed. Workers on other accounts stay where they are; the new main session takes them over
    (`store.link_session`)."""
    mine = [w for w in _watched(rec.id)
            if w.session and (r := store.session(w.session)) and r.account == rec.account]
    live = _own_listing(rec)[1] if mine else None
    for w in mine:
        if live is None:
            _say(f"worker {w.name} not moved: {rec.account}'s list of running sessions cannot "
                 "be had")
        elif _running_as(w.session, live):
            _pickup_background(store.session(w.session),
                               Request(w.session, True, kind=PICKUP, account=target))


def cmd_handoff(a) -> int:
    """Hand the current session over to a fresh session that reads its checkpoint first, on the
    target (decisions 36 and 40: `-a`, else the first account of the start ranking that can take
    the work, this session's own included); with none, say what to do instead and why for each
    account, and change nothing. On another account, this session's workers on its own move to
    the target first (`_move_workers`). With NOTE: the note is
    appended, then the launcher stops this session and starts the fresh one (without a launcher,
    in the background). Without NOTE (the user's `!`): the launcher stops this session, has it
    write the note in one headless turn, then starts the fresh one."""
    prov = _provider()
    if _no_tool():
        return 1
    if (here := prov.current_session()) is None:
        _say("not inside a session: handoff is for the session it runs in; to move another "
             "one: fairshare pickup SESSION")
        return 2
    if _unknown_account(a.account):
        return 2
    if (rec := store.session(here)) is None:
        _say(f"no record of this session ({here}) yet; it appears once its status line ran")
        return 1
    launcher = _launcher()
    if not a.note and launcher is None:
        _say("this session was not started by fairshare, so nothing can write its note while it "
             "waits; ask the session's agent instead: /fairshare handoff")
        return 1
    req = Request(rec.id, True, prov.session_pid(), HANDOFF if a.note else HANDOFF_NOTE,
                  a.model, a.effort, a.account, _handoff_name(rec))
    if not req.account:
        s, model = _survey(), _carry(rec, req)[0]
        if found := _targets(s, None, model, rec.cwd):
            req = replace(req, account=found[0].id)
        elif launcher is None:
            acct = next((x for x in _load()[0] if x.id == rec.account and x.plan), None)
            _say(_keep_working(acct, room(acct, s.snaps.get(acct.id), s.now)[1], s.now) if acct
                 else "no account can take the work now; nothing done")
            if why := _why_none(s, model, rec.cwd):
                _say(f"why: {why}")
            return 1
        elif why := _why_none(s, model, rec.cwd):
            _say(f"no account can take the work now; why: {why}")
    if req.account and req.account != rec.account:
        _move_workers(rec, req.account)
    if a.note:
        print(_write_checkpoint(rec.id, a.note))
        if launcher is None:
            if code := _pickup_background(rec, req):
                return code
            print("this session keeps running: stop here and leave the work to the new session")
            return 0
        _request(launcher, req)
        print(f"the launcher will stop this session{_waits_first(req)} and start a fresh one "
              f"{_where(req)} that reads the note first")
        return 0
    _request(launcher, req)
    print(f"the launcher will stop this session, have it write its handoff note{_waits_first(req)}"
          f" and start a fresh one {_where(req)} that reads it first")
    return 0


def _waits_first(req: Request) -> str:
    """The wait a handoff with no account makes before its fresh session (decision 41)."""
    return "" if req.account else (", stop your workers on this account, wait until an account "
                                   "can take the work,")


def _where(req: Request) -> str:
    return f"on {req.account}" if req.account else "there"


def _write_note(rec: SessionRecord, req: Request) -> bool:
    """In the launcher, after it stopped its child: resume that session headless for one turn
    that writes its handoff note (no tools, its model and effort), on its own account when it
    can take work (its cache is warm), or, for a handoff that will wait (no account in `req`:
    decision 41), when it has any room left now; else the top eligible one; append the answer as
    its checkpoint. A status line shows each step (`_Status`); on a terminal, `c` skips. False,
    with one line why, when no note was written: the caller goes on without one."""
    status = _Status(_interactive())

    def fail(why: str) -> bool:
        status.clear()
        _say(f"no handoff note ({why}); " + (
            "picking the session up instead" if req.account else
            "the fresh session reads the transcript instead"))
        return False
    status.show("checking accounts…")
    try:
        s = _drawing(status, _survey)
    except SystemExit as e:
        return fail(str(e))
    own = next((v.account for v in s.verdicts if v.account.id == rec.account), None)
    acct = own if own and (_can_work(s, rec.account) or not req.account and room(
        _refilled(own, False), s.snaps.get(own.id), s.now)[0] > 0) else next(
        (v.account for v in s.verdicts if v.eligible), None)
    if acct is None:
        return fail("no account can take work")
    prov = providers.get(acct.provider)
    model, effort = _carry(rec, req)
    cmd, env = prov.note_command(acct, rec.id, prov.model_args(model, effort), HANDOFF_NOTE_ASK)
    try:
        proc = subprocess.Popen(cmd, env=_background_env(env), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                cwd=rec.cwd if rec.cwd and os.path.isdir(rec.cwd) else None)
    except OSError as e:
        return fail(f"cannot start {cmd[0]}: {e.strerror}")
    try:
        how, text = _note_wait(proc, prov, acct.id, status)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
    if how != "done":
        return fail("skipped" if how == "skip" else f"no answer in {HANDOFF_WAIT_S} s")
    if proc.returncode or not text:
        return fail(f"the turn failed (exit {proc.returncode})" if proc.returncode
                    else "the answer held no note")
    path = _write_checkpoint(rec.id, text)
    status.clear()
    print(f"✓ note saved, {len(text.split())} words → {path}", file=sys.stderr, flush=True)
    return True


TICK_S = 0.1                              # the status line's redraw interval
SPIN_UTF8, SPIN_ASCII = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", "|/-\\"
STATUS_PHASE_WIDTH = 44                   # the phase's column, so the clock stays put


def _width() -> int:
    try:
        return max(os.get_terminal_size(sys.stderr.fileno()).columns, 20)
    except (OSError, ValueError):
        return 80


class _Status:
    """One status line on stderr. On a terminal (`tty`): a spinner, the phase, the time since
    it began (m:ss) and a tail, redrawn in place by `draw`, cut to the terminal's width.
    Otherwise each phase once, as a plain line, as it starts."""

    def __init__(self, tty: bool):
        self.tty, self.start = tty, time.monotonic()
        self.phase = self.detail = self.tail = ""
        utf8 = (getattr(sys.stderr, "encoding", None) or "").lower().replace("-", "") == "utf8"
        self.frames = SPIN_UTF8 if utf8 else SPIN_ASCII

    def show(self, phase: str, detail: str = "", tail: str = "") -> None:
        """Show `phase` (with `detail` and `tail`, on a terminal only)."""
        if phase != self.phase and not self.tty:
            print(phase, file=sys.stderr, flush=True)
        self.phase, self.detail, self.tail = phase, detail, tail
        self.draw()

    def draw(self) -> None:
        if not self.tty:
            return
        t = time.monotonic() - self.start
        line = (f"{self.frames[int(t / TICK_S) % len(self.frames)]} "
                f"{self.phase + self.detail:<{STATUS_PHASE_WIDTH}} "
                f"{int(t) // 60}:{int(t) % 60:02d}{self.tail}")
        print(f"\r{line[:_width() - 1]}\x1b[K", end="", file=sys.stderr, flush=True)

    def clear(self) -> None:
        if self.tty:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)


def _drawing(status: _Status, fn):
    """`fn()` in a worker thread while this one redraws `status`: its result, or its exception
    (a SystemExit too)."""
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(fn)
        while True:
            try:
                return future.result(TICK_S)
            except TimeoutError:
                status.draw()


def _note_wait(proc: subprocess.Popen, prov, where: str, status: _Status,
               seconds: float | None = None) -> tuple[str, str | None]:
    """Wait for `proc`, the note turn, reading its output pipe as it comes (so it never fills)
    and showing its phase on `status`: reading the session on `where` until the model's first
    event, thinking, then writing the note with its words so far (`Provider.note_event`). The
    phase never goes back; a line that says nothing keeps it. "done" and the answer's text
    (`Provider.note_text` of the final line; None without one) when the turn ended; "skip"
    when `c` was typed (on a terminal: cbreak mode, always restored); "timeout" after `seconds`
    (HANDOFF_WAIT_S)."""
    end = time.monotonic() + (HANDOFF_WAIT_S if seconds is None else seconds)
    tty_fd = sys.stdin.fileno() if status.tty else None
    tail = " · c = skip" if tty_fd is not None else ""
    pipe, buf, last, phase, written = proc.stdout.fileno(), b"", "", 0, ""

    def show() -> None:
        status.show(*((f"reading the session on {where}…", ""), ("thinking…", ""),
                      ("writing the note", f" · {len(written.split())} words"))[phase], tail)

    def read(lines: list[bytes]) -> None:
        nonlocal last, phase, written
        for raw in lines:
            if not (line := raw.decode("utf-8", "replace").strip()):
                continue
            last, ev = line, prov.note_event(line)
            if ev and ev.kind == NOTE_THINKING:
                phase = max(phase, 1)
            elif ev and ev.kind == NOTE_WRITING:
                phase, written = 2, written + ev.text
    saved = None
    try:
        if tty_fd is not None:
            saved = termios.tcgetattr(tty_fd)
            tty.setcbreak(tty_fd)
            termios.tcflush(tty_fd, termios.TCIFLUSH)
        show()
        while not ((done := proc.poll() is not None) and pipe is None):
            if not done and (left := end - time.monotonic()) <= 0:
                return "timeout", None
            ready = select.select([f for f in (pipe, tty_fd) if f is not None], [], [],
                                  0 if done else min(left, TICK_S))[0]
            if pipe is not None and pipe in ready:
                if chunk := os.read(pipe, 65536):
                    *lines, buf = (buf + chunk).split(b"\n")
                    read(lines)
                else:                                 # the end of the output
                    pipe = None
            elif done:                                # ended, and its pipe held open elsewhere
                break
            if tty_fd is not None and tty_fd in ready and os.read(tty_fd, 1).lower() == b"c":
                return "skip", None
            show()
        read([buf])
        return "done", prov.note_text(last) if last else None
    finally:
        if saved is not None:
            termios.tcsetattr(tty_fd, termios.TCSADRAIN, saved)
        status.clear()


# --- Switch: inside a session started by the launcher (decisions 23 and 43).

def cmd_switch(a) -> int:
    """Inside a session: ask its launcher to stop it and start a fresh session on the best
    account (or `-a`) in the same folder, keeping its model and effort. Never a nested launch."""
    prov = _provider()
    if (here := prov.current_session()) is None:
        _say("not inside a session: switch is for the session it runs in; to start one: fairshare")
        return 2
    if (launcher := _launcher()) is None:
        _say("this session was not started by fairshare's launcher, so it cannot switch from "
             "inside; /exit, then fairshare")
        return 1
    if _unknown_account(a.account):
        return 2
    accounts = _load()[0]
    rec = store.session(here) or ((acct := _session_account(accounts)) and store.note_session(
        SessionSeen(here, os.getcwd()), acct.id, _now()))
    if rec is None:
        _say(f"no record of this session ({here}); nothing switched")
        return 1
    _request(launcher, Request(rec.id, True, prov.session_pid(), SWITCH, a.model, a.effort,
                               a.account))
    print("the launcher will stop this session and start a fresh one on the best account")
    return 0


def _background_env(env: dict[str, str]) -> dict[str, str]:
    """A background session's environment: no launcher of ours, and no BROWSER, which would not
    reach it anyway (the provider starts background sessions from its own pool): it uses the
    system browser."""
    return {k: v for k, v in env.items() if k not in (LAUNCHER_ENV, browser.ENV)}


def _start_background(acct: Account, name: str | None, prompt: str, cwd: str,
                      extra: list[str] = (), errors: list[str] | None = None) -> int:
    """The start check on the account's hub folder, then a session with no terminal named
    `name` (None: none given), in `cwd`, with `extra` arguments (a resume, a model), whose
    first message is `prompt`; the tool's own output passes through. `errors`: what it wrote to
    stderr is also kept there (passed through once it ends)."""
    prov = providers.get(acct.provider)
    hub = acct.config_dir.parent.parent
    if not hub_mod.present(hub, acct.id):
        _say(_no_hub(hub))
        return 1
    try:
        for note in hub_mod.check(hub, acct.id, prov):
            _say(note)
    except OSError as e:
        _say(f"cannot prepare {acct.id}'s folder in the hub ({e}); not started")
        return 1
    cmd, env = prov.background(acct, name, prompt, list(extra))
    try:
        r = subprocess.run(cmd, env=_background_env(env), cwd=cwd, stdin=subprocess.DEVNULL,
                           **({} if errors is None else {"stderr": subprocess.PIPE, "text": True}))
    except OSError as e:
        _say(f"cannot start {cmd[0]}: {e.strerror}")
        return 127 if isinstance(e, FileNotFoundError) else 126
    if errors is not None and r.stderr:
        errors.append(r.stderr)
        print(r.stderr, end="", file=sys.stderr, flush=True)
    return r.returncode


# --- Folder trust without a terminal: copy, never create (decision 21).

def _copy_refused(here: Path) -> str | None:
    """Why trust for the canonical folder `here` may not be copied, else None: never in HOME
    (the provider keeps trust there per session), never where the user answered "only"."""
    if here == Path.home().resolve():
        return "fairshare writes no trust in HOME"
    if store.trust_only(here):
        return f"you answered \"only\" for {here} before, so fairshare copies no trust there"
    return None


def _trusting(accounts: list[Account], here: Path) -> list[Account]:
    """The joined accounts (with a plan) whose state trusts `here`."""
    return [a for a in accounts if a.plan is not None
            and providers.get(a.provider).trusts(a.config_dir, here) is True]


def _copy_trust(to: Account, source: Account, here: Path, hub: Path, tell) -> bool:
    """Write trust for `here` into `to`'s state, as the provider's own dialog would (lock,
    backup, read back), because `source` already trusts it. One line: through `tell` when
    written, on stderr when not."""
    try:
        key = providers.get(to.provider).trust(to.config_dir, here,
                                               hub_mod.backup_dir(hub, f"trust-{to.id}"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        _say(f"{to.id}: trust not written ({e})")
        return False
    tell(f"{to.id} now trusts {key} (copied from {source.id})")
    return True


def _start_here(candidates: list[Account], here: Path, accounts: list[Account],
                hub: Path) -> Account | None:
    """The first of `candidates` that trusts `here`, or that can get trust by copy (copied now,
    one line); None when none can."""
    refused, sources = _copy_refused(here), _trusting(accounts, here)
    for c in candidates:
        if any(t.id == c.id for t in sources):
            return c
        src = None if refused else next((t for t in sources if t.provider == c.provider), None)
        if src and _copy_trust(c, src, here, hub, _say):
            return c
    return None


def _why_untrusted(here: Path, accounts: list[Account]) -> str:
    """Why trust could not be had for `here` without a terminal."""
    if refused := _copy_refused(here):
        return refused
    if not _trusting(accounts, here):
        return ("no account trusts it, so there is nothing to copy: start a session there from a "
                "terminal and answer the trust question")
    return "copying trust failed"


def cmd_trust(a) -> int:
    """Copy folder trust for PATH (default: here) from an account that trusts it to every
    joined account that lacks it. Never creates trust, never in HOME, never where the user
    answered "only". Needs no terminal."""
    here = Path(a.path or os.getcwd()).expanduser().resolve()
    if not here.is_dir():
        _say(f"{here} is not a folder")
        return 2
    accounts, _, hub = _load()
    _require_hub(hub)
    if here == Path.home().resolve():
        _say(f"{here} is HOME: {_copy_refused(here)} (each session there asks for itself)")
        return 1
    sources = _trusting(accounts, here)
    lacking = [x for x in accounts if x.plan is not None and x not in sources]
    if not lacking:
        print(f"every account already trusts {here}; nothing to copy")
        return 0
    if refused := _copy_refused(here):
        _say(f"{refused}; nothing copied")
        return 1
    if not sources:
        _say(f"no account trusts {here}, and fairshare never creates trust: start a session "
             "there from a terminal (`fairshare`) and answer the question")
        return 1
    failed = 0
    for x in lacking:
        src = next((t for t in sources if t.provider == x.provider), None)
        if src is None:
            _say(f"{x.id}: no account of its provider trusts {here}; nothing copied")
            failed += 1
        elif not _copy_trust(x, src, here, hub, print):
            failed += 1
    return 1 if failed else 0


# --- Workers: background sessions a main session starts (decision 22).

WORKER_LINE = ("You are a worker for session {parent}. When fairshare asks for a checkpoint, run "
               'fairshare checkpoint "<what is done, what is next>".')
JOIN_WAIT = 10.0       # seconds a new worker's session id is looked for by its name
JOIN_POLL = 0.5        # seconds between looks
JOIN_RETRY_S = 3600    # a worker still unjoined this long after its start is no longer looked for


def _joined(w: Worker, session_id: str, now: float) -> None:
    """Note a worker's session id, and mark its session record as a worker's."""
    store.join_worker(w.name, session_id)
    store.update_session(session_id, lambda old: replace(
        old or SessionRecord(session_id, w.account, w.cwd, None, now),
        role=ROLE_WORKER, parent=w.parent, parent_said=w.parent))


def _listings(account_ids: set[str], accounts: list[Account]) -> dict[str, list | None]:
    """{account id: the sessions running now as listed through that account (None when the
    list could not be had)}, one listing per account: a background session is listed only
    through the account it runs on."""
    return {a.id: providers.get(a.provider).list_sessions(a)
            for a in accounts if a.id in account_ids}


def _join_pending(pending: list[Worker], accounts: list[Account], now: float) -> dict[str, str]:
    """Look the unjoined workers among `pending` up by name, each in the listing of its own
    account; join each one found. {name: session id} of those joined."""
    todo = [w for w in pending if w.session is None and now - w.started < JOIN_RETRY_S]
    live = _listings({w.account for w in todo}, accounts)
    found = {}
    for w in todo:
        if sid := next((x.id for x in live.get(w.account) or [] if x.name == w.name), None):
            _joined(w, sid, now)
            found[w.name] = sid
    return found


REMOVE_SUBCOMMAND = "rm"   # the tool's own removal of a background session (`<tool> rm <id>`)


def _remove_worker(target: str) -> int:
    """`worker --remove`: the calling session is done with the worker `target` names (its name,
    or its session id or the start of one; only this session's own workers). The provider's
    removal, run as `run -a ID rm` runs it (`_pass_through`: its message and exit status are
    its own), on the account the worker's session runs on. Then the worker is marked removed,
    and `watch` says no more of it; the same when that account no longer lists the session at
    all. Refused by the tool (unpushed work in a worktree it made): not marked, exit 1."""
    if (here := _provider().current_session()) is None:
        _say("not inside a session: a worker belongs to the session that starts it")
        return 2
    found = [w for w in store.workers(store.latest(here))
             if w.name == target or (w.session and w.session.startswith(target))]
    if len(found) != 1:
        _say(f"no worker of this session is named {target!r} or has a session starting with it"
             if not found else f"{target!r} matches {len(found)} workers; give more of the id")
        return 2
    w = found[0]
    if not w.session:
        _say(f"worker {w.name} has no session id yet; nothing to remove")
        return 1
    if _no_tool():
        return 1
    rec = store.session(w.session)
    accounts = _load()[0]
    acct = next((x for x in accounts if x.id == (rec.account if rec else w.account)), None)
    if acct is None:
        _say(f"worker {w.name}: no account '{rec.account if rec else w.account}' is configured")
        return 1
    live = providers.get(acct.provider).list_sessions(acct, ended=True)
    listed = next((x for x in live if x.id == w.session), None) if live is not None else None
    if live is None or listed:
        if _pass_through(acct.id, [REMOVE_SUBCOMMAND,
                                   listed.handle if listed and listed.handle else w.session]):
            return 1
    store.remove_worker(w.name, _now())
    print(f"worker {w.name} removed ({w.session[:8]} on {acct.id}); watch will not speak of it")
    return 0


def cmd_worker(a) -> int:
    """Start a background session for the calling session, on the model and effort the main
    session chose (`--effort none` for a model without one): on --account, else the top
    eligible account that has that model's week left and trusts this folder or can get its
    trust by copy; named, recorded, and joined to its session id by that name. `--remove NAME`
    instead removes a worker of this session (`_remove_worker`)."""
    if a.remove:
        return _remove_worker(a.remove)
    prov = _provider()
    if (parent := prov.current_session()) is None:
        _say("not inside a session: a worker belongs to the session that starts it")
        return 2
    if not ACCOUNT_ID.fullmatch(a.name):
        _say(f"worker name {a.name!r}: use letters, digits, '.', '-' or '_'")
        return 2
    here = Path(os.getcwd()).resolve()
    accounts, _, hub = _load()
    _require_hub(hub)
    if a.account:
        chosen = next((x for x in accounts if x.id == a.account), None)
        if chosen is None:
            _say(f"no account '{a.account}' (configured: {', '.join(x.id for x in accounts)})")
            return 2
        if chosen.plan is None:
            _say(f"{chosen.id}: {chosen.plan_error}")
            return 1
        candidates = [chosen]
    else:
        s = _survey()
        if not any(v.eligible for v in s.verdicts):
            _say("no account can take work now; no worker started")
            return 1
        candidates = [v.account for v in _having_model(s, a.model, here)]
        if not candidates:
            _say(f"{_no_model_line(a.model)}; name another with --model; no worker started")
            return 1
    acct = _start_here(candidates, here, accounts, hub)
    if acct is None:
        _say(f"{', '.join(c.id for c in candidates)} cannot work in {here}: "
             f"{_why_untrusted(here, accounts)}; no worker started")
        return 1
    w = Worker(a.name, parent, acct.id, str(here), _now(), model=a.model, effort=a.effort)
    if not store.add_worker(w):
        _say(f"a worker named {a.name} is recorded already; choose another --name")
        return 2
    _say(f"starting worker {w.name} on {acct.id}")
    prompt = WORKER_LINE.format(parent=parent) + "\n\n" + a.prompt
    before = _live_named(acct, w.name)
    if code := _start_background(acct, w.name, prompt, str(here),
                                 providers.get(acct.provider).model_args(a.model, a.effort)):
        store.drop_worker(w.name)
        return code
    if sid := _named_session(acct, w.name, before):
        _joined(w, sid, _now())
        print(f"worker {w.name} started on {acct.id} (session {sid[:8]})")
    else:
        print(f"worker {w.name} started on {acct.id}; its session id is not known yet "
              "(fairshare finds it by name later)")
    return 0


WORKER_STILL_S = 1800  # a worker whose cost has not moved this long has its cost recorded


def _measure(w: Worker, rec: SessionRecord | None) -> bool:
    """Record a worker's measured cost (its session's, as far as the series knows) and duration
    (its start to its last cost movement) on its worker record. Nothing reads them yet: data for
    sizing work later. False when there is no cost data or nothing changed."""
    if rec is None or not rec.costs:
        return False
    return store.finish_worker(w.name, store.total_cost(rec.costs),
                               max(0.0, rec.costs[-1][-1][0] - w.started))


def _measure_still(workers: list[Worker], now: float) -> None:
    """`_measure` each worker whose cost has not moved for WORKER_STILL_S."""
    for w in workers:
        if w.session and (rec := store.session(w.session)) and rec.costs \
                and now - rec.costs[-1][-1][0] >= WORKER_STILL_S:
            _measure(w, rec)


# --- Checkpoints: a session's own notes of where it stands, as files (decision 22).

def _target_workers(target: str, here: str | None) -> list[Worker] | None:
    """The workers `target` names: `all` (the calling session's), a worker's name, or its
    session id or the start of one. A session that went on under a new id counts as that one
    (`store.latest`). None (said why) when it names none."""
    if target == "all":
        if here is None:
            _say("`all` means this session's workers, and this is not inside a session")
            return None
        return store.workers(store.latest(here))
    if w := store.worker(target):
        return [w]
    ends = {store.latest(r.id) for r in store.sessions() if r.id.startswith(target)}
    found = [w for w in store.workers() if w.session
             and (w.session.startswith(target) or w.session in ends)]
    if len(found) != 1:
        _say(f"no worker is named {target!r} or has a session starting with it"
             if not found else f"{target!r} matches {len(found)} workers; give more of the id")
        return None
    return found


def _request_checkpoints(target: str, here: str | None) -> int:
    """Ask each named worker for a checkpoint: its hooks pass it on at its next event. `all`
    skips the workers that `watch` saw end (a named one is still asked)."""
    found = _target_workers(target, here)
    if found is None:
        return 2
    if not found:
        print("this session has no workers")
        return 0
    if target == "all" and (parent := store.session(store.latest(here))):
        live = [w for w in found if not (w.session and parent.reported.get(f"ended:{w.session}"))]
        if skipped := len(found) - len(live):
            print(f"skipped {skipped} worker{'s' if skipped > 1 else ''} that ended")
        if not live:
            return 0
        found = live
    accounts, now, left = _load()[0], _now(), 0
    joined = _join_pending(found, accounts, now)
    for w in found:
        if (sid := w.session or joined.get(w.name)) is None:
            print(f"{w.name}: its session id is not known yet; not asked (try again shortly)")
            left += 1
            continue
        store.update_session(sid, lambda old: replace(
            old or SessionRecord(sid, w.account, w.cwd, None, now, role=ROLE_WORKER,
                                 parent=w.parent),
            checkpoint_requested=now, request_said=None))
        print(f"{w.name} (session {sid[:8]}): asked for a checkpoint")
    return 1 if left else 0


def _show_checkpoint(target: str) -> int:
    """Print the checkpoint note of a session (its id or start) or of a worker (its name)."""
    w = store.worker(target)
    ids = [w.session] if w and w.session else [i for i in store.checkpointed()
                                                 if i.startswith(target)]
    if len(ids) != 1 or not (path := store.checkpoint_path(ids[0])) or not path.is_file():
        _say(f"no checkpoint note for {target!r}" if len(ids) < 2
             else f"{target!r} matches {len(ids)} notes; give more of the id")
        return 1
    print(path.read_text(encoding="utf-8"), end="")
    return 0


def cmd_checkpoint(a) -> int:
    """`checkpoint TEXT`: append a note to this session's checkpoint file and clear its pending
    request. `--request X`: ask workers for one. `--show X`: print a session's note."""
    here = _provider().current_session()
    if a.request:
        return _request_checkpoints(a.request, here)
    if a.show:
        return _show_checkpoint(a.show)
    if not a.text:
        _say('say where you stand: fairshare checkpoint "<what is done, what is next>"')
        return 2
    if here is None:
        _say("not inside a session: a checkpoint belongs to the session that writes it")
        return 2
    print(_write_checkpoint(here, a.text))
    return 0


# --- `fairshare watch`: a main session waits on it as a background command (decision 22).

WATCH_LOCAL_S = 5.0    # seconds between looks at local state (snapshot, records, notes)
WATCH_LIST_S = 15.0    # seconds between listings of the running sessions (a subprocess)
CONTEXT_SAY_PCT = 75   # a worker's context use (% of the window it compacts at) that watch
                       # says, once, so its main session can ask for a checkpoint first
CONTEXT_REARM_PCT = 50 # below this again (it compacted), it is said again when it next fills


def _watched(here: str) -> list[Worker]:
    """The workers of `here` that `watch` speaks of: not those it removed (`worker --remove`)."""
    return [w for w in store.workers(here) if w.removed is None]


def _watch_local(here: str, acct: Account | None, accounts: list[Account], t: Tuning,
                 now: float) -> list[str]:
    """What concerns the session `here` in local state: the handoff stage (`_stage_lines`), and
    per worker a checkpoint written, a stop by its limit, a turn end, or its context filled to
    CONTEXT_SAY_PCT of the window it compacts at (said again once it fell below
    CONTEXT_REARM_PCT: a compaction), since watch last said so.
    Said things are marked on the session's record. A checkpoint copied to a worker's new
    session (a pickup) counts as said when the old session's was; a turn end clears the worker's
    busy mark (`_watch_live`), and one older than its stop by its limit goes unsaid."""
    events = []
    mine = _watched(here)
    _measure_still(mine, now)
    if acct and acct.plan and (rec := store.session(here)) and rec.role != ROLE_WORKER:
        events.extend(_stage_lines(rec, acct, accounts, t, now))
    found = []
    for w in mine:
        if not w.session:
            continue
        note = store.checkpoint_path(w.session)
        size = note.stat().st_size if note and note.is_file() else 0
        rec = store.session(w.session)
        found.append((w, note, size, rec and rec.stranded_at, rec and rec.account,
                      rec and rec.stopped, rec and rec.continues, rec and rec.context))
    resets = {}
    for x in {f[4] for f in found if f[3]}:
        a = next((a for a in accounts if a.id == x), None)
        if a and providers.get(a.provider).resumes_at_reset and (
                lim := _limit(a, store.load(x), t, now)):
            resets[x] = (f"resets {_clock(lim[1], now)} ({providers.get(a.provider).tool} "
                         "resumes it then); ")

    def change(old: SessionRecord | None) -> SessionRecord | None:
        if old is None:
            return None
        seen, said = dict(old.reported), []
        for w, note, size, stranded, account, stopped, before, context in found:
            if size > seen.get(f"checkpoint:{w.session}",
                               seen.get(f"checkpoint:{before}", 0) if before else 0):
                said.append(f"worker {w.name} wrote a checkpoint: {note}")
            if size:
                seen[f"checkpoint:{w.session}"] = size
            if stranded and seen.get(f"stranded:{w.session}") != stranded:
                seen[f"stranded:{w.session}"] = stranded
                said.append(f"worker {w.name} was stopped by {account}'s limit: "
                            f"{resets.get(account, '')}fairshare pickup {w.session}")
            if stopped and seen.get(f"stopped:{w.session}") != stopped[0]:
                seen[f"stopped:{w.session}"] = stopped[0]
                seen.pop(f"busy:{w.session}", None)
                if not (stranded and stranded >= stopped[0]):
                    said.append(f"worker {w.name} {_turn_end_text(stopped[1])}: "
                                f"fairshare transcript {w.session[:8]} --tail 1")
            full = f"context:{w.session}"
            if context is not None and context < CONTEXT_REARM_PCT:
                seen.pop(full, None)
            elif context is not None and context >= CONTEXT_SAY_PCT and not seen.get(full):
                seen[full] = 1
                said.append(f"worker {w.name} has used {context:g}% of its context before it "
                            f"compacts: fairshare checkpoint --request {w.name}")
        events.extend(said)
        return replace(old, reported=seen) if seen != old.reported else None
    store.update_session(here, change)
    return events


def _turn_end_text(tasks: int) -> str:
    """What a worker's turn end is called in `watch`, by the background tasks it left running."""
    if not tasks:
        return "ended its turn and is waiting"
    return (f"ended its turn with {tasks} background task{'s' if tasks > 1 else ''} still running "
            f"(it wakes when {'that' if tasks == 1 else 'one'} ends)")


WAIT_ENDS = {"allowed": "a person allowed it", "denied": "a person denied it",
             "timed out": "nobody answered, so it was denied (the prompt timed out)"}


def _wait_end_text(name: str, prov, transcript: str | None, since: float) -> str:
    """What `watch` says when a worker it said was waiting no longer waits: how the wait ended,
    from the worker's transcript, when the provider can tell. `since` is the `waiting:` mark: the
    time the wait was first said (an old mark of 1 has none: any decision in the tail counts)."""
    end = prov.wait_outcome(Path(transcript), None if since == 1 else since) \
        if transcript else None
    if end in WAIT_ENDS:
        return f"worker {name} no longer waits: {WAIT_ENDS[end]}"
    return f"worker {name} no longer waits (answered, or timed out)"


WORKER_GRACE_S = 60.0   # a worker missing from the listing this soon after its start is not
                        # judged ended: a new background session may not be listed yet


def _watch_live(here: str, accounts: list[Account], now: float) -> list[str]:
    """From the running sessions: each worker of `here` that ended (no longer listed, once
    WORKER_GRACE_S has passed since its start), went idle after it was seen busy, or waits for a
    person's answer (a question, a permission prompt or another dialog: said once each time it starts waiting,
    with the command that opens it, even after a turn end its hook stamped, as a prompt comes in
    the middle of a turn), once each, and, when such a wait clears or the worker ends while in
    it, how it ended (`_wait_end_text`); pending joins are retried first. A worker is looked for in the listing of the account its
    session runs on, and only when that listing came. Busy and idle are not read for a worker
    whose turn ends its own hook stamps (`_watch_local` says those): the listing can say busy
    for hours after a turn ended."""
    mine = _watched(here)
    if not mine:
        return []
    joined = _join_pending(mine, accounts, now)
    mine = [(w, store.session(w.session))
            for w in (replace(w, session=w.session or joined.get(w.name)) for w in mine)
            if w.session]
    mine = [(w, r.account if r else w.account, bool(r and r.stopped), r and r.transcript)
            for w, r in mine]
    live = _listings({x for _, x, _, _ in mine}, accounts)
    state = {x: {s.id: s for s in ls} for x, ls in live.items() if ls is not None}
    provs = {a.id: providers.get(a.provider) for a in accounts}
    mine = [(w, x, state[x], stamps, (provs.get(x) or _provider(), t))
            for w, x, stamps, t in mine if x in state]
    events, ended_now = [], []

    def change(old: SessionRecord | None) -> SessionRecord | None:
        if old is None:
            return None
        seen, said = dict(old.reported), []
        for w, acct, state, stamps, (prov, transcript) in mine:
            ended, busy, wait = f"ended:{w.session}", f"busy:{w.session}", f"waiting:{w.session}"
            if w.session not in state:
                if now - w.started < WORKER_GRACE_S:
                    continue
                ended_now.append(w)
                if since := seen.pop(wait, None):
                    said.append(_wait_end_text(w.name, prov, transcript, since))
                if not seen.get(ended):
                    seen[ended] = 1
                    said.append(f"worker {w.name} ended")
                continue
            seen.pop(ended, None)
            if not state[w.session].waiting:
                if since := seen.pop(wait, None):
                    said.append(_wait_end_text(w.name, prov, transcript, since))
            elif not seen.get(wait):
                seen[wait] = now
                said.append(f"worker {w.name} is waiting for an answer (a question, a "
                            f"permission prompt or another dialog) that only a person can give: fairshare run -a "
                            f"{acct} attach {w.session[:8]}")
            if stamps:
                continue
            if state[w.session].busy:
                seen[busy] = 1
            elif state[w.session].busy is False and seen.pop(busy, None):
                said.append(f"worker {w.name} went idle")
        events.extend(said)
        return replace(old, reported=seen) if seen != old.reported else None
    store.update_session(here, change)
    for w in ended_now:
        _measure(w, store.session(w.session))
    return events


def cmd_watch(a) -> int:
    """Block until something concerns the calling session, print one line per event and exit 0;
    `nothing happened` when --timeout runs out. Local state every WATCH_LOCAL_S seconds, the
    running sessions every WATCH_LIST_S. Writes only what it said (and joins) on the session's
    record, so a restarted watch does not repeat itself."""
    if (here := _provider().current_session()) is None:
        _say("not inside a session: watch waits for what concerns the session that runs it")
        return 2
    here = store.latest(here)
    accounts, tuning, _ = _load()
    start = _now()
    rec = store.session(here)
    acct = next((x for x in accounts if rec and x.id == rec.account), None) \
        or _session_account(accounts)
    if rec is None:
        rec = store.note_session(SessionSeen(here), acct.id if acct else "", start)
    next_list = start
    while True:
        now = _now()
        events = _watch_local(here, acct, accounts, tuning, now)
        if now >= next_list:
            events += _watch_live(here, accounts, now)
            next_list = now + WATCH_LIST_S
        if events:
            print("\n".join(events))
            return 0
        if a.timeout is not None and now >= start + a.timeout:
            print("nothing happened")
            return 0
        _sleep(WATCH_LOCAL_S if a.timeout is None else min(WATCH_LOCAL_S,
                                                            start + a.timeout - now))


def cmd_transcript(a) -> int:
    """The main conversation of a recorded session, oldest first: one block per message, the
    last N, each prefixed `user:` or `assistant:`. Never a raw record."""
    if (rec := _find_session(a.session)) is None:
        return 2
    if not rec.transcript:
        _say(f"no transcript recorded for {rec.id[:8]}")
        return 1
    said = _provider().transcript_text(Path(rec.transcript))
    if not said:
        _say(f"{rec.transcript}: could not be read, or its layout was not understood; "
             "nothing shown")
        return 1
    print("\n\n".join(_block(role, text) for role, text in said[-a.tail:]))
    return 0


OUTPUT_LINES = 20      # a command's output in `fairshare transcript` shows at most this many lines


def _block(role: str, text: str) -> str:
    """One message of `fairshare transcript`; a command the user ran and its output, shortened."""
    if role == "command":
        return f"user ran: {text}"
    if role == "output":
        lines = text.splitlines()
        more = len(lines) - OUTPUT_LINES
        return "output:\n" + "\n".join(lines[:OUTPUT_LINES]) + (
            f"\n… ({more} more lines)" if more > 0 else "")
    return f"{role}: {text}"


def _duration(text: str) -> float:
    """Seconds in `30m`, `3h`, `2d` (decimals allowed)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", text.strip())
    if not m or float(m[1]) <= 0:
        raise SystemExit(f"fairshare: --for takes a length such as 30m, 3h or 2d, not '{text}'")
    return float(m[1]) * {"m": 60, "h": HOUR, "d": 24 * HOUR}[m[2]]


def _midnight(now: float) -> float:
    """The start of tomorrow, local time."""
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, 0, 0, 0, 0, 0, -1))


def cmd_full_reset(a) -> int:
    """Plan a full reset the provider granted on an account for this week (decisions 29 and 42):
    fairshare cannot see held resets, so the user says. The account's week counts that much more
    room (ranking, stages, targets) until the reset is seen used or the week resets."""
    now = _now()
    if a.id is None:
        if a.cancel:
            store.drop_full_reset()
        plans = store.active_full_resets(now)
        for i, week in sorted(plans.items()):
            print(f"full reset planned on {i} until {_clock(week, now)}")
        if not plans:
            print("no full reset planned")
        return 0
    accounts = _load()[0]
    acct = next((x for x in accounts if x.id == a.id), None)
    if acct is None:
        _say(f"no account '{a.id}' (configured: {', '.join(x.id for x in accounts)})")
        return 2
    if a.cancel:
        store.drop_full_reset(a.id)
        print(f"no full reset planned on {a.id}")
        return 0
    snap, p = store.load(a.id), acct.plan
    week = p and snap and snap.windows.get(p.long_name)
    if not week or week.resets_at <= now:
        _say(f"no current weekly window known for {a.id}, so nothing to plan against "
             "(`fairshare status` asks for its usage)")
        return 2
    store.plan_full_reset(a.id, week.resets_at)
    print(f"full reset planned on {a.id}: +{FULL_RESET_PCT:.0f}% until it is used or the week "
          f"resets ({_clock(week.resets_at, now)}); `fairshare full-reset {a.id} --cancel` "
          "drops it")
    return 0


def cmd_prefer(a) -> int:
    """Prefer one account for a while: launches, and later handoffs and briefings, go to it while
    it can take work. It ends on its own (default: the end of today), so it never pins."""
    now = _now()
    if a.off:
        store.clear_preference()
        print("no preferred account; the best account is used")
        return 0
    if a.id is None:
        pref = store.preference(now)
        print(f"preferring {pref[0]} until {_clock(pref[1], now)}" if pref
              else "no preferred account")
        return 0
    accounts = _load()[0]
    if a.id not in {x.id for x in accounts}:
        _say(f"no account '{a.id}' (configured: {', '.join(x.id for x in accounts)})")
        return 2
    until = now + _duration(a.duration) if a.duration else _midnight(now)
    store.save_preference(a.id, until)
    print(f"preferring {a.id} until {_clock(until, now)}"
          + ("" if a.duration else " (--for sets how long)")
          + "; `fairshare prefer --off` ends it")
    return 0


def _tilde(p: Path, home: Path) -> str:
    return f"~/{p.relative_to(home)}" if p.is_relative_to(home) and p != home else str(p)


def _yes(question: str) -> bool:
    return input(f"{question} [y/N] ").strip().lower() == "y"


def _ask_yes(question: str) -> bool:
    """`_yes` on stderr's side of a launch; end of input is no."""
    try:
        print(f"fairshare: {question} [y/N] ", end="", file=sys.stderr)
        return input().strip().lower() == "y"
    except EOFError:
        return False


def _needs_terminal(command: str) -> int:
    _say(f"{command} asks questions and there is no terminal to answer them")
    return 2


def _by_provider(accounts: list[Account]):
    """(provider, its accounts) for each provider that has any."""
    for prov in providers.REGISTRY.values():
        if mine := [x for x in accounts if x.provider == prov.name]:
            yield prov, mine


def _provider():
    """The provider a new account joins. There is one; a second will need a flag on join."""
    (prov,) = providers.REGISTRY.values()
    return prov


def _read(p: Path) -> str | None:
    try:
        return p.read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _installed() -> str | None:
    """Absolute path of the installed `fairshare` command, as the shell would find it."""
    found = shutil.which("fairshare")
    return os.path.abspath(found) if found else None


def _need_installed(command: str) -> str:
    if not (installed := _installed()):
        raise SystemExit("fairshare: no installed `fairshare` found on PATH; install it first "
                         f"(pipx install fairshare-cli), then run `fairshare {command}` again")
    return installed


def _config_text(path: Path) -> str:
    """accounts.toml as text ("" when there is none). A file that cannot be read or parsed is
    refused, never taken for empty."""
    if not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
        tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SystemExit(f"fairshare: {path}: {e}; fix it or move it aside, then run this again")
    return text


def _edit_config(change) -> None:
    """Apply `change` (text -> text) to accounts.toml: under a lock, re-read just before writing,
    back up, write atomically, read back. Only the lines of the change differ."""
    path = store.config_path()
    with store.locked(path.with_name(path.name + ".lock")):
        old = _config_text(path)
        try:
            new = change(old)
        except ValueError as e:
            raise SystemExit(f"fairshare: {path}: {e}; nothing written")
        if new != old:
            backup = store.write_with_backup(path, new)
            print(f"Wrote {path}" + (f" (backup: {backup})" if backup else ""))


def _wire(prov, hub: Path, installed: str) -> str | None:
    """The hub's settings carry the usage hook: the installed fairshare by absolute path, then
    the user's own hook, if any (`--then`). What happened, or None when nothing changed."""
    return hub_mod.edit_shared(hub, prov.capture_file(hub_mod.shared_dir(hub)),
                               lambda text: prov.wire(text, shlex.quote(installed)), "settings")


def _wire_hub(prov, hub: Path, installed: str) -> None:
    if note := _wire(prov, hub, installed):
        print(f"usage hook: {note}")
    if note := _install_skill(prov, hub):
        print(f"skill: {note}")


def _skill_state(prov, hub: Path) -> tuple[Path, str, str | None, str]:
    """fairshare's skill in the hub: its place, the shipped text, what is there (None: nothing),
    and a word for it: current, missing, outdated or foreign (someone else's skill)."""
    dest, text = prov.skill(hub_mod.shared_dir(hub))
    there = _read(dest) if dest.exists() else None
    word = ("missing" if there is None else "current" if there == text
            else "outdated" if prov.own_skill(there) else "foreign")
    return dest, text, there, word


def _install_skill(prov, hub: Path) -> str | None:
    """Install fairshare's skill in the hub (one line), or refresh it (its diff shown first);
    another skill of that name is never touched. What happened ("installed in …", "updated …"),
    or None when it was current."""
    dest, text, there, word = _skill_state(prov, hub)
    if word == "current":
        return None
    if word == "foreign":
        return f"{dest} is not fairshare's skill; left alone"
    if there is not None:
        print(hub_mod.diff(prov, dest.name, there.encode(), text.encode(),
                           f"{dest.name} (fairshare's skill)").rstrip("\n"))

    def change(old: str | None) -> str | None:
        if old == text:
            return None
        if old is not None and not prov.own_skill(old):
            raise ValueError("not fairshare's skill")
        return text
    note = hub_mod.edit_shared(hub, dest, change, "skill")
    return f"installed in {dest}" if there is None and note == f"updated {dest}" else note


def _copy_state(prov, source: Path, account: Account, hub: Path) -> None:
    """After asking, carry over the few keys of the user's folder's state file that the
    provider allows (trust, user MCP servers, onboarding) into the new account's. The user's
    file is only read."""
    home = Path.home()
    src_path, dest = prov.state_file(source, home), prov.state_file(account.config_dir, home)
    if not src_path.exists():
        return
    try:
        src = json.loads(src_path.read_text(encoding="utf-8"))
        if not isinstance(src, dict):
            raise ValueError("not an object")
    except (OSError, UnicodeDecodeError, ValueError) as e:
        _say(f"{src_path} cannot be read ({e}); nothing copied from it")
        return

    def current() -> dict:
        if not dest.exists():
            return {}
        d = json.loads(dest.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError("not an object")
        return d

    shown = None
    try:
        while True:
            new, what = prov.merge_state(current(), src)
            if not what:
                return
            if what != shown:
                print(f"From {src_path}, {account.id} can take: {'; '.join(what)}.")
                if not _yes("Copy these?"):
                    print("  not copied")
                    return
                shown = what
            with prov.hold_state(dest):
                new, what = prov.merge_state(current(), src)
                if what != shown:
                    continue                     # it changed meanwhile: show it and ask again
                store.write_with_backup(dest, json.dumps(new, indent=2, ensure_ascii=False)
                                        + "\n", hub_mod.backup_dir(hub, account.id))
                if json.loads(dest.read_text(encoding="utf-8")) != new:
                    raise OSError(f"{dest} did not read back as written")
                print("  copied")
                return
    except (OSError, UnicodeDecodeError, ValueError) as e:
        _say(f"{dest}: {e}; nothing copied")


def _default_id(source: Path | None, taken: set[str], hub: Path) -> str:
    """The alias or folder name of `source` (as setup shows it), else the lowest free
    account-N. Never anything from the login."""
    if source is not None:
        for prov in providers.REGISTRY.values():
            for c in prov.discover(Path.home()):
                if c.config_dir.resolve() == source.resolve():
                    return c.id
        return source.name.lstrip(".")
    n = 1
    while f"account-{n}" in taken or hub_mod.account_dir(hub, f"account-{n}").exists():
        n += 1
    return f"account-{n}"


def _twins(acct: Account, st: AccountStatus, accounts: list[Account]) -> list[str]:
    """The other configured accounts signed in as the same login as `acct` (one quota)."""
    others = [a for a in accounts if a.provider == acct.provider and a.plan is not None
              and a.id != acct.id]
    return [a.id for a, s in zip(others, _probe(others))
            if s and st.identity and s.identity == st.identity]


def _resign(acct: Account, accounts: list[Account], hub: Path) -> AccountStatus | None:
    """Sign an account that is already joined in again: only the provider's own sign-in in its
    folder (with its browser), then the sign-in check. Nothing else changes. Its status when it
    is signed in as a subscription login, else None (said why)."""
    prov = providers.get(acct.provider)
    print(f"Signing in {acct.id} again: follow the sign-in the provider opens. Nothing else "
          "changes.")
    cmd, env = prov.login_command(acct.config_dir)
    if code := session.run_child(cmd, {**env, **_browser_env(hub, acct)}):
        _say(f"the sign-in did not finish (exit {code}); nothing changed")
        return None
    st = prov.account_status(acct)
    if st is None:
        _say(f"the sign-in check for {acct.id} gave no answer; `fairshare status` checks it again")
        return None
    store.record_subscription(acct.id, st.logged_in and st.usable, _now())
    if not (st.logged_in and st.usable):
        _say(f"{acct.id} is {'not a subscription login' if st.logged_in else 'not signed in'}")
        return None
    if twins := _twins(acct, st, accounts):
        _say(f"same login as {twins[0]}: one quota")
    print(f"{acct.id} is signed in")
    return st


def _ask_browser(account_id: str) -> str | None:
    """Which browser the account's sign-in opens in, as a `browser` line; None: the default."""
    profiles = browser.chrome_profiles(Path.home())
    picks = [None, *(f"{browser.CHROME}{d}" for d, _ in profiles), browser.COMMAND]
    print(f"Which browser should {account_id}'s sign-in links open in?")
    print("  1  the default browser")
    for i, (_, display) in enumerate(profiles, 2):
        print(f"  {i}  Chrome profile {display}")
    print(f"  {len(picks)}  a command (an executable that takes the link)")
    while True:
        answer = input("Choose [1]: ").strip()
        if not answer:
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(picks):
            break
    if (pick := picks[int(answer) - 1]) != browser.COMMAND:
        return pick
    while path := input("Absolute path of the command (Enter for the default browser): ").strip():
        try:
            browser.parse(browser.COMMAND + path)
            return browser.COMMAND + path
        except ValueError as e:
            print(e)
    return None


def _ask_name(where: str, default: str, taken: set[str], hub: Path) -> str:
    """A name for the account joined from `where`, asked until it is a valid id that no
    configured account and no hub folder has. The default may name a hub folder: join reuses it,
    as it does without the question."""
    while True:
        name = input(f"Name for {where} [{default}]: ").strip() or default
        if not ACCOUNT_ID.fullmatch(name):
            print(f"account id {name!r}: use letters, digits, '.', '-' or '_'")
        elif name in taken:
            print(f"{name} is already joined")
        elif name != default and hub_mod.account_dir(hub, name).exists():
            print(f"{name} is taken by a folder already in the hub")
        else:
            return name


def _same_login(account_id: str, twin: str, prov) -> str:
    """On a terminal, what to do with an account that signed in as `twin`'s login: "" (sign in
    again), "k" (keep anyway) or "n" (don't add)."""
    print(f"{account_id} signed in as the same account as {twin}, so they share one quota: "
          "keeping both adds nothing.")
    print(f"Usually the browser was still signed in to that account. Sign out on {prov.web}, "
          "or choose another browser profile, then:")
    while (choice := input("[Enter] sign in again · k = keep anyway · n = don't add "
                           ).strip().lower()) not in ("", "k", "n"):
        pass
    return choice


def _join(account_id: str | None, source: Path | None) -> int:
    """Create the account's folder in the hub with its links, run the provider's own sign-in in
    it, check who signed in, copy from the user's folder when asked, and add it to the config.
    An id already joined is only signed in again. With no id, a terminal is asked for one."""
    accounts, _, hub = _load()
    if account_id in {a.id for a in accounts}:
        acct = next(a for a in accounts if a.id == account_id)
        if source is not None:
            _say(f"{account_id} is already joined; --from is for a new account")
            return 2
        if not hub_mod.present(hub, account_id):
            _say(_no_hub(hub))
            return 1
        return 0 if _resign(acct, accounts, hub) else 1
    installed = _need_installed("join")
    prov = _provider()
    if source is not None:
        if not source.is_dir():
            _say(f"{source} is not a folder")
            return 2
        if source.resolve().is_relative_to(hub.resolve()):
            _say(f"{source} is inside the hub; name one of your own folders")
            return 2
    taken = {a.id for a in accounts}
    if account_id is None:
        account_id = _default_id(source, taken, hub)
        if _interactive():
            where = _tilde(source, Path.home()) if source is not None else "the new account"
            account_id = _ask_name(where, account_id, taken, hub)
    if not ACCOUNT_ID.fullmatch(account_id):
        _say(f"account id {account_id!r}: use letters, digits, '.', '-' or '_'")
        return 2
    if account_id in taken:
        _say(f"{account_id} is already joined (configured: {', '.join(sorted(taken))}); "
             f"`fairshare join {account_id}` signs it in again")
        return 2
    folder = hub_mod.account_dir(hub, account_id)
    if folder.exists():
        print(f"{account_id}: using the folder already in the hub, {folder}")
    for note in hub_mod.check(hub, account_id, prov):
        print(note)
    spec = _ask_browser(account_id) if _interactive() else None
    while True:                              # again while the login is another account's
        print(f"Signing in {account_id}: follow the sign-in the provider opens.")
        cmd, env = prov.login_command(folder)
        if code := session.run_child(cmd, {**env, **browser.env(hub, account_id, spec)}):
            _say(f"the sign-in did not finish (exit {code}); {account_id} not added; its folder "
                 f"stays at {folder}")
            return 1
        acct = Account(account_id, prov.name, load_plan(prov.default_plan), folder, browser=spec)
        st = prov.account_status(acct)
        if st is None:
            _say(f"the sign-in check for {account_id} gave no answer; it is added with plan "
                 f"{prov.default_plan}, and `fairshare status` checks it again")
            break
        store.record_subscription(account_id, st.logged_in and st.usable, _now())
        if not (st.logged_in and st.usable):
            _say(f"{account_id} is {'not a subscription login' if st.logged_in else 'not signed in'}"
                 f"; not added; its folder stays at {folder}")
            return 1
        if not (twins := _twins(acct, st, accounts)):
            break
        if not _interactive():
            print(f"same login as {twins[0]}: one quota")
            choice = "n"
        else:
            choice = _same_login(account_id, twins[0], prov)
        if choice == "k":
            break
        if choice == "n":
            print(f"{account_id} not added; its folder stays at {folder}")
            return 1
        spec = _ask_browser(account_id)
    if source is not None:
        settings = prov.capture_file(hub_mod.shared_dir(hub)).name
        prepare = {settings: lambda text: prov.wire(text, shlex.quote(installed)) or text}
        for note in hub_mod.seed(hub, source, account_id, prov, prepare):
            print(f"from {_tilde(source, Path.home())}: {note}")
    _wire_hub(prov, hub, installed)
    if source is not None:
        _copy_state(prov, source, acct, hub)
    plan = (st and st.plan) or prov.default_plan
    entry = {"id": account_id, "plan": plan,
             **({"from": str(source.resolve())} if source else {}),
             **({"browser": spec} if spec else {})}
    _edit_config(lambda text: with_account(text, entry))
    print(f"joined {account_id} ({plan})")
    return 0


def cmd_join(a) -> int:
    """`_join`, then, for a new account, the offer of its line in fairshare's block of aliases
    (when the joined folder has an alias, or a block exists)."""
    if _no_tool():
        return 1
    try:
        before = {x.id for x in _load()[0]}
        if code := _join(a.id, Path(a.source).expanduser() if a.source else None):
            return code
        accounts, _, hub = _load()
        for acct in [x for x in accounts if x.id not in before]:
            _offer_aliases(accounts, hub, only=acct.id)
        return 0
    except EOFError:
        return _needs_terminal("join")


def cmd_leave(a) -> int:
    """Stop routing to an account. Its folder and login stay; --logout signs it out first."""
    accounts, _, _ = _load()
    acct = next((x for x in accounts if x.id == a.id), None)
    if acct is None:
        _say(f"no account '{a.id}' (configured: {', '.join(x.id for x in accounts)})")
        return 2
    if a.logout:
        cmd, env = providers.get(acct.provider).logout_command(acct.config_dir)
        if code := session.run_child(cmd, env):
            _say(f"signing out {acct.id} failed (exit {code}); nothing changed")
            return 1
    _edit_config(lambda text: without_account(text, acct.id))
    print(f"left {acct.id}: no session is routed to it. Its folder"
          + (" stays" if a.logout else " and login stay") + f" at {acct.config_dir}")
    return 0


def _sign_in_labels(found, home: Path) -> list[str]:
    """What the sign-in check says of each of the user's own folders, all at once: "" when signed
    in with a subscription. A folder with no state file is not checked (the check would create
    one there): "sign-in unknown", as for a check that gives no answer."""
    accounts = [Account(c.id, c.provider, None, c.config_dir) for c in found]
    checked = [a for a in accounts
               if providers.get(a.provider).state_file(a.config_dir, home).exists()]
    answers = dict(zip((a.config_dir for a in checked), _probe(checked)))
    labels = []
    for a in accounts:
        st = answers.get(a.config_dir)
        labels.append("sign-in unknown" if st is None else "signed out" if not st.logged_in
                      else "not a subscription login" if not st.usable else "")
    return labels


def _setup() -> int:
    path, home = store.config_path(), Path.home()
    installed = _need_installed("setup")
    parsed = tomllib.loads(_config_text(path))
    if "hub" in parsed:
        print(f"Hub: {parsed['hub']}")
    else:
        hub_text = input(f"Hub folder (holds what every account shares) [{DEFAULT_HUB}]: ").strip()
        _edit_config(lambda text: with_hub(text, hub_text or DEFAULT_HUB))
    hub = _load()[2]
    hub_mod.accounts_dir(hub).mkdir(parents=True, exist_ok=True)    # a hub even with none joined
    if _no_tool("run `fairshare setup` again to join accounts"):
        for prov in providers.REGISTRY.values():
            _wire_hub(prov, hub, installed)
        return 1
    found = [c for prov in providers.REGISTRY.values() for c in prov.discover(home)
             if not c.config_dir.resolve().is_relative_to(hub.resolve())]
    print("Your own folders (fairshare copies from them and never changes them):" if found else
          "Found none of your own folders. Add an account with `fairshare join`.")
    joined = {a.id for a in _load()[0]}
    labels = _sign_in_labels(found, home)
    for i, (c, label) in enumerate(zip(found, labels), 1):
        print(f"  {i}  {c.id:<12} {_tilde(c.config_dir, home):<24} {c.found}"
              + (f"  ({label})" if label else "") + ("  (joined)" if c.id in joined else ""))
    # `all`: the signed-in folders first (the provider's default one leads discover's order)
    every = [c for c, label in sorted(zip(found, labels), key=lambda x: x[1] != "")]
    if found:
        seeded = dict.fromkeys(f for c in found for f in _seeded_files(providers.get(c.provider)))
        print(f"The first folder joined decides the shared {', '.join(seeded)}; "
              f"'all' joins in this order: {', '.join(c.id for c in every)}")
    answer = input("Join which? Numbers separated by spaces, 'all', or Enter for none: "
                   ) if found else ""
    words = answer.replace(",", " ").split()
    try:
        picked = every if words == ["all"] else [found[int(w) - 1] for w in words]
    except (ValueError, IndexError):
        _say(f"not a choice: {answer.strip()!r}; nothing joined")
        return 2
    for c in [c for c in picked if c.id in joined]:
        print(f"{c.id} is already joined; skipped (`fairshare join {c.id}` signs it in again)")
    failed = [c.id for c in picked if c.id not in joined and _join(None, c.config_dir) != 0]
    for prov in providers.REGISTRY.values():         # each join did this; also with none picked
        _wire_hub(prov, hub, installed)
        _offer_remote_control(prov, hub)
    _offer_aliases(_load()[0], hub)
    if failed:
        _say(f"not joined: {', '.join(failed)}")
    prov = _provider()
    print(f"start sessions with `fairshare`; plain `{prov.command}` still uses {prov.default_dir}, "
          "outside the hub")
    return 1 if failed else 0


def _offer_remote_control(prov, hub: Path) -> None:
    """Setup's one question about the provider's remote control, asked only while the shared
    settings say nothing about it: an answer already there (the user's, from the folder that
    seeded them) stands. Enter turns it on for every session on every account (one shared
    file); n leaves the file alone."""
    path = prov.capture_file(hub_mod.shared_dir(hub))
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else None
    except (OSError, UnicodeDecodeError):
        return
    if not prov.remote_control or prov.remote_controlled(text) is not None:
        return
    if input(f"Turn on {prov.remote_control} for every session? [Y/n] "
             ).strip().lower()[:1] == "n":
        print("not turned on")
    elif note := hub_mod.edit_shared(hub, path, prov.with_remote_control, "settings"):
        print(f"remote control: {note}")


def cmd_setup(_a) -> int:
    """Ask where the hub goes, then join each of the user's own folders they pick."""
    try:
        return _setup()
    except EOFError:
        return _needs_terminal("setup")


def _offer_setup() -> int:
    """Bare `fairshare` with no config: offer setup on a terminal, else say how."""
    how = f"no config at {store.config_path()}; run `fairshare setup` to set up your accounts"
    if not _interactive():
        _say(how)
        return 2
    try:
        if input("fairshare is not set up yet. Run `fairshare setup` now? [Y/n] "
                 ).strip().lower() in ("", "y", "yes"):
            return cmd_setup(None)
    except EOFError:
        pass
    _say(how)
    return 2


# --- The user's aliases (decision 31): fairshare's one block in their shell files.

def _alias_account(al: Alias, accounts: list[Account], hub: Path) -> Account | None:
    """The account an alias of the user's now stands for: the one joined from the folder it
    names; for an account joined before join recorded its folder, the one named like the alias.
    None for an alias to a folder in the hub, or to one never joined."""
    d = al.config_dir.resolve()
    if d.is_relative_to(hub.resolve()):
        return None
    return (next((a for a in accounts if a.source and a.source.resolve() == d), None)
            or next((a for a in accounts if a.source is None and a.id == al.name), None))


def _plain(al: Alias) -> bool:
    """Whether the alias runs the provider's tool with nothing but the folder."""
    return al.tool and not al.prefix and not al.args


def _exact(p: Path) -> str | None:
    """A shell file's text, every byte as it is; None when it cannot be read."""
    try:
        return p.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _alias_plan(prov, accounts: list[Account], hub: Path, home: Path, only: str | None = None
                ) -> tuple[dict[Path, tuple[list[str], list[str]]], list[str]]:
    """What fairshare's block should hold in each shell file where it would change: per file,
    its lines and what to say before asking; plus one note per alias left alone. A block keeps
    its lines, except one for an account no longer configured; it gains a line for each alias of
    the user's that starts the tool alone on a folder joined into the hub (`only`: that account's
    aliases alone), in the file where that alias is. With `only` and no such alias, each file that
    has a block gains a line named after the account, unless that name is taken."""
    ids = {a.id for a in accounts}
    found = prov.aliases(home)
    matched = [(al, acct) for al in found if (acct := _alias_account(al, accounts, hub))
               and (only is None or acct.id == only)]
    notes = []
    for al, acct in matched:
        if not _plain(al):
            where = f"alias {al.name} ({_tilde(al.rc, home)}, line {al.line})"
            notes.append(f"{where} runs something other than {prov.command}: left alone"
                         if not al.tool else
                         f"{where} passes more than the folder: left alone; to start {acct.id} "
                         "through fairshare, write it yourself: "
                         + shell.alias_line(al.name,
                                            shell.run_words(acct.id, al.prefix, al.args)))
    wanted: dict[Path, dict[str, str]] = {}               # file -> alias name -> account id
    for al, acct in matched:
        if _plain(al):
            wanted.setdefault(al.rc, {})[al.name] = acct.id
    texts = {p: t for rc in prov.rc_files if (t := _exact(p := home / rc)) is not None}
    if only is not None and not matched:
        free = (only not in set().union(*map(shell.defined, texts.values()))
                and shutil.which(only) is None)
        for path, text in texts.items():
            if not _has_block(text):
                continue
            if free:
                wanted.setdefault(path, {})[only] = only
            else:
                notes.append(f"{_tilde(path, home)}: no alias added for {only}, the name is "
                             "taken; add one to fairshare's block yourself: "
                             + shell.alias_line("NAME", shell.run_words(only)))
    plan = {}
    for path, text in texts.items():
        names = dict(wanted.get(path, {}))
        if not names and not _has_block(text):
            continue
        try:
            current, start = shell.block_lines(text) or [], shell.start_line(text)
        except ValueError as e:
            notes.append(f"{_tilde(path, home)}: {e}; not changed")
            continue
        lines = []
        for line in current:
            name, acct_id = shell.entry(line)
            if name in names:
                lines.append(shell.alias_line(name, shell.run_words(names.pop(name))))
            elif acct_id is None or acct_id in ids:
                lines.append(line)
        lines += [shell.alias_line(n, shell.run_words(i)) for n, i in names.items()]
        mine = [al for al in found if al.rc == path and al.name in shell.names(lines)]
        if start is not None:
            notes += [f"alias {al.name} ({_tilde(path, home)}, line {al.line}) comes after "
                      "fairshare's block, so it still wins: run `fairshare aliases --remove`, "
                      "then `fairshare aliases`" for al in mine if al.line > start]
        if shell.with_block(text, lines) == text:
            continue
        over = [al for al in mine if start is None or al.line < start]
        say = [f"It makes {', '.join(sorted(shell.names(lines)))} start {prov.tool} through "
               "fairshare, on the hub's accounts."]
        if over:
            say.append("It overrides your own alias "
                       + ", ".join(f"{al.name} (line {al.line})" for al in over)
                       + " above it; your lines stay as they are.")
        plan[path] = (lines, say)
    return plan, notes


def _has_block(text: str | None) -> bool:
    """Whether a shell file's text holds fairshare's block (or a broken one)."""
    try:
        return text is not None and shell.span(text) is not None
    except ValueError:
        return True


def _edit_shell_file(path: Path, change, home: Path, say: list[str]) -> bool:
    """Show the diff `change` (text -> text) makes to the user's shell file `path` (fairshare's
    lines only: no line of the user's is shown), say `say`, then ask; Enter is yes. Back the file
    up beside it first. A link (a dotfile manager's), a file that cannot be written, or no
    terminal: never written; what to paste, or remove, is printed instead. True when written."""
    name = _tilde(path, home)
    if (old := _exact(path)) is None:
        _say(f"{name} cannot be read as text; not changed")
        return False
    try:
        new = change(old)
    except ValueError as e:
        _say(f"{name}: {e}; not changed")
        return False
    if new == old:
        return False
    why = ("is a link (a dotfile manager's?)" if path.is_symlink() else
           "cannot be written" if not (os.access(path, os.W_OK)
                                       and os.access(path.parent, os.W_OK)) else
           None if _interactive() else "needs a yes on a terminal")
    if why:
        s = shell.span(new)
        how = (f"paste this at its end, replacing any block of fairshare's there:\n"
               f"{new[s[0]:s[1]]}" if s else
               f"remove the lines from `{shell.START}` to `{shell.END}`.")
        if not path.is_symlink() and why.startswith("needs"):
            how = f"run `fairshare aliases{'' if s else ' --remove'}` on a terminal, or {how}"
        print(f"{name} {why}: not changed. To apply it, {how}".rstrip("\n"))
        return False
    print("".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), name, name,
                                       n=0)).rstrip("\n"))
    for line in say:
        print(line)
    try:
        if input(f"Change {name}? [Y/n] ").strip().lower()[:1] == "n":
            print(f"{name} not changed")
            return False
    except EOFError:
        print(f"{name} not changed")
        return False
    if _exact(path) != old:
        _say(f"{name} changed while asking; not changed (run `fairshare aliases` again)")
        return False
    backup = store.write_with_backup(path, new)
    print(f"Wrote {name}" + (f" (backup: {_tilde(backup, home)})" if backup else "")
          + f"; new shells use it, `source {name}` updates this one")
    return True


def _offer_aliases(accounts: list[Account], hub: Path, only: str | None = None) -> bool:
    """Say the notes and offer each shell file's block as `_alias_plan` builds it. False when
    there was nothing to offer."""
    prov, home = _provider(), Path.home()
    plan, notes = _alias_plan(prov, accounts, hub, home, only)
    for note in notes:
        print(note)
    for path, (lines, say) in plan.items():
        _edit_shell_file(path, lambda text, lines=lines: shell.with_block(text, lines), home,
                         say)
    return bool(plan)


def cmd_aliases(a) -> int:
    """Offer fairshare's block of aliases in the user's shell files, so their old per-account
    aliases start the hub's accounts; --remove takes the block out. Both ask, per file, and do
    nothing when nothing would change."""
    accounts, _, hub = _load()
    prov, home = _provider(), Path.home()
    if a.remove:
        files = [p for rc in prov.rc_files if _has_block(_exact(p := home / rc))]
        for path in files:
            _edit_shell_file(path, shell.without_block, home, [])
        if not files:
            print("no fairshare block in your shell files; nothing to remove")
        return 0
    if not _offer_aliases(accounts, hub):
        print("nothing to change in your shell files")
    return 0


def _seeded_files(prov) -> list[str]:
    """The provider's shared files that the first folder copied decides (a later one's are only
    shown as a diff): neither folders nor append-only `.jsonl` logs."""
    return [i for i in prov.shared if not i.endswith("/") and not i.endswith(".jsonl")]


def _merge_back_prompt(prov, shared: Path, folders: list[str]) -> str:
    """What join copied in, as a prompt that copies it back: never what join never copies
    (`not_copied`) nor fairshare's own skill."""
    dirs = [i.rstrip("/") + "/" for i in prov.shared if i.endswith("/")
            and i not in prov.not_copied]
    logs = [i for i in prov.shared if i.endswith(".jsonl")]
    files = _seeded_files(prov)
    skill = prov.skill(shared)[0].parent.relative_to(shared).as_posix() + "/"
    return "\n".join([
        f"fairshare kept my {prov.name} history and settings in one shared folder, {shared}.",
        "Merge it back into my own config folders ("
        + (", ".join(folders) if folders else "ask me which") + ") without losing anything:",
        f"- folders ({', '.join(dirs)}): copy every file my folder lacks, except {skill}",
        "  (fairshare's own skill); when a file is in both with different content, keep both",
        "  and give the incoming one a new name;",
        f"- {', '.join(logs)}: append the lines my file lacks, in their order;",
        f"- {', '.join(files)}: show me the differences and ask before changing anything.",
        f"Never delete or change anything in {shared}, never open or copy a login file, and show",
        "me the plan and wait for my yes before you change anything."])


def cmd_uninstall(_a) -> int:
    """Changes nothing: says where everything is, how to remove fairshare, and gives a prompt
    for the user's own agent to merge the hub's history back into their own folders."""
    path, home = store.config_path(), Path.home()
    hub, accounts = None, []
    if path.exists():
        try:
            accounts, _, hub = load_accounts(path)
        except ConfigError as e:
            print(f"{path}: {e}")
    print("fairshare never changed your own folders, so there is nothing to undo in them.")
    print(f"Config: {path}" + ("" if path.exists() else " (none)"))
    if olds := sorted(p.name for p in path.parent.glob(path.name + ".bak-fairshare-*")):
        print(f"  backups of it, beside it: {', '.join(olds)}")
    print(f"State (usage snapshots, session records and checkpoint notes): {store.state_dir()}")
    for prov in providers.REGISTRY.values():
        for rc in [rc for rc in prov.rc_files if _has_block(_exact(home / rc))]:
            print(f"Shell file ~/{rc}: holds fairshare's block of aliases; "
                  "`fairshare aliases --remove` takes it out (with a backup beside it)")
    if hub is not None:
        shared = hub_mod.shared_dir(hub)
        print(f"Hub: {hub}" + ("" if hub.exists() else " (not created)"))
        held = sorted(p.name + "/" * p.is_dir() for p in shared.iterdir()) if shared.is_dir() else []
        print(f"  shared: {', '.join(held) or 'nothing'}")
        configured = {a.id for a in accounts}
        folders = sorted(p.name for p in (hub / "accounts").iterdir()) \
            if (hub / "accounts").is_dir() else []
        print("  accounts: " + (", ".join(f"{i}{'' if i in configured else ' (left)'}"
                                          for i in folders) or "none"))
        if folders:
            print("  each stays signed in (on macOS, one keychain entry per folder) when the hub "
                  "is deleted; `fairshare leave --logout <id>` signs one out first")
        backups = hub / "backups"
        print(f"  backups: {len(list(backups.iterdir())) if backups.is_dir() else 0} "
              "folder(s) of things fairshare moved aside")
    print("To remove the installed fairshare: pipx uninstall fairshare-cli (or however you installed "
          "it). The config, the state and the hub stay until you delete them yourself.")
    if hub is not None:
        for prov in providers.REGISTRY.values():
            mine = [_tilde(c.config_dir, home) for c in prov.discover(home)]
            print("To bring the hub's history back into your own folders, give your own agent "
                  "this prompt:\n")
            print(_merge_back_prompt(prov, hub_mod.shared_dir(hub), mine))
    return 0


def _runs(runner: tuple[str, ...]) -> bool:
    """Whether the fairshare command `runner` starts and answers --help."""
    try:
        return subprocess.run([*runner, "--help"], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def cmd_doctor(a) -> int:
    """Read-only checks; with --fix, repairs first (one line each), then the checks. Exit 0 when
    everything ends fixed."""
    if a.hub and not a.fix:
        _say("--hub goes with --fix")
        return 2
    if not a.fix:
        return _doctor()
    fixed = _fix(Path(a.hub).expanduser() if a.hub else None)
    print()
    return 0 if _doctor() == 0 and fixed else 1


def _show(prov, item: str, old: str | None, new: str, name: str) -> None:
    print(hub_mod.diff(prov, item, (old or "").encode(), new.encode(), name).rstrip("\n"))


def _fix(hub_arg: Path | None) -> bool:
    """doctor --fix: find a moved hub (asking, or --hub), run the start check for every account,
    rewire a stale usage hook, offer to rename the old hub path in the shared settings, and after
    a move run the sign-in check. One line per fix; True when nothing is left to do."""
    left = []

    def report(ok: bool, text: str) -> None:
        print(f"{'fixed' if ok else 'FAIL '}  {text}")
        if not ok:
            left.append(text)

    path = store.config_path()
    try:
        accounts, _, hub = load_accounts(path)
    except (ConfigError, OSError) as e:
        report(False, f"{path.name}: {e}; fix it first")
        return False
    old = None
    if not hub_mod.present(hub):
        new = hub_arg
        if new is None and _interactive():
            while True:
                try:
                    answer = input(f"No hub at {hub}. Where is it now? (Enter to stop) ").strip()
                except EOFError:
                    break
                if not answer:
                    break
                if hub_mod.present(Path(answer).expanduser()):
                    new = Path(answer).expanduser()
                    break
                print(f"{answer} holds no shared/ and accounts/ folders")
        if new is None:
            report(False, f"no hub at {hub}; run `fairshare doctor --fix --hub PATH` with where "
                          "it is now")
            return False
        if not hub_mod.present(new):
            report(False, f"{new} holds no shared/ and accounts/ folders; nothing changed")
            return False
        new = Path(os.path.abspath(new))
        _edit_config(lambda text: with_hub(text, str(new)))
        report(True, f"hub: now {new} (was {hub})")
        old, hub = hub, new
        accounts = _load()[0]
    elif hub_arg is not None and Path(os.path.abspath(hub_arg)) != hub:
        print(f"note   the hub at {hub} is there; --hub {hub_arg} not used")
    for prov, mine in _by_provider(accounts):
        for acct in mine:
            try:
                for note in hub_mod.check(hub, acct.id, prov):
                    report(True, note)
            except OSError as e:
                report(False, f"{acct.id}: cannot repair its folder in the hub ({e})")
    installed = _installed()
    for prov, _mine in _by_provider(accounts):
        settings = prov.capture_file(hub_mod.shared_dir(hub))
        text = _read(settings)
        if installed is None:
            report(False, "no installed `fairshare` on PATH; the usage hook cannot be rewired")
        else:
            try:
                if new_text := prov.wire(text, shlex.quote(installed)):
                    _show(prov, settings.name, text, new_text, f"{settings.name} (rewired)")
                    note = _wire(prov, hub, installed)
                    report(note is not None and note.startswith("updated"),
                           f"usage hook: {note or 'unchanged'}")
            except ValueError as e:
                report(False, f"usage hook: {settings} {e}; left as it is")
        if (_skill_state(prov, hub)[3]) != "current":
            note = _install_skill(prov, hub)
            report(bool(note and note.startswith(("updated", "installed"))), f"skill: {note}")
        if old is not None:
            text = _read(settings)
            try:
                new_text, places = prov.repath(text, str(old), str(hub)) if text else (None, [])
            except ValueError as e:
                report(False, f"{settings}: {e}; it may still name the old hub")
                continue
            if not places:
                continue
            _show(prov, settings.name, text, new_text, f"{settings.name} (old hub path renamed)")
            yes = _interactive() and _ask_yes(f"{settings.name} names the old hub in "
                                              f"{', '.join(places)}. Rename it?")
            note = yes and hub_mod.edit_shared(hub, settings,
                                               lambda t: prov.repath(t, str(old), str(hub))[0],
                                               "settings")
            if note and note.startswith("updated"):
                report(True, f"old hub path renamed in {', '.join(places)}: {note}")
            else:
                report(False, f"{settings.name} still names the old hub in {', '.join(places)}"
                       + (f" ({note})" if note else ""))
    if old is not None:                   # a moved login may read as signed out (keychain entries)
        planned = [a for a in accounts if a.plan is not None and a.provider in providers.REGISTRY]
        for a, st in zip(planned, _probe(planned)):
            if st is not None and not st.logged_in:
                report(False, f"{a.id} is signed out after the move; `fairshare join {a.id}` "
                              "signs it in again")
    return not left


def _usage_check(a: Account, use: dict[str, Window] | str | None) -> str:
    """doctor's line for one account's usage probe: what it read (names and a count, never a
    value), why it failed, or that it is off."""
    if use is None:
        return "usage probe off (usage_args = [])"
    if isinstance(use, str):
        return f"usage probe failed ({use})"
    plain = sorted(k for k in use if not window_model(k))
    models = len(use) - len(plain)
    read = [*plain, *([f"{models} model week{'s' * (models != 1)}"] if models else [])]
    return (f"usage probe answers ({', '.join(read)}), "
            + ("local command" if a.usage_args is None else "with usage_args"))


def _doctor() -> int:
    """One line per check, read-only. Safe to paste: account ids and plan names only."""
    failed = []

    def check(ok: bool, text: str) -> None:
        print(f"{'pass' if ok else 'FAIL'}  {text}")
        if not ok:
            failed.append(text)

    def warn(text: str) -> None:
        print(f"warn  {text}")

    for prov in providers.REGISTRY.values():
        found = prov.find_binary() is not None
        check(found, f"{prov.name}: command " + (f"found, version {prov.version() or 'unknown'}"
                                                 if found else "not found on PATH"))
    accounts: list[Account] = []
    hub = None
    path = store.config_path()
    if not path.exists():
        check(False, "accounts.toml not found (run `fairshare setup`)")
    else:
        try:
            accounts, _, hub = load_accounts(path)
            old = [k for k in tomllib.loads(path.read_text()).get("policy", {})
                   if k in RETIRED_POLICY]
            if old:
                warn(f"{path.name}: [policy] {', '.join(old)} no longer used; you may remove "
                     f"{'it' if len(old) == 1 else 'them'}")
        except ConfigError as e:
            check(False, f"{path.name}: {e} (fix it, or move it aside and run `fairshare setup`)")
    if hub is not None and not hub_mod.present(hub):
        check(False, "no hub at the configured path; if you moved it, run `fairshare doctor --fix`")
        accounts = []                 # a sign-in check would create folders at the old path
    checkable = [a for a in accounts if a.plan is not None and a.provider in providers.REGISTRY]
    answers = iter(_check(checkable, _now()))
    for a in accounts:
        if a.plan is None:
            check(False, f"{a.id}: {a.plan_error}")
        elif a.provider not in providers.REGISTRY:
            check(False, f"{a.id}: unknown provider {a.provider}")
        else:
            st, use = next(answers)
            until = (f" until {time.strftime('%Y-%m-%d', time.localtime(st.expires_at))}"
                     if st and st.expires_at else "")
            how = ("answers: " + ("signed out" if not st.logged_in else
                                  "not a subscription login" if not st.usable else
                                  f"signed in{until}, plan {st.plan or a.plan.name}")
                   ) if st else "gave no answer"
            check(st is not None, f"{a.id}: sign-in check {how}")
            check(not isinstance(use, str), f"{a.id}: {_usage_check(a, use)}")
            check(*(lambda ok, text: (ok, f"{a.id}: {text}"))(
                *providers.get(a.provider).check_state(a.config_dir)))
    callers: dict[tuple[str, ...], list[str]] = {}
    for prov, _mine in _by_provider(accounts):
        text = _read(prov.capture_file(hub_mod.shared_dir(hub)))
        cap = prov.wired(text)
        check(cap is not None, f"{prov.name}: usage hook in the hub "
              + ("calls fairshare capture" if cap else "does not call fairshare capture "
                                                       "(run `fairshare setup`)"))
        if cap:
            callers.setdefault(cap.runner, []).append(prov.name)
        runner = prov.hooked(text)
        check(runner is not None, f"{prov.name}: hooks in the hub ({', '.join(HOOKS)}) "
              + ("call fairshare hook" if runner else "do not all call fairshare hook "
                                                     "(run `fairshare doctor --fix`)"))
        if runner and runner not in callers:
            callers[runner] = []
        where, _, _, word = _skill_state(prov, hub)
        check(word == "current", f"{prov.name}: skill in the hub is " + {
            "current": "current", "missing": "missing (run `fairshare doctor --fix`)",
            "outdated": "outdated (run `fairshare doctor --fix`)",
            "foreign": f"not fairshare's: {where.parent.name}/ holds another skill"}[word])
    for prov, _mine in _by_provider(accounts):
        good, home = [], Path.home()
        for al in prov.aliases(home):
            if (acct := _alias_account(al, accounts, hub)) is None:
                continue
            text = _read(al.rc) or ""
            try:
                lines, start = shell.block_lines(text) or [], shell.start_line(text)
            except ValueError:
                lines, start = [], None
            if al.name in shell.names(lines) and start > al.line:
                good.append(al.name)
            else:
                warn(f"{prov.name}: alias {al.name} in {_tilde(al.rc, home)} still starts "
                     f"{prov.tool} on your own folder, not on {acct.id}'s in the hub "
                     "(run `fairshare aliases`)")
        if good:
            check(True, f"{prov.name}: your aliases {', '.join(good)} start the hub's accounts")
    if not callers and (installed := _installed()):
        callers[(installed,)] = []
    if not callers:
        check(False, "fairshare command not found on PATH")
    for runner, names in callers.items():
        who = f"called by the {', '.join(names)} usage hook" if names else "installed"
        check(_runs(runner), f"fairshare command ({who}) runs")
    return 1 if failed else 0


def _positive(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"a whole number of 1 or more, not {text!r}")
    return int(text)


def _carry_flags(p: argparse.ArgumentParser) -> None:
    """The flags of every verb that starts a session in place of another (D3)."""
    p.add_argument("--model", help="start on this model (default: the session's latest)")
    p.add_argument("--effort", help="at this effort level (default: the session's latest)")
    p.add_argument("-a", "--account", metavar="ID", help="on this account, skipping the ranking")


def _run_args(parser: argparse.ArgumentParser, rest: list[str]) -> argparse.Namespace:
    """`run [-a ID | --account ID] [--] ARGS...`. Only a leading -a/--account is fairshare's;
    everything else goes to the provider unchanged (it takes a prompt as its first argument, so a
    positional id or argparse's own option handling would not do)."""
    account = None
    if rest[:1] in (["-a"], ["--account"]):
        if len(rest) < 2:
            parser.error("run: --account needs an id")
        account, rest = rest[1], rest[2:]
    elif rest and rest[0].startswith("--account="):
        account, rest = rest[0].partition("=")[2], rest[1:]
    return argparse.Namespace(account=account, args=rest[1:] if rest[:1] == ["--"] else rest)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fairshare", description=__doc__)
    p.add_argument("-v", "--version", action="version", version=f"fairshare {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    stp = sub.add_parser("status", help="the accounts, their usage, the choice and the live "
                         "sessions; --json: the same as one JSON object")
    stp.add_argument("--json", action="store_true", help="print one JSON object, nothing else")
    stp.set_defaults(f=cmd_status)
    cp = sub.add_parser("capture", help="the usage hook; the account is the session's own folder")
    cp.add_argument("account", nargs="?", help=argparse.SUPPRESS)   # the form before the hub
    cp.add_argument("--then", help="the user's own command for this hook, run after recording")
    cp.set_defaults(f=cmd_capture)
    sub.add_parser("run", help="start a session on the best account (also: no command at all, "
                   "outside a session; inside one that is `status`); "
                   "`run [-a ID] [--] ARGS...` passes ARGS to the provider unchanged")
    pp = sub.add_parser("prefer", help="prefer one account for a while (default: the rest of "
                        "today); with no id, show the current preference")
    pp.add_argument("id", nargs="?")
    pp.add_argument("--for", dest="duration", metavar="LENGTH", help="e.g. 30m, 3h, 2d")
    pp.add_argument("--off", action="store_true", help="end the preference now")
    pp.set_defaults(f=cmd_prefer)
    fp = sub.add_parser("full-reset", help="say you will use a full reset the provider granted "
                        "on an account this week, so it counts as room until it is used; with no "
                        "id, show the plans")
    fp.add_argument("id", nargs="?")
    fp.add_argument("--cancel", action="store_true", help="drop the plan (every plan, with no id)")
    fp.set_defaults(f=cmd_full_reset)
    sub.add_parser("setup", help="choose the hub and join your own folders"
                   ).set_defaults(f=cmd_setup)
    jp = sub.add_parser("join", help="add an account: sign in to it in its own hub folder")
    jp.add_argument("id", nargs="?", help="default: the --from folder's alias or name, "
                                          "else account-N")
    jp.add_argument("--from", dest="source", metavar="FOLDER",
                    help="copy (never move) history and settings from one of your own folders")
    jp.set_defaults(f=cmd_join)
    lp = sub.add_parser("leave", help="stop routing to an account; its folder and login stay")
    lp.add_argument("id")
    lp.add_argument("--logout", action="store_true", help="also sign that account out")
    lp.set_defaults(f=cmd_leave)
    al = sub.add_parser("aliases", help="make your own per-account aliases start the hub's "
                        "accounts: one block at the end of your shell file, shown and asked")
    al.add_argument("--remove", action="store_true", help="take that block out")
    al.set_defaults(f=cmd_aliases)
    sub.add_parser("uninstall", help="say how to remove fairshare; changes nothing"
                   ).set_defaults(f=cmd_uninstall)
    kp = sub.add_parser("pickup", help="continue the same session, under its own id, on the "
                        "first other account that can take the work (inside a session: this one; "
                        "from a terminal with no SESSION: pick from a list)")
    kp.add_argument("session", nargs="?", metavar="SESSION", help="a session id or its start")
    kp.add_argument("--bg", action="store_true", help="in the background, with no terminal")
    _carry_flags(kp)
    kp.set_defaults(f=cmd_pickup)
    hq = sub.add_parser("handoff", help="inside a session: a checkpoint, then a fresh session on "
                        "the first account that can take the work, its own included, which "
                        "reads it first; this session's workers move there too; with no such "
                        "account it waits for one (with no NOTE, the launcher has the session "
                        "write it)")
    hq.add_argument("note", nargs="?", metavar="NOTE", help="what was done, what is next, open "
                    "decisions, files touched")
    _carry_flags(hq)
    hq.set_defaults(f=cmd_handoff)
    sw = sub.add_parser("switch", help="inside a session: stop it and start a fresh one on the "
                        "best account, with nothing carried over but the folder, the model and "
                        "the effort")
    _carry_flags(sw)
    sw.set_defaults(f=cmd_switch)
    tp = sub.add_parser("transcript", help="show what a recorded session said, as text")
    tp.add_argument("session", metavar="SESSION", help="a session id or its start")
    tp.add_argument("--tail", type=_positive, default=40, metavar="N",
                    help="the last N messages (default 40)")
    tp.set_defaults(f=cmd_transcript)
    sp = sub.add_parser("trust", help="copy folder trust from an account that has it to the "
                        "accounts that lack it (never creates trust)")
    sp.add_argument("path", nargs="?", metavar="PATH", help="default: the current folder")
    sp.set_defaults(f=cmd_trust)
    wp = sub.add_parser("worker", help="inside a session: start a background worker session, "
                        "or --remove one")
    wp.add_argument("--account", metavar="ID", help="default: the best account")
    wp.add_argument("--name", help="the task in a few words, unique across every recorded "
                    "worker: e.g. fs-watch-stops (required to start one)")
    wp.add_argument("--model", help="the worker's model, fitted to its task (required to "
                    "start one)")
    wp.add_argument("--effort", help="its effort level; `none` for a model without one "
                    "(required to start one)")
    wp.add_argument("--remove", metavar="NAME", help="instead of starting one: remove this "
                    "session's worker NAME (or its session id) once you are done with it, and "
                    "`watch` says no more of it; refused when that would lose unpushed work")
    wp.add_argument("prompt", metavar="PROMPT", nargs="?")
    wp.set_defaults(f=cmd_worker)
    cq = sub.add_parser("checkpoint", help="inside a session: note where it stands; "
                        "--request asks workers for one, --show prints a note")
    cq.add_argument("text", nargs="?", metavar="TEXT")
    one = cq.add_mutually_exclusive_group()
    one.add_argument("--request", metavar="SESSION|NAME|all",
                     help="ask a worker (or all of this session's) for a checkpoint")
    one.add_argument("--show", metavar="SESSION|NAME", help="print a session's checkpoint note")
    cq.set_defaults(f=cmd_checkpoint)
    ap = sub.add_parser("watch", help="inside a session: wait until something concerns it "
                        "(the handoff stage, its workers), then say what")
    ap.add_argument("--timeout", type=_positive, metavar="SECONDS",
                    help="give up after this long: `nothing happened`")
    ap.set_defaults(f=cmd_watch)
    rp = sub.add_parser("probe", help=argparse.SUPPRESS)  # capture starts it in the background
    rp.add_argument("id")
    rp.set_defaults(f=cmd_probe)
    hp = sub.add_parser("hook", help=argparse.SUPPRESS)   # fairshare's own hooks call it
    hp.add_argument("name")
    hp.set_defaults(f=cmd_hook)
    dp = sub.add_parser("doctor", help="check the setup, read-only; --fix repairs what it can")
    dp.add_argument("--fix", action="store_true", help="repair: find a moved hub, relink, rewire")
    dp.add_argument("--hub", metavar="PATH", help="with --fix: where the hub is now")
    dp.set_defaults(f=cmd_doctor)
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] in (["-v"], ["--version"]):
        print(f"fairshare {__version__}")
        return 0
    if not argv and not store.config_path().exists():
        return _offer_setup()
    if not argv and _provider().current_session():       # never a start, nor the session's end
        _say("inside a session, this is `fairshare status`; `fairshare switch` ends the session "
             "for a fresh one")
        argv = ["status"]
    if not argv or argv[0] == "run":
        return cmd_run(_run_args(p, argv[1:]))
    if argv[0] not in sub.choices and argv[0] in _provider().subcommands:
        return cmd_run(_run_args(p, argv))               # refused: it names no account
    if argv[0] not in sub.choices and argv[0] not in ("-h", "--help"):
        verb = "switch" if argv[0][:1] == "-" and _provider().current_session() else "run"
        _say(f"'{argv[0]}' is not a command; did you mean: fairshare {verb} {shlex.join(argv)}")
        return 2
    a = p.parse_args(argv)
    if a.cmd == "worker" and not a.remove and (missing := [
            f for f, v in (("--name", a.name), ("--model", a.model), ("--effort", a.effort),
                           ("PROMPT", a.prompt)) if v is None]):
        wp.error(f"the following arguments are required: {', '.join(missing)} (or --remove NAME)")
    return a.f(a)


if __name__ == "__main__":
    sys.exit(main())
