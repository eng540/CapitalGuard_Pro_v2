import unittest

from capitalguard.application.services.channel_audit_scope import (
    AuditItemState as Item,
    PublicChannelSource,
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

    def test_unknown_states_never_silently_reduce_the_denominator(self):
        with self.assertRaises(ValueError):
            summarize_audit_sample(["FULL_REPLAY"], scope_complete=True)
