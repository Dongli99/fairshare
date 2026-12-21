"""`fairshare full-reset` (decisions 29 and 42): the user plans a full reset the provider granted
(fairshare cannot see held resets). The planned account's week counts the refill as room, in the
ranking, the stages and the target alike, until the reset is seen used (a probe's fall, or a
moved reset) or the week resets; status and the bar say so, and when it is due."""
import os
import tempfile
import unittest
from dataclasses import replace
from unittest import mock

from fairshare import cli, policy, store
from fairshare.model import Account, Snapshot, Tuning, Window, load_plan

from test_honest import H, NOW, ORG, Fleet
import test_hooks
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
        self.assertIn("full reset planned and due: the week is spent or nearly; use it now "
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
        self.assertTrue(policy.handoff_due(self.acct(100), self.snap(99, five=95), NOW))  # 5h binds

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

    def test_a_spent_week_stays_spent_until_the_refill_shows(self):
        v = policy.evaluate(self.acct(100), self.snap(100), NOW, Tuning())
        self.assertFalse(v.eligible)
        self.assertLess(v.score, 0)

    def test_reset_due_once_the_week_by_itself_is_at_the_handoff_room(self):
        self.assertFalse(policy.reset_due(self.acct(100), self.snap(97), NOW))   # 23 points
        self.assertTrue(policy.reset_due(self.acct(100), self.snap(98), NOW))    # spent
        self.assertFalse(policy.reset_due(self.acct(), self.snap(99), NOW))      # no plan
        self.assertFalse(policy.reset_due(self.acct(100), self.snap(99), WEEK))  # week over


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


class Bar(unittest.TestCase):
    def line(self, week, refill=100.0):
        acct = Account("a", "claude", load_plan("claude-pro"), None, refill=refill)
        snap = Snapshot(NOW, {"five_hour": Window(10, NOW + 3 * H), "seven_day": Window(week, WEEK)})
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
        self.stage(five=(10, 3), seven=(99, 50))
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
