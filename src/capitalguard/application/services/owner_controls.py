"""Owner controls for implemented surfaces: open to everyone by default.

Owner decision 2026-12-20: nothing implemented stays silently blocked.
Restrictions are an owner setting (admin panel), persisted in
``owner_surface_controls`` and read from the database on every gate
decision. There is deliberately no process cache: a restriction saved by
one worker is the decision every other worker (and the same worker after
a restart) makes on its next request, and a restriction whose save fails
or rolls back never appears anywhere. Identity/isolation are untouched:
"open" still requires an authenticated workspace actor and every read
stays scoped to that actor.

States for a toggleable surface:
- ``open``: every workspace role.
- ``restricted``: only the surface's declared ``restricted_roles``
  (for personal reads that is the owner alone, so the owner keeps
  reading while everyone else is paused with the declared reason).
- ``paused``: nobody, owner included. This is the only state that is a
  global stop; a trader-only restriction must never be treated as one
  (channel-audit reconciliation relies on exactly this distinction).

Downgrade/rollback and schema compatibility: this code requires the
owner-controls schema. If the main table is absent, a legacy archive
row (left by an older downgrade) is still enforced; with no archived
row the gate refuses with a declared Arabic 503
(OwnerControlSchemaIncompatible) instead of guessing "pre-migration,
therefore open" -- an incompatible app/schema pair must never serve.
The migration itself refuses to downgrade while any surface is
non-open, so a rollback to a pre-controls binary can never silently
reopen a restriction the owner has not lifted; the owner opens the
surfaces (a recorded decision) or stays on the compatible version.

Official rollback (redeploying the previous release) does not pass
through the schema-downgrade gate, so compatibility is enforced at
every point that path does pass: the entrypoint pre-upgrade check
refuses declared when the database revision is unknown to the binary
being activated (schema newer than the version), application startup
refuses to serve when the schema is not at-or-after the owner-controls
revision with its table present, and the rollback decision check
(``--rollback-check --target-head <revision>``) must pass before a
previous release is redeployed -- it refuses while a live restriction
would land on a pre-controls target or the schema is newer than the
target. No incompatible version/schema pair serves silently.

Surfaces that are not implemented/ready (billing, copy/auto/live trading)
or are definitionally role-bound (recommendation creation needs an analyst
record, operations are the owner's) are listed with their reason and are
not toggleable here; opening them is a separate product decision, never a
silent flag flip.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from capitalguard.infrastructure.observability.swallow import (
    log_swallowed as _log_swallowed, sqlstate_of as _sqlstate_of)

log = logging.getLogger(__name__)

OPEN = "open"
RESTRICTED = "restricted"
PAUSED = "paused"
STATES = (OPEN, RESTRICTED, PAUSED)
WORKSPACE_ROLES = ("trader", "analyst", "admin")

# key, Arabic label, default state, toggleable, roles allowed when restricted, reason
SURFACES = (
    {"key": "channel_audit", "label": "تدقيق القناة", "default": OPEN, "toggleable": True,
     "restricted_roles": ("analyst", "admin"),
     "reason": "مفتوح للجميع؛ التقييد يجعله للمحلل والمالك فقط، والإيقاف العام يمنع الجميع."},
    {"key": "historical_intake", "label": "استقبال المحتوى التاريخي وتحليله", "default": OPEN, "toggleable": True,
     "restricted_roles": ("analyst", "admin"),
     "reason": "مفتوح للجميع على دفعات كل حساب الخاصة به؛ التقييد يجعله للمحلل والمالك فقط، والإيقاف العام يمنع الجميع."},
    {"key": "web_personal_reads", "label": "قراءة بيانات الحساب الخاصة في الويب", "default": OPEN, "toggleable": True,
     "restricted_roles": ("admin",),
     "reason": "مفتوحة لصاحب الحساب الموثق فقط؛ التقييد يوقفها عن غير المالك ويبقيها للمالك، والإيقاف العام يمنع الجميع."},
    {"key": "recommendation_creation", "label": "إنشاء التوصيات ونشرها", "default": RESTRICTED, "toggleable": False,
     "restricted_roles": ("analyst", "admin"),
     "reason": "يتطلب حساب محلل نشطاً لأن التوصية تسجل باسم محلل ومسؤوليته؛ يعيّن المالك المحللين من لوحته."},
    {"key": "admin_operations", "label": "عمليات الإدارة والمراجعة", "default": RESTRICTED, "toggleable": False,
     "restricted_roles": ("admin",),
     "reason": "قرارات المالك وحده (اعتماد دفعات، تعيين محللين، قيود الأسطح)."},
    {"key": "public_ranking", "label": "التصنيف والسجل العام", "default": RESTRICTED, "toggleable": False,
     "restricted_roles": ("admin",),
     "reason": "لا نطاق عام معتمد بعد؛ النشر العام يحتاج اعتماداً صريحاً لكل سجل بمقامه ولقطته."},
    {"key": "billing_and_execution", "label": "الدفع والنسخ والتنفيذ الآلي والحي", "default": RESTRICTED, "toggleable": False,
     "restricted_roles": (),
     "reason": "غير منفذة/غير جاهزة؛ لا مال حقيقي ولا تنفيذ أوامر في النظام حالياً."},
)
_BY_KEY = {s["key"]: s for s in SURFACES}


class OwnerControlUnavailable(RuntimeError):
    """The persisted policy could not be read; gates must fail closed
    with a declared reason instead of guessing from process memory.

    ``declared_message`` is the operator-facing Arabic reason for the
    exact failure; the exception argument stays a short internal detail
    (surface key / reason slug) and is never printed by the gates."""

    code = "OWNER_CONTROL_UNAVAILABLE"
    message = "تعذرت قراءة قيد المالك المحفوظ الآن؛ لم يُفترض فتح أو تقييد. أعد المحاولة."

    def __init__(self, detail=None, *, declared_message=None):
        self.declared_message = declared_message or self.message
        super().__init__(detail or self.declared_message)


class OwnerControlSchemaIncompatible(OwnerControlUnavailable):
    """The database schema does not carry the owner-controls table this
    version requires (migration not applied, or rolled back). Serving
    anyway would silently drop every owner restriction, so gates refuse
    with this declared Arabic reason until the schema is upgraded."""

    code = "OWNER_CONTROL_SCHEMA_INCOMPATIBLE"
    message = ("إصدار قاعدة البيانات غير متوافق مع قيود المالك في هذه النسخة؛ "
               "لن تُخدم الأسطح المقيدة حتى تُرقّى الهجرة. لم يُفترض فتح أي سطح.")


class SchemaRevisionUnreadable(OwnerControlUnavailable):
    """The schema revision itself could not be read (database
    unreachable/suspended, auth, ...). This is NOT an incompatibility
    verdict and the gate read no owner restriction: compatibility is
    simply unproven, so startup refuses fail-closed until the database
    answers again. Naming it as owner-controls incompatibility sent
    the 2026-12-29 deploy diagnosis down the wrong path."""

    code = "SCHEMA_REVISION_UNREADABLE"
    message = ("تعذرت قراءة مراجعة مخطط قاعدة البيانات، فلم يثبت توافق هذه "
               "النسخة مع المخطط؛ رفض التشغيل إغلاقاً آمناً حتى تعود قاعدة "
               "البيانات وتُقرأ المراجعة. لم تُقرأ قيود مالك ولم يُفترض "
               "توافق أو فتح أي سطح.")


def _surface(key: str) -> dict:
    try:
        return _BY_KEY[key]
    except KeyError:
        raise ValueError(f"unknown surface: {key}") from None


def _is_missing_table(exc: Exception) -> bool:
    # PostgreSQL 42P01 / SQLite "no such table". A missing main table
    # alone does NOT prove pre-migration: after a downgrade the table is
    # gone but the archive holds the owner's restrictions, and those
    # stay in force (see _archived_row_state). Only main table AND
    # archive both absent means no restriction can have been saved.
    # Any other read failure must fail closed (see effective()).
    orig = getattr(exc, "orig", None)
    if getattr(orig, "pgcode", None) == "42P01":
        return True
    text = str(exc).lower()
    if "no such table" in text:  # SQLite
        return True
    # PostgreSQL wording only ("relation \"x\" does not exist"). A bare
    # "does not exist" in a connection error (host/database/role) must
    # NOT be read as a missing table: that would pass the gate as a
    # fresh database while the real database is merely unreachable.
    import re

    return re.search(r'relation\s+"[^"]+"\s+does not exist', text) is not None


def _validated_state(key: str, state, reason):
    if state not in STATES:
        # A corrupt/unknown persisted state is not an open door.
        log.warning("owner control %s has unknown state %r; treating as paused", key, state)
        return PAUSED, reason or "حالة قيد غير معروفة في السجل المحفوظ."
    return state, reason or ""


def _archived_row_state(session, key: str):
    """Archived (state, reason) while downgraded, or None pre-migration.

    Called only when the main table is absent. A legacy archive row
    (older downgrade) stays in force with its declared reason until an
    upgrade restores it. With no archived row the schema is simply
    incompatible with this version -- pre-migration or rolled back --
    and the gate refuses declared (OwnerControlSchemaIncompatible)
    rather than reading "table missing" as "open". Any other archive
    read failure fails closed as OwnerControlUnavailable.
    """
    from sqlalchemy import text

    try:
        row = session.execute(
            text("SELECT state, reason FROM owner_surface_controls_archive"
                 " WHERE surface_key = :key"),
            {"key": key}).first()
    except Exception as exc:
        try:
            session.rollback()
        except Exception as _rollback_exc:
            # A failed rollback must be visible, never silently swallowed;
            # the declared refusal below still decides the outcome.
            _log_swallowed(log, "owner_controls:rollback_after_archive_read_failed", _rollback_exc, level=logging.WARNING)
        if _is_missing_table(exc):
            log.warning(
                "owner_surface_controls and its archive are absent; "
                "%s schema is incompatible with this version", key)
            raise OwnerControlSchemaIncompatible(key) from None
        log.warning("archived owner control read failed for %s (%s)",
                    key, type(exc).__name__)
        raise OwnerControlUnavailable(key) from None
    if row is None:
        # Archive present but no row for this surface: the main schema
        # is still absent, so this version cannot prove the surface was
        # open. Refuse declared instead of serving on a guess.
        raise OwnerControlSchemaIncompatible(key)
    log.warning(
        "owner_surface_controls absent (downgrade?); enforcing archived "
        "state %r for %s until upgrade restores it", row[0], key)
    return _validated_state(key, row[0], row[1])


def _row_state(session, key: str):
    """Persisted (state, reason), or None when no row / pre-migration.

    When the main table is absent the archive decides: an archived
    restriction stays in force, and no archived row means the schema
    is incompatible with this version (declared 503, never a guessed
    open). Raises OwnerControlUnavailable on any other database
    failure: the caller must not substitute a cached or default
    decision for a policy it could not read.
    """
    from capitalguard.infrastructure.db.models.owner_surface_control import OwnerSurfaceControl
    try:
        # populate_existing: a long-lived session must not serve a stale
        # identity-map row instead of the persisted policy.
        row = session.get(OwnerSurfaceControl, key, populate_existing=True)
    except Exception as exc:
        try:
            session.rollback()
        except Exception as _rollback_exc:
            # A failed rollback must be visible, never silently swallowed;
            # the declared refusal below still decides the outcome.
            _log_swallowed(log, "owner_controls:rollback_after_policy_read_failed", _rollback_exc, level=logging.WARNING)
        if _is_missing_table(exc):
            # Downgrade or pre-migration: the archive distinguishes a
            # preserved restriction from an incompatible schema.
            # Never default to open from this branch.
            return _archived_row_state(session, key)
        log.warning("owner control read failed for %s (%s)", key, type(exc).__name__)
        raise OwnerControlUnavailable(key) from None
    if row is None:
        return None
    return _validated_state(key, row.state, row.reason)


def effective(key: str, session=None) -> dict:
    """Current control for a surface, decided from the database.

    Toggleable surfaces require a session: without one there is no
    honest decision, so this raises instead of consulting memory.
    Non-toggleable surfaces are definitional and need no row.
    """
    surface = _surface(key)
    if not surface["toggleable"]:
        return {**surface, "state": surface["default"],
                "restricted_roles": list(surface["restricted_roles"])}
    if session is None:
        raise OwnerControlUnavailable(f"{key}: database session required")
    persisted = _row_state(session, key)
    if persisted is None:
        state, reason = surface["default"], surface["reason"]
    else:
        state, reason = persisted[0], persisted[1] or surface["reason"]
    return {**surface, "state": state, "reason": reason,
            "restricted_roles": list(surface["restricted_roles"])}


def list_controls(session) -> list[dict]:
    return [effective(s["key"], session) for s in SURFACES]


def role_allowed(key: str, role: str, session) -> bool:
    if role not in WORKSPACE_ROLES:
        return False
    control = effective(key, session)
    if control["state"] == OPEN:
        return True
    if control["state"] == PAUSED:
        return False
    return role in control["restricted_roles"]


def globally_paused(key: str, session) -> bool:
    """True only for the declared global stop (paused), read from DB.

    A restriction that still lets analysts/the owner in is not a stop
    and must not authorize operator reconciliation.
    """
    return effective(key, session)["state"] == PAUSED


def set_control(session, key: str, state: str, reason: str, actor_telegram_id: int) -> dict:
    """Persist an owner restriction/opening atomically. Caller owns the
    transaction (commit/rollback); nothing is remembered in this
    process, so a failed save leaves no restriction anywhere.

    The write is a single INSERT ... ON CONFLICT DO UPDATE on
    PostgreSQL/SQLite: two owners/workers saving the same surface for
    the first time concurrently cannot race into an unhandled
    IntegrityError -- the second save updates the row the first one
    created, and the previous state is preserved until the upsert
    itself succeeds. Other dialects fall back to a savepoint-guarded
    insert/update with the same contract.
    """
    surface = _surface(key)
    if not surface["toggleable"]:
        raise ValueError("هذا السطح لا يُفتح من لوحة القيود: " + surface["reason"])
    if state not in STATES:
        raise ValueError("state must be open, restricted or paused")
    reason = (reason or "").strip()[:500]
    if state != OPEN and not reason:
        raise ValueError("التقييد أو الإيقاف العام يحتاج سبباً معلناً يراه المالك والمستخدم.")
    from capitalguard.infrastructure.db.models.owner_surface_control import OwnerSurfaceControl
    values = {"surface_key": key, "state": state, "reason": reason,
              "updated_by_telegram_id": actor_telegram_id,
              "updated_at": datetime.now(timezone.utc)}
    try:
        dialect = session.get_bind().dialect.name
    except Exception:
        dialect = ""
    try:
        if dialect in ("postgresql", "sqlite"):
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as _insert
            else:
                from sqlalchemy.dialects.sqlite import insert as _insert
            stmt = _insert(OwnerSurfaceControl).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=["surface_key"],
                set_={name: values[name] for name in
                      ("state", "reason", "updated_by_telegram_id", "updated_at")})
            session.execute(stmt)
        else:
            _set_control_savepoint(session, OwnerSurfaceControl, values)
    except Exception as exc:
        try:
            session.rollback()
        except Exception as _rollback_exc:
            # A failed rollback must be visible, never silently swallowed;
            # the declared refusal below still decides the outcome.
            _log_swallowed(log, "owner_controls:rollback_after_policy_save_failed", _rollback_exc, level=logging.WARNING)
        if _is_missing_table(exc):
            # Downgraded/pre-migration: an archived restriction (if any)
            # stays in force and cannot be changed from the panel until
            # the migration is re-applied; refuse with a declared
            # reason instead of a bare 500 or a silent no-op.
            raise OwnerControlSchemaIncompatible(key) from None
        raise
    # The upsert may have bypassed a stale identity-map row.
    session.expire_all()
    return effective(key, session)


def _set_control_savepoint(session, model, values) -> None:
    """Insert-or-update inside a savepoint: a concurrent first save
    that wins the insert turns this one into an update of that row,
    never an unhandled IntegrityError, and a failure rolls back only
    to the savepoint so the caller's transaction and the previous
    persisted state survive."""
    from sqlalchemy.exc import IntegrityError

    key = values["surface_key"]
    row = session.get(model, key, populate_existing=True)
    if row is not None:
        for name, value in values.items():
            if name != "surface_key":
                setattr(row, name, value)
        session.flush()
        return
    try:
        with session.begin_nested():
            session.add(model(**values))
            session.flush()
    except IntegrityError:
        # Concurrent first save won; update its row instead.
        row = session.get(model, key, populate_existing=True)
        if row is None:
            raise
        for name, value in values.items():
            if name != "surface_key":
                setattr(row, name, value)
        session.flush()


# --- Version/schema compatibility (official rollback enforcement) ---

REQUIRED_SCHEMA_REVISION = "20261220_owner_controls"

# One declared Arabic refusal per distinct gate failure. The single
# merged message this replaced named owner restrictions for every
# cause -- including a merely unreadable revision, where the gate
# reads no restriction at all -- and misled deploy diagnosis.
# SCHEMA_INCOMPATIBLE_MESSAGE stays as the generic incompatibility
# wording for existing readers; the gates raise the specific one.
SCHEMA_INCOMPATIBLE_MESSAGE = (
    "رفض التشغيل: نسخة غير متوافقة مع مخطط قاعدة البيانات، فلن "
    "تُخدم الأسطح حتى تتوافق النسخة مع المخطط. لم يُفترض فتح أي سطح."
)
SCHEMA_REVISION_UNREADABLE_MESSAGE = SchemaRevisionUnreadable.message
SCHEMA_REVISION_UNKNOWN_MESSAGE = (
    "رفض التشغيل: مراجعة مخطط قاعدة البيانات غير معروفة لهذه النسخة "
    "(المخطط أحدث منها أو من فرع آخر)، فقد يحمل قيود مالك لا تستطيع "
    "هذه النسخة تنفيذها؛ لن تُخدم الأسطح حتى تتوافق النسخة مع المخطط. "
    "لم يُفترض فتح أي سطح."
)
SCHEMA_BEFORE_REQUIRED_MESSAGE = (
    "رفض التشغيل: مخطط قاعدة البيانات أقدم من مراجعة قيود المالك التي "
    "تتطلبها هذه النسخة؛ رقِّ الهجرة أولاً، فلن تُخدم الأسطح على مخطط "
    "لا يحمل قيود المالك. لم يُفترض فتح أي سطح."
)
SCHEMA_NO_REVISION_MESSAGE = (
    "رفض بدء التطبيق: لا مراجعة مخطط مسجلة في قاعدة البيانات، أي لم "
    "تُطبق الهجرات بعد؛ طبّق الهجرات أولاً. لم يُفترض فتح أي سطح."
)
SCHEMA_TABLE_ABSENT_MESSAGE = (
    "رفض التشغيل: مراجعة المخطط عند مراجعة قيود المالك أو بعدها لكن "
    "جدول قيود المالك غائب، فالمخطط غير مكتمل أو غير متسق؛ لن تُخدم "
    "الأسطح حتى يكتمل المخطط. لم يُفترض فتح أي سطح."
)
SCHEMA_MULTIPLE_REVISIONS_MESSAGE = (
    "رفض التشغيل: سجل مراجعة مخطط قاعدة البيانات يحمل أكثر من مراجعة "
    "واحدة، فلا يمكن إثبات توافق هذه النسخة مع المخطط؛ أصلح سجل "
    "المراجعة أولاً. لم يُفترض فتح أي سطح."
)
SCHEMA_GATE_UNEXPECTED_MESSAGE = (
    "تعذر إثبات توافق هذه النسخة مع مخطط قاعدة البيانات بسبب خطأ غير "
    "متوقع؛ رفض التشغيل إغلاقاً آمناً. لم يُفترض توافق أو فتح أي سطح."
)


def _revision_chain(revision, script_directory=None):
    """[revision, ..., base] following down_revision, or None when the
    revision is unknown to this binary's migration scripts (the schema
    is newer than the version -- the rollback-to-old pair)."""
    if revision is None:
        return None
    if script_directory is None:
        script_directory = _script_directory()
    if script_directory is None:
        # No scripts beside the binary: only the exact required
        # revision is provably compatible, nothing is guessed.
        return [revision] if revision == REQUIRED_SCHEMA_REVISION else None
    chain = []
    current = revision
    while current is not None:
        try:
            script = script_directory.get_revision(current)
        except Exception:
            return None
        if script is None:
            return None
        chain.append(current)
        down = script.down_revision
        if isinstance(down, (tuple, list)):
            down = down[0] if down else None
        current = down
    return chain


def _script_directory():
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        for candidate in ("alembic.ini", "/app/alembic.ini"):
            try:
                return ScriptDirectory.from_config(Config(candidate))
            except Exception as exc:
                # Declared safe behaviour stands (try the next candidate,
                # then exact-revision-only); the failure is recorded,
                # never silently swallowed.
                _log_swallowed(log, "owner_controls:script_directory_candidate_failed",
                               exc, level=logging.WARNING)
                continue
    except Exception as exc:
        _log_swallowed(log, "owner_controls:script_directory_unavailable",
                       exc, level=logging.WARNING)
    return None


def _db_revision(session):
    """Current alembic revision, or None when no migration has run."""
    from sqlalchemy import text

    try:
        rows = session.execute(
            text("SELECT version_num FROM alembic_version")).fetchall()
    except Exception as exc:
        try:
            session.rollback()
        except Exception as rollback_exc:
            _log_swallowed(log, "owner_controls:rollback_after_revision_read_failed",
                           rollback_exc, level=logging.WARNING)
        if _is_missing_table(exc):
            return None
        # Name the failure layer before wrapping it away: type and
        # SQLSTATE only (never exception text, which can carry the
        # database URL).  Without this the 2027-01-01 boot incident
        # could not be told apart from a lock wait or a dead pooler.
        log.error(
            "schema revision read failed: %s sqlstate=%s",
            type(exc).__name__, _sqlstate_of(exc) or "unknown")
        raise SchemaRevisionUnreadable("schema revision unreadable") from None
    if not rows:
        return None
    if len(rows) > 1:
        raise OwnerControlSchemaIncompatible(
            "multiple schema revisions",
            declared_message=SCHEMA_MULTIPLE_REVISIONS_MESSAGE)
    return rows[0][0]


def _has_table(session, name) -> bool:
    from sqlalchemy import inspect as sa_inspect

    try:
        return sa_inspect(session.get_bind()).has_table(name)
    except Exception:
        # A schema-state read failure is unreadable, not "absent":
        # naming it absent would declare an incompatibility that was
        # never proven.
        raise SchemaRevisionUnreadable("schema table state unreadable") from None


def check_schema_compatibility(session, script_directory=None) -> str:
    """Strict startup gate: this version serves only on a schema at or
    after the owner-controls revision with its table present. A
    downgraded schema, a schema newer than this binary (rollback to an
    older release), or an unreadable revision refuses declared in
    Arabic -- an incompatible pair never serves."""
    revision = _db_revision(session)
    if revision is None:
        log.error("no schema revision recorded; migrations not applied")
        raise OwnerControlSchemaIncompatible(
            "no schema revision", declared_message=SCHEMA_NO_REVISION_MESSAGE)
    chain = _revision_chain(revision, script_directory)
    if chain is None:
        log.error("schema revision %r unknown to this version", revision)
        raise OwnerControlSchemaIncompatible(
            "schema revision unknown",
            declared_message=SCHEMA_REVISION_UNKNOWN_MESSAGE)
    if REQUIRED_SCHEMA_REVISION not in chain:
        log.error("schema revision %r predates owner-controls revision", revision)
        raise OwnerControlSchemaIncompatible(
            "schema before required revision",
            declared_message=SCHEMA_BEFORE_REQUIRED_MESSAGE)
    if not _has_table(session, "owner_surface_controls"):
        log.error("owner_surface_controls absent at revision %r", revision)
        raise OwnerControlSchemaIncompatible(
            "owner controls table absent",
            declared_message=SCHEMA_TABLE_ABSENT_MESSAGE)
    return revision


def check_pre_upgrade(session, script_directory=None) -> str:
    """Entrypoint gate before ``alembic upgrade head``: a fresh database
    and a known older revision may proceed (the upgrade creates the
    schema); a revision unknown to this binary means the schema is
    newer than the version being activated -- refuse declared instead
    of crashing undeclared inside the migration tool."""
    revision = _db_revision(session)
    if revision is None:
        return "fresh"
    if _revision_chain(revision, script_directory) is None:
        log.error("schema revision %r unknown to this version", revision)
        raise OwnerControlSchemaIncompatible(
            "schema revision unknown",
            declared_message=SCHEMA_REVISION_UNKNOWN_MESSAGE)
    return revision


def live_restrictions(session) -> list:
    """Non-open (surface, state) rows in the main table or the archive."""
    from sqlalchemy import text

    found = []
    for table in ("owner_surface_controls", "owner_surface_controls_archive"):
        if not _has_table(session, table):
            continue
        rows = session.execute(text(
            f"SELECT surface_key, state FROM {table}"
            " WHERE state <> 'open' ORDER BY surface_key")).fetchall()
        found.extend((row[0], row[1]) for row in rows)
    return found


TELEGRAM_PERSISTENCE_REVISION = "20261224_telegram_persistence"


def telegram_state_rows(session) -> int:
    """PTB state entries preserved in PostgreSQL (main + legacy
    archive, sticky-selection marker included)."""
    from sqlalchemy import text

    total = 0
    for table in ("telegram_persistence_entries",
                  "telegram_persistence_entries_archive"):
        if _has_table(session, table):
            total += session.execute(
                text(f"SELECT count(*) FROM {table}")).scalar() or 0
    return total


def rollback_decision(session, target_head, script_directory=None) -> dict:
    """Official-rollback gate, run BEFORE redeploying a previous
    release. Refuses declared when the schema is newer than the target
    (its entrypoint could not even locate the revision) or a live
    owner restriction would land on a pre-controls target that cannot
    enforce it. The owner opens every surface (a recorded decision)
    and downgrades the schema first, or stays on the compatible
    version. A target predating the Telegram-persistence revision
    reads PTB state only from Redis (ptb:v2:*): the decision names
    the preserving path (downgrading with this binary fences the
    Core writer with an ACCESS EXCLUSIVE table lock before the
    snapshot, exports the PostgreSQL entries to that Redis layout in
    one atomic transaction -- a starting old release never reads a
    partial export -- verified by read-back, and refuses outright
    when Redis does not answer) and refuses
    while any entry still sits in PostgreSQL, where the target
    cannot read it, instead of letting the state be lost silently."""
    revision = _db_revision(session)
    target_chain = _revision_chain(target_head, script_directory)
    if target_chain is None:
        return {"allowed": False,
                "reason": "إصدار التراجع المستهدف غير معروف لهذه النسخة؛ "
                          "لا يفعّل تراجع لا يمكن إثبات توافقه مع المخطط."}
    live = live_restrictions(session)
    if live and REQUIRED_SCHEMA_REVISION not in target_chain:
        names = "، ".join(f"{key}={state}" for key, state in live)
        return {"allowed": False,
                "reason": "قيود مالك نافذة (" + names + ") وإصدار التراجع "
                          "المستهدف سابق لقيود المالك ولا يستطيع تنفيذها؛ "
                          "افتح الأسطح من لوحة المالك أولاً أو ابقَ على "
                          "النسخة المتوافقة."}
    telegram_rows = (telegram_state_rows(session)
                     if TELEGRAM_PERSISTENCE_REVISION not in target_chain
                     else 0)
    if revision is not None and revision not in target_chain:
        reason = ("مخطط قاعدة البيانات أحدث من إصدار التراجع "
                  "المستهدف؛ اخفض المخطط أولاً (وهو يرفض تحت "
                  "قيد مالك نافذ) أو ابقَ على النسخة المتوافقة.")
        if telegram_rows:
            reason += (f" حالة Telegram المحفوظة في PostgreSQL "
                       f"({telegram_rows} مدخلاً) لا تُحذف بالخفض: "
                       "خفض هذه النسخة يصدّرها إلى Redis بصيغة "
                       "ptb:v2:* التي يقرؤها الإصدار المستهدف فعلاً "
                       "ويتحقق بقراءتها، ويرفض الخفض أصلاً إن لم "
                       "يجب Redis فتبقى الحالة في PostgreSQL.")
        return {"allowed": False, "reason": reason}
    if telegram_rows:
        # Schema already downgraded but entries still sit in
        # PostgreSQL (legacy archive, or a main table recreated
        # checkfirst): the target reads only Redis, so allowing the
        # rollback here would strand that state unread. Refuse with
        # the path that exports it.
        return {"allowed": False,
                "reason": "مخطط قاعدة البيانات متوافق، لكن حالة "
                          f"Telegram ({telegram_rows} مدخلاً) ما زالت "
                          "في PostgreSQL والإصدار المستهدف يقرؤها من "
                          "Redis فقط؛ رقِّ بهذه النسخة ثم اخفض بها "
                          "لتصديرها إلى Redis بصيغة ptb:v2:* قبل "
                          "التراجع، حتى لا تُفقد."}
    return {"allowed": True,
            "reason": "إصدار التراجع متوافق مع مخطط قاعدة البيانات "
                      "ولا قيد مالك نافذاً يسقط بالتراجع."}


def release_alembic_head(release_sha, repo="."):
    """The alembic head of one release, derived from that release's own
    tree -- the single source of truth for a rollback target. The
    operator names only the release identity; its schema head is read
    from ``alembic/versions`` at that exact commit, never declared
    separately, so the checked target and the switched-to target
    cannot diverge. Returns None (refuse) when the release is unknown,
    has no migrations, or has more than one head."""
    import re
    import subprocess

    if not re.fullmatch(r"[0-9a-f]{7,40}", str(release_sha or "")):
        return None
    try:
        listing = subprocess.run(
            ["git", "-C", str(repo), "ls-tree", "-r", "--name-only",
             str(release_sha), "--", "alembic/versions"],
            capture_output=True, text=True, timeout=30)
        if listing.returncode != 0:
            _log_swallowed(log, "owner_controls:release_tree_unreadable",
                           RuntimeError("git ls-tree failed"), level=logging.WARNING)
            return None
        revisions, downs = set(), set()
        for path in listing.stdout.splitlines():
            if not path.endswith(".py"):
                continue
            shown = subprocess.run(
                ["git", "-C", str(repo), "show", f"{release_sha}:{path}"],
                capture_output=True, text=True, timeout=30)
            if shown.returncode != 0:
                return None
            rev = re.search(r"^revision\s*(?::[^=]+)?=\s*['\"]([^'\"]+)['\"]",
                            shown.stdout, re.MULTILINE)
            if not rev:
                continue
            revisions.add(rev.group(1))
            down = re.search(r"^down_revision\s*(?::[^=]+)?=\s*(.+)$",
                             shown.stdout, re.MULTILINE)
            if down:
                downs.update(re.findall(r"['\"]([^'\"]+)['\"]", down.group(1)))
    except Exception as exc:
        _log_swallowed(log, "owner_controls:release_head_derivation_failed",
                       exc, level=logging.WARNING)
        return None
    heads = revisions - downs
    return heads.pop() if len(heads) == 1 else None


def _cli(argv=None) -> int:
    """Entrypoint/rollback gates: ``--pre-upgrade`` before migrations,
    ``--check-schema`` strict, ``--rollback-check --target-head REV``
    before redeploying a previous release. Exit 2 = declared refusal."""
    import argparse
    import os
    import sys

    parser = argparse.ArgumentParser(prog="owner_controls")
    parser.add_argument("--pre-upgrade", action="store_true")
    parser.add_argument("--check-schema", action="store_true")
    parser.add_argument("--rollback-check", action="store_true")
    parser.add_argument("--target-head")
    parser.add_argument("--release-head", metavar="RELEASE_SHA",
                        help="print the alembic head derived from that release's own tree")
    args = parser.parse_args(argv)

    if args.release_head:
        head = release_alembic_head(args.release_head)
        if head is None:
            print("رفض معلن: تعذر اشتقاق رأس مخطط إصدار التراجع من شجرته؛ لا تراجع بلا هدف مثبت.")
            return 2
        print(head)
        return 0

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    url = (os.environ.get("DATABASE_URL") or "").strip()
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    if not url:
        print("DATABASE_URL غير مضبوط؛ لا يمكن إثبات توافق النسخة مع المخطط.")
        return 2
    # A06-5: one engine configuration. The shared engine when the URL is
    # the configured one; otherwise an engine with the same proven
    # connect_args/pool settings, never a bare divergent create_engine.
    from capitalguard.config import settings as _settings
    from capitalguard.infrastructure.db.base import (
        POOL_TIMEOUT_SECONDS, connect_args_for, engine as _shared_engine,
        register_transaction_timeouts)
    if url == _settings.DATABASE_URL:
        _engine = _shared_engine
    else:
        _pool_kwargs = {} if url.startswith("sqlite") else {
            "pool_size": _settings.DB_POOL_SIZE,
            "max_overflow": _settings.DB_MAX_OVERFLOW,
        }
        _engine = create_engine(
            url, connect_args=connect_args_for(url), pool_pre_ping=True,
            pool_recycle=1800, pool_timeout=POOL_TIMEOUT_SECONDS,
            **_pool_kwargs)
        register_transaction_timeouts(_engine)
    session = sessionmaker(bind=_engine)()
    try:
        if args.rollback_check:
            if not args.target_head:
                print("يلزم --target-head لإثبات توافق إصدار التراجع.")
                return 2
            decision = rollback_decision(session, args.target_head)
            print(decision["reason"])
            return 0 if decision["allowed"] else 2
        if args.pre_upgrade:
            check_pre_upgrade(session)
        else:
            check_schema_compatibility(session)
        print("توافق النسخة مع مخطط قاعدة البيانات مثبت.")
        return 0
    except OwnerControlUnavailable as exc:
        # The exact declared reason for this failure (unreadable vs
        # unknown vs older vs absent...), never the merged wording.
        print(exc.declared_message)
        return 2
    except Exception as exc:  # unexpected: fail closed, declared, type only
        print(SCHEMA_GATE_UNEXPECTED_MESSAGE, f"({type(exc).__name__})")
        return 2
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(_cli())
