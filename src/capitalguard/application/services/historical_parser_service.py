"""Non-operational parser for historical channel messages."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from capitalguard.application.services.financial_consistency_service import FinancialConsistencyService
from capitalguard.application.services.historical_outcome_reconciliation_service import HistoricalOutcomeReconciliationService
from capitalguard.application.services.parsing_service import ParsingService


@dataclass(frozen=True)
class HistoricalParseResult:
    parse_status: str
    parser_path: str
    confidence_score: Decimal
    data: dict[str, Any]
    errors: tuple[str, ...]


class HistoricalParserService:
    """Uses shared normalization rules but never calls CreationService."""

    _NUMBER = r"[0-9٠-٩][0-9٠-٩,]*(?:\.[0-9٠-٩]+)?[KkMmBb]?"

    def __init__(
        self,
        parsing_service: ParsingService,
        consistency_service: FinancialConsistencyService | None = None,
    ):
        self.parsing_service = parsing_service
        self.consistency_service = consistency_service or FinancialConsistencyService()
        self.outcome_service = HistoricalOutcomeReconciliationService()

    def _number_after(self, text: str, labels: str) -> Decimal | None:
        match = re.search(rf"(?:{labels})\s*[:=\-]?\s*({self._NUMBER})", text, re.IGNORECASE)
        return self.parsing_service._parse_one_number(match.group(1)) if match else None

    def _signed_number_after(self, text: str, labels: str) -> Decimal | None:
        match = re.search(rf"(?:{labels})\s*[:=\-]?\s*([+-]?{self._NUMBER})", text, re.IGNORECASE)
        return self.parsing_service._parse_one_number(match.group(1)) if match else None

    def _reported_pnl(self, text: str) -> Decimal | None:
        match = re.search(
            r"(?:RESULT|PNL|PROFIT|LOSS|النتيجة|الربح|الخسارة)[^%\n]*?([+-]?" + self._NUMBER + r")\s*%",
            text,
            re.IGNORECASE,
        )
        return self.parsing_service._parse_one_number(match.group(1)) if match else None

    def _unbound_pct_tokens(self, text: str) -> list[float]:
        """Bare percentage symbols ("30%") the target parser does not read. They are source evidence about
        allocation that cannot be bound to a target by rule: recorded (values only, in text order) so routing can
        accept a model allocation only when the source actually states it. Excluded: explicit `@ N` markers (read
        by the target parser) and reported-result percentages (PNL/RESULT/PROFIT/LOSS labels)."""
        scrubbed = re.sub(r"@\s*\S+", " ", text)
        scrubbed = re.sub(
            r"(?:RESULT|PNL|PROFIT|LOSS|النتيجة|الربح|الخسارة)[^%\n]*?[+-]?" + self._NUMBER + r"\s*%",
            " ", scrubbed, flags=re.IGNORECASE,
        )
        out: list[float] = []
        for m in re.finditer(r"(?<![\w.])([0-9٠-٩]+(?:\.[0-9٠-٩]+)?)\s*%", scrubbed):
            val = self.parsing_service._parse_one_number(m.group(1))
            if val is not None and Decimal("0") < val <= Decimal("100"):
                out.append(float(val))
        return out

    def _target_tokens(self, text: str) -> list[str]:
        # Consume a target index only when it is structurally separated from
        # the price (for example `TP1:78K` or `TP 1 78K`).  Without the
        # lookahead, `TP 78K` consumes the leading `7` as an index and leaves
        # `8K`, corrupting the canonical target value.
        target_marker = r"(?:(?:TP|TARGETS?|TGT|الهدف|الاهداف|الأهداف|هدف|اهداف|أهداف)(?:[ \t]*\d+)?(?=[ \t]*[:=\-])|(?:TP|TARGETS?|TGT|الهدف|الاهداف|الأهداف|هدف|اهداف|أهداف)\d{1,2}(?![\d.,KkMmBb])(?=[ \t]+[0-9٠-٩])|(?:TP|TARGETS?|TGT|الهدف|الاهداف|الأهداف|هدف|اهداف|أهداف)[ \t]+\d{1,2}(?![\d.,KkMmBb])(?=[ \t]+[0-9٠-٩])|(?:TP|TARGETS?|TGT|الهدف|الاهداف|الأهداف|هدف|اهداف|أهداف)(?=[ \t]+[0-9٠-٩]))"
        matches = []
        follow = re.compile(
            r"[ \t,;/|]+(?:(?:and|و|ثم)[ \t]+)?([0-9٠-٩][0-9٠-٩,]*(?:\.[0-9٠-٩]+)?[Kk]?)"
            r"(?![\w:%@])(?!\.\d)(?![ \t]*[-\u2013]\s*\$?\d)(?![ \t]*(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b|pips?|pts?|points?|min\w*|hours?|hrs?|days?|lots?|usdt|usd|dollars?|contracts?|\$|x\b|ساعة|دقيقة|يوم|نقطة|نقاط))",
            re.IGNORECASE,
        )
        for found in re.finditer(
            rf"{target_marker}\s*[:=\-]?\s*({self._NUMBER}(?:\s*@\s*\S+)?)",
            text,
            re.IGNORECASE,
        ):
            token = found.group(1)
            if "@" not in token:
                # Defect fix: a source that writes the share closed at each target as "📦30%" on the same line
                # ("TP1: 91300.0 (+0.2%) 📦30%"). Read it as price@pct; without it every share was lost (0.0).
                line_rest = text[found.end():].split("\n", 1)[0]
                share = re.search(r"PKGSHARE([0-9]+(?:\.[0-9]+)?)X", line_rest)
                if share and Decimal("0") < Decimal(share.group(1)) <= Decimal("100"):
                    token = f"{token}@{share.group(1)}"
            matches.append(token)
            # "tp 60500 61000": bare prices that follow the first target on the same line are more targets, unless a
            # unit word follows (20 pips), the number is a timeframe or year (15m, 2024: outside 0.2x to 5x of the first
            # target) or a clock time.
            first = self.parsing_service._parse_one_number(re.sub(r"@.*", "", found.group(1)))
            pos = found.end()
            while True:
                m = follow.match(text, pos)
                if not m:
                    break
                value = self.parsing_service._parse_one_number(m.group(1))
                pos = m.end()
                if not (first and value and Decimal("0.2") <= value / first <= Decimal("5")):
                    continue
                if Decimal("1990") <= value <= Decimal("2100") and abs(value - first) / first > Decimal("0.2"):
                    continue  # a year, not a price near the first target
                matches.append(m.group(1))
        return [re.sub(r"\s+", "", match).rstrip(",;") for match in matches]

    def parse(self, raw_text: str) -> HistoricalParseResult:
        # The package emoji is dropped by normalization, so keep its share as a plain-ASCII marker for _target_tokens.
        raw_text = re.sub(r"📦\s*([0-9]+(?:\.[0-9]+)?)\s*%", r" PKGSHARE\1X ", raw_text or "")
        cleaned = self.parsing_service._normalize_text(raw_text)
        asset, side = self.parsing_service._find_asset_and_side(cleaned)
        if not side:
            asset = None
        entry = self._number_after(cleaned, r"ENTRY|IN|دخول")
        stop_loss = self._number_after(cleaned, r"STOP(?:\s*LOSS)?|SL|وقف")
        target_tokens = self._target_tokens(cleaned)
        targets = self.parsing_service._parse_targets_list(target_tokens, mark_observed=True)
        exit_price = self._number_after(cleaned, r"EXIT(?:\s*PRICE)?|CLOSE(?:\s*PRICE)?|الخروج|إغلاق")
        reported_pnl_pct = self._reported_pnl(cleaned)
        errors: list[str] = []
        if not asset:
            errors.append("ASSET_NOT_FOUND")
        if not side:
            errors.append("SIDE_NOT_FOUND")
        if entry is None:
            errors.append("ENTRY_NOT_FOUND")
        if stop_loss is None:
            errors.append("STOP_NOT_FOUND")
        if not targets:
            errors.append("TARGETS_NOT_FOUND")

        outcome = None
        if exit_price is not None or reported_pnl_pct is not None:
            outcome = self.outcome_service.check_reported_outcome(
                side=side,
                entry=entry,
                exit_price=exit_price,
                reported_pnl_pct=reported_pnl_pct,
            )

        consistency = self.consistency_service.check(
            side=side,
            entry=entry,
            stop_loss=stop_loss,
            targets=targets,
        )
        errors.extend(consistency.errors)
        fields_present = int(bool(asset and side)) + int(entry is not None) + int(stop_loss is not None) + int(bool(targets))
        confidence = Decimal(str(min(1.0, fields_present / 4))).quantize(Decimal("0.0001"))
        if asset and side and entry is not None and stop_loss is not None and targets and consistency.is_consistent:
            status = "PARSED"
        elif fields_present:
            status = "PARTIAL"
        else:
            status = "UNPARSED"
        return HistoricalParseResult(
            parse_status=status,
            parser_path="shared_normalization_regex",
            confidence_score=confidence,
            data={
                "asset": asset,
                "side": side,
                "entry": entry,
                "stop_loss": stop_loss,
                "targets": targets,
                "exit_price": exit_price,
                "reported_pnl_pct": reported_pnl_pct,
                "unbound_pct_tokens": self._unbound_pct_tokens(cleaned),
                "financial_outcome": {
                    "status": outcome.status,
                    "derived_pnl_pct": str(outcome.derived_pnl_pct) if outcome and outcome.derived_pnl_pct is not None else None,
                    "reported_pnl_pct": str(outcome.reported_pnl_pct) if outcome and outcome.reported_pnl_pct is not None else None,
                    "errors": list(outcome.errors) if outcome else [],
                    "warnings": list(outcome.warnings) if outcome else [],
                } if outcome else None,
                "raw_text": raw_text,
                "financial_consistency": {
                    "is_consistent": consistency.is_consistent,
                    "errors": list(consistency.errors),
                    "warnings": list(consistency.warnings),
                },
            },
            errors=tuple(errors),
        )
