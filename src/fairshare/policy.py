"""The routing rule. Pure: accounts + snapshots + now in, ranked verdicts out. No I/O."""
from __future__ import annotations

import math
from dataclasses import dataclass, replace

from .model import Account, Snapshot, Tuning

HOUR = 3600.0

# The two stages of a working session. Room is counted in percent of a Pro short window, on both
# windows (the week by `Plan.per_short`), so one amount means the same work on every plan.
HANDOFF_ROOM = 10.0         # room at or below which a main session hands off
RESET_SOON_S = 30 * 60.0    # a limit lifting this soon is waited out: no handoff
TARGET_ROOM = 30.0          # room a move target needs when its limit lifts an hour or more away


@dataclass(frozen=True)
class Verdict:
    account: Account
    eligible: bool                  # False = near or at a limit; the CLI reports it, ranking
                                    # ignores it
    score: float                    # budget units to burn per hour to use the long window fully,
                                    # scaled down while the short window is nearly full; a spent
                                    # window (week or short) is -(hours until the later of them
                                    # resets), below any usable account
    reason: str
    usable_in: float                # hours until it is eligible again; 0 when eligible now


def _dur(hours: float, digits: int = 0) -> str:
    """A time to reset for people: minutes under an hour, else hours."""
    return f"{max(0, round(hours * 60))}m" if hours < 1 else f"{hours:.{digits}f}h"


def evaluate(acct: Account, snap: Snapshot | None, now: float, t: Tuning) -> Verdict:
    """`acct.refill`: percent of the long window the user will refill before it resets (a planned
    full reset), counted as room left. The week is then worked to its limit (100%, not
    `long_exhausted_pct`), where the user lifts it; at the limit it is spent until the refill
    shows. So is the short window when its limit is the one the user lifts (`_short_refill`)."""
    p = acct.plan
    wins = snap.windows if snap else {}
    short, long_ = wins.get(p.short_name), wins.get(p.long_name)
    # A window past its reset has rolled over: treat as unused.
    if short and short.resets_at <= now:
        short = None
    if long_ and long_.resets_at <= now:
        long_ = None

    short_used = short.used_pct if short else 0.0
    short_in = (short.resets_at - now) / HOUR if short else None
    long_used = long_.used_pct if long_ else 0.0
    long_in = (long_.resets_at - now) / HOUR if long_ else p.long_hours  # unknown = a fresh window
    score = p.capacity * (100.0 - long_used + acct.refill) / max(long_in, t.min_hours)

    # A spent window is a fact, not a preference: nothing usable until it resets. The line is
    # the week's for both: a short window that full takes no work, however soon it resets.
    exhausted = long_used >= (100.0 if acct.refill else t.long_exhausted_pct)
    lifted = bool(_short_refill(acct, snap, now))
    spent = short_used >= (100.0 if lifted else t.long_exhausted_pct)
    # Nearly full, not spent and not about to reset: only the unused part of that window is usable.
    hot = (not spent and not lifted and short_used >= t.short_hot_pct
           and (short_in or 0) >= t.grace_hours)
    if hot:
        score *= (100.0 - short_used) / 100.0
    if exhausted or spent:
        score = -max(long_in if exhausted else 0.0, short_in if spent else 0.0)
    if long_ is None and not spent:
        why = f"no active {p.long_name} window, assumed fresh"
    elif (hot or spent) and not exhausted:
        why = f"{p.short_name} {short_used:.0f}% used, resets in {_dur(short_in, 1)}"
    else:
        why = f"{p.long_name} {long_used:.0f}% used, resets in {_dur(long_in)}"
    if acct.refill:   # the refill is not there yet: say what is, for a job bigger than that
        why += (f", +{acct.refill:.0f}% planned ({max(0.0, 100.0 - long_used):.0f}% left until it "
                "is used)")
    # A hot short window stops counting once its reset is within the grace period; a spent one
    # counts until it resets.
    usable_in = max(short_in - t.grace_hours if hot else 0.0, short_in if spent else 0.0,
                    long_in if exhausted else 0.0)
    return Verdict(acct, not (hot or spent or exhausted), score, why, usable_in)


def rank(accounts: list[Account], snaps: dict[str, Snapshot], now: float,
         t: Tuning = Tuning()) -> list[Verdict]:
    """Best first: highest score, ties by id. The grace hour holds only while no account is
    eligible without it: what is left of a nearly full window lasts minutes, so a session started
    there soon stops at its limit and waits, while another account could work now. Likewise an
    account in its handoff stage (`handoff_due`) takes no session while another eligible one is
    not: a session started there would be told to hand off at once. It is usable again when the
    window that binds it resets."""
    vs = [evaluate(a, snaps.get(a.id), now, t) for a in accounts]
    firm = [evaluate(a, snaps.get(a.id), now, replace(t, grace_hours=0.0)) for a in accounts]
    if any(f.eligible for f in firm):
        vs = [f if v.eligible else v for v, f in zip(vs, firm)]
    leaving = {v.account.id for v in vs
               if v.eligible and handoff_due(v.account, snaps.get(v.account.id), now)}
    if any(v.eligible and v.account.id not in leaving for v in vs):
        vs = [replace(v, eligible=False,
                      usable_in=_lifts_in(v.account, snaps.get(v.account.id), now))
              if v.account.id in leaving else v for v in vs]
    return sorted(vs, key=lambda v: (-v.score, v.account.id))


def _lifts_in(acct: Account, snap: Snapshot | None, now: float) -> float:
    """Hours until the window that binds the account's room resets; 0 when none binds."""
    at = room(acct, snap, now)[1]
    return max(0.0, (at - now) / HOUR) if at is not None else 0.0


