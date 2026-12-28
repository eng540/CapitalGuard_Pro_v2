"""PTB persistence: PostgreSQL-backed, Redis kept when it answers.

2026-12-24: the external Redis (tramway proxy) stopped answering
(ConnectionReset on ping, twice after restart) and Core refused to
start, so /ready was 502 with the whole product down for a store that
only holds PTB user/chat/bot/callback/conversation data. Owner ruling
was: external Redis stays while it works; when it stops, replace it.
Replacement here needs no sixth Railway service and no new external
dependency: the existing PostgreSQL database gains one table
(telegram_persistence_entries, Alembic 20261224_telegram_persistence)
and the same BasePersistence semantics run on it.

Selection at startup (build_startup_persistence) is sticky once the
transition to PostgreSQL has happened. Before any transition, if
REDIS_URL is set and answers a bounded ping, the Redis backend is used
exactly as before (no working function ended, no data moved); if it
is unset or does not answer, PostgreSQL is used, a durable selection
marker row is written into the PostgreSQL table, and the choice is
logged by name. After that transition, a later startup NEVER switches
back to Redis merely because a ping succeeds again: the marker (or,
for state saved by the first PostgreSQL build before the marker
existed, any entry already in the table) keeps PostgreSQL as the
state store, so updates saved there cannot vanish behind stale Redis
state. Returning to Redis would be a deliberate, separately decided
migration of the PostgreSQL entries, never a startup side effect.

First-transition baseline: the marker records whether the pre-outage
Redis state (user_data/chat_data/bot_data/callback_data, plus
conversations) has been imported into PostgreSQL yet
(``redis_baseline``: ``pending``/``imported``; a legacy marker without
the field, or pre-marker entries, means pending). Import runs at the
first transition if Redis is readable despite the failed ping, else
at the first later startup where Redis answers again, before the
backend is handed out: every Redis entry PostgreSQL does not already
hold is copied in byte-identical, PostgreSQL entries written during
the outage win per entry, and entries deleted in PostgreSQL during
the outage stay deleted (a tombstone row records each such deletion
while the baseline is pending). Only then is the baseline marked
imported, so stale Redis is never re-imported over newer state and a
later rollback export carries the merged whole instead of wiping the
original Redis keys with an empty/partial snapshot. Deletion and its
tombstone commit in one transaction, and the import merge (tombstone
and existing-entry checks, inserts, marker flip, tombstone clear)
runs in one transaction under a writer fence, so a failure or a
concurrent writer between those steps can never resurrect a deleted
entry or overwrite a newer PostgreSQL write with stale Redis state.
The marker is re-read inside that fenced transaction: a boot that
read stale Redis before another boot -- or the rollback preservation
below -- committed the import exits without merging, so a row
deleted between the two commits (after the tombstones were cleared)
is never re-imported. The fence wait is bounded by an explicit lock
timeout; a boot that cannot take the fence defers the import to the
next startup instead of hanging.
If the downgrade migration runs while the baseline is still pending,
it first preserves that baseline into PostgreSQL and commits it
before any Redis key is deleted, so a failed export loses nothing
and a retry exports the complete PostgreSQL snapshot. Declared loss
scope, the only one: an entry overwritten in PostgreSQL during the
outage supersedes its Redis version (per user/chat entry;
bot_data/callback_data are singletons), and a Redis
payload the codec cannot decode is skipped and counted in the log
instead of poisoning the store -- it was unreadable on either
backend. If Redis never answers again, nothing is imported and
nothing is claimed; the downgrade then refuses rather than wiping.

Declared exception from preservation: conversation states
(``ptb:v2:conversations`` in Redis, the ``conversations`` namespace
in PostgreSQL) are cleared at EVERY startup on BOTH backends -- the
pre-existing clean-slate policy, unchanged by this transition. They
are the one namespace never preserved across a restart; a rollback
export carries them to Redis, and the old release's next startup
clears them there too. User/chat/callback state is preserved.
``bot_data`` is runtime-only in this application (the live service
container and per-batch reply slots): PTB deep-copies it before every
persistence update, and the service container holds the Bot object,
which refuses deepcopy -- so with bot_data storage enabled the first
periodic update raised, killed the persistence updater task, and
user/chat/callback state stopped being saved at all, and shutdown
raised the same way. Bot-data storage is therefore disabled at the
PTB level; the stored bot_data entry is still read/written by the
baseline import and rollback export below, byte-identical.
"""
import copy
import json
import logging
import os
from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

