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
        count = summarize_audit_sample([Item.FULL_REPLAY] * 20 + [Item.NON_AUDITABLE] * 5 + [Item.EXCLUDED] * 3, scope_complete=True)
        self.assertEqual((count.observed, count.excluded, count.non_auditable, count.denominator), (28, 3, 5, 25))
        self.assertTrue(count.sufficient_for_sample_result)

    def test_minimum_coverage_completion_and_pending_all_matter(self):
        for states, complete in (
            ([Item.FULL_REPLAY] * 19, True),
            ([Item.FULL_REPLAY] * 23 + [Item.NON_AUDITABLE] * 6, True),
            ([Item.FULL_REPLAY] * 24, False),
            ([Item.FULL_REPLAY] * 24 + [Item.PENDING], True),
            ([], True),
        ):
            with self.subTest(size=len(states), complete=complete):
                self.assertFalse(summarize_audit_sample(states, scope_complete=complete).sufficient_for_sample_result)

    def test_unknown_states_never_silently_reduce_the_denominator(self):
        with self.assertRaises(ValueError):
            summarize_audit_sample(["FULL_REPLAY"], scope_complete=True)