def spread(verdicts: list[Verdict], running: dict[str, int], close: float) -> list[Verdict]:
    """Of the eligible accounts scoring within `close` (a fraction) of the best eligible one, the
    one with the fewest sessions `running` (by account id) goes where that best one was; ties keep
    the ranking. Sessions started close together then do not all draw on one account, which the
    score alone cannot see: their usage shows only once they work."""
    eligible = [v for v in verdicts if v.eligible]
    if not eligible:
        return verdicts
    near = [v for v in eligible if v.score >= eligible[0].score * (1 - close)]
    pick = min(near, key=lambda v: running.get(v.account.id, 0))
    out = [v for v in verdicts if v is not pick]
    out.insert(verdicts.index(eligible[0]), pick)
    return out


def prefer(verdicts: list[Verdict], account_id: str) -> list[Verdict]:
    """The user's preferred account first while it is eligible; otherwise the ranking as is."""
    chosen = [v for v in verdicts if v.account.id == account_id and v.eligible]
    return chosen + [v for v in verdicts if v not in chosen]


def versus(first: Verdict, others: list[Verdict]) -> str:
    """Why `first` goes before the next account that can take work, for a reader who sees only
    percentages: the rule and both reasons. Empty when no other account can take work."""
    second = next((v for v in others if v.eligible and v is not first), None)
    if second is None:
        return ""
    a, b = first.account.id, second.account.id
    if first.score >= second.score:
        rule = (f"score {first.score:.2f} vs {second.score:.2f}: room left per hour until it "
                "resets, so room that would expire unused is spent first")
    else:
        rule = (f"score {first.score:.2f} vs {second.score:.2f}, close enough that the one with "
                "fewer sessions running, or the preferred one, goes first")
    return f"{a} before {b} ({rule}); {a}: {first.reason}; {b}: {second.reason}"


def _short_refill(acct: Account, snap: Snapshot | None, now: float) -> float:
    """The planned full reset (`acct.refill`) as room in the short window, which it refills too:
    only when less than TARGET_ROOM of the week would be left behind the short limit. No session
    could then come back once that window resets, so the user lifts this limit; with more of the
    week left, a reset there would waste it."""
    p, wins = acct.plan, snap.windows if snap else {}
    week, short = wins.get(p.long_name), wins.get(p.short_name)
    if not (acct.refill and p.per_short and week and short and min(
            week.resets_at, short.resets_at) > now):
        return 0.0
    behind = (100.0 - week.used_pct) * 100.0 / p.per_short - (100.0 - short.used_pct)
    return acct.refill if behind * p.capacity < TARGET_ROOM else 0.0


def room(acct: Account, snap: Snapshot | None, now: float) -> tuple[float, float | None]:
    """The account's room as of `now`, in percent of a Pro short window: the smaller of its
    windows' (a window past its reset, or absent, counts as unused), and when the window that
    binds resets (None: no window in use binds). A planned full reset (`acct.refill`) counts as
    room in the week, and near its end in the short window (`_short_refill`), so the ranking, the
    stages and the target agree (decisions 42 and 43)."""
    p, wins = acct.plan, snap.windows if snap else {}
    out: tuple[float, float | None] = (100.0 * p.capacity if p.short_name else math.inf, None)
    for name, scale, more in ((p.short_name, 1.0, _short_refill(acct, snap, now)),
                              (p.long_name, 100.0 / (p.per_short or math.inf), acct.refill)):
        w = wins.get(name) if name else None
        if w and w.resets_at > now and scale:
            left = (100.0 - w.used_pct + more) * p.capacity * scale
            if left < out[0]:
                out = (left, w.resets_at)
    return out if out[0] != math.inf else (100.0, None)


def handoff_due(acct: Account, snap: Snapshot | None, now: float) -> bool:
    """Whether a main session on `acct` should hand off now: HANDOFF_ROOM or less is left, and
    still would be once the windows lifting within RESET_SOON_S have reset (a soon reset is
    waited out at the limit, unless it frees nothing)."""
    return all(room(acct, snap, t)[0] <= HANDOFF_ROOM for t in (now, now + RESET_SOON_S))


def can_take(acct: Account, snap: Snapshot | None, now: float) -> bool:
    """Whether a handed-off session may move to `acct`: some room, enough to last until its
    binding window lifts (TARGET_ROOM with an hour or more to go, HANDOFF_ROOM with half an hour,
    a straight line between and below: the owner's points), and TARGET_ROOM once it has lifted,
    so the session does not reach the handoff stage again at once."""
    left, at = room(acct, snap, now)
    if at is None:
        return left > 0
    minutes = (at - now) / 60.0
    need = min(TARGET_ROOM, HANDOFF_ROOM * (minutes - 15.0) / 15.0)
    return left > 0 and left >= need and room(acct, snap, at)[0] >= TARGET_ROOM


def reset_due(acct: Account, snap: Snapshot | None, now: float, t: Tuning = Tuning()) -> bool:
    """Whether a planned full reset (`acct.refill`) is the next thing to use: the week by itself,
    with no plan, would be spent (`long_exhausted_pct`) or has HANDOFF_ROOM or less left. The
    refill is worth most on a spent week, so the account works on to the limit and the user then
    uses the reset (decision 42). So it is too when the short window that the reset would lift
    (`_short_refill`) is spent."""
    p = acct.plan
    w = snap.windows.get(p.long_name) if acct.refill and p and p.long_name and snap else None
    if w is None or w.resets_at <= now:
        return False
    if _short_refill(acct, snap, now) and (
            snap.windows[p.short_name].used_pct >= t.long_exhausted_pct):
        return True
    return w.used_pct >= t.long_exhausted_pct or bool(p.per_short) and (
        100.0 - w.used_pct) * p.capacity * 100.0 / p.per_short <= HANDOFF_ROOM