from telegram.ext import BasePersistence, PersistenceInput

from capitalguard.config import settings

log = logging.getLogger(__name__)

# Bounded so a dead/blackholed Redis can never hang startup again.
REDIS_PING_TIMEOUT_SECONDS = 2.0


class _PersistenceCodec:
    """JSON codec for PTB persistence data; deliberately rejects unknown types."""

    @staticmethod
    def encode(value):
        if isinstance(value, dict):
            return {
                "__type__": "dict",
                "items": [[_PersistenceCodec.encode(k), _PersistenceCodec.encode(v)] for k, v in value.items()],
            }
        if isinstance(value, tuple):
            return {"__type__": "tuple", "items": [_PersistenceCodec.encode(v) for v in value]}
        if isinstance(value, set):
            return {"__type__": "set", "items": [_PersistenceCodec.encode(v) for v in value]}
        if isinstance(value, list):
            return [_PersistenceCodec.encode(v) for v in value]
        if isinstance(value, Decimal):
            return {"__type__": "decimal", "value": str(value)}
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        raise TypeError(f"Unsupported persistence type: {type(value).__name__}")

    @staticmethod
    def decode(value):
        if isinstance(value, list):
            return [_PersistenceCodec.decode(v) for v in value]
        if not isinstance(value, dict):
            return value
        marker = value.get("__type__")
        if marker == "dict":
            return {
                _PersistenceCodec.decode(k): _PersistenceCodec.decode(v)
                for k, v in value.get("items", [])
            }
        if marker == "tuple":
            return tuple(_PersistenceCodec.decode(v) for v in value.get("items", []))
        if marker == "set":
            return set(_PersistenceCodec.decode(v) for v in value.get("items", []))
        if marker == "decimal":
            if "value" not in value:
                raise ValueError("Decimal persistence payload has no value")
            return Decimal(value["value"])
        raise ValueError("Unknown persistence payload type")


def dump_persistence(value) -> bytes:
    return json.dumps(_PersistenceCodec.encode(value), separators=(",", ":")).encode("utf-8")


def load_persistence(data: bytes):
    return _PersistenceCodec.decode(json.loads(data.decode("utf-8")))


