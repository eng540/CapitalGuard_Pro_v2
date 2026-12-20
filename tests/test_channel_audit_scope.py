import runpy
import unittest
from pathlib import Path

from capitalguard.application.services.channel_audit_scope import (
    MAX_PUBLIC_PAGES,
    MAX_PUBLIC_POSTS,
    PUBLIC_READ_BUDGET_SECONDS,
    AuditItemState as Item,
    PublicChannelSource,
    current_scope_limits,
    execution_scope_limits,
    legacy_scope_limits,
    recorded_scope_limits,
    resolve_confirmed_scope_limits,
    summarize_audit_sample,
)


class ChannelAuditScopeTests(unittest.TestCase):
    def test_normalizes_only_public_channel_profile_links(self):
        self.assertEqual(PublicChannelSource.from_input(" t.ME/s/Example_AR/ ").canonical_url, "https://t.me/example_ar")
        for raw in (
            "http://t.me/example_ar", "https://t.me:443/example_ar", "https://example.com/t.me/example_ar",
            "https://t.me@other.example/example_ar", "https://t.me/example_ar?before=10", "https://t.me/example_ar#more",
            "https://t.me/../example_ar", "https://t.me/%65xample_ar", "https://t.me/example_ar/12",
            "https://t.me/+invitation", "https://t.me/c/123/456", "https://t.me/login", "https://t.me/Kname",
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                PublicChannelSource.from_input(raw)

    def test_coverage_denominator_retains_non_auditable_posts(self):
        count = summarize_audit_sample([Item.FULL_REPLAY] * 32 + [Item.NON_AUDITABLE] * 8 + [Item.EXCLUDED] * 3, scope_complete=True)
        self.assertEqual((count.observed, count.excluded, count.non_auditable, count.denominator), (43, 3, 8, 40))
        self.assertTrue(count.sufficient_for_sample_result)

    def test_exact_replay_boundary_with_all_other_gates_identical(self):
        for completed, allowed in [(29, False), (30, True), (31, True)]:
            with self.subTest(completed=completed):
                sample = summarize_audit_sample([Item.FULL_REPLAY] * completed, scope_complete=True)
                self.assertEqual(sample.sufficient_for_sample_result, allowed)

    def test_minimum_coverage_completion_and_pending_all_matter(self):
        for states, complete in (
            ([Item.FULL_REPLAY] * 31 + [Item.NON_AUDITABLE] * 8, True),
            ([Item.FULL_REPLAY] * 31, False),
            ([Item.FULL_REPLAY] * 31 + [Item.PENDING], True),
            ([], True),
        ):
            with self.subTest(size=len(states), complete=complete):
                self.assertFalse(summarize_audit_sample(states, scope_complete=complete).sufficient_for_sample_result)

    def test_declared_window_is_the_single_reference_for_reader_receipt_and_ui(self):
        self.assertEqual((MAX_PUBLIC_POSTS, MAX_PUBLIC_PAGES, PUBLIC_READ_BUDGET_SECONDS), (200, 10, 45))
        self.assertEqual(current_scope_limits(),
                         {"max_posts": 200, "max_pages": 10, "read_budget_seconds": 45})
        # The Web mirror the pre-audit promise imports is generated from this
        # module; a hand-edited or stale mirror fails here, not for the user.
        root = Path(__file__).resolve().parents[1]
        runpy.run_path(str(root / "scripts/generate_channel_audit_limits.py"))["generate"](True)

    def test_recorded_limits_come_from_the_receipt_never_from_current_constants(self):
        unknown = {"max_posts": None, "max_pages": None, "read_budget_seconds": None}
        # Receipt created before limits were recorded (e.g. under 60/3).
        self.assertEqual(recorded_scope_limits({"phase": "FINISHED", "observed": 60}), unknown)
        self.assertEqual(recorded_scope_limits(
            {"max_posts": 60, "max_pages": 3, "read_budget_seconds": 12}),
            {"max_posts": 60, "max_pages": 3, "read_budget_seconds": 12})
        self.assertEqual(recorded_scope_limits(current_scope_limits()), current_scope_limits())
        for bad in (0, -1, True, "200", 200.0, None):
            with self.subTest(bad=bad):
                self.assertEqual(recorded_scope_limits({"max_posts": bad})["max_posts"], None)

    def test_unknown_states_never_silently_reduce_the_denominator(self):
        with self.assertRaises(ValueError):
            summarize_audit_sample(["FULL_REPLAY"], scope_complete=True)

    def test_unconfirmed_scope_is_capped_at_the_legacy_declared_window(self):
        legacy = {"max_posts": 60, "max_pages": 3, "read_budget_seconds": 12}
        self.assertEqual(legacy_scope_limits(), legacy)
        # Queued before recording: capped at legacy, never widened to 200/10.
        self.assertEqual(execution_scope_limits({"phase": "QUEUED"}),
                         (legacy, "LEGACY_UNRECORDED_RESERVATION"))
        # Incomplete recording: known fields stay ceilings, missing cap legacy.
        self.assertEqual(execution_scope_limits({"max_posts": 30})[0],
                         {"max_posts": 30, "max_pages": 3, "read_budget_seconds": 12})
        # Recorded limits execute as reserved, source preserved.
        self.assertEqual(execution_scope_limits({**legacy, "scope_limits_source": "LEGACY_LINK_ONLY"}),
                         (legacy, "LEGACY_LINK_ONLY"))

    def test_only_a_declared_window_can_be_confirmed(self):
        self.assertEqual(resolve_confirmed_scope_limits(current_scope_limits()), current_scope_limits())
        self.assertEqual(resolve_confirmed_scope_limits(legacy_scope_limits()), legacy_scope_limits())
        for bad in ({"max_posts": 201, "max_pages": 10, "read_budget_seconds": 45},
                    {"max_posts": 200, "max_pages": 10},
                    {"max_posts": 100, "max_pages": 5, "read_budget_seconds": 20}, None, "200/10"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                resolve_confirmed_scope_limits(bad)
