"""`fairshare full-reset` (decisions 29 and 42): the user plans a full reset the provider granted
(fairshare cannot see held resets). The planned account's week counts the refill as room, in the
ranking, the stages and the target alike, until the reset is seen used (a probe's fall, or a
moved reset) or the week resets; status and the bar say so, and when it is due."""
import contextlib
import io
import os
import tempfile
import time
import unittest
from dataclasses import replace
from unittest import mock

from fairshare import cli, policy, store
from fairshare.model import Account, Request, Snapshot, Tuning, Window, load_plan
from fairshare.providers import claude

from test_honest import H, NOW, ORG, Fleet
import test_fork
import test_hooks
from test_pickup import SID
from test_workers import Work

WEEK = NOW + 50 * H                                  # Sun 10:00 UTC


class Command(Fleet):
    def setUp(self):
        super().setUp()
        self.add("a", orgId=ORG + "a")
        self.add("b", orgId=ORG + "b")
        self.snap("a", five=(10, 3), seven=(50, 50))
        self.snap("b", five=(10, 3), seven=(80, 50))

    def test_plan_list_and_cancel(self):
        self.assertEqual(self.go("full-reset", "b"), (0, (
            "full reset planned on b: +100% until it is used or the week resets (Sun 10:00); "
            "`fairshare full-reset b --cancel` drops it\n"), ""))
        self.assertEqual(store.active_full_resets(NOW), {"b": WEEK})
        self.assertEqual(self.go("full-reset")[1], "full reset planned on b until Sun 10:00\n")
        self.assertEqual(self.go("full-reset", "b", "--cancel")[1], "no full reset planned on b\n")
        self.assertEqual(self.go("full-reset")[1], "no full reset planned\n")

    def test_planning_again_replaces_the_plan_and_cancel_alone_drops_every_plan(self):
        self.go("full-reset", "a")
        store.record("a", {"seven_day": Window(10, WEEK)}, NOW + 60, probe=True)   # used
        self.assertEqual(store.active_full_resets(NOW + 60), {})
        self.go("full-reset", "a")
        self.go("full-reset", "b")
        self.assertEqual(store.full_resets(), {"a": (WEEK, None), "b": (WEEK, None)})
        self.assertEqual(self.go("full-reset", "--cancel")[1], "no full reset planned\n")
        self.assertEqual(store.full_resets(), {})

    def test_an_unknown_account_or_one_with_no_current_week_is_refused(self):
        code, out, err = self.go("full-reset", "nope")
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err, "fairshare: no account 'nope' (configured: a, b)\n")
        self.add("c", orgId=ORG + "c")                               # no snapshot at all
        self.snap("b", five=(10, 3), seven=(80, -1))                 # its week already reset
        for i in ("c", "b"):
            with self.subTest(account=i):
                code, out, err = self.go("full-reset", i)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err, f"fairshare: no current weekly window known for {i}, so "
                                      "nothing to plan against (`fairshare status` asks for its "
                                      "usage)\n")
        self.assertEqual(store.full_resets(), {})

    def test_a_plan_ends_at_the_weekly_reset(self):
        self.go("full-reset", "a")
        self.assertEqual(store.active_full_resets(WEEK - 1), {"a": WEEK})
        self.assertEqual(store.active_full_resets(WEEK), {})
        self.clock[0] = WEEK + 1
        self.assertEqual(self.go("full-reset")[1], "no full reset planned\n")

    def test_the_planned_account_ranks_first_and_status_says_so(self):
        out = self.go("status")[1]
        self.assertTrue(out.startswith("> a "), out)                 # 50% left beats 20%
        self.go("full-reset", "b")
        out = self.go("status")[1].splitlines()
        self.assertTrue(out[0].startswith("> b "), out)              # 120% beats 50%
        self.assertIn("seven_day 80% used, resets in 50h, +100% planned (20% left until it is "
                      "used)", out[0])
        self.assertIn("    full reset planned: +100% until it is used or the week resets "
                      "(Sun 10:00); `fairshare full-reset b --cancel` drops it", out)
        self.go("run")
        self.assertEqual(self.launched_dir(), str(self.tmp / "hub/accounts/b"))

    def test_status_says_how_to_use_it_once_it_is_due(self):
        self.go("full-reset", "b")
        self.snap("b", five=(10, 3), seven=(99, 50))
        out = self.go("status")[1]
        self.assertIn("full reset planned and due: work on to the limit, then use it "
                      "(`/limit-reset` in a session on that account, or claude.ai's usage page); "
                      "`fairshare full-reset b --cancel` drops it", out)