class _SharedPersistence(BasePersistence):
    """PTB semantics once; subclasses provide entry storage only.

    Storage contract (sync primitives, bytes payloads):
      _read(namespace, key) -> bytes | None
      _write(namespace, key, payload: bytes)
      _remove(namespace, key)
      _read_all(namespace) -> dict[str, bytes]
      _clear(namespace)
    Namespaces: bot_data / callback_data (key ''), chat_data / user_data
    (key = id), conversations (key = conversation name).
    """

    backend_name = "abstract"

    def __init__(self):
        # bot_data=False: see module docstring. It is the runtime
        # service container, not state; enabling it breaks every
        # periodic persistence update (Bot deepcopy) and with it the
        # user/chat/callback saves in the same run.
        super().__init__(store_data=PersistenceInput(bot_data=False))
        # Last snapshot this process wrote to (or read from) the store, per
        # user/chat. PTB refreshes user/chat data from the store before
        # EVERY update but only flushes in-memory changes every
        # update_interval (60s), so a plain dict.update(loaded) on refresh
        # overwrites newer unflushed state with the stale snapshot: live
        # 2026-12-26 that reverted a guided draft to its pre-type_handler
        # form (KeyError order_type at the prices step) and reverted a
        # fresh /rec session's activity stamp to an old one (instant
        # «انتهت مدة الجلسة»). The known snapshot lets refresh merge
        # three ways instead: keys changed locally since the snapshot are
        # newer and win (including local deletions, which are never
        # resurrected); external changes apply only to untouched keys.
        self._known_user_data: Dict[int, Dict[str, Any]] = {}
        self._known_chat_data: Dict[int, Dict[str, Any]] = {}
        # Identity of the in-memory dict PTB hands back on every refresh
        # (Application.user_data[user_id] is one long-lived dict). A
        # different dict object means a fresh local state that must be
        # loaded from the store, not a local deletion of every key.
        self._known_user_local: Dict[int, int] = {}
        self._known_chat_local: Dict[int, int] = {}
        # Last payload this process wrote/read for the singleton
        # namespaces. PTB flushes every update_interval (60s) whether
        # or not anything changed; rewriting identical state moved
        # the whole entry over the metered DB link 1440 times a day.
        # Skipping an unchanged write also stops this process from
        # clobbering a newer external write with its stale copy.
        self._known_singletons: Dict[str, Optional[bytes]] = {}

    @staticmethod
    def _merge_refresh(local: Dict[str, Any], loaded: Dict[str, Any],
                       known: Dict[str, Any]) -> Dict[str, Any]:
        """Apply ``loaded`` (store) onto ``local`` (in memory) without
        clobbering local changes made since ``known`` (last snapshot this
        process wrote/read). Returns the new known snapshot."""
        missing = object()
        for key in set(local) | set(loaded) | set(known):
            local_value = local.get(key, missing)
            known_value = known.get(key, missing)
            if local_value is not known_value and local_value != known_value:
                continue  # locally changed (or deleted) since the snapshot: newer, keep
            loaded_value = loaded.get(key, missing)
            if loaded_value is missing:
                local.pop(key, None)  # externally deleted, locally untouched
            else:
                local[key] = loaded_value
        return copy.deepcopy(loaded)

    def _read(self, namespace: str, key: str) -> Optional[bytes]:
        raise NotImplementedError

    def _write(self, namespace: str, key: str, payload: bytes) -> None:
        raise NotImplementedError

    def _remove(self, namespace: str, key: str) -> None:
        raise NotImplementedError

    def _read_all(self, namespace: str) -> Dict[str, bytes]:
        raise NotImplementedError

    def _clear(self, namespace: str) -> None:
        raise NotImplementedError

    async def clear_conversations(self) -> None:
        """Startup clean slate for conversation states: the declared
        exception from preservation, on both backends, every startup.
        No other namespace is cleared here."""
        self._clear("conversations")

    async def get_bot_data(self) -> Dict[str, Any]:
        data = self._read("bot_data", "")
        self._known_singletons["bot_data"] = data
        return load_persistence(data) if data else {}

    async def update_bot_data(self, data: Dict[str, Any]) -> None:
        # Direct callers (baseline/rollback paths) keep working; the
        # runtime-only keys never reach the codec.
        snapshot = {k: v for k, v in dict(data).items()
                    if k not in ("services", "auto_slots")}
        payload = dump_persistence(snapshot)
        if self._known_singletons.get("bot_data") == payload:
            return
        self._write("bot_data", "", payload)
        self._known_singletons["bot_data"] = payload

    async def get_chat_data(self) -> Dict[int, Dict[str, Any]]:
        data = {int(k): load_persistence(v) for k, v in self._read_all("chat_data").items()}
        self._known_chat_data = {chat_id: copy.deepcopy(value) for chat_id, value in data.items()}
        self._known_chat_local = {chat_id: id(value) for chat_id, value in data.items()}
        return data

    async def update_chat_data(self, chat_id: int, data: Dict[str, Any]) -> None:
        if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED and not data:
            self._remove("chat_data", str(chat_id))
            self._known_chat_data[chat_id] = {}
            return  # PTB marks even read-only first contacts; do not leave an ID-only entry.
        if self._known_chat_data.get(chat_id) == dict(data) and chat_id in self._known_chat_data:
            return  # unchanged since last write/read: no DB traffic
        self._write("chat_data", str(chat_id), dump_persistence(data))
        self._known_chat_data[chat_id] = copy.deepcopy(dict(data))

    async def get_user_data(self) -> Dict[int, Dict[str, Any]]:
        data = {int(k): load_persistence(v) for k, v in self._read_all("user_data").items()}
        self._known_user_data = {user_id: copy.deepcopy(value) for user_id, value in data.items()}
        self._known_user_local = {user_id: id(value) for user_id, value in data.items()}
        return data

    async def update_user_data(self, user_id: int, data: Dict[str, Any]) -> None:
        from capitalguard.interfaces.telegram.text_signal_handler import PREVIEW_KEY
        snapshot = dict(data)
        if (snapshot.get(PREVIEW_KEY) or {}).get("form_actor"):
            snapshot.pop(PREVIEW_KEY)  # An in-flight private card has one owning bot process.
        if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED and not data:
            self._remove("user_data", str(user_id))
            self._known_user_data[user_id] = {}
            return  # Same for a PTB user key created only to handle a notice.
        if self._known_user_data.get(user_id) == snapshot and user_id in self._known_user_data:
            return  # unchanged since last write/read: no DB traffic
        self._write("user_data", str(user_id), dump_persistence(snapshot))
        self._known_user_data[user_id] = copy.deepcopy(snapshot)

    async def get_conversations(self, name: str) -> Dict:
        data = self._read("conversations", name)
        return load_persistence(data) if data else {}

    async def update_conversation(self, name: str, key: Tuple[int, ...], new_state: Optional[object]) -> None:
        conversations = await self.get_conversations(name)
        before = dump_persistence(conversations)
        if new_state is None:
            conversations.pop(key, None)
        else:
            conversations[key] = new_state
        payload = dump_persistence(conversations)
        if payload != before:
            self._write("conversations", name, payload)

    async def drop_chat_data(self, chat_id: int) -> None:
        self._remove("chat_data", str(chat_id))
        self._known_chat_data.pop(chat_id, None)
        self._known_chat_local.pop(chat_id, None)

    async def drop_user_data(self, user_id: int) -> None:
        self._remove("user_data", str(user_id))
        self._known_user_data.pop(user_id, None)
        self._known_user_local.pop(user_id, None)

    async def get_callback_data(self) -> Optional[Any]:
        data = self._read("callback_data", "")
        self._known_singletons["callback_data"] = data
        return load_persistence(data) if data else None

    async def update_callback_data(self, data: Any) -> None:
        if data:
            payload = dump_persistence(data)
            if self._known_singletons.get("callback_data") == payload:
                return
            self._write("callback_data", "", payload)
            self._known_singletons["callback_data"] = payload
        elif not ("callback_data" in self._known_singletons
                  and self._known_singletons["callback_data"] is None):
            self._remove("callback_data", "")
            self._known_singletons["callback_data"] = None

    async def refresh_bot_data(self, bot_data: Dict) -> None:
        bot_data.update(await self.get_bot_data())

    async def refresh_chat_data(self, chat_id: int, chat_data: Dict) -> None:
        data = self._read("chat_data", str(chat_id))
        loaded = load_persistence(data) if data else {}
        known = self._known_chat_data.get(chat_id, {}) \
            if self._known_chat_local.get(chat_id) == id(chat_data) else {}
        self._known_chat_local[chat_id] = id(chat_data)
        self._known_chat_data[chat_id] = self._merge_refresh(chat_data, loaded, known)

    async def refresh_user_data(self, user_id: int, user_data: Dict) -> None:
        data = self._read("user_data", str(user_id))
        loaded = load_persistence(data) if data else {}
        from capitalguard.interfaces.telegram.text_signal_handler import PREVIEW_KEY
        if (user_data.get(PREVIEW_KEY) or {}).get("form_actor") or (loaded.get(PREVIEW_KEY) or {}).get("form_actor"):
            loaded.pop(PREVIEW_KEY, None)
        known = self._known_user_data.get(user_id, {}) \
            if self._known_user_local.get(user_id) == id(user_data) else {}
        self._known_user_local[user_id] = id(user_data)
        self._known_user_data[user_id] = self._merge_refresh(user_data, loaded, known)

    async def flush(self) -> None:
        pass


