from __future__ import annotations

import os

import logging
from datetime import datetime, timezone
import re
from decimal import Decimal, ROUND_DOWN
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import (
    HistoricalCanonicalMessage,
    HistoricalFinancialCandidate,
    HistoricalMessageRevision,
    HistoricalRecommendationDraft,
    HistoricalSignal,
    HistoricalSignalMaterialization,
)



_UNSIGNED_PCT = re.compile(r"(?<![\w.+\-])\d+(?:\.\d+)?\s*%")


_NON_SHARE_LINE = re.compile(
    r"stop|\bsl\b|loss|risk|result|net\s|profit|pnl|leverage|وقف|ايقاف|إيقاف|خسار|مخاطر|رافعة|نتيجة|ربح|بنسب[ةه]", re.IGNORECASE)
_TARGET_WORD = re.compile(r"\btp\s*\d|target|هدف|اهداف|أهداف|🎯", re.IGNORECASE)


def _shares_may_be_stated(raw_text: Any) -> bool:
    """A printed percent may be a closing share, except on a line that is about the stop / risk / result and names no
    target (e.g. 'stop loss 4.165 (3.03%)'): that percent is the stop distance, not a share (register D01)."""
    for line in str(raw_text or "").splitlines():
        if _UNSIGNED_PCT.search(line):
            if _NON_SHARE_LINE.search(line) and not _TARGET_WORD.search(line):
                continue
            return True
    return False


def assume_equal_split(target_values: list, raw_text: Any) -> bool:
    """Stage-1 owner decision: an equal split is a separate labeled scenario
    outside the official result and denominator. It is never written into the
    stored target levels; unknown shares stay None. Kept as a named seam so
    callers cannot silently reintroduce an applied default."""
    return False

class HistoricalSignalMaterializationBlocked(ValueError):
    """Raised when a G4 draft cannot be safely materialized into history."""


