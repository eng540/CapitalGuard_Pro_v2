"""/db_defaults is admin-only and SELECT-only; the comparison flags a drifted or missing default."""
import inspect
from capitalguard.application.services import historical_inspect_service as h
from capitalguard.interfaces.telegram import admin_commands as ac

GOOD = {("ai_retry_jobs", "kind"): "'FORWARD'::character varying", ("channel_catalog", "is_active"): "true",
        ("dedup_ledger", "outcome"): "'accepted'::character varying", ("scoped_identity_counters", "next_value"): "1",
        ("scoped_identity_counters", "scope_id"): "0", ("user_trades", "status"): "'WATCHLIST'::tradestatus",
        ("watched_channels", "is_active"): "true"}


def test_all_match():
    out = h.compare_db_defaults(GOOD)
    assert out.splitlines()[0].startswith("افتراضيات القاعدة الحية: 7/7") and "DIFF" not in out


def test_drift_and_missing_are_flagged():
    bad = dict(GOOD); bad[("user_trades", "status")] = "'PENDING'::tradestatus"; del bad[("dedup_ledger", "outcome")]
    out = h.compare_db_defaults(bad)
    assert "5/7" in out and out.count("DIFF") == 2 and "غير موجود" in out


def test_null_default_is_a_diff():
    bad = dict(GOOD); bad[("watched_channels", "is_active")] = None
    assert "6/7" in h.compare_db_defaults(bad)


def test_query_is_select_only_and_command_is_admin_guarded():
    src = inspect.getsource(h.db_defaults).upper()
    assert "SELECT" in src and not any(w in src for w in ("INSERT", "UPDATE ", "DELETE", "ALTER", "DROP", "COMMIT"))
    cmd = inspect.getsource(ac.db_defaults_cmd)
    assert "_is_admin(update.effective_chat.id)" in cmd
    assert 'CommandHandler("db_defaults", db_defaults_cmd, filters=admin_filter)' in inspect.getsource(ac)


def test_expected_matches_baseline():
    import json
    base = json.load(open("scripts/model_migration_diff_baseline.json"))
    cols = {e.split()[1] for e in base if e.startswith("modify_default")}
    assert cols == {f"{t}.{c}" for t, c in h.DB_DEFAULTS_EXPECTED}
