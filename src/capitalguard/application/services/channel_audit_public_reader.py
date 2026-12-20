"""Read bounded snapshots of visible public Telegram posts, without logging in."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from time import monotonic
from typing import Callable

import httpx

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

from .channel_audit_scope import MAX_PUBLIC_PAGES, MAX_PUBLIC_POSTS, PUBLIC_READ_BUDGET_SECONDS, PublicChannelSource

_LOG = logging.getLogger(__name__)
_MAX_PAGE_BYTES = 2_000_000
_MAX_TEXT = 20_000
_PUBLIC_PAGE_TIMEOUT_SECONDS = 6
_ID = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_NO_TEXT = frozenset({"script", "style", "template"})


@dataclass(frozen=True)
class PublicPostSnapshot:
    message_id: int
    published_at: datetime | None
    raw_text: str | None
    edit_marker: bool
    is_repost: bool
    reply_to_message_id: int | None = None


@dataclass(frozen=True)
class PublicChannelSnapshot:
    source: PublicChannelSource
    read_at: datetime
    posts: tuple[PublicPostSnapshot, ...]
    pages_read: int
    limit_reached: bool
    failure: str | None = None

    @property
    def scope_complete(self) -> bool:
        return self.failure is None


@dataclass
class _Post:
    message_id: int
    text: list[str] = field(default_factory=list)
    meta: list[str] = field(default_factory=list)
    published_at: datetime | None = None
    repost: bool = False
    text_size: int = 0
    reply_to_message_id: int | None = None

    def snapshot(self) -> PublicPostSnapshot:
        raw_text = "".join(self.text).strip() if self.text_size <= _MAX_TEXT else None
        return PublicPostSnapshot(
            self.message_id, self.published_at, raw_text or None,
            bool(re.search(r"\bedited\b", " ".join(self.meta), re.IGNORECASE)), self.repost,
            self.reply_to_message_id,
        )


class _PreviewParser(HTMLParser):
    def __init__(self, source: PublicChannelSource):
        super().__init__(convert_charrefs=True)
        self.source = source
        self.stack: list[tuple[str, str | None]] = []
        self.depths: dict[str, int] = {}
        self.post: _Post | None = None
        self.posts: dict[int, PublicPostSnapshot] = {}
        self.before: int | None = None
        self.history = False
        self.invalid = False

    def _push(self, tag: str, key: str | None = None):
        if tag not in _VOID:
            self.stack.append((tag, key))
            if key:
                self.depths[key] = self.depths.get(key, 0) + 1

    def handle_starttag(self, tag, attrs):
        options = dict(attrs)
        classes = (options.get("class") or "").split()
        if tag in _NO_TEXT:
            self._push(tag, "ignored")
            return
        if self.depths.get("ignored"):
            self._push(tag)
            return
        if tag == "section" and "js-message_history" in classes:
            self.history = True
            self._push(tag, "history")
        elif not self.depths.get("history"):
            self._push(tag)
        elif "js-widget_message" in classes:
            token = (options.get("data-post") or "").split("/")
            if tag != "div" or self.post or len(token) != 2 or token[0].lower() != self.source.handle or not _ID.fullmatch(token[1]):
                self.invalid = True
                self._push(tag)
                return
            self.post = _Post(int(token[1]))
            self._push(tag, "post")
        elif "js-messages_more" in classes and self.post is None:
            value = options.get("data-before") or ""
            if not value and _ID.fullmatch(options.get("data-after") or ""):
                pass  # Older pages also offer a way forward; never fetch it.
            elif not _ID.fullmatch(value) or self.before is not None or options.get("data-after") is not None:
                self.invalid = True
            else:
                self.before = int(value)
            self._push(tag)
        elif self.post and tag == "div" and "js-message_text" in classes:
            self._push(tag, "text")
        elif self.post and "tgme_widget_message_meta" in classes:
            self._push(tag, "meta")
        elif self.post and tag == "a" and "tgme_widget_message_date" in classes:
            self._push(tag, "date")
        else:
            if self.post:
                if any(cls.startswith("tgme_widget_message_forwarded_from") for cls in classes):
                    self.post.repost = True
                if "js-reply_to" in classes or "tgme_widget_message_reply" in classes:
                    # Explicit reply evidence only: the preview's own reply
                    # block naming the answered message in this channel.
                    value = options.get("data-reply-to") or ""
                    href = options.get("href") or ""
                    match = re.fullmatch(rf"(?:https://t\.me)?/{re.escape(self.source.handle)}/([1-9][0-9]{{0,18}})", href, re.I)
                    attribute_id = int(value) if _ID.fullmatch(value) else None
                    href_id = int(match.group(1)) if match else None
                    # A foreign or mismatched link cannot be rescued by a bare
                    # numeric attribute; message IDs are only channel-scoped.
                    reply_id = (href_id if not value or href_id == attribute_id else None) if href else attribute_id
                    if reply_id is not None and reply_id != self.post.message_id:
                        if self.post.reply_to_message_id not in (None, reply_id):
                            self.invalid = True
                        self.post.reply_to_message_id = reply_id
                if tag == "time" and self.depths.get("date"):
                    try:
                        value = datetime.fromisoformat(options.get("datetime") or "")
                        if value.tzinfo is not None:
                            self.post.published_at = value.astimezone(timezone.utc)
                    except ValueError as exc:
                        self.post.published_at = None
                        _log_swallowed(_LOG, "channel_audit_public_reader:publish_timestamp", exc, level=logging.DEBUG)
                if tag == "br" and self.depths.get("text"):
                    self.handle_data("\n")
            self._push(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                break
        else:
            return
        for _, key in reversed(self.stack[index:]):
            if key:
                self.depths[key] -= 1
            if key == "post" and self.post:
                item = self.post.snapshot()
                if item.message_id in self.posts:
                    self.invalid = True
                self.posts[item.message_id] = item
                self.post = None
        del self.stack[index:]

    def handle_data(self, data):
        if not self.post or self.depths.get("ignored"):
            return
        if self.depths.get("text"):
            self.post.text_size += len(data)
            if self.post.text_size <= _MAX_TEXT:
                self.post.text.append(data)
        elif self.depths.get("meta") and not self.depths.get("date"):
            self.post.meta.append(data)


class _ReadFailure(Exception):
    pass


def _load_page(client: httpx.Client, handle: str, before: int | None, deadline: float) -> str:
    # Never fetch anchors from Telegram markup, private links, other hosts, media, or redirects.
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _ReadFailure("SOURCE_TIMEOUT")
    timeout = min(_PUBLIC_PAGE_TIMEOUT_SECONDS, remaining)
    with client.stream("GET", f"https://t.me/s/{handle}", params={"before": before} if before else None,
                       timeout=timeout) as response:
        if response.status_code == 429:
            raise _ReadFailure("SOURCE_RATE_LIMITED")
        if response.status_code in {401, 403, 451}:
            raise _ReadFailure("SOURCE_ACCESS_REFUSED")
        if monotonic() >= deadline:
            raise _ReadFailure("SOURCE_TIMEOUT")
        if response.status_code != 200:
            raise _ReadFailure("SOURCE_UNAVAILABLE")
        if response.headers.get("content-type", "").split(";", 1)[0].lower().strip() != "text/html":
            raise _ReadFailure("SOURCE_FORMAT_UNSUPPORTED")
        payload = bytearray()
        for chunk in response.iter_bytes(16_384):
            if monotonic() >= deadline:
                raise _ReadFailure("SOURCE_TIMEOUT")
            payload.extend(chunk)
            if len(payload) > _MAX_PAGE_BYTES:
                raise _ReadFailure("SOURCE_PAGE_TOO_LARGE")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _ReadFailure("SOURCE_FORMAT_UNSUPPORTED") from exc


def read_public_channel(
    source: PublicChannelSource, *, on_progress: Callable[[int, int], None] | None = None,
    transport: httpx.BaseTransport | None = None, limits: dict | None = None,
) -> PublicChannelSnapshot:
    # Revalidate even when this service is called with a directly constructed object.
    source = PublicChannelSource.from_input(source.canonical_url)
    # A reserved receipt runs under the limits it was promised at reservation,
    # even if the declared window changed before reading started. Only a
    # direct call without a reservation uses the current declared window.
    if limits is None:
        limits = {"max_posts": MAX_PUBLIC_POSTS, "max_pages": MAX_PUBLIC_PAGES,
                  "read_budget_seconds": PUBLIC_READ_BUDGET_SECONDS}
    max_posts, max_pages = limits["max_posts"], limits["max_pages"]
    read_budget = limits["read_budget_seconds"]
    if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0
               for v in (max_posts, max_pages, read_budget)):
        raise ValueError("Public audit scope limits must be positive integers")
    observed: dict[int, PublicPostSnapshot] = {}
    before = None
    failure = None
    limit_reached = False
    pages = 0
    read_at = datetime.now(timezone.utc)
    deadline = monotonic() + read_budget
    with httpx.Client(transport=transport, follow_redirects=False, trust_env=False,
                      headers={"Accept-Language": "en", "Accept-Encoding": "identity"}) as client:
        for _ in range(max_pages):
            try:
                if monotonic() >= deadline:
                    raise _ReadFailure("SOURCE_TIMEOUT")
                # Discard any cookies set by Telegram; the preview is always unauthenticated.
                client.cookies.clear()
                parser = _PreviewParser(source)
                parser.feed(_load_page(client, source.handle, before, deadline))
                parser.close()
                ids = sorted(parser.posts, reverse=True)
                if monotonic() >= deadline:
                    raise _ReadFailure("SOURCE_TIMEOUT")
                if not parser.history:
                    raise _ReadFailure("SOURCE_PREVIEW_MISSING")
                if (parser.invalid or parser.post
                        or (before is not None and ids and ids[0] >= before)
                        or (parser.before is not None and (not ids or parser.before != ids[-1]))):
                    raise _ReadFailure("SOURCE_COVERAGE_UNVERIFIABLE")
                if not ids:
                    raise _ReadFailure("SOURCE_NO_VISIBLE_POSTS")
                for message_id in ids:
                    if len(observed) >= max_posts:
                        break
                    post = parser.posts[message_id]
                    observed[message_id] = post if not post.published_at or post.published_at <= read_at else PublicPostSnapshot(
                        post.message_id, None, post.raw_text, post.edit_marker, post.is_repost,
                        post.reply_to_message_id,
                    )
                pages += 1
                if on_progress:
                    on_progress(pages, len(observed))
                before = parser.before
                limit_reached = len(observed) >= max_posts or (before is not None and pages == max_pages)
                if limit_reached or before is None:
                    break
            except httpx.TimeoutException:
                failure = "SOURCE_TIMEOUT"
                break
            except httpx.HTTPError:
                failure = "SOURCE_UNAVAILABLE"
                break
            except _ReadFailure as exc:
                failure = str(exc)
                break
    if failure is not None:
        _LOG.info("Public Telegram sample acquisition incomplete: reason=%s verified_pages=%d observed=%d",
                  failure, pages, len(observed))
    return PublicChannelSnapshot(source, read_at, tuple(observed.values()), pages, limit_reached, failure)