class HistoricalSignalMaterializationService:
    """G5-only writer: materializes accepted drafts, never market outcomes or live entities."""

    REQUIRED_NEW = {"ASSET", "DIRECTION", "ENTRY"}
    @staticmethod
    def asset_base(value) -> str:
        t = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
        return re.sub(r"(USDT|USDC|BUSD|USD)$", "", t) or t

    UNIQUE_FIELDS = {"ASSET", "DIRECTION", "ENTRY", "STOP_LOSS", "LEVERAGE", "RISK_PERCENT", "MARKET"}

    @staticmethod
    def _with_local_package_shares(raw_text, target_values):
        """Kept as a no-op seam. The local rules reader is stopped (owner 50594998), so no per-target share is taken from it;
        shares come from the AI reading only."""
        return target_values  # rules reader stopped (owner 50594998): allocations never come from it

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        if value is None:
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:SOURCE_TIMESTAMP_MISSING")
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    @staticmethod
    def _image_evidence(session, receipt_id) -> bool:
        """True when the receipt carries a picture (read by the vision reader, which is also an AI reading)."""
        from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
        receipt = session.get(HistoricalForwardReceipt, int(receipt_id))
        meta = dict(getattr(receipt, "metadata_json", None) or {})
        return bool(meta.get("media") or meta.get("image") or meta.get("has_image"))

    @staticmethod
    def _flatten_candidate_ids(chain: dict[str, Any] | None) -> list[int]:
        values: list[Any] = []
        for item in (chain or {}).values():
            values.extend(item if isinstance(item, list) else [item])
        return sorted({int(item) for item in values if (isinstance(item, int) and not isinstance(item, bool)) or (isinstance(item, str) and len(item) <= 20 and item.isdecimal())})

    @staticmethod
    def _candidate_value(candidate: HistoricalFinancialCandidate):
        value = candidate.value_json
        if isinstance(value, dict) and "value" in value:
            return value["value"]
        return value if value is not None else candidate.normalized_value

    def materialize(self, session: Session, *, draft_id: int, verified_relative_basis: dict | None = None,
                    receipt_id: int | None = None) -> HistoricalSignal:
        existing = session.execute(
            select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.draft_id == draft_id)
        ).scalar_one_or_none()
        if existing is not None:
            return existing.signal

        draft = session.get(HistoricalRecommendationDraft, draft_id)
        if draft is None:
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND")
        if draft.status != "ACCEPTED":
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_ACCEPTED")
        parent_materialization = None
        if draft.related_draft_id is not None:
            parent_materialization = session.execute(
                select(HistoricalSignalMaterialization).where(
                    HistoricalSignalMaterialization.draft_id == draft.related_draft_id
                )
            ).scalar_one_or_none()
            if parent_materialization is None:
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:LIFECYCLE_PARENT_MATERIALIZATION_REQUIRED")
        revision = session.get(HistoricalMessageRevision, draft.revision_id)
        if revision is None or revision.message_id is None or revision.evidence_id is None:
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:PROVENANCE_INCOMPLETE")
        # The receipt being progressed carries the current full reading. The
        # shared canonical revision may still point at an earlier receipt
        # (evidence already existed, so record_receipt did not take over);
        # materializing that stale reading blocked a fresh complete re-forward
        # as 'market unspecified' (ENA receipt 691). A caller-supplied receipt
        # is used only when it is provably the same canonical message text.
        effective_receipt_id = revision.receipt_id
        if receipt_id is not None and draft.draft_kind == "NEW_RECOMMENDATION":
            from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as _Receipt
            _fresh = session.get(_Receipt, int(receipt_id))
            _canonical = session.get(HistoricalCanonicalMessage, revision.message_id)
            if (_fresh is not None and _canonical is not None
                    and _canonical.source_kind == "TELEGRAM"
                    and _fresh.source_chat_id == _canonical.source_chat_id
                    and _fresh.source_message_id == _canonical.external_message_id
                    and _fresh.content_hash == revision.content_hash
                    and _fresh.raw_text == revision.raw_text):
                effective_receipt_id = _fresh.id
        source_timestamp = self._utc(revision.source_timestamp) if revision.source_timestamp is not None else None
        from capitalguard.application.services.claimed_post_time import SOURCE_FORWARD, SOURCE_TEXT, claimed_post_time
        if source_timestamp is not None:
            # Public previews expose a publish label, not an immutable Telegram forward.
            from .channel_audit_scope import PUBLIC_PREVIEW_SOURCE
            from capitalguard.infrastructure.db.models import HistoricalSignalEvidence
            evidence = session.get(HistoricalSignalEvidence, revision.evidence_id)
            decision_time = source_timestamp
            decision_time_source = ("PUBLIC_PREVIEW_PUBLISH_LABEL"
                                    if getattr(evidence, "source_kind", None) == PUBLIC_PREVIEW_SOURCE else SOURCE_FORWARD)
        else:
            claimed_time = claimed_post_time(revision.raw_text, None)
            if claimed_time is None:
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:SOURCE_TIMESTAMP_MISSING")
            decision_time, decision_time_source = claimed_time, SOURCE_TEXT

        from capitalguard.application.services.historical_single_truth import single_truth_record, projection_from_record
        from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
        if draft.draft_kind == "NEW_RECOMMENDATION" and effective_receipt_id is not None:
            from capitalguard.application.services.historical_structured_review import source_review
            receipt = session.get(HistoricalForwardReceipt, effective_receipt_id)
            routing = ((getattr(receipt, "metadata_json", None) or {}).get("ai_routing") or {})
            from capitalguard.application.services.historical_ai_first_adapter import authoritative_receipt
            if (not authoritative_receipt(receipt) and routing.get("mode") == "AI_FIRST"
                    and source_review(routing, revision.raw_text or "").get("path_issues")):
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:SEMANTIC_REVIEW_REQUIRED")
        from .historical_confirmed_correction import CORRECTION_KIND
        if draft.draft_kind == CORRECTION_KIND:
            st_record = single_truth_record(session, revision.receipt_id, HistoricalForwardReceipt, correction_draft=draft)
            if st_record is None:
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:CORRECTION_PROVENANCE_REQUIRED")
        else:
            st_record = single_truth_record(session, effective_receipt_id, HistoricalForwardReceipt)
        relative_basis = None
        if verified_relative_basis is not None:
            from .historical_target_study_contract import target_terms, validate_target_study_candidate
            from .historical_target_observations import target_price_from_entered_price
            receipt = session.get(HistoricalForwardReceipt, revision.receipt_id) if revision.receipt_id is not None else None
            typed = validate_target_study_candidate(revision.raw_text, (receipt.metadata_json or {}).get("target_observation_terms")) if receipt else None
            if (not typed or typed.get("stop_state") != "STATED" or receipt.evidence_id != revision.evidence_id
                    or parent_materialization is not None or draft.draft_kind != "NEW_RECOMMENDATION"
                    or (draft.override_json or {}).get("policy") != "HISTORICAL_RELATIVE_STUDY_V1"
                    or verified_relative_basis.get("version") != "VERIFIED_ENTRY_PERCENT_V1"):
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:RELATIVE_PROVENANCE_REQUIRED")
            calculated = target_price_from_entered_price(verified_relative_basis.get("entry_price"), typed["side"], target_terms(typed)[0])
            if (calculated is None or format(calculated, "f") != verified_relative_basis.get("effective_target")
                    or typed["targets"][0]["value"] != verified_relative_basis.get("distance_pct")):
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:RELATIVE_BASIS_MISMATCH")
            relative_basis = dict(verified_relative_basis, terms=typed)
            # Adapt the accepted deterministic projection into the existing
            # signal constructor. Do not store it as an AI/source price reading.
            st_record = {"reading": {"asset": typed["asset"], "side": typed["side"], "entry": typed["entry"],
                                     "stop_loss": typed["stop_loss"], "market": typed["market"],
                                     "targets": [relative_basis["effective_target"]]}, "needs_review": False}
        st_projection = projection_from_record(st_record, {}, None) if st_record is not None else None
        if st_record is None and effective_receipt_id and os.getenv("HISTORICAL_REQUIRE_AI_READING", "1") != "0" and not self._image_evidence(session, effective_receipt_id):
            # ONE reading (owner 59622091): a text receipt with no AI reading never falls back to the old candidate rows.
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:AI_READING_MISSING")
        if st_projection is not None and st_projection.get("status") != "SUCCESS":
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:SINGLE_TRUTH_REVIEW_REQUIRED")

        candidate_ids = self._flatten_candidate_ids(draft.evidence_chain_json)
        candidates = session.execute(
            select(HistoricalFinancialCandidate).where(HistoricalFinancialCandidate.id.in_(candidate_ids))
        ).scalars().all() if candidate_ids else []
        if candidate_ids and len(candidates) != len(candidate_ids):
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:CANDIDATE_PROVENANCE_INCOMPLETE")
        if st_record is None and any(item.status != "CANDIDATE" or item.review_status != "ACCEPTED" for item in candidates):
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:CANDIDATE_NOT_ACCEPTED")

        by_field: dict[str, list[HistoricalFinancialCandidate]] = {}
        for item in candidates:
            by_field.setdefault(item.field_type, []).append(item)
        def _cmp(field, item):
            v = str(self._candidate_value(item))
            return self.asset_base(v) if field == "ASSET" else v   # "HANA" and "HANAUSDT" are one asset, not a conflict
        conflicting_fields = {
            field
            for field, items in by_field.items()
            if field in self.UNIQUE_FIELDS
            and len({_cmp(field, item) for item in items}) > 1
        }
        if "ASSET" in by_field and "ASSET" not in conflicting_fields and len(by_field["ASSET"]) > 1:
            # keep the spelling that carries the quote currency, so the provider symbol resolves
            by_field["ASSET"].sort(key=lambda it: 0 if re.search(r"(USDT|USDC|BUSD|USD)$", str(self._candidate_value(it)).upper()) else 1)
        if conflicting_fields and st_projection is None:
            fields = ",".join(sorted(conflicting_fields))
            raise HistoricalSignalMaterializationBlocked(
                f"MATERIALIZATION_BLOCKED:CANDIDATE_CONFLICT:{fields}"
            )
        if st_projection is None and draft.draft_kind == "NEW_RECOMMENDATION" and not self.REQUIRED_NEW.issubset(by_field):
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:REQUIRED_CANDIDATE_MISSING")

        values = {field: self._candidate_value(items[0]) for field, items in by_field.items()}
        target_values = []
        for index, candidate in enumerate(by_field.get("TARGET", []), start=1):
            value = self._candidate_value(candidate)
            if isinstance(value, dict):
                target_values.append({
                    "price": value.get("price", value.get("value", value.get("target"))),
                    "close_percent": value.get("close_percent", value.get("percentage")),
                    "index": value.get("index", index),
                })
            else:
                target_values.append({"price": value, "close_percent": None, "index": index})
        if st_projection is None:
            target_values = self._with_local_package_shares(revision.raw_text, target_values)
        stated_market = str(values["MARKET"]) if "MARKET" in values else None
        market_source = "EXPLICIT" if stated_market else None
        if stated_market is None:
            # The market the message itself stated (EXPLICIT) lives only in the semantic projection, not in a candidate.
            projection = (draft.evidence_chain_json or {}).get("semantic_materialization") or {}
            resolution = projection.get("market_resolution") or {}
            canonical_market = (projection.get("canonical") or {}).get("market")
            if canonical_market and str(resolution.get("source") or "").upper() in {"EXPLICIT", "INFERRED_FROM_LEVERAGE"}:
                stated_market = str(canonical_market).strip().upper()
                market_source = str(resolution.get("source")).upper()
        stop_close = None
        reading_leverage = None
        entry_levels = None
        entry_weights_conflicting = False
        entry_high = None
        if st_projection is not None:
            # The stored AI reading is the only value source. Regex candidates remain provenance, never inputs to G5.
            r = st_record["reading"]
            values = {"ASSET": r.get("asset"), "DIRECTION": r.get("side"), "ENTRY": r.get("entry"),
                      "STOP_LOSS": r.get("stop_loss")}
            levels = r.get("target_levels") or [{"price": value, "pct": None} for value in r.get("targets") or []]
            target_values = [{"price": level["price"],
                              "close_percent": float(level["pct"]) if level.get("pct") is not None else None,
                              "pct_observed": level.get("pct") is not None,
                              "share_source": level.get("share_source") or ("STATED" if level.get("pct") is not None else "UNKNOWN"),
                              "index": i}
                             for i, level in enumerate(levels, 1)]
            stated_market = r.get("market")
            market_source = "EXPLICIT" if stated_market else None
            if not stated_market:
                # The single-truth projection already resolved the market
                # deterministically (leverage without a stated market means
                # Futures); materialization must not drop that resolution and
                # then block as "market unspecified" (ENA receipt 689).
                _resolution = (st_projection or {}).get("market_resolution") or {}
                _canonical_market = ((st_projection or {}).get("canonical") or {}).get("market")
                if _canonical_market and str(_resolution.get("source") or "").upper() in {
                        "EXPLICIT", "INFERRED_FROM_LEVERAGE", "USER_CONFIRMED"}:
                    stated_market = str(_canonical_market).strip().upper()
                    market_source = str(_resolution.get("source")).upper()
            reading_leverage = r.get("leverage")
            stop_close = r.get("stop_close")
            entry_levels = r.get("entry_levels") if isinstance(r.get("entry_levels"), list) and len(r.get("entry_levels")) >= 2 else None
            if entry_levels is None:
                # Already-saved Single-Truth records carry the AI levels only
                # as record.entries; G5 consumes that saved shape as written.
                from capitalguard.application.services.historical_single_truth import entry_levels_from_entries
                _saved = entry_levels_from_entries((st_record or {}).get("entries"))
                entry_levels = _saved if len(_saved) >= 2 else None
            entry_weights_conflicting = bool(
                r.get("entry_weights_conflicting")
                or ((st_projection or {}).get("canonical") or {}).get("entry_weights_conflicting")
                or ((st_record or {}).get("structured_review") or {}).get("entry_weights_conflicting"))
            entry_high = r.get("entry_high")  # CG-A13: the stated zone bound is part of the plan as written
        if stop_close is None and st_projection is None:
            # Image receipt: owner 63130801 — the system never guesses or injects a stop the vision reader did not
            # read. A frame-stated stop in the caption stays UNREAD and is flagged in provenance (was regex-injected
            # before this decision).
            from capitalguard.application.services.stop_close_evidence import stop_frame_timeframe
            frame_flag = stop_frame_timeframe(revision.raw_text or "")
        else:
            frame_flag = None
        if relative_basis is not None:
            target_values[0]["relative_basis"] = relative_basis
        # Final defense (plan stage 3): a documented human correction —
        # Web Intake or confirmed correction — is re-checked by the ONE
        # correction_blockers gate immediately before materialization, so
        # no weaker/older path can persist a contradictory reading into
        # simulation. AI readings keep their existing gates unchanged.
        _override = draft.override_json or {}
        if parent_materialization is None and (
                draft.draft_kind == CORRECTION_KIND
                or _override.get("actor_type") == "USER_CORRECTION"):
            from capitalguard.application.services.correction_blockers import (
                correction_blockers, with_implicit_single_share)
            _fields = _override.get("fields") if isinstance(_override.get("fields"), dict) else {}
            # Market resolution for the final defense, in provenance order: a
            # market the documented correction itself carries wins as
            # USER_CONFIRMED; otherwise leverage (correction first, then the
            # reading) means Futures INFERRED_FROM_LEVERAGE — never WRITTEN.
            # A market conflict / not-carried statement still blocks by name:
            # leverage never overrides a declared-market contradiction.
            _corr_market = str(_fields.get("market") or "").strip().upper()
            # A documented correction belongs to its actor (Web intake binds
            # actor_user_id to the batch owner). The shared canonical draft
            # can be materialized from another account's fresh receipt of the
            # same message; that account never confirmed this market, so it
            # must not be attributed to them as USER_CONFIRMED without a
            # documented shared authority. Only the correction actor's own
            # effective receipt carries the confirmation; otherwise the
            # reading's leverage alone may infer Futures.
            from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as _EffReceipt
            _eff_receipt = (session.get(_EffReceipt, effective_receipt_id)
                            if effective_receipt_id is not None else None)
            _corr_actor = _override.get("actor_user_id")
            if _corr_actor is None and draft.draft_kind == CORRECTION_KIND:
                _corr_actor = draft.reviewed_by_user_id
            _own_correction = (
                _corr_actor is not None and _eff_receipt is not None
                and str(_corr_actor) == str(_eff_receipt.forwarding_user_id))
            _corr_leverage = _fields.get("leverage") if _own_correction else None
            if (_own_correction and _corr_market in {"FUTURES", "SPOT"}
                    and (str(stated_market or "").strip().upper() not in {"FUTURES", "SPOT"}
                         or market_source == "INFERRED_FROM_LEVERAGE")):
                # The actor's own documented market outranks a leverage
                # inference (never an explicit written market).
                stated_market, market_source = _corr_market, "USER_CONFIRMED"
            elif str(stated_market or "").strip().upper() not in {"FUTURES", "SPOT"}:
                _resolution_source = str(
                    ((st_projection or {}).get("market_resolution") or {}).get("source") or "").upper()
                if _resolution_source not in {"CONFLICT", "NOT_CARRIED"}:
                    from capitalguard.interfaces.telegram.leverage_text import valid_leverage
                    if valid_leverage(_corr_leverage or reading_leverage) is not None:
                        stated_market, market_source = "FUTURES", "INFERRED_FROM_LEVERAGE"
            _preview = {
                "asset": values.get("ASSET"), "side": values.get("DIRECTION"),
                "market": stated_market, "entry": values.get("ENTRY"),
                "entry_high": entry_high, "stop_loss": values.get("STOP_LOSS"),
                "leverage": _corr_leverage or reading_leverage,
                "targets": [{"price": t.get("price"),
                             "close_percent": t.get("close_percent", t.get("percentage"))}
                            for t in target_values],
                "channel_info": {"id": revision.evidence_id or draft.id},
                "message_date": decision_time.isoformat(),
                "source": None,
            }
            _blockers = correction_blockers(with_implicit_single_share(_preview))
            if _blockers:
                raise HistoricalSignalMaterializationBlocked(
                    "MATERIALIZATION_BLOCKED:CORRECTION_INCONSISTENT:" + " ".join(_blockers))
        signal = parent_materialization.signal if parent_materialization else HistoricalSignal(
            public_ref=f"HIST-G5-{draft.id:012d}",
            evidence_id=revision.evidence_id,
            asset=str(values["ASSET"]) if "ASSET" in values else None,
            side=str(values["DIRECTION"]) if "DIRECTION" in values else None,
            entry=Decimal(str(values["ENTRY"])) if "ENTRY" in values else None,
            stop_loss=Decimal(str(values["STOP_LOSS"])) if "STOP_LOSS" in values else None,
            targets=target_values,
            market=stated_market,
            decision_timestamp=decision_time,
            status="MATERIALIZED",
            trust_tier="UNVERIFIED",
            confidence_score=Decimal(str(draft.confidence_score or 0)),
            eligible_for_ranking=False,
        )
        try:
            if parent_materialization is None:
                session.add(signal)
                session.flush()
            materialization = HistoricalSignalMaterialization(
                draft_id=draft.id,
                signal_id=signal.id,
                related_materialization_id=parent_materialization.id if parent_materialization else None,
                revision_id=revision.id,
                evidence_id=revision.evidence_id,
                materialization_kind=draft.draft_kind,
                source_timestamp=decision_time,
                provenance_json={
                    "draft_id": draft.id,
                    "candidate_ids": candidate_ids,
                    "revision_id": revision.id,
                    # The receipt whose reading this materialization was
                    # actually built from. The shared revision keeps pointing
                    # at its original receipt (origin link unchanged); a
                    # fresh re-forward of the same canonical message records
                    # its own receipt here so run-reading retrieval returns
                    # the fresh reading, never the stale original one.
                    **({"effective_receipt_id": int(effective_receipt_id)}
                       if effective_receipt_id is not None else {}),
                    "canonical_message_id": revision.message_id,
                    "evidence_id": revision.evidence_id,
                    "source_timestamp": source_timestamp.isoformat() if source_timestamp is not None else None,
                    "decision_time_source": decision_time_source,
                    "stop_close_frame_unread": frame_flag,  # owner 63130801: flagged, never injected
                    "decision_timestamp": decision_time.isoformat(),
                    **({"reading_source": "USER_CONFIRMED", "market_source": "USER_CONFIRMED",
                        "correction_request_id": draft.correction_request_id,
                        "original_source": draft.evidence_chain_json["original_source"]}
                       if draft.draft_kind == CORRECTION_KIND else {}),
                    **({"market_source": market_source}
                       if market_source and draft.draft_kind != CORRECTION_KIND else {}),
                    **({"stop_close": stop_close} if stop_close else {}),
                    **({"entry_levels": entry_levels} if entry_levels else {}),
                    **({"entry_weights_conflicting": True} if entry_weights_conflicting else {}),
                    # A weighted ladder is not a zone: its second level must
                    # never be stored as the zone bound (phase-10 defect ب).
                    **({"entry_high": str(entry_high)} if entry_high not in (None, "") and not entry_levels else {}),
                    **({"relative_target_basis": relative_basis} if relative_basis is not None else {}),
                },
            )
            session.add(materialization)
            session.flush()
        except IntegrityError:
            session.rollback()
            materialized = session.execute(
                select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.draft_id == draft_id)
            ).scalar_one_or_none()
            if materialized is None:
                raise
            return materialized.signal
        return signal