class Policy(unittest.TestCase):
    """The refill counts as week room for the ranking, the stages and a move's target (decision
    42); a spent week stays spent until the refill shows."""
    PRO = load_plan("claude-pro")

    def acct(self, refill=0.0):
        return Account("a", "claude", self.PRO, None, refill=refill)

    def snap(self, week, five=10):
        return Snapshot(NOW, {"five_hour": Window(five, NOW + 3 * H),
                              "seven_day": Window(week, WEEK)})

    def test_a_nearly_spent_week_is_no_handoff_stage_with_a_plan(self):
        self.assertTrue(policy.handoff_due(self.acct(), self.snap(99), NOW))
        self.assertFalse(policy.handoff_due(self.acct(100), self.snap(99), NOW))

    def test_the_short_limit_is_worked_to_when_little_of_the_week_is_left_behind_it(self):
        """The reset refills both windows: near the week's end the user lifts whichever limit
        comes first, so neither moves the session. With much of the week left, it would waste
        the reset, and the short window hands off as without a plan."""
        other = replace(self.acct(), id="b")
        for week, five, stays in ((99, 95, True), (97, 90, True), (97, 99, True),
                                  (94, 95, False), (20, 95, False)):
            with self.subTest(week=week, five=five):
                snap = self.snap(week, five=five)
                self.assertTrue(policy.handoff_due(self.acct(), snap, NOW))
                self.assertEqual(policy.handoff_due(self.acct(100), snap, NOW), not stays)
                top = policy.rank([self.acct(100), other], {"a": snap, "b": self.snap(50)}, NOW)[0]
                self.assertEqual(top.account.id, "a" if stays else "b")
        full = policy.evaluate(self.acct(100), self.snap(99, five=100), NOW, Tuning())
        self.assertFalse(full.eligible)                              # at the limit it is spent
        self.assertEqual(full.usable_in, 3)

    def test_the_refill_counts_as_room_for_a_target(self):
        self.assertFalse(policy.can_take(self.acct(), self.snap(97), NOW))       # 23 points
        self.assertTrue(policy.can_take(self.acct(100), self.snap(97), NOW))

    def test_the_planned_account_ranks_first(self):
        other = replace(self.acct(), id="b")
        snaps = {"a": self.snap(97), "b": self.snap(50)}
        self.assertEqual([v.account.id for v in policy.rank([self.acct(), other], snaps, NOW)],
                         ["b", "a"])
        self.assertEqual([v.account.id for v in policy.rank([self.acct(100), other], snaps, NOW)],
                         ["a", "b"])

    def test_a_planned_week_is_worked_to_its_limit_not_to_the_spent_line(self):
        """At 98% every start, worker and handoff left the account whose limit the user was
        about to lift, so it never got there (2026-12-21)."""
        other = replace(self.acct(), id="b")
        for week in (98, 99):
            snaps = {"a": self.snap(week), "b": self.snap(50)}
            for refill, best in ((100, "a"), (0, "b")):
                with self.subTest(week=week, refill=refill):
                    top = policy.rank([self.acct(refill), other], snaps, NOW)[0]
                    self.assertEqual((top.account.id, top.eligible), (best, True))
            self.assertFalse(policy.evaluate(self.acct(), self.snap(week), NOW, Tuning()).eligible)

    def test_a_spent_week_stays_spent_until_the_refill_shows(self):
        v = policy.evaluate(self.acct(100), self.snap(100), NOW, Tuning())
        self.assertFalse(v.eligible)
        self.assertLess(v.score, 0)

    def test_reset_due_once_the_week_by_itself_is_at_the_handoff_room(self):
        self.assertFalse(policy.reset_due(self.acct(100), self.snap(97), NOW))   # 23 points
        self.assertTrue(policy.reset_due(self.acct(100), self.snap(98), NOW))    # spent
        self.assertFalse(policy.reset_due(self.acct(), self.snap(99), NOW))      # no plan
        self.assertFalse(policy.reset_due(self.acct(100), self.snap(99), WEEK))  # week over
        self.assertTrue(policy.reset_due(self.acct(100), self.snap(97, five=100), NOW))
        self.assertFalse(policy.reset_due(self.acct(100), self.snap(50, five=100), NOW))


