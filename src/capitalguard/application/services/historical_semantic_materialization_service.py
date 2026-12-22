from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from capitalguard.application.services.historical_content_understanding_service import (
    HistoricalContentUnderstandingService,
)
from capitalguard.application.services.historical_financial_candidate_service import (
    HistoricalFinancialCandidateService,
)
from capitalguard.application.services.historical_adjudication_service import HistoricalAdjudicationService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.models import (
    HistoricalContentInterpretation,
    HistoricalFinancialCandidate,
    HistoricalMessageRevision,
)
from capitalguard.infrastructure.db.repository import ParsingRepository



def semantic_sanity_enforced() -> bool:
    import os
    return os.environ.get("HISTORICAL_SEMANTIC_SANITY_ENFORCE", "0").strip() == "1"


def semantic_sanity_issues(canonical: dict) -> list[dict]:
    """Structural checks on one extracted signal. Returns issue codes with the field and a plain Arabic reason.
    Never raises; a value that cannot be read as a number is left to the other layers.
    Recorded always; it blocks only when HISTORICAL_SEMANTIC_SANITY_ENFORCE=1."""
    from decimal import Decimal, InvalidOperation

    def num(v):
        try:
            return Decimal(str(v).replace(",", ""))
        except (InvalidOperation, ValueError, TypeError):
            return None

    out: list[dict] = []
    try:
        side = str(canonical.get("direction") or canonical.get("side") or "").upper()
        entry = num(canonical.get("entry"))
        stop = num(canonical.get("stop_loss"))
        targets = [t for t in (num(x) for x in (canonical.get("targets") or [])) if t is not None]
        if entry is None or entry <= 0 or side not in ("LONG", "SHORT"):
            return out
        if stop is not None and ((side == "LONG" and stop >= entry) or (side == "SHORT" and stop <= entry)):
            out.append({"code": "STOP_WRONG_SIDE", "field": "stop_loss", "reason_ar": "الوقف في الجهة الخاطئة من الدخول بالنسبة للاتجاه"})
        for t in targets:
            if t < entry * Decimal("0.2") or t > entry * Decimal("5"):
                out.append({"code": "TARGET_IMPLAUSIBLE", "field": "targets", "reason_ar": "قيمة هدف بعيدة جدًا عن سعر الدخول وغالبًا ليست سعرًا"})
                break
        wrong = [t for t in targets if (side == "LONG" and t <= entry) or (side == "SHORT" and t >= entry)]
        if wrong:
            out.append({"code": "TARGET_WRONG_SIDE", "field": "targets", "reason_ar": "هدف في عكس اتجاه الصفقة بالنسبة للدخول"})
    except Exception:  # a diagnostic must not break extraction
        return out
    return out


class HistoricalSemanticMaterializationError(ValueError):
    """Raised when source semantics cannot be materialized safely."""


