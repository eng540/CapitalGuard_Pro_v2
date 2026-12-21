"""Trace one existing immediate private no-save reply, not staged or scheduled intake."""
from __future__ import annotations

import logging
from uuid import uuid4

from telegram import ReplyParameters

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

# The deployed API already sends this Uvicorn namespace to its console. Do not
# raise global/framework logging levels or enable webhook body logging.
log = logging.getLogger("uvicorn.error.capitalguard.forward_diagnostic")

# Do not log arbitrary reader/provider strings, even if their shapes look safe.
_READER_FAILURES = frozenset({
    "AI_NO_SIGNAL", "AI_NO_SIGNAL_SUSPECT", "AI_NON_TRADE_ANALYSIS", "AI_NON_TRADE_TEST", "AI_NON_TRADE_SHOWCASE",
    "AI_MALFORMED_OUTPUT", "AI_MULTIPLE_SIGNALS", "AI_TARGET_STUDY_REVIEW", "AI_NOT_CONFIGURED",
    "AI_PROVIDER_UNAVAILABLE", "AI_PROVIDER_RATE_LIMITED", "AI_DEADLINE", "AiProviderError",
    "AI_UNUSABLE_DATA", "AI_INCONSISTENT_DATA", "AI_UNVERIFIED_FIELDS", "AI_GATE_ERROR",
    "SINGLE_TRUTH_REVIEW", "SINGLE_TRUTH_READER_DISABLED", "SINGLE_TRUTH_NOT_CONFIGURED",
    "SINGLE_TRUTH_PENDING", "SINGLE_TRUTH_UNREADABLE",
})
_READER_OUTCOMES = frozenset({
    "NON_SIGNAL", "PROVIDER_FAILURE", "AI_PARSED", "AI_UNVERIFIED", "TARGET_OBSERVATION", "CHART_LEVELS",
})


class ForwardDiagnostic:
    def __init__(self, *, channel_origin: bool, immediate: bool = True):
        self.channel_origin = channel_origin
        self.immediate = immediate
        self.readers: dict[str, tuple[str, str]] = {}

    def read(self, modality: str, outcome, failure_class) -> None:
        self.readers[modality] = (
            outcome if isinstance(outcome, str) and outcome in _READER_OUTCOMES else "OTHER",
            failure_class if isinstance(failure_class, str) and failure_class in _READER_FAILURES
            else ("NONE" if failure_class is None else "OTHER"),
        )

    def _emit(self, ref: str, reason: str) -> None:
        text_outcome, text_failure = self.readers.get("text", ("NOT_RUN", "NONE"))
        image_outcome, image_failure = self.readers.get("image", ("NOT_RUN", "NONE"))
        if reason == "TEXT_READER_REFUSAL":
            reason += "_" + text_failure
        elif reason == "IMAGE_READER_REFUSAL":
            reason += "_" + image_failure
        try:
            log.info("historical_forward ref=%s reason=%s channel_origin=%s text=%s/%s image=%s/%s",
                     ref, reason, self.channel_origin, text_outcome, text_failure, image_outcome, image_failure)
        except Exception as exc:
            _log_swallowed(log, "forward_diagnostic:emit", exc)

    async def reply(self, message, text: str, reason: str) -> None:
        # The exact reference is in this one Telegram reply; no rows, duplicate replies,
        # or deferred job bookkeeping. Leave an unsuccessful send uncorrelated.
        ref = uuid4().hex if self.immediate else None
        await message.reply_text(
            text + ("\nمرجع التشخيص: " + ref if ref else ""),
            reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True),
        )
        if ref:
            self._emit(ref, reason)
