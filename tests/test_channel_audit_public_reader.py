from datetime import timezone
import logging

import httpx
import pytest

from capitalguard.application.services.channel_audit_public_reader import read_public_channel
from capitalguard.application.services.channel_audit_scope import (
    MAX_PUBLIC_PAGES, MAX_PUBLIC_POSTS, PUBLIC_READ_BUDGET_SECONDS, PublicChannelSource,
    legacy_scope_limits,
)


SOURCE = PublicChannelSource.from_input("https://t.me/arabic_example")


def post(post_id, *, handle="arabic_example", body="توصية<br>BTC &amp; هدف", edit=False, repost=False, published="2024-03-01T08:00:00+00:00"):
    modified = "edited " if edit else ""
    shared = '<div class="tgme_widget_message_forwarded_from">Other</div>' if repost else ""
    return f'''<div class="tgme_widget_message js-widget_message" data-post="{handle}/{post_id}">
    {shared}<div class="js-message_text">{body}</div><span class="tgme_widget_message_meta">{modified}
    <a class="tgme_widget_message_date"><time datetime="{published}">12:00</time></a></span></div>'''


def page(posts, *, before=None, after=None):
    controls = (
        (f'<a class="js-messages_more" data-before="{before}" href="https://example.test/no"></a>' if before else "")
        + (f'<a class="js-messages_more" data-after="{after}"></a>' if after else "")
    )
    return httpx.Response(200, headers={"content-type": "text/html;charset=UTF-8"},
        text=f'<section class="js-message_history">{controls}{"".join(posts)}</section>')


def test_public_reader_reads_only_the_fixed_host_and_older_cursor_retains_boundary_rows(caplog):
    seen = []

    def fetch(request):
        assert request.method == "GET" and request.url.host == "t.me" and request.url.path == "/s/arabic_example"
        assert "cookie" not in request.headers and "authorization" not in request.headers
        seen.append(request.url.params.get("before"))
        if len(seen) == 1:
            result = page([post(100, edit=True), post(101, repost=True), post(102, body="محتوى<script>not visible</script>")], before=100)
            result.headers["set-cookie"] = "sample=id"
            return result
        return page([post(95, body="", published="SYNTH_TIMESTAMP_BAD_RAW"), post(99)], after=99)

    progress = []
    with caplog.at_level(logging.DEBUG, logger="capitalguard.application.services.channel_audit_public_reader"):
        result = read_public_channel(SOURCE, transport=httpx.MockTransport(fetch), on_progress=lambda *counts: progress.append(counts))
    assert "channel_audit_public_reader:publish_timestamp: ValueError" in caplog.text
    assert "SYNTH_TIMESTAMP_BAD_RAW" not in caplog.text
    assert seen == [None, "100"]
    assert progress == [(1, 3), (2, 5)]
    assert result.scope_complete and not result.limit_reached
    assert [row.message_id for row in result.posts] == [102, 101, 100, 99, 95]
    assert result.posts[0].raw_text == "محتوى"
    assert result.posts[1].is_repost and not result.posts[1].edit_marker
    assert result.posts[2].edit_marker
    assert result.posts[3].raw_text == "توصية\nBTC & هدف"
    assert result.posts[3].published_at.tzinfo == timezone.utc
    assert result.posts[4].raw_text is None and result.posts[4].published_at is None


def test_declared_page_and_post_boundaries_are_never_exceeded():
    seen = []

    def fetch(request):
        before = int(request.url.params.get("before", "1000"))
        seen.append(before)
        return page([post(i) for i in range(before - 20, before)], before=before - 20)

    result = read_public_channel(SOURCE, transport=httpx.MockTransport(fetch))
    assert seen == [1000 - 20 * page for page in range(MAX_PUBLIC_PAGES)]
    assert result.limit_reached and result.scope_complete and len(result.posts) == MAX_PUBLIC_POSTS


@pytest.mark.parametrize("later, failure", [
    (lambda: httpx.Response(429), "SOURCE_RATE_LIMITED"),
    (lambda: httpx.Response(302, headers={"location": "https://example.test/no"}), "SOURCE_UNAVAILABLE"),
    (lambda: httpx.Response(403), "SOURCE_ACCESS_REFUSED"),
    (lambda: httpx.Response(200, text="Login"), "SOURCE_FORMAT_UNSUPPORTED"),
    (lambda: httpx.Response(200, headers={"content-type": "text/html"}, text="<main>Web preview unavailable</main>"), "SOURCE_PREVIEW_MISSING"),
    (lambda: page([]), "SOURCE_NO_VISIBLE_POSTS"),
    (lambda: page([post(9, handle="different")]), "SOURCE_COVERAGE_UNVERIFIABLE"),
    (lambda: page([post(10)]), "SOURCE_COVERAGE_UNVERIFIABLE"),
    (lambda: page([post(9), post(9)]), "SOURCE_COVERAGE_UNVERIFIABLE"),
    (lambda: page([post(9)], before=8), "SOURCE_COVERAGE_UNVERIFIABLE"),
])
def test_partial_source_failure_keeps_the_read_count_but_cannot_complete_scope(later, failure):
    requests = []

    def fetch(request):
        requests.append(request)
        return page([post(10)], before=10) if len(requests) == 1 else later()

    result = read_public_channel(SOURCE, transport=httpx.MockTransport(fetch))
    assert len(requests) == 2
    assert result.failure == failure and not result.scope_complete
    assert result.pages_read == 1 and len(result.posts) == 1