class HistoricalSemanticMaterializationService:
    """Materialize source meaning through existing G1-G3 contracts.

    This service deliberately does not create HistoricalSignal or invoke G5.
    It persists the semantic projection inside the existing G2 interpretation
    JSON and reuses HistoricalFinancialCandidate for field-level evidence.
    """

    MATERIALIZATION_VERSION = "g6-semantic-v1"
    IMAGE_EXTRACTOR_VERSION = "g6-vision-candidate-v1"
    _FIELD_MAP = {
        "ASSET": "asset",
        "DIRECTION": "direction",
        "ENTRY": "entry",
        "STOP_LOSS": "stop_loss",
        "LEVERAGE": "leverage",
    }

    def __init__(self):
        self.interpreter = HistoricalContentUnderstandingService()
        self.candidate_service = HistoricalFinancialCandidateService()
        self.adjudicator = HistoricalAdjudicationService()
        self.parser = ParsingService(ParsingRepository)

    @staticmethod
    def _as_decimal(value: Any) -> Decimal | None:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return value if value.is_finite() and value > 0 else None
        try:
            return ParsingService(ParsingRepository)._parse_one_number(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None

    @staticmethod
    def _confidence(payload: dict[str, Any], field: str) -> Decimal:
        raw = payload.get(f"{field.lower()}_confidence", payload.get("confidence", 0.5))
        try:
            value = Decimal(str(raw))
        except Exception:
            value = Decimal("0.5000")
        return max(Decimal("0"), min(Decimal("1"), value)).quantize(Decimal("0.0001"))

    @staticmethod
    def _image_payload(image_result: dict[str, Any] | None) -> dict[str, Any] | None:
        if not image_result:
            return None
        if image_result.get("status") == "error":
            return None
        payload = image_result.get("data", image_result)
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _normalize_asset(value: Any) -> str | None:
        if value is None or not str(value).strip():
            return None
        normalized = str(value).strip().upper().replace(" ", "")
        if "/TETHERUS" in normalized:
            normalized = normalized.replace("/TETHERUS", "USDT")
        elif normalized.endswith("/USDT"):
            normalized = normalized[:-5] + "USDT"
        elif normalized.endswith("-USDT"):
            normalized = normalized[:-5] + "USDT"
        if "/" in normalized or "-" in normalized or not re.fullmatch(r"[A-Z0-9]{3,20}", normalized):
            return None
        return normalized

    @staticmethod
    def _title_caption_asset(image_asset: Any, raw_text: str | None) -> str | None:
        """Exact agreement of two independent sources: the chart title read from the image (BASE/USDT-style) and the
        caption hashtags/cashtags. Anything else (one source only, a different tag, several different tags) gives None."""
        match = re.match(r"\s*([A-Z0-9]{2,15})\s*[/\-]?\s*(USDT|TETHERUS|TETHER)\b", str(image_asset or "").upper())
        if not match:
            return None
        base = match.group(1)
        tags = {t.upper() for t in re.findall(r"(?<![A-Za-z0-9])[#$]([A-Za-z][A-Za-z0-9]{1,14})", raw_text or "")}
        tags = {t[:-4] if t.endswith("USDT") and len(t) > 4 else t for t in tags}
        return base + "USDT" if tags == {base} else None

    def _candidate_value(self, field: str, value: Any) -> tuple[Any, str] | None:
        if field == "ASSET":
            normalized_asset = self._normalize_asset(value)
            return ({"value": normalized_asset}, normalized_asset) if normalized_asset else None
        if field in {"ENTRY", "STOP_LOSS", "LEVERAGE"}:
            numeric = self._as_decimal(value)
            if numeric is None:
                return None
            return {"value": str(numeric)}, str(numeric)
        if field == "TARGET":
            numeric = self._as_decimal(value)
            if numeric is None:
                return None
            return {"value": str(numeric)}, str(numeric)
        if value is None or not str(value).strip():
            return None
        normalized = str(value).strip().upper()
        return {"value": normalized}, normalized

    def _persist_image_candidates(
        self,
        session: Session,
        *,
        interpretation: HistoricalContentInterpretation,
        image_result: dict[str, Any],
        image_provenance: dict[str, Any] | None,
    ) -> list[HistoricalFinancialCandidate]:
        payload = self._image_payload(image_result)
        if payload is None:
            return []
        provenance_base = {
            "revision_id": interpretation.revision_id,
            "interpretation_id": interpretation.id,
            "modality": "IMAGE",
            "extraction_method": "VISION",
            "extractor_version": self.IMAGE_EXTRACTOR_VERSION,
            **(image_provenance or {}),
        }
        candidates: list[HistoricalFinancialCandidate] = []
        scalar_fields = {
            "ASSET": payload.get("asset"),
            "DIRECTION": payload.get("side", payload.get("direction")),
            "ENTRY": payload.get("entry"),
            "STOP_LOSS": payload.get("stop_loss"),
            "LEVERAGE": payload.get("leverage"),
        }
        for field, raw_value in scalar_fields.items():
            normalized = self._candidate_value(field, raw_value)
            if normalized is None:
                continue
            value_json, normalized_value = normalized
            span = f"image:{field.lower()}"
            provenance = {**provenance_base, "field": field, "location": payload.get(f"{field.lower()}_location")}
            existing = session.execute(
                select(HistoricalFinancialCandidate).where(
                    HistoricalFinancialCandidate.interpretation_id == interpretation.id,
                    HistoricalFinancialCandidate.field_type == field,
                    HistoricalFinancialCandidate.normalized_value == normalized_value,
                    HistoricalFinancialCandidate.span_text == span,
                    HistoricalFinancialCandidate.extractor_version == self.IMAGE_EXTRACTOR_VERSION,
                )
            ).scalar_one_or_none()
            if existing is not None:
                candidates.append(existing)
                continue
            item = HistoricalFinancialCandidate(
                interpretation_id=interpretation.id,
                field_type=field,
                value_json=value_json,
                normalized_value=normalized_value,
                span_text=span,
                confidence_score=self._confidence(payload, field),
                status="CANDIDATE",
                extractor_version=self.IMAGE_EXTRACTOR_VERSION,
                provenance_json=provenance,
                review_status="PENDING",
            )
            session.add(item)
            candidates.append(item)

        targets = payload.get("targets") or []
        for index, target in enumerate(targets, start=1):
            raw_value = target.get("price") if isinstance(target, dict) else target
            normalized = self._candidate_value("TARGET", raw_value)
            if normalized is None:
                continue
            value_json, normalized_value = normalized
            value_json["index"] = index
            span = f"image:target:{index}"
            provenance = {**provenance_base, "field": "TARGET", "index": index, "location": (target.get("location") if isinstance(target, dict) else None)}
            existing = session.execute(
                select(HistoricalFinancialCandidate).where(
                    HistoricalFinancialCandidate.interpretation_id == interpretation.id,
                    HistoricalFinancialCandidate.field_type == "TARGET",
                    HistoricalFinancialCandidate.normalized_value == normalized_value,
                    HistoricalFinancialCandidate.span_text == span,
                    HistoricalFinancialCandidate.extractor_version == self.IMAGE_EXTRACTOR_VERSION,
                )
            ).scalar_one_or_none()
            if existing is not None:
                candidates.append(existing)
                continue
            item = HistoricalFinancialCandidate(
                interpretation_id=interpretation.id,
                field_type="TARGET",
                value_json=value_json,
                normalized_value=normalized_value,
                span_text=span,
                confidence_score=Decimal("0.5000"),
                status="CANDIDATE",
                extractor_version=self.IMAGE_EXTRACTOR_VERSION,
                provenance_json=provenance,
                review_status="PENDING",
            )
            session.add(item)
            candidates.append(item)
        session.flush()
        return candidates

    # Quote suffixes that may be read off an asset string. TETHERUS is the chart spelling of USDT. BUSD is not kept:
    # BUSD pairs no longer trade, so a BUSD reading is left as an ordinary (different) asset and stays a conflict.
    _QUOTE_SUFFIXES = (("TETHERUS", "USDT"), ("USDT", "USDT"), ("USDC", "USDC"))

    @classmethod
    def _collapse_asset_values(cls, values: list[str]) -> str | None:
        """Several readings of one asset agree when they have the same base and at most one distinct normalized quote
        (SHELL, SHELLUSDT, SHELL/USDT, SHELLTETHERUS). Different bases (1000PEPE vs PEPE) or quotes stay a conflict.
        Returns BASE+QUOTE with the quote normalized (TETHERUS -> USDT), or the bare base when no reading has a quote."""
        parsed = []
        for raw in values:
            text = str(raw).upper().replace("/", "").replace("-", "").replace(" ", "")
            base, quote = text, None
            for suffix, normalized in cls._QUOTE_SUFFIXES:
                if text.endswith(suffix) and len(text) - len(suffix) >= 2:
                    base, quote = text[: -len(suffix)], normalized
                    break
            parsed.append((base, quote))
        if len({b for b, _ in parsed}) != 1:
            return None
        quotes = {q for _, q in parsed if q}
        if len(quotes) > 1:
            return None
        base = parsed[0][0]
        return base + next(iter(quotes)) if quotes else base

    @staticmethod
    def _distinct_values(items: list[HistoricalFinancialCandidate]) -> list[str]:
        return sorted({str(item.normalized_value) for item in items})

    _ENTRY_LINE = re.compile(
        r"^\W*(?:entry(?:\s*zone|\s*range|\s*price)?|buy(?:\s*zone)?|الدخول|دخول|منطقة\s*الدخول)\s*[:：=]\s*"
        r"[$€]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:-|–|—|to|إلى|الى)\s*[$€]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*$",
        re.IGNORECASE)

    @classmethod
    def _text_entry_range_second(cls, raw_text, entry) -> str | None:
        """Second price of a range stated on an entry line of the message text ("Entry: a - b"). Strict: the whole line is
        the label plus two numbers, and the first number must equal the entry already read. Validation of the second price
        stays with _entry_range_high. Display only: the stored entry is unchanged."""
        from decimal import Decimal, InvalidOperation
        if not raw_text or entry in (None, ""):
            return None
        try:
            want = Decimal(str(entry))
        except (InvalidOperation, ValueError, TypeError):
            return None
        pairs = set()
        for line in str(raw_text).splitlines():
            m = cls._ENTRY_LINE.match(line.strip(" \t*_`•-"))
            if m:  # every range line counts, whatever its first number
                pairs.add((Decimal(m.group(1).replace(",", "")), Decimal(m.group(2).replace(",", ""))))  # digits only
        if len(pairs) != 1:
            return None
        a, b = next(iter(pairs))
        return format(b, "f") if a == want else None

    @staticmethod
    def _entry_range_high(raw_high, entry, side=None, stop_loss=None) -> str | None:
        """Second price of a stated entry range. Kept only when it is a finite number, different from the entry, within
        0.5x-2x of it, and on the right side of the stop (LONG above, SHORT below). Anything else is dropped."""
        from decimal import Decimal, InvalidOperation
        try:
            if raw_high in (None, "") or entry in (None, "") or isinstance(raw_high, bool):
                return None
            high, low = Decimal(str(raw_high)), Decimal(str(entry))
            stop = Decimal(str(stop_loss)) if stop_loss not in (None, "") else None
        except (InvalidOperation, ValueError, TypeError):
            return None
        if not high.is_finite() or not low.is_finite() or high == low or high <= 0 or low <= 0:
            return None
        if not (low / 2 <= high <= low * 2):
            return None
        if stop is not None and stop.is_finite():
            direction = str(side or "").upper()
            if direction.startswith("LONG") and high <= stop:
                return None
            if direction.startswith("SHORT") and high >= stop:
                return None
        return format(high, "f")

    @staticmethod
    def _market_statements(raw_text: str | None, image_payload: dict[str, Any] | None) -> tuple[str | None, str | None]:
        """(market printed in the image, market named in the caption). Only SPOT or FUTURES count; any other image
        value (a guess, an exchange name) is not a market statement."""
        image_market = str((image_payload or {}).get("market") or "").strip().upper()
        image = "SPOT" if image_market == "SPOT" else (
            "FUTURES" if image_market in ("FUTURES", "FUTURE", "PERP", "PERPETUAL", "USDM", "USD-M") else None)
        from capitalguard.application.services.historical_ai_first_adapter import market_statement
        return image, market_statement(raw_text)

    @classmethod
    def _market_value(
        cls,
        raw_text: str | None,
        image_payload: dict[str, Any] | None,
        default_market: str | None = None,
    ) -> str | None:
        """The market the message itself states. Image and caption that both state a market and differ give NO market
        (the projection marks the conflict); the default is never used to settle a disagreement."""
        image, caption = cls._market_statements(raw_text, image_payload)
        if caption == "BOTH" or (image and caption and image != caption):
            return None
        if image or caption:
            return image or caption
        return str(default_market).strip().upper() if default_market else None

    def _build_projection(
        self,
        candidates: list[HistoricalFinancialCandidate],
        *,
        raw_text: str | None = None,
        image_payload: dict[str, Any] | None = None,
        default_market: str | None = None,
    ) -> dict[str, Any]:
        grouped: dict[str, list[HistoricalFinancialCandidate]] = {}
        for item in candidates:
            grouped.setdefault(item.field_type, []).append(item)
        asset_source_issue = None
        asset_override = None
        if image_payload is not None:
            image_rows = [r for rows in grouped.values() for r in rows if (r.provenance_json or {}).get("modality") == "IMAGE"]
            image_has_asset = any(r.field_type == "ASSET" for r in image_rows)
            # The image claims a signal when it carried any financial field or an asset string (even an unusable one).
            image_claims_signal = any(r.field_type != "ASSET" for r in image_rows) or bool(str(image_payload.get("asset") or "").strip())
            if image_claims_signal and not image_has_asset:
                # A caption/header word must not stand in for the asset of an image-derived signal.
                # A decorative/non-signal photo (no financial fields, no asset) leaves a complete text signal untouched.
                grouped["ASSET"] = []
                asset_source_issue = "IMAGE_ASSET_MISSING_OR_INVALID"
                asset_override = self._title_caption_asset(image_payload.get("asset"), raw_text)
                logging.getLogger(__name__).warning(
                    "image asset reading: present=%s length=%s title_caption_agree=%s",
                    bool(str(image_payload.get("asset") or "").strip()), len(str(image_payload.get("asset") or "")), bool(asset_override))
                if asset_override:
                    asset_source_issue = None
        canonical: dict[str, Any] = {}
        evidence: dict[str, list[dict[str, Any]]] = {}
        conflicts: list[str] = []
        missing: list[str] = []
        required = ("ASSET", "DIRECTION", "ENTRY", "STOP_LOSS", "TARGET")
        for field, output in self._FIELD_MAP.items():
            rows = grouped.get(field, [])
            values = self._distinct_values(rows)
            if field == "ASSET" and len(values) > 1:
                collapsed = self._collapse_asset_values(values)
                if collapsed is not None:
                    values = [collapsed]
            if len(values) > 1:
                conflicts.append(output)
                if field == "ASSET":
                    # Ticker symbols are public; log which readings disagree and where each came from.
                    logging.getLogger(__name__).warning(
                        "asset conflict: values=%s modalities=%s",
                        sorted(str(v)[:20] for v in values)[:4],
                        sorted({str((r.provenance_json or {}).get("modality", "TEXT")) for r in rows}),
                    )
                canonical[output] = None
            elif values:
                canonical[output] = values[0] if field not in {"ENTRY", "STOP_LOSS", "LEVERAGE"} else values[0]
            else:
                canonical[output] = None
            evidence[output] = [
                {
                    "candidate_id": row.id,
                    "modality": (row.provenance_json or {}).get("modality", "TEXT"),
                    "span": row.span_text,
                    "raw_value": row.value_json,
                    "normalized_value": row.normalized_value,
                    "normalization": {
                        "source_span": row.span_text,
                        "normalized_value": row.normalized_value,
                    },
                    "extractor_version": row.extractor_version,
                    "provenance": row.provenance_json,
                    "status": row.status,
                    "validation_status": row.status,
                    "review_status": row.review_status,
                    "final_semantic_status": None,
                }
                for row in rows
            ]
        if asset_override:
            canonical["asset"] = asset_override
            evidence["asset"] = [{"modality": "IMAGE_AND_CAPTION", "normalized_value": asset_override,
                                  "verification": "IMAGE_TITLE_CAPTION_AGREE", "status": "CANDIDATE", "final_semantic_status": None}]
        target_rows = grouped.get("TARGET", [])
        if target_rows:
            target_values = self._distinct_values(target_rows)
            canonical["targets"] = target_values
        else:
            canonical["targets"] = []
        for field in required:
            if field == "ASSET" and asset_override:
                continue
            if not grouped.get(field):
                missing.append(self._FIELD_MAP.get(field, field.lower()))
        image_market, caption_market = self._market_statements(raw_text, image_payload)
        market_conflict = caption_market == "BOTH" or bool(image_market and caption_market and image_market != caption_market)
        if market_conflict:
            conflicts.append("market")
        issues = semantic_sanity_issues(canonical)
        if issues and semantic_sanity_enforced() and not conflicts:
            conflicts.append("semantic_sanity")
        if conflicts:
            status = "CONFLICT"
        elif missing:
            status = "INCOMPLETE"
        elif any(row.status != "CANDIDATE" for row in candidates):
            status = "AMBIGUOUS"
        else:
            status = "SUCCESS"
        for rows in evidence.values():
            for item in rows:
                item["final_semantic_status"] = status
        raw_high = (image_payload or {}).get("entry_high")
        if raw_high in (None, ""):
            raw_high = self._text_entry_range_second(raw_text, canonical.get("entry"))
        entry_high = self._entry_range_high(raw_high, canonical.get("entry"), canonical.get("direction", canonical.get("side")), canonical.get("stop_loss"))
        if entry_high is not None:
            canonical["entry_high"] = entry_high  # display only: the stored entry stays the first value
        explicit_market = None if market_conflict else (image_market or caption_market)
        # Owner rule: a message that states no market but names a leverage is a FUTURES message. Firm, not an assumption.
        from capitalguard.interfaces.telegram.leverage_text import market_leverage, valid_leverage
        # Text: only a leverage written with a leverage word, or a bare Nx on the signal header line. An image-only message
        # (no caption text) uses the image reading's leverage, capped to 1..125.
        has_leverage = (market_leverage(raw_text, canonical.get("asset")) is not None) if (raw_text or "").strip() else (valid_leverage(canonical.get("leverage")) is not None)
        inferred_futures = (not market_conflict) and (not explicit_market) and has_leverage
        canonical["market"] = None if market_conflict else (explicit_market or ("FUTURES" if inferred_futures else (
            str(default_market).strip().upper() if default_market else None
        )))
        market_resolution = {
            "value": canonical["market"],
            "source": "CONFLICT" if market_conflict else (
                "EXPLICIT" if explicit_market else ("INFERRED_FROM_LEVERAGE" if inferred_futures else (
                    "POLICY_DEFAULT" if canonical["market"] else None))),
        }
        if explicit_market == "SPOT" and has_leverage:
            market_resolution["note"] = "SPOT_WITH_LEVERAGE"   # stated spot plus a leverage: stated market stays, card says needs review
        if explicit_market:
            market_resolution["stated_in"] = "IMAGE" if image_market else "CAPTION"
        unspecified: list[str] = []
        if canonical["market"] is None and not market_conflict:
            from capitalguard.config import settings
            if getattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", False):
                # Switch ON: a message that states no market is still a complete signal. The card says "unspecified"
                # and the replay uses the configured series, labelled assumed. It does not block the simulation.
                unspecified.append("market")
            else:
                missing.append("market")
                if status == "SUCCESS":
                    status = "INCOMPLETE"
                    for rows in evidence.values():
                        for item in rows:
                            item["final_semantic_status"] = status
        return {
            "materialization_version": self.MATERIALIZATION_VERSION,
            "status": status,
            "canonical": canonical,
            "field_evidence": evidence,
            "missing_fields": missing,
            "unspecified_fields": unspecified,
            "conflicting_fields": conflicts,
            **({"semantic_issues": issues} if issues else {}),
            "market_resolution": market_resolution,
            **({"asset_source_issue": asset_source_issue} if asset_source_issue else {}),
        }

    def materialize_revision(
        self,
        session: Session,
        *,
        revision_id: int,
        image_result: dict[str, Any] | None = None,
        image_provenance: dict[str, Any] | None = None,
        default_market: str | None = None,
    ) -> dict[str, Any]:
        revision = session.get(HistoricalMessageRevision, revision_id)
        if revision is None:
            raise HistoricalSemanticMaterializationError("Historical message revision does not exist")
        interpretation = self.interpreter.interpret_revision(session, revision_id=revision_id)
        from capitalguard.application.services.historical_ai_first_adapter import authoritative_receipt
        from capitalguard.application.services.historical_single_truth import projection_from_record, single_truth_record
        from capitalguard.infrastructure.db.models import HistoricalForwardReceipt

        receipt = session.get(HistoricalForwardReceipt, revision.receipt_id) if revision.receipt_id else None
        single_source = authoritative_receipt(receipt)
        if single_source:
            reading = single_truth_record(session, revision.receipt_id, HistoricalForwardReceipt)
            projection = projection_from_record(reading or {"reading": {}, "needs_review": True}, {}, default_market)
            projection["intake_read_available"] = bool(reading)
            return self._store_projection(session, revision, interpretation, projection, image_provenance, selected=True)
        candidates = []
        if revision.raw_text and revision.raw_text.strip():
            candidates.extend(self.candidate_service.extract(session, interpretation_id=interpretation.id))
        if image_result:
            candidates.extend(
                self._persist_image_candidates(
                    session,
                    interpretation=interpretation,
                    image_result=image_result,
                    image_provenance=image_provenance,
                )
            )
        projection = self._build_projection(
            candidates,
            raw_text=revision.raw_text,
            image_payload=self._image_payload(image_result),
            default_market=default_market,
        )
        if getattr(revision, "receipt_id", None):
            st_record = single_truth_record(session, revision.receipt_id, HistoricalForwardReceipt)
            logging.getLogger(__name__).warning("Projection source: revision_receipt_id=%s record_found=%s image=%s",
                                                revision.receipt_id, st_record is not None, bool(image_result))
            if st_record is not None:
                # The AI reading is the record; candidate rows (text or chart image) are evidence only: no override, no conflict.
                # With an image attached the record is used when it is complete by itself; an image-only post (a record
                # with no prices) keeps the image candidates, as before.
                from_record = projection_from_record(st_record, projection, default_market)
                if not image_result or from_record.get("status") == "SUCCESS":
                    if image_result:
                        # Names only: the fields where the image candidates disagree with the AI reading. The reading stays
                        # the record (images are evidence only); the disagreement is kept for review and diagnostics.
                        differ = [str(k)[:32] for k in (projection.get("conflicting_fields") or [])][:8]
                        if differ:
                            from_record["image_disagreement"] = differ
                    projection = from_record
        if not image_result and not (getattr(revision, "receipt_id", None)
                                     and single_truth_record(session, revision.receipt_id, HistoricalForwardReceipt) is not None):
            # Stage 8 confinement, function by function: text candidates
            # are deterministic evidence marking only. Without the AI
            # reading (or an AI image reading) they may flag/block and be
            # shown for review, but they never become a SUCCESS canonical
            # reading and never enter simulation. The exit is the AI
            # re-read or the documented manual card (stage 6).
            projection = {**projection,
                          "status": "INCOMPLETE" if projection.get("status") == "SUCCESS" else projection.get("status"),
                          "reader_version": "local",
                          "reading_needs_review": True,
                          "local_evidence_only": True}
        else:
            projection = {**projection, "reader_version": projection.get("reader_version") or "ai"}
        if getattr(revision, "receipt_id", None):
            from capitalguard.application.services.historical_structured_review import source_review
            receipt = session.get(HistoricalForwardReceipt, revision.receipt_id)
            routing = ((getattr(receipt, "metadata_json", None) or {}).get("ai_routing") or {})
            if routing.get("mode") == "AI_FIRST":
                reading = routing.get("final_reading") or {}
                if reading and reading.get("stop_loss") in (None, ""):
                    # The historical reader's partial value is the one shown and cannot be backfilled by candidate rows.
                    projection = {**projection, "status": "INCOMPLETE",
                                  "canonical": {**projection["canonical"], "stop_loss": None},
                                  "missing_fields": list(dict.fromkeys([*projection["missing_fields"], "stop_loss"]))}
                review = source_review(routing, revision.raw_text or "")
                if review.get("path_issues"):
                    status = "CONFLICT" if projection.get("conflicting_fields") else "AMBIGUOUS"
                    projection = {**projection, "status": status, "structured_review": review,
                                  "conflicting_fields": list(dict.fromkeys([*(projection.get("conflicting_fields") or []),
                                                                            *(field for _, field in review["path_issues"])]))}
                    projection["field_evidence"] = {k: [dict(row, final_semantic_status=status) for row in rows]
                                                     for k, rows in (projection.get("field_evidence") or {}).items()}
        return self._store_projection(session, revision, interpretation, projection, image_provenance)

    def _store_projection(self, session, revision, interpretation, projection, image_provenance, *, selected=False):
        if selected:
            projection = {**projection, "intake_scope": "VERIFIED_DIRECT_CHANNEL_TEXT"}
        draft = self.adjudicator.adjudicate(session, revision_id=revision.id,
            **({"selected_reading_status": projection.get("status")} if selected else {}))
        draft.evidence_chain_json = {
            **(draft.evidence_chain_json or {}),
            "semantic_materialization": projection,
            "materialization_version": self.MATERIALIZATION_VERSION,
        }
        interpretation.provenance_json = {
            **(interpretation.provenance_json or {}),
            "semantic_materialization": {
                "version": self.MATERIALIZATION_VERSION,
                "revision_id": revision.id,
                "draft_id": draft.id,
                "image_provenance": image_provenance,
            },
        }
        session.flush()
        return projection

    def materialize_related_revisions(
        self,
        session: Session,
        *,
        anchor_revision_id: int,
        related_revision_ids: list[int],
    ) -> dict[str, Any]:
        """Materialize approved related revisions without flattening their evidence."""
        revisions = [session.get(HistoricalMessageRevision, anchor_revision_id)]
        revisions.extend(session.get(HistoricalMessageRevision, item) for item in related_revision_ids)
        if any(item is None for item in revisions):
            raise HistoricalSemanticMaterializationError("Related historical revision does not exist")
        message_ids = [item.message_id for item in revisions]
        if len(set(message_ids)) != len(message_ids):
            raise HistoricalSemanticMaterializationError("Related revisions must belong to distinct messages")
        if related_revision_ids:
            from capitalguard.infrastructure.db.models import HistoricalMessageRelationship

            relationships = session.execute(
                select(HistoricalMessageRelationship).where(
                    HistoricalMessageRelationship.source_message_id.in_(message_ids[1:]),
                    HistoricalMessageRelationship.target_message_id == message_ids[0],
                    HistoricalMessageRelationship.review_status == "ACCEPTED",
                )
            ).scalars().all()
            if len(relationships) != len(related_revision_ids):
                raise HistoricalSemanticMaterializationError("Related-message context is not approved")
        projections = [
            self.materialize_revision(session, revision_id=item.id)
            for item in revisions
        ]
        interpretation_ids = [
            row.id
            for row in session.execute(
                select(HistoricalContentInterpretation).where(
                    HistoricalContentInterpretation.revision_id.in_(item.id for item in revisions)
                )
            ).scalars().all()
        ]
        candidates = session.execute(
            select(HistoricalFinancialCandidate).where(
                HistoricalFinancialCandidate.interpretation_id.in_(interpretation_ids)
            )
        ).scalars().all()
        combined = self._build_projection(
            list(candidates),
            raw_text="\n".join(item.raw_text or "" for item in revisions),
        )
        combined["related_context"] = {
            "anchor_revision_id": anchor_revision_id,
            "related_revision_ids": related_revision_ids,
            "source_revision_ids": [item.id for item in revisions],
            "individual_statuses": [item["status"] for item in projections],
        }
        anchor_interpretation = session.execute(
            select(HistoricalContentInterpretation).where(
                HistoricalContentInterpretation.revision_id == anchor_revision_id
            )
        ).scalar_one()
        anchor_draft = self.adjudicator.adjudicate(session, revision_id=anchor_revision_id)
        anchor_draft.evidence_chain_json = {
            **(anchor_draft.evidence_chain_json or {}),
            "semantic_materialization": combined,
            "materialization_version": self.MATERIALIZATION_VERSION,
        }
        session.flush()
        return combined

