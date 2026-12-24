"""CI boot regression: bot_data is the runtime service container.

PTB deep-copies bot_data before every persistence update; the service
container holds the Bot object, which refuses deepcopy. With bot_data
storage enabled the first periodic update raised, killed the
persistence updater, and user/chat/callback saves in the same run
never happened; shutdown raised the same way (reproduced locally
against a seeded PostgreSQL boot). Bot-data storage is disabled at
the PTB level, while the stored entry remains readable/writable for
the baseline import and rollback export.
"""
import asyncio
import copy

from capitalguard.infrastructure.telegram_persistence import (
    PostgresPersistence,
    RedisPersistence,
    dump_persistence,
    load_persistence,
)


class _FakeRedis:
    def __init__(self):
        self.values = {}
        self.hashes = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)
        self.hashes.pop(key, None)

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def hdel(self, key, field):
        self.hashes.get(key, {}).pop(field, None)

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))


def test_bot_data_storage_disabled_user_chat_callback_preserved():
    for persistence in (RedisPersistence(_FakeRedis()),):
        assert persistence.store_data.bot_data is False
        assert persistence.store_data.user_data is True
        assert persistence.store_data.chat_data is True
        assert persistence.store_data.callback_data is True


def test_update_bot_data_strips_runtime_keys_keeps_state():
    fake = _FakeRedis()
    persistence = RedisPersistence(fake)

    class _Bot:
        def __deepcopy__(self, memo):
            raise TypeError("Bot objects cannot be deepcopied!")

    asyncio.run(persistence.update_bot_data(
        {"services": {"notifier": _Bot()}, "auto_slots": {1: {}}, "mode": "live"}))
    assert asyncio.run(persistence.get_bot_data()) == {"mode": "live"}
    # The exact PTB failure mode: deepcopy of the runtime bot_data.
    runtime = {"services": {"notifier": _Bot()}}
    try:
        copy.deepcopy(runtime)
    except TypeError:
        pass
    else:  # pragma: no cover - documents why storage is disabled
        raise AssertionError("runtime bot_data unexpectedly deepcopyable")


def test_codec_round_trip_unchanged():
    assert load_persistence(dump_persistence({"mode": "live"})) == {"mode": "live"}
    assert PostgresPersistence is not None
