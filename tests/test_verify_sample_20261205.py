"""/verify_sample: admin-only, SELECT-only, numbers-only output, spread sampling, n capped at 20."""
import re
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.historical_signal import HistoricalImportBatch
from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
from capitalguard.application.services.historical_inspect_service import verify_sample


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e)()


def _receipt(s, rid, raw_text, md, created=None, status="STAGED", reason=None):
    b = s.query(HistoricalImportBatch).first()
    if b is None:
        b = HistoricalImportBatch(batch_ref="b1", source_kind="FORWARD", manifest_hash="h")
        s.add(b)
        s.flush()
    r = HistoricalForwardReceipt(
        batch_id=b.id, receiver_chat_id=1, receiver_message_id=rid,
        source_origin_type="CHANNEL", content_hash=f"h{rid}",
        raw_text=raw_text, metadata_json=md,
        created_at=created or datetime.now(timezone.utc),
        validation_status=status, rejection_reason=reason,
    )
    s.add(r)
    s.flush()
    return r.id


def _plan(pcts):
    return {
        "asset": "ETHUSDT", "side": "LONG", "entry": 100, "entry_high": None, "stop_loss": 90,
        "targets": [{"price": 110 + 10 * i, "close_percent": p} for i, p in enumerate(pcts)],
    }


def _flagged(s, rid, words, pcts=(40, 40)):
    return _receipt(s, rid, f"eth long entry {words[0]} stop {words[1]} tp {words[2]} close {words[3]} percent",
                    {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(pcts)}})  # 12a when sum != 100


def test_sample_spreads_over_ids_and_prints_numbers_only():
    s = _session()
    for i in range(1, 16):
        _flagged(s, i, (f"10{i}", f"9{i}", f"11{i}", f"WORD{i}"))
    s.commit()
    out = verify_sample(s, "12a", n=10, days=7)
    ids = [int(m.group(1)) for m in re.finditer(r"إيصال (\d+) \|", out)]
    assert len(ids) == 10 and ids[0] == 1 and ids[-1] == 15 and len(set(ids)) == 10  # spread, not only newest
    assert "WORD" not in out and "percent" not in out and "entry" not in out.split("مخزن:")[0]  # no words from the text
    assert "12a" in out and "مخزن:" in out and "أرقام النص:" in out


def test_numbers_only_contract_on_words_with_digits():
    s = _session()
    _flagged(s, 1, ("100", "90", "110", "SECRET"))
    s.commit()
    out = verify_sample(s, "12a", n=5, days=7)
    assert "SECRET" not in out and "100" in out


def test_no_writes_guarded():
    s = _session()
    _flagged(s, 1, ("100", "90", "110", "X"))
    s.commit()
    def _guard(conn, cursor, statement, parameters, context, executemany):
        if not statement.strip().upper().startswith("SELECT"):
            raise AssertionError("non-SELECT attempted")
    conn = s.connection()
    event.listen(conn, "before_cursor_execute", _guard)
    try:
        verify_sample(s, "12a", n=5, days=7)
        verify_sample(s, "norecord", n=5, days=7)
    finally:
        event.remove(conn, "before_cursor_execute", _guard)


def test_norecord_lists_status_reason_date_only():
    s = _session()
    _receipt(s, 1, "some raw ZZTEXT words", {}, status="REJECTED", reason="duplicate")
    _flagged(s, 2, ("100", "90", "110", "Y"))
    s.commit()
    out = verify_sample(s, "norecord", n=10, days=7)
    assert "إيصال 1 |" in out and "REJECTED" in out and "duplicate" in out
    assert "ZZTEXT" not in out and "إيصال 2 |" not in out


def test_n_capped_at_20_and_unknown_check():
    s = _session()
    assert "فحص غير معروف" in verify_sample(s, "bogus")
    for i in range(1, 26):
        _flagged(s, i, (f"10{i}", "90", "110", "W"))
    s.commit()
    out = verify_sample(s, "12a", n=50, days=7)
    assert len([m for m in re.finditer(r"إيصال \d+ \|", out)]) == 20


def test_command_registered_admin_only():
    import inspect
    from capitalguard.interfaces.telegram import admin_commands as a
    assert 'CommandHandler("verify_sample", verify_sample_cmd, filters=admin_filter)' in inspect.getsource(a)


_ALPHA = r"[^\W\d_]+"
_FIXED_TEMPLATES = [
    "عينة فحص", "مصابًا في آخر", "يومًا (فحص", "موزعة على المعرّفات، أرقام فقط:",
    "إيصال", "مخزن:", "أرقام النص:", "السبب:", "سبب", "فحص غير معروف. المتاح:",
    "إيصالات بلا سجل ai_routing", "حالة", "أُنشئ",
]
_FIELD_TOKENS = {"entry", "high", "stop", "loss", "tp", "x", "a", "b", "ai", "routing", "norecord"}


def _allowed_tokens():
    from capitalguard.application.services.historical_inspect_service import _GAP_CHECKS
    allowed = set(_FIELD_TOKENS)
    for t in _FIXED_TEMPLATES + [lbl for _, _, lbl in _GAP_CHECKS]:
        allowed.update(re.findall(_ALPHA, t))
    return allowed


def test_every_line_has_no_letters_outside_fixed_labels():
    """Random Arabic and English words (including the text's first word) must never leak; only the closed list of
    fixed labels, field names, codes and numbers may appear on any output line."""
    import random
    rng = random.Random(7)
    ar = "ابتجثحخدذرزسشصضطظعغفقكلمنهوي"
    en = "abcdefghijklmnopqrstuvwxyz"

    def rw(alpha):
        return "".join(rng.choice(alpha) for _ in range(rng.randint(3, 7)))

    s = _session()
    for i in range(1, 13):
        words = [rw(ar if i % 2 else en) for _ in range(5)]
        raw = f"{words[0]} {100 + i} {words[1]} {90} {words[2]} {110} {words[3]} 40 {words[4]} 40"
        _receipt(s, i, raw, {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan((40, 40))}})
    _receipt(s, 99, rw(ar) + " " + rw(en), {}, status="REJECTED", reason="duplicate")
    s.commit()
    allowed = _allowed_tokens() | {"REJECTED", "duplicate"}  # app-generated status strings, not user text
    for out in (verify_sample(s, "12a", n=10, days=7), verify_sample(s, "norecord", n=5, days=7)):
        for line in out.splitlines():
            for tok in re.findall(_ALPHA, line):
                assert tok in allowed, f"leaked token {tok!r} in line: {line!r}"