class Detection(unittest.TestCase):
    """The plan is marked used when `record` takes a lower value under the same reset (only the
    probe's credited-back path does) or a running window's reset moves."""
    OLD = {"five_hour": Window(60, 10_000), "seven_day": Window(70, 500_000)}

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = mock.patch.dict(os.environ, {"FAIRSHARE_STATE": d.name})
        env.start()
        self.addCleanup(env.stop)
        store.save("a", Snapshot(100.0, self.OLD))
        store.save("b", Snapshot(100.0, self.OLD))
        store.plan_full_reset("a", 500_000)
        store.plan_full_reset("b", 500_000)

    def used(self):
        return {k: used for k, (_, used) in store.full_resets().items()}

    def test_a_probes_fall_of_the_week_or_the_short_window_marks_it_used(self):
        for k in ("seven_day", "five_hour"):
            with self.subTest(window=k):
                self.setUp()
                store.record("a", {k: Window(3, self.OLD[k].resets_at - 60)}, 200.0, probe=True)
                self.assertEqual(self.used(), {"a": 200.0, "b": None})
                self.assertEqual(store.active_full_resets(200.0), {"b": 500_000})

    def test_a_status_line_redraw_lower_is_stale_and_marks_nothing(self):
        store.record("a", {"seven_day": Window(3, 500_000), "five_hour": Window(0, 10_000)}, 200.0)
        self.assertEqual(store.load("a").windows, self.OLD)
        self.assertEqual(self.used(), {"a": None, "b": None})

    def test_a_rise_or_a_probes_rounding_marks_nothing(self):
        store.record("a", {"seven_day": Window(75, 500_000)}, 200.0)
        store.record("a", {"seven_day": Window(74, 500_000)}, 300.0, probe=True)
        self.assertEqual(self.used(), {"a": None, "b": None})

    def test_a_moved_weekly_reset_ends_it(self):
        store.record("a", {"seven_day": Window(72, 500_000 + 2 * 86_400)}, 200.0)
        self.assertEqual(self.used(), {"a": 200.0, "b": None})

    def test_a_short_window_that_rolled_over_marks_nothing(self):
        store.record("a", {"five_hour": Window(2, 30_000)}, 10_500.0)
        self.assertEqual(self.used(), {"a": None, "b": None})

    def test_the_next_short_window_seen_just_before_the_stored_reset_marks_nothing(self):
        # the stored reset is to the minute: the new window can show up a little before it
        store.record("a", {"five_hour": Window(6, 9_950 + 18_000)}, 9_950.0, probe=True)
        self.assertEqual(self.used(), {"a": None, "b": None})

    def test_a_used_plan_is_not_marked_again(self):
        store.record("a", {"seven_day": Window(3, 500_000)}, 200.0, probe=True)
        store.record("a", {"five_hour": Window(1, 10_000)}, 300.0, probe=True)
        self.assertEqual(self.used()["a"], 200.0)


class Refills:
    """A fake usage probe that shows an account refilled once the clock is past `used_at`; before
    that, and for any other account, it fails and the saved numbers stand."""
    used_at = NOW

    def refills(self, acct_id, short_in=5):
        self.probed = []

        def read_usage(acct, now):
            self.probed.append((acct.id, now))
            if acct.id != acct_id or now < self.used_at:
                return "no answer"
            return {"five_hour": Window(1, now + short_in * H), "seven_day": Window(1, WEEK)}
        p = mock.patch.object(claude, "read_usage", read_usage)
        p.start()
        self.addCleanup(p.stop)