class RedisPersistence(_SharedPersistence):
    """Original backend, byte-identical Redis layout (ptb:v2:*)."""

    backend_name = "redis"

    def __init__(self, redis_client):
        super().__init__()
        self.redis_client = redis_client
        # v2 namespace prevents accidentally decoding legacy pickle payloads.
        prefix = "ptb:v2:"
        self.user_data_key = f"{prefix}user_data"
        self.chat_data_key = f"{prefix}chat_data"
        self.bot_data_key = f"{prefix}bot_data"
        self.callback_data_key = f"{prefix}callback_data"
        self.conversations_key = f"{prefix}conversations"
        self._keys = {
            "bot_data": self.bot_data_key,
            "callback_data": self.callback_data_key,
            "chat_data": self.chat_data_key,
            "user_data": self.user_data_key,
            "conversations": self.conversations_key,
        }

    def _read(self, namespace, key):
        if namespace in ("bot_data", "callback_data"):
            return self.redis_client.get(self._keys[namespace])
        return self.redis_client.hget(self._keys[namespace], key)

    def _write(self, namespace, key, payload):
        if namespace in ("bot_data", "callback_data"):
            self.redis_client.set(self._keys[namespace], payload)
        else:
            self.redis_client.hset(self._keys[namespace], key, payload)

    def _remove(self, namespace, key):
        if namespace in ("bot_data", "callback_data"):
            self.redis_client.delete(self._keys[namespace])
        else:
            self.redis_client.hdel(self._keys[namespace], key)

    def _read_all(self, namespace):
        return {
            (k.decode() if isinstance(k, bytes) else str(k)): v
            for k, v in self.redis_client.hgetall(self._keys[namespace]).items()
        }

    def _clear(self, namespace):
        self.redis_client.delete(self._keys[namespace])


