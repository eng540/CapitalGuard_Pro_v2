from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


class ProtectionPolicyError(ValueError):
    """Raised when a profit-protection policy is unsafe or internally inconsistent."""


@dataclass(frozen=True)
class ProtectionPolicy:
    mode: str
    active: bool
    side: str
    entry: Decimal | None = None
    stop_loss: Decimal | None = None
    trailing_value: Decimal | None = None
    profit_stop_price: Decimal | None = None
    break_even_after_profit_pct: Decimal | None = None
    break_even_buffer: Decimal = Decimal("0")

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> "ProtectionPolicy":
        def decimal(name: str, default: Decimal | None = None) -> Decimal | None:
            value = record.get(name, default)
            if value is None:
                return None
            if isinstance(value, Decimal):
                return value
            try:
                return Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ProtectionPolicyError(f"{name} must be numeric") from exc

        return cls(
            mode=str(record.get("profit_stop_mode", "NONE")).upper(),
            active=bool(record.get("profit_stop_active", False)),
            side=str(record.get("side", "LONG")).upper(),
            entry=decimal("entry"),
            stop_loss=decimal("stop_loss"),
            trailing_value=decimal("profit_stop_trailing_value"),
            profit_stop_price=decimal("profit_stop_price"),
            break_even_after_profit_pct=decimal("break_even_after_profit_pct"),
            break_even_buffer=decimal("break_even_buffer", Decimal("0")) or Decimal("0"),
        )

    def validate(self) -> None:
        if self.mode not in {"NONE", "FIXED", "TRAILING", "BREAK_EVEN", "TIME_BASED"}:
            raise ProtectionPolicyError(f"Unsupported protection mode: {self.mode}")
        if self.side not in {"LONG", "SHORT"}:
            raise ProtectionPolicyError("side must be LONG or SHORT")
        if not self.active or self.mode == "NONE":
            return
        if self.entry is None or self.entry <= 0:
            raise ProtectionPolicyError("entry must be positive for active protection")
        if self.stop_loss is None or self.stop_loss <= 0:
            raise ProtectionPolicyError("stop_loss must be positive for active protection")
        # The stop may legitimately sit at or beyond entry once breakeven or trailing has moved it into
        # profit. Requiring it to stay on the loss side rejected every strategy change on such a trade
        # and made the engine silently skip an active trailing stop after its first ratchet. The loss-side
        # rule belongs to trade creation and the manual stop edit, not to profit protection.
        if self.mode == "TRAILING":
            if self.trailing_value is None or self.trailing_value <= 0:
                raise ProtectionPolicyError("TRAILING requires a positive trailing value")
        if self.mode == "FIXED":
            if self.profit_stop_price is None or self.profit_stop_price <= 0:
                raise ProtectionPolicyError("FIXED requires a positive profit stop price")
        if self.mode == "BREAK_EVEN":
            if self.break_even_after_profit_pct is None or self.break_even_after_profit_pct <= 0:
                raise ProtectionPolicyError("BREAK_EVEN requires a positive profit threshold")
            if self.break_even_buffer < 0:
                raise ProtectionPolicyError("break_even_buffer cannot be negative")

    def is_valid(self) -> bool:
        try:
            self.validate()
        except ProtectionPolicyError:
            return False
        return True


TRAILING_PERCENT_MAX = Decimal("10")  # same default as the engine (boot config percentage_threshold)


def describe_trailing(value: Decimal | None, side: str, percent_max: Decimal = TRAILING_PERCENT_MAX, unit: str | None = None) -> str:
    """Plain-language reading of a trailing value exactly as the engine interprets it. A stored unit
    ('percentage' / 'price_distance') wins; without one (NULL/'legacy_guess') the pre-F-50 reading stands:
    up to percent_max is a percent of the best price reached, above it is an absolute price distance."""
    if value is None or not value.is_finite() or value <= 0:
        return "Trailing distance not set"
    shown = format(value.normalize(), "f")
    extreme = "highest" if str(side).upper() == "LONG" else "lowest"
    where = "below" if str(side).upper() == "LONG" else "above"
    if unit == "percentage" or (unit in (None, "legacy_guess") and value <= percent_max):
        return f"Trailing stop follows {shown}% {where} the {extreme} price reached"
    return f"Trailing stop follows {shown} (price distance) {where} the {extreme} price reached"


def describe_trailing_ar(value: Decimal | None, side: str, percent_max: Decimal = TRAILING_PERCENT_MAX, unit: str | None = None) -> str:
    """Arabic reading of the trailing rule exactly as the engine interprets it (same unit rule as describe_trailing)."""
    if value is None or not value.is_finite() or value <= 0:
        return "لم تُحدَّد مسافة الوقف المتحرك"
    shown = format(value.normalize(), "f")
    long_side = str(side).upper() == "LONG"
    extreme = "أعلى" if long_side else "أدنى"
    where = "أسفل" if long_side else "أعلى"
    if unit == "percentage" or (unit in (None, "legacy_guess") and value <= percent_max):
        return f"يتبع الوقف السعر بمسافة {shown}% {where} {extreme} سعر وصل إليه"
    return f"يتبع الوقف السعر بمسافة {shown} (فرق سعر) {where} {extreme} سعر وصل إليه"