class Used(Refills, Fleet):
    """What the user sees once the reset is used, and a login shared by two folders."""

    def setUp(self):
        super().setUp()
        self.add("a", orgId=ORG + "a")
        self.snap("a", five=(10, 3), seven=(99, 50))

    def test_the_survey_that_sees_it_used_counts_the_refill_once(self):
        store.plan_full_reset("a", WEEK)
        self.refills("a")
        s = cli._survey()
        self.assertEqual(store.active_full_resets(NOW), {})
        self.assertEqual(s.verdicts[0].account.refill, 0)
        self.assertNotIn("planned", s.verdicts[0].reason)

    def test_a_plan_on_a_folder_counts_for_the_login_it_shares(self):
        self.add("a2", orgId=ORG + "a")                              # one quota, ranked as a2
        self.snap("a2", five=(10, 3), seven=(97, 50), at=NOW + 1)
        store.plan_full_reset("a", WEEK)
        s = cli._survey()
        self.assertEqual([(a.id, rep) for a, rep in s.twins], [("a", "a2")])
        self.assertIn("+100% planned", s.verdicts[0].reason)

    def test_a_start_that_waits_goes_on_when_the_reset_is_used(self):
        self.snap("a", five=(10, 3), seven=(100, 50))
        store.plan_full_reset("a", WEEK)
        self.used_at = NOW + 20 * 60
        self.refills("a")
        code, _, err = self.go("run", tty=True, answers=["w"])       # asked once
        self.assertEqual(code, 0, err)
        self.assertEqual(self.launched_dir(), str(self.tmp / "hub/accounts/a"))
        self.assertLessEqual(self.clock[0], self.used_at + 5 * 60 + 60)

    def test_a_wait_with_no_plan_asks_nothing(self):
        self.refills("a")
        self.used_at = WEEK
        cli._wait_until(NOW + 2 * H)
        self.assertEqual(self.probed, [])


class Waits(Refills, test_fork.Running):
    """A session on a, whose limit the full reset lifts before its reset does."""

    def setUp(self):
        super().setUp()
        for x in "abc":
            self.snap(x, five=(10, 3), seven=(100, 50))
        self.record(stranded=None)
        store.plan_full_reset("a", WEEK)

    def test_a_handoff_that_waits_goes_on_when_the_reset_is_used(self):
        self.used_at = NOW + 20 * 60
        self.refills("a")
        code, err = self.launches("run", "-a", "a", requests=[
            Request(SID, True, 4321, "handoff", name="work-h2")])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.started_args()[1], "a")
        self.assertLessEqual(self.clock[0], self.used_at + 5 * 60 + 60)
        self.assertIn("waiting: the first account resets at Sun 10:00, or once the full reset "
                      "planned on a is used", err)

    def test_a_plan_made_during_the_wait_counts_too(self):
        store.drop_full_reset()
        self.used_at = NOW + 20 * 60
        self.refills("a")
        sleep = self.sleep

        def nap(t):
            sleep(t)
            if len(self.slept) == 3:
                store.plan_full_reset("a", WEEK)
        with mock.patch.object(cli, "_sleep", nap):
            code, err = self.launches("run", "-a", "a", requests=[
                Request(SID, True, 4321, "handoff", name="work-h2")])
        self.assertEqual((code, self.started_args()[1]), (0, "a"), err)
        self.assertLessEqual(self.clock[0], self.used_at + 5 * 60 + 60)

    def test_a_spent_week_runs_no_note_turn_for_the_refill_to_come(self):
        with mock.patch.object(claude, "note_command") as asked, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(cli._write_note(store.session(SID), Request(
                SID, True, 4321, "handoff-note")))
        asked.assert_not_called()

    def test_the_limit_that_stopped_a_session_holds_it_only_until_the_refill(self):
        cli._hold(SID, "a", WEEK, NOW)
        self.assertEqual(cli._held(store.session(SID), "a", NOW), WEEK)
        self.refills("a")
        code, _, err = self.go("pickup", SID, "-a", "a", tty=True)
        self.assertEqual(code, 0, err)
        self.assertNotIn("not resuming it there", err)
        self.launched.assert_called_once()

    def test_a_refilled_week_holds_it_again_only_once_spent(self):
        cli._hold(SID, "a", WEEK, NOW)                   # the refill keeps the week's reset day
        for five, week, held in ((10, 85, None), (90, 97, None), (10, 98, WEEK)):
            with self.subTest(five=five, week=week):
                self.snap("a", five=(five, 3), seven=(week, 50))
                self.assertEqual(cli._held(store.session(SID), "a", NOW), held)

    def test_the_short_window_that_stopped_it_holds_it_at_its_own_mark(self):
        until = NOW + 3 * H
        cli._hold(SID, "a", until, NOW)
        for five, held in ((84, None), (85, until)):
            with self.subTest(five=five):
                self.snap("a", five=(five, 3), seven=(20, 50))
                self.assertEqual(cli._held(store.session(SID), "a", NOW), held)


