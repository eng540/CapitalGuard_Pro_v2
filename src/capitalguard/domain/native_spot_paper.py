"""Durable identity of native paper rows, independent of rollout flags."""
import re


PAPER_REVISION_PREFIX = 'spot-paper-v1:'


def is_native_spot_paper_revision(revision):
    return isinstance(revision, str) and re.fullmatch(PAPER_REVISION_PREFIX + r'[0-9a-f]{32}', revision) is not None
