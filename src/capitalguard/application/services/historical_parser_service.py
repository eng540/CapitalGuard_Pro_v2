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

    # Share marker after a target number. Binds ONLY:
    #   glued integer, % optional .......... 120@50, 120@50%
    #   glued decimal, % required .......... 120@50.5%
    #   spaced form, % required ............ 120 @ 50%
    # Any other GLUED @text stays bound as a typed (invalid) marker (120@abc
    # -> observed 0.0, never silently fillable). SPACED non-% text is never a
    # share: `@ 12:30`, `@ 5 pm`, `@ 12.30`, `@ 1230` (times) stay unbound.
    _SHARE = (
        r"(?:@[0-9٠-٩]+%?(?![\w.:])"
        r"|@[0-9٠-٩]+\.[0-9٠-٩]+%(?![\w.:])"
        r"|\s+@\s*[0-9٠-٩]+(?:\.[0-9٠-٩]+)?%(?![\w.:])"
        rf"|@(?![0-9٠-٩]+\.[0-9٠-٩]+(?!%)(?![\w.:]))\S+)"
    )

    # A glued decimal WITHOUT '%' is never a share: it is consumed but not
    # captured, so `120@49.5` leaves a bare 120 (declared follow-up change;
    # previously the catch-all bound it and it was read as 49.5).
    _TRAIL_NO_PCT_DECIMAL = r"(?:@[0-9٠-٩]+\.[0-9٠-٩]+(?!%)(?![\w.:]))?"

    # Labeled markers (`TP1: 110 @ 40`) keep the established looser convention:
    # a spaced bare number binds (pinned live-compatibility behavior, incl.
    # `@ 0.0` and pct_observed provenance), and spaced non-numeric garbage
    # stays bound as a typed-invalid marker (`@ abc` -> observed 0.0). A spaced
    # clock time or time-of-day never binds: the number guard rejects `:` and a
    # following time word (`@ 5 pm`, `@ 12 a.m.`, `@ 5 UTC`, `@ 5 o'clock`,
    # `@ 5 hrs`, `@ 5 hours`).
    _SHARE_LABELED = (
        r"(?:@[0-9٠-٩]+%?(?![\w.:])"
        r"|@[0-9٠-٩]+\.[0-9٠-٩]+%(?![\w.:])"
        r"|\s+@\s*[0-9٠-٩]+(?:\.[0-9٠-٩]+)?%(?![\w.:])"
        r"|\s+@\s*[0-9٠-٩]+(?:\.[0-9٠-٩]+)?(?![\w.:٠-٩])(?!\s*(?:[aApP]\.?\s?[mM]\.?|utc|o[\s'’]?clock|hrs?|hours?)\b)"
        r"|\s+@\s*(?![0-9٠-٩])\S+"
        rf"|@(?![0-9٠-٩]+\.[0-9٠-٩]+(?!%)(?![\w.:]))\S+)"
    )

    def __init__(
        self,
        parsing_service: ParsingService,
        consistency_service: FinancialConsistencyService | None = None,
    ):
        self.parsing_service = parsing_service
        self.consistency_service = consistency_service or FinancialConsistencyService()
        self.outcome_service = HistoricalOutcomeReconciliationService()

    def _number_after(self, text: str, labels: str) -> Decimal | None:
        match = re.search(rf"(?:(?<![^\W\d_])|(?<=\bال)|(?<=\bوال)|(?<=\bبال))(?:{labels})\s*[:=\-]?\s*({self._NUMBER})", text, re.IGNORECASE)
        return self.parsing_service._parse_one_number(match.group(1)) if match else None

    def _signed_number_after(self, text: str, labels: str) -> Decimal | None:
        match = re.search(rf"(?:(?<![^\W\d_])|(?<=\bال)|(?<=\bوال)|(?<=\bبال))(?:{labels})\s*[:=\-]?\s*([+-]?{self._NUMBER})", text, re.IGNORECASE)
        return self.parsing_service._parse_one_number(match.group(1)) if match else None

    def _reported_pnl(self, text: str) -> Decimal | None:
        match = re.search(
            r"(?:(?<![^\W\d_])|(?<=\bال)|(?<=\bوال)|(?<=\bبال))(?:RESULT|PNL|PROFIT|LOSS|النتيجة|الربح|الخسارة)[^%\n]*?([+-]?" + self._NUMBER + r")\s*%",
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
            r"(?:(?<![^\W\d_])|(?<=\bال)|(?<=\bوال)|(?<=\bبال))(?:RESULT|PNL|PROFIT|LOSS|النتيجة|الربح|الخسارة)[^%\n]*?[+-]?" + self._NUMBER + r"\s*%",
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
        shares: list = []   # per matched target: the 📦 share written on its line, or None
        follow = re.compile(
            rf"[ \t,;/|]+(?:(?:and|و|ثم)[ \t]+)?([0-9٠-٩][0-9٠-٩,]*(?:\.[0-9٠-٩]+)?[Kk]?{self._SHARE}?){self._TRAIL_NO_PCT_DECIMAL}"
            r"(?![\w:%@])(?!\.\d)(?![ \t]*[-\u2013]\s*\$?\d)(?![ \t]*(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b|pips?|pts?|points?|min\w*|hours?|hrs?|days?|lots?|usdt|usd|dollars?|contracts?|\$|x\b|ساعة|دقيقة|يوم|نقطة|نقاط))",
            re.IGNORECASE,
        )
        for found in re.finditer(
            rf"{target_marker}\s*[:=\-]?\s*({self._NUMBER}{self._SHARE_LABELED}?){self._TRAIL_NO_PCT_DECIMAL}",
            text,
            re.IGNORECASE,
        ):
            if re.match(r"[0-9٠-٩]{1,2}[:：][0-9٠-٩]{2}(?![0-9٠-٩])", text[found.start(1):]):
                continue  # a clock time (17:46 in a "Latest Updates" line), not a target price
            matches.append(found.group(1))
            shares.append(self._package_share(text, found.end()) if "@" not in found.group(1) else None)
            # "tp 60500 61000": bare prices that follow the first target on the same line are more targets, unless a
            # unit word follows (20 pips), the number is a timeframe or year (15m, 2024: outside 0.2x to 5x of the first
            # target) or a clock time.
            first = self.parsing_service._parse_one_number(re.sub(r"@.*", "", found.group(1)))
            pos = found.end()
            while True:
                m = follow.match(text, pos)
                if not m:
                    break
                value = self.parsing_service._parse_one_number(re.sub(r"\s*@.*", "", m.group(1)))
                pos = m.end()
                if not (first and value and Decimal("0.2") <= value / first <= Decimal("5")):
                    continue
                if Decimal("1990") <= value <= Decimal("2100") and abs(value - first) / first > Decimal("0.2"):
                    continue  # a year, not a price near the first target
                matches.append(m.group(1))
                shares.append(None)
        out = [re.sub(r"\s+", "", match).rstrip(",;") for match in matches]
        # Package shares ("📦30%") are used only as a complete set: every target has one and they sum to 100 (+-0.1).
        # A mixed line (30, none, 50) or a set that does not add up gives none, never a guess.
        if out and len(shares) == len(out) and all(v is not None for v in shares) and abs(sum(shares) - Decimal(100)) <= Decimal("0.1"):
            out = [f"{tok}@{v}" for tok, v in zip(out, shares)]
        return out

    @staticmethod
    def _unused_package_shares(text: str, target_tokens: list[str]) -> list[float]:
        """Package shares that were not applied as a complete set stay as unbound percentage evidence (same
        conservative handling a bare "30%" always had), so routing still protects against a model allocation."""
        found = [float(x) for x in re.findall(r"PKGSHARE([0-9]+(?:\.[0-9]+)?)PCT", text)]
        applied = bool(found) and len(target_tokens) == len(found) and all("@" in t for t in target_tokens)
        return [] if applied else found

    @staticmethod
    def _package_share(text: str, pos: int) -> Decimal | None:
        line_rest = text[pos:].split("\n", 1)[0]
        m = re.search(r"PKGSHARE([0-9]+(?:\.[0-9]+)?)PCT", line_rest)
        if not m:
            return None
        value = Decimal(m.group(1))
        return value if Decimal("0") < value <= Decimal("100") else None

    _LEVERAGE = re.compile(r"(?<![\w.])([0-9]{1,3})\s*[xX\u00d7](?![\w])")

    # A bare "Nx" on the headline counts only when it sits right next to LONG/SHORT
    # ("BTCUSDT LONG 20x", "20x LONG"); "risk 3x reward" on the same line does not.
    _HEADLINE_LEVERAGE = re.compile(
        r"(?i)(?<![\w])(?:LONG|SHORT)(?![\w])[^\w\n]{0,4}([0-9]{1,3})\s*[xX\u00d7](?![\w])"
        r"|(?<![\w.])([0-9]{1,3})\s*[xX\u00d7][^\w\n]{0,4}(?:LONG|SHORT)(?![\w])")

    _KEYWORD_LEVERAGE = re.compile(
        r"(?:leverage|lev|\u0631\u0627\u0641\u0639\u0629|\u0631\u0627\u0641\u0639\u0647)"
        r"\s*[:=]?\s*([0-9]{1,3})\s*[xX\u00d7]?(?![\w])"
        r"|(?<![\w.])([0-9]{1,3})\s*[xX\u00d7]\s*(?:leverage|lev)",
        re.IGNORECASE)

    def _stated_leverage(self, raw_text: str) -> Decimal | None:
        """A stated leverage like "20x" / "20X" / "20×", else None.

        Anchored so an unrelated "Nx" elsewhere in the card ("volume up 2x") is never read as
        leverage: an explicit leverage/lev/رافعة keyword wins first, otherwise only a bare "Nx"
        on the headline line (the one carrying LONG/SHORT) counts. "0x" means unleveraged."""
        text = raw_text or ""
        m = self._KEYWORD_LEVERAGE.search(text)
        value: Decimal | None = None
        if m:
            value = Decimal(next(g for g in m.groups() if g))
        else:
            for line in text.split("\n"):
                if re.search(r"(?i)(?<![\w])(LONG|SHORT)(?![\w])", line):
                    lm = self._HEADLINE_LEVERAGE.search(line)
                    if lm:
                        value = Decimal(next(g for g in lm.groups() if g))
                    break
        if value is None or value <= 0:
            return None
        return value

    def _brackets_are_gains(self, raw_text: str, matches: list) -> bool:
        """True when the bracketed percentages on the target lines are each the target's own gain
        (|price-entry|/entry*100, or that times a stated leverage) and so are not shares."""
        try:
            norm = self.parsing_service._normalize_text(raw_text)
            entry = self._number_after(norm, r"ENTRY|IN|دخول")
            if not entry:
                return False
            lev = self._LEVERAGE.search(raw_text)
            factors = [Decimal(1)] + ([Decimal(lev.group(1))] if lev else [])
            for factor in factors:
                ok = True
                for m in matches:
                    price = self.parsing_service._parse_one_number(re.sub(r"^[A-Za-z]+[ \t]*\d{1,2}[ \t]*[:=][ \t]*", "", m.group(1)))
                    if not price:
                        ok = False
                        break
                    gain = abs(price - entry) / entry * 100 * factor
                    pct = Decimal(m.group(2))
                    if abs(pct - gain) > max(Decimal("0.15"), pct * Decimal("0.05")):
                        ok = False
                        break
                if ok:
                    return True
            return False
        except Exception:  # noqa: BLE001 - a failed check must not turn a bracket into a share
            return True

    def parse(self, raw_text: str) -> HistoricalParseResult:
        # The package emoji is dropped by normalization, so keep its share as a plain-ASCII marker for _target_tokens.
        original_text = raw_text
        marked = re.sub(r"📦\s*([0-9]+(?:\.[0-9]+)?)\s*%", r" PKGSHARE\1PCT ", raw_text or "")
        # An older result card writes a stated share as "TP1: 71,600.00 (40%)". The newer card shows the target's gain there
        # ("(0.6%)") and carries the share as a package emoji, so a line that already has a package share is left alone.
        # It is used only through the same complete-set rule (every target has one and they sum to 100).
        card_share = re.compile(
            r"((?:TP|TARGET)[ \t]*\d{1,2}[ \t]*[:=][ \t]*[0-9][0-9.,]*[Kk]?)[ \t]*\([ \t]*([0-9]+(?:\.[0-9]+)?)[ \t]*%[ \t]*\)",
            re.IGNORECASE)
        card_lines = [l for l in marked.split("\n") if "PKGSHARE" not in l and card_share.search(l)]
        if card_lines and not self._brackets_are_gains(raw_text or "", [card_share.search(l) for l in card_lines]):
            marked = "\n".join(
                line if "PKGSHARE" in line else card_share.sub(r"\1 PKGSHARE\2PCT ", line)
                for line in marked.split("\n")
            )
        cleaned = self.parsing_service._normalize_text(marked)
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
                leverage=self._stated_leverage(original_text),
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
                "unbound_pct_tokens": self._unbound_pct_tokens(cleaned) + self._unused_package_shares(cleaned, target_tokens),
                "financial_outcome": {
                    "status": outcome.status,
                    "derived_pnl_pct": str(outcome.derived_pnl_pct) if outcome and outcome.derived_pnl_pct is not None else None,
                    "reported_pnl_pct": str(outcome.reported_pnl_pct) if outcome and outcome.reported_pnl_pct is not None else None,
                    "errors": list(outcome.errors) if outcome else [],
                    "warnings": list(outcome.warnings) if outcome else [],
                } if outcome else None,
                "raw_text": original_text,
                "financial_consistency": {
                    "is_consistent": consistency.is_consistent,
                    "errors": list(consistency.errors),
                    "warnings": list(consistency.warnings),
                },
            },
            errors=tuple(errors),
        )
