from datetime import timezone
import logging

import httpx
import pytest

from capitalguard.application.services.channel_audit_public_reader import read_public_channel
from capitalguard.application.services.channel_audit_scope import PublicChannelSource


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
    assert seen == [1000, 980, 960]
    assert result.limit_reached and result.scope_complete and len(result.posts) == 60


@pytest.mark.parametrize("later, failure", [
    (lambda: httpx.Response(429), "SOURCE_RATE_LIMITED"),
    (lambda: httpx.Response(302, headers={"location": "https://example.test/no"}), "SOURCE_UNAVAILABLE"),
    (lambda: httpx.Response(200, text="Login"), "SOURCE_FORMAT_UNSUPPORTED"),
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


def test_no_network_on_directly_constructed_bad_handle():
    with pytest.raises(ValueError, match="public channel"):
        read_public_channel(PublicChannelSource("bad/foo"), transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request")))
