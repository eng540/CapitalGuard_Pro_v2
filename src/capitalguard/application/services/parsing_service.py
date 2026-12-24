"""Deterministic text/number evidence helpers (plan stage 8).

Stage 8 (owner 2026-12-22 19:52) deleted the local reading decision that
lived here: regex templates, the NER fallback and ``extract_trade_data``
had no production caller and a local interpreter may never decide a
reading. What remains is system logic only — normalization, number/unit
parsing, target-token evidence and asset/side *marking* used to flag or
block an AI reading, never to fill one. The AI reader alone interprets;
a documented human correction is the only other source of values.
"""
from __future__ import annotations

import logging
import re
import unicodedata
import hashlib
from typing import Dict, Any, Optional, List, Tuple
from decimal import Decimal

from capitalguard.infrastructure.db.repository import ParsingRepository
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)


class ParsingService:
    """Evidence-marking helpers only; never a reading decision (stage 8)."""

    def __init__(self, parsing_repo_class: type[ParsingRepository], idempotency_window_seconds: int = 300):
        self.parsing_repo_class = parsing_repo_class
        self.idempotency_window_seconds = int(idempotency_window_seconds)
        self._AR_TO_EN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
        self._SUFFIXES = {"K": Decimal("1000"), "M": Decimal("1000000"), "B": Decimal("1000000000")}
        self._side_maps = {
            'LONG': ('long', 'buy', 'شراء', 'صعود'),
            'SHORT': ('short', 'sell', 'بيع', 'هبوط'),
        }
        self.ASSET_BLACKLIST = {
            'ACTIVE', 'SIGNAL', 'PERFORMANCE', 'ENTRY', 'STOP', 'PLAN', 'EXIT',
            'NOTES', 'LONG', 'SHORT',
            # F-59: order verbs are never assets; without these the bare-word
            # fallback in _find_asset_and_side returned "BUY"/"SELL" as the asset.
            'BUY', 'SELL',
        }

    # ---------------- Normalization & Numeric Helpers ----------------
    def _normalize_text(self, text: str) -> str:
        if not text: return ""
        s = unicodedata.normalize("NFKC", text)
        s = s.translate(self._AR_TO_EN_DIGITS)
        s = s.replace("،", ",")
        s = re.sub(r'[^\w\s\u0600-\u06FF@:.,\d\-+%$#/|]', ' ', s, flags=re.UNICODE)
        s = re.sub(r'(\r\n|\r|\n){2,}', '\n', s)
        s = re.sub(r'\s{2,}', ' ', s)
        return s.strip()

    def _normalize_for_key(self, text: str) -> str:
        return self._normalize_text(text).upper()

    def _compute_hint_hash(self, content: str) -> str:
        h = hashlib.sha256(self._normalize_for_key(content).encode('utf-8')).hexdigest()
        return h

    def _parse_one_number(self, token: str) -> Optional[Decimal]:
        if token is None: return None
        try:
            t = unicodedata.normalize("NFKC", str(token)).strip().replace(",", "")
            t = t.translate(self._AR_TO_EN_DIGITS).upper()
            t = t.translate(str.maketrans({"ك": "K", "م": "M", "ب": "B"}))
            if not t:
                return None
            multiplier = Decimal("1")
            num_part = t
            if t[-1].isalpha() and t[-1] in self._SUFFIXES:
                multiplier = self._SUFFIXES[t[-1]]
                num_part = t[:-1]
            if not re.fullmatch(r"[+\-]?\d*\.?\d+", num_part):
                return None
            val = Decimal(num_part) * multiplier
            return val if val.is_finite() and val > 0 else None
        except Exception:
            return None

    def _parse_pct_marker(self, pct_str: str) -> Tuple[bool, float]:
        """Parse an explicitly typed `@ N` percentage marker. _parse_one_number has price semantics and flattens
        0 to None; a typed `@ 0`/`@ 0.0` is a real observed allocation and must not vanish. Returns
        (typed, value): typed=False only when the text is not a finite number; values outside 0..100 keep the
        established 0.0 sanitization. Suffixes (K/M/B) are NOT valid in percentages."""
        try:
            t = unicodedata.normalize("NFKC", str(pct_str)).strip().replace(",", "")
            t = t.translate(self._AR_TO_EN_DIGITS)
            if not t or not re.fullmatch(r"[+\-]?\d*\.?\d+", t):
                return False, 0.0
            val = Decimal(t)
            if not val.is_finite():
                return False, 0.0
            return True, float(val) if Decimal("0") <= val <= Decimal("100") else 0.0
        except Exception:
            return False, 0.0

    def _parse_targets_list(self, tokens: List[str], mark_observed: bool = False) -> List[Dict[str, Any]]:
        parsed_targets: List[Dict[str, Any]] = []
        if not tokens:
            return parsed_targets

        normalized_tokens = [str(token).strip() for token in tokens if token]
        has_marker = any("@" in token for token in normalized_tokens)
        missing_indexes: List[int] = []

        for token in normalized_tokens:
            try:
                price_str = token
                pct_str = ""
                marker_present = "@" in token
                if marker_present:
                    price_str, pct_str = token.split("@", 1)
                    pct_str = pct_str.strip().replace("%", "")
                price = self._parse_one_number(price_str.strip())
                pct_f = 0.0
                if marker_present and pct_str:
                    _typed, pct_f = self._parse_pct_marker(pct_str)
                if price is not None:
                    parsed_targets.append({"price": price, "close_percent": pct_f})
                    # Only bare targets (no `@` at all) are unobserved gaps. Any typed marker text - valid,
                    # zero, out of range (sanitized to 0.0) or unparseable - is protected from silent filling.
                    if not marker_present:
                        missing_indexes.append(len(parsed_targets) - 1)
            except Exception as _exc:
                _log_swallowed(log, "parsing_service:149", _exc, level=logging.DEBUG)
                continue

        if not parsed_targets:
            return parsed_targets

        explicit_total = sum(
            target["close_percent"]
            for index, target in enumerate(parsed_targets)
            if index not in missing_indexes
        )
        if missing_indexes and has_marker and explicit_total < 100.0:
            # Only carry forward the remaining percentage to bare targets
            # appearing after an explicit percentage. A bare target before
            # the first explicit percentage remains 0% by design.
            explicit_indexes = [
                index for index, token in enumerate(normalized_tokens)
                if "@" in token and token.split("@", 1)[1].strip().replace("%", "")
            ]
            last_explicit = max(explicit_indexes, default=-1)
            trailing_missing = [index for index in missing_indexes if index > last_explicit]
            if trailing_missing:
                remaining = max(0.0, 100.0 - explicit_total)
                # Whole 0.01% units (the stored share precision): the
                # computed default must itself be storable exactly, with
                # the indivisible units going to the earliest targets.
                units = int(round(remaining * 100))
                base, extra = divmod(units, len(trailing_missing))
                for position, index in enumerate(trailing_missing):
                    parsed_targets[index]["close_percent"] = (
                        base + (1 if position < extra else 0)) / 100
        elif not has_marker:
            # Preserve the established convention for bare target lists:
            # the final target closes the remaining position.
            parsed_targets[-1]["close_percent"] = 100.0

        if mark_observed:
            # Allocation provenance for AI-first routing: only a target whose percentage came from an explicit
            # `@ N` marker is observed; bare targets, fill-forward shares and the final-100 convention are
            # parser-computed defaults, not readings from the source text. Typed but unparseable markers
            # (e.g. `@ abc`) stay observed (value 0.0): never silently fillable.
            for index, target in enumerate(parsed_targets):
                target["pct_observed"] = index not in missing_indexes

        return parsed_targets

    def _clean_text(self, text: str) -> str:
        """Backward-compatible name for the canonical text normalizer."""
        return self._normalize_text(text)

    def _find_asset_and_side(self, text: str) -> Tuple[Optional[str], Optional[str]]:
        asset, side = None, None
        txt = text.upper()
        for s, keywords in self._side_maps.items():
            if any(re.search(r'\b' + re.escape(kw.upper()) + r'\b', txt) for kw in keywords):
                side = s
                break
        # Standard trading pairs have priority over Telegram sequence tags.
        # In particular, #123/#46 are recommendation numbers, not financial assets.
        pair_match = re.search(r'\b([A-Z]{2,8}[/-]?(?:USDT|PERP|BTC|ETH))\b', txt)
        if pair_match and pair_match.group(1).upper() not in self.ASSET_BLACKLIST:
            asset = pair_match.group(1).upper().replace('/', '').replace('-', '')
        else:
            # Hashtags may identify an asset only when they contain at least one letter.
            hashtag_match = re.search(r'#([A-Z]*[A-Z0-9]{2,11})\b', txt)
            if hashtag_match and not hashtag_match.group(1).isdigit() and hashtag_match.group(1).upper() not in self.ASSET_BLACKLIST:
                asset = hashtag_match.group(1).upper()
            else:
                # F-59: skip leading order verbs (BUY/SELL) so they no longer hide
                # the real asset behind them ("BUY BTC entry ..."). The first
                # remaining word decides exactly as before: a blacklisted or
                # guard word still yields no asset instead of scanning on to a
                # word that was never the asset (e.g. LEVERAGE).
                for fallback in re.finditer(r'\b([A-Z]{3,8})\b', txt):
                    candidate = fallback.group(1).upper()
                    if candidate in ('BUY', 'SELL'):
                        continue
                    if candidate in self.ASSET_BLACKLIST:
                        break
                    if candidate in ['ENTRY', 'STOP', 'LONG', 'SHORT', 'TARGET']:
                        break
                    base_asset = candidate
                    # Telegram often writes the base symbol (e.g. BTC) while the
                    # execution market is the canonical USDT pair.
                    usdt_bases = {
                        'BTC', 'ETH', 'BNB', 'SOL', 'XRP', 'ADA', 'DOGE', 'AVAX',
                        'LINK', 'DOT', 'TRX', 'LTC', 'BCH', 'UNI', 'ATOM', 'ETC',
                        'FIL', 'NEAR', 'APT', 'ARB', 'OP', 'SUI', 'TON', 'PEPE',
                    }
                    asset = f"{base_asset}USDT" if base_asset in usdt_bases else base_asset
                    break
        return asset, side

    def _has_out_of_range_pct_marker(self, tokens: List[str]) -> bool:
        """F-59: True when a token carries a typed `@ N` marker whose value is a
        finite number outside 0..100. The established sanitize-to-0.0 behavior in
        _parse_pct_marker must not apply here: an out-of-range allocation silently
        zeroed changes the stored trade, so the caller rejects the parse instead."""
        for token in tokens:
            if "@" not in token:
                continue
            pct_text = token.split("@", 1)[1].strip().replace("%", "")
            try:
                t = unicodedata.normalize("NFKC", pct_text).strip().replace(",", "")
                t = t.translate(self._AR_TO_EN_DIGITS)
                if not t or not re.fullmatch(r"[+\-]?\d*\.?\d+", t):
                    continue  # unparseable marker: kept by the established 0.0 handling
                val = Decimal(t)
                if val.is_finite() and not (Decimal("0") <= val <= Decimal("100")):
                    return True
            except Exception as _exc:
                _log_swallowed(log, "parsing_service:pct_marker_range", _exc, level=logging.DEBUG)
                continue
        return False

    def _target_tokens_historical(self, text: str) -> List[str]:
        """F-59: tokenize targets with the historical parser's tokenizer so the
        interactive fallback and the historical path read the same text the same
        way (`tp1: x tp2: y` markers with lookaheads). Deferred import: the
        historical parser module imports this service at module level."""
        try:
            from capitalguard.application.services.historical_parser_service import HistoricalParserService
            return HistoricalParserService(self)._target_tokens(text)
        except Exception as e:
            log.debug("Historical target tokenizer unavailable in NER fallback (%s)", type(e).__name__)
            return []

    def _target_tokens_legacy(self, text: str) -> List[str]:
        """Pre-fix single-regex target tokenizer, kept only as evidence
        comparison: when it finds more target tokens than the historical
        tokenizer, the wider evidence set is marked (never a reading)."""
        tpat = r'(?:TARGETS?|TPS?(?:(?=(\d{1,2}(?![\d.,])))\1(?:\s*[:=>])?|(?!\d)|(?=\d{3}))|هدف|اهداف)\s*(?!\d{1,2}:\d{2}(?!\d))(?:(?:\d+)\s*[:=>]\s*)?(?P<t>(?:(?![\d.,]*:\d)[\d.,]+[KMB]?\s*(?:@\d+%?)?\s*[\s,\n]*)+)'
        tm = re.search(tpat, text, re.IGNORECASE)
        if not tm:
            return []
        return [t for t in re.split(r'[\s,\n,]+', tm.group('t')) if t]

    def evidence_target_tokens(self, text: str) -> List[str]:
        """Target-token evidence marking (stage 8): scrub currency units
        after a number so a following target token is never lost, then
        mark the wider of the historical/legacy token sets. This flags
        evidence for the AI reading; it extracts no reading values."""
        scrubbed = re.sub(r'(?<=\d)\s+(?:(?:usdt|usd|dollars?|pips)\b|\$(?=\s))',
                          ' ', text, flags=re.IGNORECASE)
        tokens = self._target_tokens_historical(scrubbed)
        legacy_tokens = self._target_tokens_legacy(scrubbed)
        return legacy_tokens if len(legacy_tokens) > len(tokens) else tokens