class PostgresPersistence(_SharedPersistence):
    """Same semantics on the existing PostgreSQL database.

    Each operation is one short PK-indexed row read/write that commits
    immediately — the same blocking profile the sync Redis client always
    had. The table is created checkfirst on construction as a
    belt to the Alembic migration's braces (entrypoint migrates first).
    """

    backend_name = "postgresql"

    def __init__(self, session_factory=None, engine=None):
        super().__init__()
        if session_factory is None or engine is None:
            from capitalguard.infrastructure.db.base import SessionLocal, engine as default_engine
            session_factory = session_factory or SessionLocal
            engine = engine or default_engine
        self._session_factory = session_factory
        from capitalguard.infrastructure.db.models.telegram_persistence import (
            TelegramPersistenceEntry,
        )
        self._model = TelegramPersistenceEntry
        TelegramPersistenceEntry.__table__.create(engine, checkfirst=True)
        self._baseline_pending_cache: Optional[bool] = None

    def _read(self, namespace, key):
        with self._session_factory() as session:
            row = session.get(self._model, (namespace, key))
            return row.payload.encode("utf-8") if row else None

    def _write(self, namespace, key, payload):
        from sqlalchemy.exc import IntegrityError
        text = payload.decode("utf-8")
        for _attempt in range(2):
            with self._session_factory() as session:
                row = session.get(self._model, (namespace, key))
                if row is None:
                    session.add(self._model(namespace=namespace, entry_key=key, payload=text))
                else:
                    row.payload = text
                try:
                    session.commit()
                    return
                except IntegrityError:
                    session.rollback()  # concurrent first insert; retry as update
        raise RuntimeError("telegram persistence write conflicted twice")

    def _remove(self, namespace, key):
        from sqlalchemy import delete
        # Delete and tombstone in ONE transaction: while the Redis
        # baseline is still pending, a deletion here must not be
        # resurrected by the later baseline import (or the downgrade
        # preservation), so the tombstone both honor is written in
        # the same commit as the deletion itself. A failure anywhere
        # before that commit rolls both back -- the entry simply
        # remains, never deleted-without-tombstone. The DELETE runs
        # first so this transaction holds the writer lock before it
        # reads the marker: against a concurrent fenced import it
        # either commits first (import then sees the tombstone) or
        # waits for the import and then deletes the imported row
        # with the marker already flipped. Conversations are exempt
        # from tombstones: cleared at every startup anyway.
        pending = None
        with self._session_factory() as session:
            session.execute(
                delete(self._model).where(
                    self._model.namespace == namespace,
                    self._model.entry_key == key))
            if namespace not in (self._MARKER_NAMESPACE,
                                 self._TOMBSTONE_NAMESPACE,
                                 "conversations"):
                marker = session.get(
                    self._model,
                    (self._MARKER_NAMESPACE, self._MARKER_KEY))
                pending = not self._marker_is_imported(
                    marker.payload if marker is not None else None)
                if pending:
                    tombstone = {
                        "namespace": self._TOMBSTONE_NAMESPACE,
                        "entry_key": f"{namespace}:{key}",
                        "payload": dump_persistence(True).decode("utf-8"),
                    }
                    dialect = session.get_bind().dialect.name
                    if dialect in ("postgresql", "sqlite"):
                        # A concurrent identical deletion may insert
                        # the same tombstone first; that is the same
                        # outcome, not a conflict to surface.
                        if dialect == "postgresql":
                            from sqlalchemy.dialects.postgresql import (
                                insert as dialect_insert)
                        else:
                            from sqlalchemy.dialects.sqlite import (
                                insert as dialect_insert)
                        session.execute(
                            dialect_insert(self._model)
                            .values(**tombstone)
                            .on_conflict_do_nothing(
                                index_elements=["namespace",
                                                "entry_key"]))
                    else:
                        session.merge(self._model(**tombstone))
            session.commit()
        if pending is not None:
            self._baseline_pending_cache = pending

    def _read_all(self, namespace):
        from sqlalchemy import select
        with self._session_factory() as session:
            rows = session.execute(
                select(self._model.entry_key, self._model.payload)
                .where(self._model.namespace == namespace)
            ).all()
            return {k: v.encode("utf-8") for k, v in rows}

    def _clear(self, namespace):
        from sqlalchemy import delete
        with self._session_factory() as session:
            session.execute(delete(self._model).where(self._model.namespace == namespace))
            session.commit()

    # Durable backend-selection marker: written the first time this
    # backend is selected at startup, in a namespace no PTB getter
    # reads. Its presence is the recorded transition; startup must
    # not undo it because Redis answers a ping again. It also
    # records whether the pre-transition Redis baseline has been
    # imported yet (see module docstring).
    _MARKER_NAMESPACE = "__backend__"
    _MARKER_KEY = "selection"
    _TOMBSTONE_NAMESPACE = "__tombstone__"
    _BASELINE_NAMESPACES = ("user_data", "chat_data", "bot_data",
                            "callback_data", "conversations")

    def has_transitioned(self) -> bool:
        """True once PostgreSQL has become the state store: the marker
        row, or any entry saved by the first PostgreSQL build before
        the marker existed (that state must not vanish either)."""
        from sqlalchemy import select
        with self._session_factory() as session:
            row = session.execute(
                select(self._model.namespace).limit(1)).first()
            return row is not None

    @staticmethod
    def _marker_is_imported(payload: Optional[str]) -> bool:
        """True only when the marker payload records the baseline as
        imported. A missing marker, a legacy marker without the
        field, or an unreadable payload all mean not imported."""
        if payload is None:
            return False
        try:
            return load_persistence(
                payload.encode("utf-8")).get("redis_baseline") == "imported"
        except Exception:
            return False

    @staticmethod
    def _marker_payload(baseline: str) -> str:
        return dump_persistence(
            {"backend": "postgresql", "sticky": True,
             "redis_baseline": baseline}).decode("utf-8")

    def record_transition(self) -> None:
        # Insert-only, never an upsert: a concurrent fenced import
        # may flip the marker to imported while this waits, and a
        # pending marker must never overwrite that flip (it would
        # re-import stale Redis over later deletions).
        from sqlalchemy.exc import IntegrityError
        with self._session_factory() as session:
            if session.get(self._model, (self._MARKER_NAMESPACE,
                                         self._MARKER_KEY)) is not None:
                return
            session.add(self._model(
                namespace=self._MARKER_NAMESPACE,
                entry_key=self._MARKER_KEY,
                payload=self._marker_payload("pending")))
            try:
                session.commit()
            except IntegrityError:
                session.rollback()  # marker created concurrently
                return
        self._baseline_pending_cache = True

    def baseline_pending(self) -> bool:
        """True until the pre-transition Redis state has been imported
        (or proven absent by a completed import). A legacy marker
        without the field, pre-marker entries, or no marker at all
        all mean the import has not happened."""
        if self._baseline_pending_cache is None:
            raw = self._read(self._MARKER_NAMESPACE, self._MARKER_KEY)
            self._baseline_pending_cache = not self._marker_is_imported(
                raw.decode("utf-8") if raw else None)
        return self._baseline_pending_cache

    @staticmethod
    def _import_fence_statements(dialect_name: str, table_name: str):
        """SQL fencing the import merge, lock wait bounded first.

        PostgreSQL: an explicit SET LOCAL lock_timeout (the same
        10s bound the rollback preservation uses) before the SHARE
        ROW EXCLUSIVE lock, so a boot queued behind another boot's
        merge fails and defers instead of hanging startup; SET
        LOCAL dies with the transaction. SQLite (tests): the
        equivalent busy_timeout before BEGIN IMMEDIATE; the caller
        restores the connection's previous value afterwards, since
        that pragma is connection-scoped. Other dialects have no
        such fence syntax."""
        if dialect_name == "postgresql":
            return ["SET LOCAL lock_timeout = '10s'",
                    f"LOCK TABLE {table_name}"
                    " IN SHARE ROW EXCLUSIVE MODE"]
        if dialect_name == "sqlite":
            return ["PRAGMA busy_timeout = 10000", "BEGIN IMMEDIATE"]
        return []

    def import_redis_baseline(self, redis_client) -> Dict[str, int]:
        """Copy the pre-transition Redis state into PostgreSQL.

        Reads the whole ptb:v2:* layout first (a read failure imports
        nothing and leaves the baseline pending for the next
        startup), then merges every entry PostgreSQL does not already
        hold and no outage deletion tombstoned, byte-identical.
        PostgreSQL entries win per entry -- they are the newer writes.
        Undecodable payloads are skipped and counted, never imported
        to poison a getter.

        The whole merge is ONE transaction under a writer fence
        (SHARE ROW EXCLUSIVE on PostgreSQL, BEGIN IMMEDIATE on
        SQLite): the tombstone/existing checks, the inserts, the
        marker flip to imported and the tombstone clear commit
        together or not at all, and no concurrent writer can commit
        between a check and its insert. A writer that committed
        before the fence is seen by the checks (its tombstone or
        newer value wins); a writer that arrives during the merge
        waits, then applies on top of the imported state -- a
        deletion deletes the imported row, an update overwrites it.
        A crash or failure mid-merge rolls everything back, leaving
        the baseline pending and the tombstones intact for a clean
        re-run. Readers are not fenced.

        The Redis snapshot above is read BEFORE the fence, so it can
        be stale by the time the fence is taken: the durable marker
        is therefore re-read inside the fenced transaction, and if
        it already records imported -- another overlapping boot, or
        the rollback preservation, committed the import first --
        this call exits without merging (zero counts). Without that
        re-read, a row deleted after that first commit (marker
        already imported, tombstones already cleared, so no
        tombstone records the deletion) would be re-imported from
        this call's stale snapshot. The fence wait itself is
        bounded by an explicit lock timeout (see
        _import_fence_statements); timing out raises, and startup
        defers the import to the next boot. Returns per-outcome
        counts."""
        source = RedisPersistence(redis_client=redis_client)
        entries = []
        for namespace in self._BASELINE_NAMESPACES:
            if namespace in ("bot_data", "callback_data"):
                payload = source._read(namespace, "")
                if payload:
                    entries.append((namespace, "", payload))
            else:
                for key, payload in source._read_all(namespace).items():
                    entries.append((namespace, key, payload))
        from sqlalchemy import delete, select, text
        counts = {"imported": 0, "kept_postgres": 0,
                  "deleted_in_postgres": 0, "unreadable_skipped": 0}
        with self._session_factory() as session:
            dialect = session.get_bind().dialect.name
            prior_busy_timeout = None
            if dialect == "sqlite":
                # Connection-scoped pragma: remember the value the
                # fence statements replace, restore it afterwards so
                # the pooled connection carries no import side effect.
                prior_busy_timeout = session.execute(
                    text("PRAGMA busy_timeout")).scalar()
            try:
                for statement in self._import_fence_statements(
                        dialect, self._model.__tablename__):
                    session.execute(text(statement))
                # Re-read the durable marker UNDER the fence (see
                # docstring): imported already -- another boot or
                # the rollback preservation won -- means exit
                # without merging this stale snapshot.
                marker = session.get(
                    self._model,
                    (self._MARKER_NAMESPACE, self._MARKER_KEY))
                if self._marker_is_imported(
                        marker.payload if marker is not None else None):
                    session.rollback()
                    self._baseline_pending_cache = False
                    log.info("PTB persistence: Redis baseline already "
                             "imported by a concurrent boot or "
                             "rollback; stale snapshot not merged.")
                    return counts
                tombstones = set(session.execute(
                    select(self._model.entry_key).where(
                        self._model.namespace
                        == self._TOMBSTONE_NAMESPACE)).scalars())
                existing = set(session.execute(
                    select(self._model.namespace,
                           self._model.entry_key).where(
                        self._model.namespace.in_(
                            self._BASELINE_NAMESPACES))).all())
                for namespace, key, payload in entries:
                    if f"{namespace}:{key}" in tombstones:
                        counts["deleted_in_postgres"] += 1
                        continue
                    if (namespace, key) in existing:
                        counts["kept_postgres"] += 1
                        continue
                    try:
                        load_persistence(payload)
                    except Exception:
                        counts["unreadable_skipped"] += 1
                        continue
                    session.add(self._model(
                        namespace=namespace, entry_key=key,
                        payload=payload.decode("utf-8")))
                    counts["imported"] += 1
                session.merge(self._model(
                    namespace=self._MARKER_NAMESPACE,
                    entry_key=self._MARKER_KEY,
                    payload=self._marker_payload("imported")))
                session.execute(
                    delete(self._model).where(
                        self._model.namespace
                        == self._TOMBSTONE_NAMESPACE))
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                if prior_busy_timeout is not None:
                    try:
                        session.execute(text(
                            "PRAGMA busy_timeout ="
                            f" {int(prior_busy_timeout)}"))
                    except Exception as _exc:
                        log.debug("busy_timeout restore failed: %s", type(_exc).__name__)  # pooled connection reset on close
        self._baseline_pending_cache = False
        return counts


