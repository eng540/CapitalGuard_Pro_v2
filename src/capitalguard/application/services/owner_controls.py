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

Surfaces that are not implemented/ready (billing, copy/auto/live trading)
or are definitionally role-bound (recommendation creation needs an analyst
record, operations are the owner's) are listed with their reason and are
not toggleable here; opening them is a separate product decision, never a
silent flag flip.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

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
    with a declared reason instead of guessing from process memory."""

    code = "OWNER_CONTROL_UNAVAILABLE"
    message = "تعذرت قراءة قيد المالك المحفوظ الآن؛ لم يُفترض فتح أو تقييد. أعد المحاولة."


class OwnerControlSchemaIncompatible(OwnerControlUnavailable):
    """The database schema does not carry the owner-controls table this
    version requires (migration not applied, or rolled back). Serving
    anyway would silently drop every owner restriction, so gates refuse
    with this declared Arabic reason until the schema is upgraded."""

    code = "OWNER_CONTROL_SCHEMA_INCOMPATIBLE"
    message = ("إصدار قاعدة البيانات غير متوافق مع قيود المالك في هذه النسخة؛ "
               "لن تُخدم الأسطح المقيدة حتى تُرقّى الهجرة. لم يُفترض فتح أي سطح.")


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
    return "no such table" in str(exc).lower() or "does not exist" in str(exc).lower()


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
        except Exception:
            pass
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
        except Exception:
            pass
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
        except Exception:
            pass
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
