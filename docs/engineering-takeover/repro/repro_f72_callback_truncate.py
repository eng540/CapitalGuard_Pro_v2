"""Local pure-function repro: CallbackBuilder.create truncates by characters, not bytes, and silently shortens trailing ids."""
import capitalguard.application.services  # import-cycle guard
from capitalguard.interfaces.telegram import keyboards as k
print("MAX =", k.MAX_CALLBACK_DATA_LENGTH)
long_ascii = k.CallbackBuilder.create("pos", "close", "trade", "1" * 80)
print("ascii: len bytes", len(long_ascii.encode()), "->", long_ascii[-12:])
non_ascii = k.CallbackBuilder.create("pos", "close", "تداول" * 20)
print("arabic: chars", len(non_ascii), "bytes", len(non_ascii.encode()), "(Telegram limit is 64 bytes)")
print("parse of truncated id:", k.CallbackBuilder.parse(k.CallbackBuilder.create("pos", "close", "trade", "123456789012345678901234567890123456789012345678901234567890999"))["params"])