def build_startup_persistence(redis_url: Optional[str] = None,
                              session_factory=None, engine=None):
    """Sticky selection: PostgreSQL once transitioned, Redis only
    before any transition and only while it answers. Never refuses to
    start over Redis alone; a PostgreSQL failure still raises (it is
    the product's own database, and its schema gate already ran).
    Returns (persistence, backend_name)."""
    postgres = PostgresPersistence(session_factory=session_factory, engine=engine)
    url = os.environ.get("REDIS_URL") if redis_url is None else redis_url

    def redis_client():
        import redis
        return redis.from_url(
            url, decode_responses=False,
            socket_connect_timeout=REDIS_PING_TIMEOUT_SECONDS,
            socket_timeout=REDIS_PING_TIMEOUT_SECONDS,
        )

    def try_baseline_import(context: str) -> None:
        # Best-effort and bounded: a failure leaves the baseline
        # pending for the next startup (or the downgrade) and
        # never blocks startup on Redis.
        if not url or not postgres.baseline_pending():
            return
        try:
            # The reads themselves are the proof; no ping gate, so a
            # Redis readable despite a failed ping still imports at
            # the first transition.
            counts = postgres.import_redis_baseline(redis_client())
            log.info("PTB persistence: Redis baseline imported into "
                     "PostgreSQL (%s): %s.", context, counts)
        except Exception as exc:
            log.warning(
                "PTB persistence: Redis baseline import deferred (%s, %s); "
                "PostgreSQL state is served and the import retries at "
                "the next startup.", context, type(exc).__name__)

    if postgres.has_transitioned():
        # Backfill the marker for state saved before it existed, then
        # keep PostgreSQL: a successful Redis ping must not resurrect
        # stale Redis state over newer PostgreSQL updates. If this is
        # the first startup where Redis answers again and the
        # pre-outage baseline was never imported, import it now --
        # merged under the PostgreSQL writes, never over them.
        postgres.record_transition()
        try_baseline_import("redis returned after transition")
        log.info("PTB persistence backend: postgresql (sticky after "
                 "transition; Redis is not reselected on ping).")
        return postgres, "postgresql"
    if url:
        try:
            client = redis_client()
            client.ping()
            log.info("PTB persistence backend: redis (answered ping, "
                     "no PostgreSQL transition recorded).")
            return RedisPersistence(redis_client=client), "redis"
        except Exception as exc:
            # Type only: the URL can embed credentials.
            log.warning(
                "PTB persistence: Redis did not answer (%s); "
                "using PostgreSQL persistence instead.", type(exc).__name__)
            # First transition: import the Redis baseline right now
            # if it is readable despite the failed ping; otherwise it
            # stays pending until Redis answers at a later startup.
            postgres.record_transition()
            try_baseline_import("first transition")
            return postgres, "postgresql"
    log.info("PTB persistence: no REDIS_URL; using PostgreSQL persistence.")
    postgres.record_transition()
    return postgres, "postgresql"
