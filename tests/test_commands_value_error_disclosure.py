"""commands.py must not echo arbitrary ValueError text: only exact known service messages are shown (provenance-based)."""
import types

import pytest

from tests.test_telegram_html_escape import _events_update_ctx, _unwrap

SECRET = "SECRET-dsn-postgres://u:p@h/db"
GENERIC = "تعذر تنفيذ الطلب. تحقق من المدخلات وحاول مرة أخرى."
ANALYST = lambda c: types.SimpleNamespace(user_type=c.UserType.ANALYST, telegram_user_id=1, id=1)  # noqa: E731


class _Sub(ValueError):
    pass


async def _events(monkeypatch, exc):
    c, msg, upd, ctx, audit = _events_update_ctx(exc=exc)
    monkeypatch.setattr(c, "get_service", lambda *a, **k: audit)
    await _unwrap(c.events_cmd)(upd, ctx, db_session=None, db_user=ANALYST(c))
    return msg.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("msg", ["User not found.", "Recommendation #5 not found.", "UserTrade #12 not found.",
                                 "Access denied. You do not own this recommendation."])
async def test_events_known_service_messages_still_shown(monkeypatch, msg):
    assert (await _events(monkeypatch, ValueError(msg))) == [f"⚠️ {msg}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    ValueError(SECRET), ValueError("Recommendation #5 not found. " + SECRET), ValueError("Recommendation #" + SECRET + " not found."),
    ValueError("invalid literal for int() with base 10: '" + SECRET + "'"), _Sub("User not found."), ValueError("User not found.", SECRET), ValueError(),
])
async def test_events_unknown_or_subclass_or_multiarg_value_error_is_generic(monkeypatch, exc):
    sent = await _events(monkeypatch, exc)
    assert sent == [f"⚠️ {GENERIC}"] and SECRET not in "".join(sent)


async def _profile(monkeypatch, args, update_exc=None):
    from capitalguard.interfaces.telegram import commands as c
    sent = []

    class _Msg:
        async def reply_html(self, t, **k):
            sent.append(t)

    class _Svc:
        def update_profile(self, *a, **k):
            if update_exc:
                raise update_exc
            raise AssertionError("not reached")

        def get_or_create(self, *a, **k):
            raise AssertionError("not reached")

    monkeypatch.setattr(c, "AnalystProfileService", lambda *a, **k: _Svc())
    monkeypatch.setattr(c, "get_service", lambda *a, **k: _Svc())
    db_session = types.SimpleNamespace(commit=lambda: None)
    await _unwrap(c.analyst_profile_cmd)(types.SimpleNamespace(message=_Msg()), types.SimpleNamespace(args=args), db_session=db_session,
                                         db_user=ANALYST(c))
    return sent


@pytest.mark.asyncio
async def test_profile_parser_messages_are_shown(monkeypatch):
    assert (await _profile(monkeypatch, ["bogus=x"]))[0].endswith("استخدم الحقول: name, bio, market, style, public")
    assert "public يجب أن تكون yes أو no" in (await _profile(monkeypatch, ["public=maybe"]))[0]


@pytest.mark.asyncio
async def test_profile_service_length_error_shown_but_foreign_value_error_is_generic(monkeypatch):
    out = await _profile(monkeypatch, ["name=x"], ValueError("bio exceeds the 500-character limit"))
    assert out == ["⚠️ bio exceeds the 500-character limit"]
    for exc in (ValueError(SECRET), ValueError(SECRET + " exceeds the 5-character limit"), ValueError("bio exceeds the 99999-character limit"),
                ValueError("bio exceeds the 500-character limit " + SECRET), _Sub("bio exceeds the 500-character limit")):
        out = await _profile(monkeypatch, ["name=x"], exc)
        assert out == [f"⚠️ {GENERIC}"] and SECRET not in "".join(out)


def test_helper_allowlist_matches_real_service_message_shapes():
    """Drift guard: the allowlisted shapes are what the services actually raise today."""
    import inspect
    from capitalguard.application.services import audit_service, analyst_profile_service
    src = inspect.getsource(audit_service.AuditService) + inspect.getsource(analyst_profile_service.AnalystProfileService)
    for lit in ("User not found.", "Access denied. You do not own this recommendation.", "exceeds the {limit}-character limit",
                "Only analysts can have an analyst profile"):
        assert lit in src


# `$` matches before a trailing newline under re.match, so only fullmatch keeps these out: pin every allowlisted shape.
_EVENT_OK = ["User not found.", "Recommendation #5 not found.", "UserTrade #12 not found.",
             "Access denied. You do not own this recommendation."]
_PROFILE_OK = ["bio exceeds the 500-character limit", "Only analysts can have an analyst profile",
               "استخدم الحقول: name, bio, market, style, public", "public يجب أن تكون yes أو no"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["\n", "\r\n", " ", "\n" + SECRET])
@pytest.mark.parametrize("msg", _EVENT_OK)
async def test_events_allowlisted_message_with_trailing_whitespace_is_generic(monkeypatch, msg, suffix):
    sent = await _events(monkeypatch, ValueError(msg + suffix))
    assert sent == [f"⚠️ {GENERIC}"] and SECRET not in "".join(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["\n", "\r\n", " ", "\n" + SECRET])
@pytest.mark.parametrize("msg", _PROFILE_OK)
async def test_profile_allowlisted_message_with_trailing_whitespace_is_generic(monkeypatch, msg, suffix):
    out = await _profile(monkeypatch, ["name=x"], ValueError(msg + suffix))
    assert out == [f"⚠️ {GENERIC}"] and SECRET not in "".join(out)


@pytest.fixture(autouse=True)
def _numeric_events_target(monkeypatch):
    """These tests exercise rendering/error text with a numeric id and no DB; reference resolution has its own tests."""
    from capitalguard.interfaces.telegram import commands as _c
    monkeypatch.setattr(_c, "_resolve_events_target", lambda session, user, raw: int(raw))