def test_real_preview_shape_with_view_placeholders_and_older_cursor():
    # Synthetic post text, public preview DOM shape observed on Telegram, including a media-only row.
    source = PublicChannelSource.from_input("https://t.me/s/Synthetic_Audit_Fixture")
    fixture = '''<section class="tgme_channel_history js-message_history">
      <div class="tgme_widget_message_centered js-messages_more_wrap">
        <a href="/s/Synthetic_Audit_Fixture?before=71002" class="tme_messages_more js-messages_more" data-before="71002">Load more</a>
      </div>
      <div class="tgme_widget_message_wrap"><div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="Synthetic_Audit_Fixture/71002">
        <div class="tgme_widget_message_text js-message_text" dir="auto">مثال<br/>BTC &amp; هدف</div>
        <a class="tgme_widget_message_date" href="/Synthetic_Audit_Fixture/71002"><time datetime="2024-04-01T10:00:00+00:00">10:00</time></a>
      </div></div>
      <div class="tgme_widget_message_wrap"><div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="Synthetic_Audit_Fixture/71003">
        <a class="tgme_widget_message_photo_wrap" href="/Synthetic_Audit_Fixture/71003"></a>
        <a class="tgme_widget_message_date" href="/Synthetic_Audit_Fixture/71003"><time datetime="2024-04-01T11:00:00+00:00">11:00</time></a>
      </div></div>
    </section>'''
    requests = []

    def fetch(request):
        assert request.url.path == "/s/synthetic_audit_fixture"
        requests.append(request.url.params.get("before"))
        if len(requests) == 1:
            return httpx.Response(200, headers={"content-type": "text/html;charset=UTF-8"}, text=fixture)
        return page([post(71001, handle="Synthetic_Audit_Fixture")], after=71001)

    result = read_public_channel(source, transport=httpx.MockTransport(fetch))
    assert requests == [None, "71002"]
    assert result.scope_complete and result.pages_read == 2
    assert [p.message_id for p in result.posts] == [71003, 71002, 71001]
    assert result.posts[0].raw_text is None and result.posts[0].published_at is not None
    assert result.posts[1].raw_text == "مثال\nBTC & هدف"


def test_page_timeout_uses_at_most_remaining_budget_without_retry(monkeypatch):
    from capitalguard.application.services import channel_audit_public_reader as reader

    clock = [10.0]
    monkeypatch.setattr(reader, "monotonic", lambda: clock[0])
    seen = []

    budget = PUBLIC_READ_BUDGET_SECONDS  # derived from the single reference, never assumed
    def fetch(request):
        seen.append((request.url.params.get("before"), request.extensions["timeout"]["read"]))
        if len(seen) == 1:
            clock[0] += budget - 9  # Slow pages leave exactly 9s of the declared budget.
            return page([post(100)], before=100)
        if len(seen) == 2:
            clock[0] += 6
            return page([post(99)], before=99)
        raise httpx.ReadTimeout("test-only")

    result = read_public_channel(SOURCE, transport=httpx.MockTransport(fetch))
    assert seen == [(None, 6.0), ("100", 6.0), ("99", float(budget - (budget - 9) - 6))]
    assert result.failure == "SOURCE_TIMEOUT" and not result.scope_complete
    assert result.pages_read == 2 and [p.message_id for p in result.posts] == [100, 99]


@pytest.mark.parametrize("response, reason", [
    (lambda: page([]), "SOURCE_NO_VISIBLE_POSTS"),
    (lambda: page([], before=100), "SOURCE_COVERAGE_UNVERIFIABLE"),
    (lambda: httpx.Response(429, headers={"retry-after": "60"}), "SOURCE_RATE_LIMITED"),
])
def test_failed_first_page_is_not_a_sample_and_is_not_retried(response, reason, caplog):
    calls = []

    def fetch(request):
        calls.append(request)
        return response()

    with caplog.at_level(logging.INFO, logger="capitalguard.application.services.channel_audit_public_reader"):
        result = read_public_channel(SOURCE, transport=httpx.MockTransport(fetch))
    assert len(calls) == 1
    assert result.failure == reason and not result.scope_complete and not result.limit_reached
    assert result.pages_read == 0 and not result.posts
    assert f"reason={reason} verified_pages=0 observed=0" in caplog.text
    assert SOURCE.handle not in caplog.text


def test_no_network_on_directly_constructed_bad_handle():
    with pytest.raises(ValueError, match="public channel"):
        read_public_channel(PublicChannelSource("bad/foo"), transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request")))


def test_reserved_limits_bound_the_read_not_current_constants():
    seen = []
    def fetch(request):
        seen.append(request.url.params.get("before"))
        return page([post(i) for i in range(100, 80, -1)], before=81)
    result = read_public_channel(SOURCE, transport=httpx.MockTransport(fetch),
                                 limits={"max_posts": 2, "max_pages": 1, "read_budget_seconds": 5})
    assert seen == [None] and len(result.posts) == 2 and result.limit_reached


def test_legacy_limits_never_reach_the_sixty_first_post():
    seen = []

    def fetch(request):
        before = int(request.url.params.get("before", "1000"))
        seen.append(before)
        return page([post(i) for i in range(before - 20, before)], before=before - 20)

    result = read_public_channel(SOURCE, transport=httpx.MockTransport(fetch),
                                 limits=legacy_scope_limits())
    assert len(seen) == 3 and result.pages_read == 3
    assert len(result.posts) == 60 and result.limit_reached
    assert min(row.message_id for row in result.posts) == 940  # 61st post (939) unread
