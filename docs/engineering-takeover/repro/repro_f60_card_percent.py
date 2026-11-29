# LOCAL pure function; no Telegram calls.
from capitalguard.interfaces.telegram.presentation_adapter import _format_targets
print(_format_targets([{"price":"160","close_percent":50.0},{"price":"170","close_percent":50.0}]))
print("--- with 'percentage' key:")
print(_format_targets([{"price":"160","percentage":50.0}]))