class Bar(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"TZ": "UTC"})
        env.start()
        time.tzset()
        self.addCleanup(time.tzset)                                  # after env.stop
        self.addCleanup(env.stop)

    def line(self, week, refill=100.0):
        acct = Account("a", "claude", load_plan("claude-pro"), None, refill=refill)
        snap = Snapshot(NOW, {"five_hour": Window(10, NOW + 3 * H),
                              "seven_day": Window(week, WEEK)})
        return cli._status_line(acct, snap, NOW, True, Tuning())

    def test_the_week_says_reset_then_use_reset_once_it_is_due_and_no_handoff_stage(self):
        self.assertEqual(self.line(20), "a · 5h 10% · 7d 20% +reset")
        self.assertEqual(self.line(97), f"a · 5h 10% · {cli.TIGHT}7d 97% (Sun 10:00) +reset"
                                        f"{cli.PLAIN}")
        self.assertEqual(self.line(99), f"a · 5h 10% · {cli.SPENT}7d 99% (Sun 10:00) use reset"
                                        f"{cli.PLAIN}")

    def test_no_plan_no_marker_and_the_handoff_stage(self):
        self.assertEqual(self.line(20, 0.0), "a · 5h 10% · 7d 20%")
        self.assertEqual(self.line(99, 0.0), f"a · 5h 10% · {cli.SPENT}7d 99% (Sun 10:00)"
                                             f"{cli.PLAIN} · {cli.TIGHT}handoff{cli.PLAIN}")


class Stage(Work):
    """The hooks of test_hooks (its helpers, not its tests): the session runs on account a."""
    hook, said, stage = test_hooks.Speaking.hook, test_hooks.Speaking.said, \
        test_hooks.Speaking.stage

    def setUp(self):
        super().setUp()
        p = mock.patch.object(cli, "_start_probe", lambda acct, cwd, now: None)
        p.start()
        self.addCleanup(p.stop)

    def test_a_planned_week_near_its_limit_is_no_handoff_stage(self):
        for five in (10, 95):                                    # nor does its 5h limit then
            self.stage(five=(five, 3), seven=(99, 50))
            store.plan_full_reset("a", NOW + 50 * H)
            self.assertIsNone(self.said())

    def test_without_a_plan_the_same_week_hands_off(self):
        self.stage(five=(10, 3), seven=(99, 50))
        self.assertIn("is in its handoff stage", self.said())

    def test_a_planned_reset_elsewhere_makes_that_account_the_target(self):
        self.stage()                                             # a: 5h at 92%
        for i in "bc":
            self.snap(i, five=(10, 3), seven=(97, 50))           # 23 points: too little to move to
        store.plan_full_reset("c", NOW + 50 * H)
        self.assertTrue(self.said().endswith("continues the work on c."))


if __name__ == "__main__":
    unittest.main()
