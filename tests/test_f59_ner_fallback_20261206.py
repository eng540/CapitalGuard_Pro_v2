"""F-59 evidence-marking pins (stage 8: the NER fallback decision is
deleted; these pin the deterministic target-token/asset marking only).

- indexed markers `tp1: x tp2: y` keep every target (previously only the first
  survived, stored as a single full-exit target);
- order verbs (BUY/SELL) are never returned as the asset;
- a typed percent outside 0-100 rejects the parse instead of being zeroed.
"""
import pytest

from capitalguard.application.services.parsing_service import ParsingService


@pytest.fixture(scope="module")
def parser():
    return ParsingService(parsing_repo_class=object)


def _fallback(parser, text):
    """Evidence composition: asset/side marking + target tokens. Returns
    None when no asset/side is marked or a share marker is out of range —
    marking/blocking only, never a reading decision."""
    cleaned = parser._normalize_text(text)
    asset, side = parser._find_asset_and_side(cleaned)
    if not asset or not side:
        return None
    tokens = parser.evidence_target_tokens(cleaned)
    if parser._has_out_of_range_pct_marker(tokens):
        return None
    targets = parser._parse_targets_list(tokens, mark_observed=True)
    return {"asset": asset, "side": side, "targets": targets}


def test_indexed_tp_markers_keep_all_targets(parser):
    parsed = _fallback(parser, "Signal: LONG #SOLUSDT entry 150 stop 140 tp1: 160 tp2: 170")
    assert parsed is not None
    assert [t["price"] for t in parsed["targets"]] == [160, 170]


def test_buy_verb_is_not_the_asset(parser):
    parsed = _fallback(parser, "BUY BTC entry 60000 sl 59000 tp 61000 62000")
    assert parsed is not None
    assert parsed["asset"] != "BUY"
    assert parsed["asset"] == "BTCUSDT"
    assert parsed["side"] == "LONG"
    assert len(parsed["targets"]) == 2


def test_sell_verb_is_not_the_asset(parser):
    asset, side = parser._find_asset_and_side(parser._normalize_text("SELL ETH entry 3000 sl 3100 tp 2900"))
    assert asset != "SELL"


@pytest.mark.parametrize("pct", ["150", "-5", "100.5"])
def test_out_of_range_percent_rejects_parse(parser, pct):
    parsed = _fallback(parser, f"BTCUSDT long entry 100 sl 90 tp 110@{pct}%")
    assert parsed is None


@pytest.mark.parametrize("pct", ["0", "50", "100"])
def test_in_range_percent_is_kept(parser, pct):
    parsed = _fallback(parser, f"BTCUSDT long entry 100 sl 90 tp 110@{pct}%")
    assert parsed is not None
    assert parsed["targets"][0]["close_percent"] == float(pct)


def test_same_line_targets_with_shares_all_survive(parser):
    parsed = _fallback(parser, "ETHUSDT LONG Entry: 3000 SL: 2900 Targets: 3100@50% 3200@50%")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [50.0, 50.0]


def test_clock_time_after_targets_is_not_a_share(parser):
    """A trailing clock time must not bind to the last target as its share
    (pre-fix regression: '120 @ 12:30' became token '120@12:30', which zeroed
    both percents and lost the last-target-100% convention)."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120 @ 12:30")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [0.0, 100.0]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110 120 @ 12:30 UTC")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [0.0, 100.0]


def test_follow_on_share_without_percent_sign_binds(parser):
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 tp 110 120@50")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [None, 50.0]


def test_side_first_without_pair_still_rejected(parser):
    """Preserved pre-fix behavior: a bare base after the side word (LONG ETH ...)
    is a rejection, not wrong data (F-59 item 4)."""
    assert _fallback(parser, "LONG ETH Entry: 3000 SL: 2900 Targets: 3100@50% 3200@50%") is None


def test_non_asset_words_never_become_the_asset(parser):
    """Regression pin: scanning past BUY/SELL must not reach words like LEVERAGE."""
    asset, _ = parser._find_asset_and_side(parser._normalize_text("Entry 77K SL 76K TP 78K Leverage 5X"))
    assert asset is None


def test_order_verb_hashtag_is_not_the_asset(parser):
    """The BUY/SELL blacklist entries (not the fallback loop skip) are what stop
    the hashtag path from adopting #BUY/#SELL as the asset: removing the entries
    makes '#BUY BTC ...' return asset 'BUY'."""
    asset, side = parser._find_asset_and_side(parser._normalize_text("#BUY BTC entry 60000 sl 59000 tp 61000"))
    assert asset == "BTCUSDT"
    asset, side = parser._find_asset_and_side(parser._normalize_text("#SELL BTCUSDT entry 60000 sl 61000 tp 59000"))
    assert asset == "BTCUSDT"
    assert side == "SHORT"


def test_valid_signal_unchanged(parser):
    parsed = _fallback(parser, "Buy BTCUSDT entry 60000 sl 59000 tp 61000")
    assert parsed is not None
    assert parsed["asset"] == "BTCUSDT"
    assert parsed["targets"][-1]["close_percent"] == 100.0


def _prices_pct(parsed):
    return [(t["price"], t["close_percent"]) for t in parsed["targets"]]


def test_spaced_clock_time_after_indexed_target_is_not_a_share(parser):
    """F-59 round 2: 'TP2 120 @ 12:30' — the spaced clock time must not bind as
    a share marker on the indexed-label branch (main ignores it)."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP1 110 TP2 120 @ 12:30")
    assert parsed is not None
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


def test_number_followed_by_currency_unit_is_still_a_target(parser):
    """F-59 round 2: restores pre-fix NER behavior — a number followed by a
    currency unit ('120 usdt') is a target, not dropped text."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120 usdt")
    assert parsed is not None
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


@pytest.mark.parametrize("tail", ["@ 5 pm", "@ 12", "@ 12.30", "@ 1230"])
def test_spaced_non_percent_marker_is_never_a_share(parser, tail):
    """F-59 round 2: the spaced form binds ONLY with '%'. Spaced bare numbers
    ('@ 5 pm', '@ 12', '@ 12.30', '@ 1230') are times/noise: main ignores them,
    the parse is NOT rejected, and no share is attached."""
    parsed = _fallback(parser, f"ETHUSDT LONG entry 100 sl 90 TP 110 120 {tail}")
    assert parsed is not None
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


def test_spaced_percent_marker_still_binds(parser):
    """F-59 round 2: the spaced form keeps binding when '%' is present."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120 @ 50%")
    assert parsed is not None
    assert _prices_pct(parsed) == [(110, None), (120, 50.0)]


def test_glued_share_forms_unchanged(parser):
    """F-59 round 2: glued bare-integer share ('120@50') and glued decimal
    share with '%' ('120@50.5%') keep binding as before."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120@50")
    assert _prices_pct(parsed) == [(110, None), (120, 50.0)]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120@50.5%")
    assert _prices_pct(parsed) == [(110, None), (120, 50.5)]


def test_targets_keyword_with_spaced_clock_and_utc_widening_kept(parser):
    """F-59 accepted widening, named in the PR body: 'Targets: 110 120 @ 12:30 UTC'
    parses to [0, 100] (pre-fix NER returned None for this input)."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110 120 @ 12:30 UTC")
    assert parsed is not None
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


@pytest.mark.parametrize("text,expected", [
    ("TP1: 120@12:30", ["120@12:30"]),
    ("TP1: 120@50abc", ["120@50abc"]),
])
def test_glued_marker_is_kept_whole_not_truncated(parser, text, expected):
    """F-59 round 2: a glued marker is never cut at a digit prefix; the whole
    glued text stays one typed marker (invalid ones are later observed 0.0 /
    rejected, never silently half-read)."""
    assert parser._target_tokens_historical(text) == expected


def test_glued_decimal_without_percent_is_not_a_share(parser):
    """F-59 follow-up (S2/S3): a glued decimal WITHOUT '%' is not a share:
    '120@49.5' is consumed but left out of the token (bare 120), never read as
    49.5 and never truncated to '@5'. '120@50.5%' keeps binding."""
    assert parser._target_tokens_historical("TP1: 120@5.5") == ["120"]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120@49.5")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120@50.5%")
    assert _prices_pct(parsed) == [(110, None), (120, 50.5)]


def test_labeled_time_unit_words_are_not_shares(parser):
    """F-59 follow-up fix 1: a spaced time/unit word after a LABELED target never
    binds as a percent ('@ 5 UTC', '@ 5 o'clock', '@ 5 hrs', '@ 5 hours')."""
    for tail in ("@ 5 UTC", "@ 5 o'clock", "@ 5 hrs"):
        parsed = _fallback(parser, f"ETHUSDT LONG entry 100 sl 90 TP1: 110 {tail}")
        assert _prices_pct(parsed) == [(110, 100.0)], tail
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP1 110 TP2 120 @ 5 hours")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


def test_dotted_am_pm_is_not_a_share(parser):
    """F-59 follow-up (A2): dotted am/pm forms stay unbound."""
    for tail in ("@ 5 P.M.", "@ 12 a.m."):
        parsed = _fallback(parser, f"ETHUSDT LONG entry 100 sl 90 TP1: 110 {tail}")
        assert _prices_pct(parsed) == [(110, 100.0)], tail


def test_labeled_spaced_garbage_is_a_typed_invalid_marker(parser):
    """F-59 follow-up (S5): 'TP1: 110 @ abc' keeps the established typed-invalid
    convention: target kept, share observed but unsanitizable -> 0.0."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP1: 110 @ abc")
    assert _prices_pct(parsed) == [(110, 0.0)]


def test_dollar_and_pips_between_targets(parser):
    """F-59 follow-up fix 2 (U2): a standalone '$' or 'pips' between numbers is
    scrubbed so the following target is never dropped."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110 $ 120")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110 120 pips")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110 dollars 120")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


def test_legacy_preference_when_it_finds_more_targets(parser):
    """F-59 follow-up (L1): when the legacy tokenizer finds MORE targets than the
    historical one (here: historical ratio-drops the 20), the legacy set wins -
    main's pre-fix behavior for this input."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 20 pips 130")
    assert _prices_pct(parsed) == [(110, 0.0), (20, 0.0), (130, 100.0)]


def test_labeled_time_of_day_is_not_a_share(parser):
    """F-59 round 3: a spaced time-of-day after a LABELED target ('TP2 120 @ 5 pm',
    'TP1: 110 @ 5 pm') must not bind as a percent; the labeled spaced-bare-number
    convention ('TP1: 110 @ 40') still binds."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP1 110 TP2 120 @ 5 pm")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP1: 110 @ 5 pm")
    assert _prices_pct(parsed) == [(110, 100.0)]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP1: 110 @ 40")
    assert _prices_pct(parsed) == [(110, 40.0)]


def test_currency_unit_between_targets_does_not_drop_the_second(parser):
    """F-59 round 3: 'Targets: 110 usd 120' must keep both targets ([0,100]),
    never silently keep only 110."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110 usd 120")
    assert parsed is not None
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


def test_explicit_percents_under_100_are_kept_as_typed(parser):
    """F-59 declared behavior: explicit percents are honored even when they sum
    under 100; the last-target-100% convention applies only to untyped targets."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120 @ 0%")
    assert _prices_pct(parsed) == [(110, None), (120, 0.0)]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120 @ 50%")
    assert _prices_pct(parsed) == [(110, None), (120, 50.0)]


def test_slash_separated_targets_parse(parser):
    """F-59 declared widening: '/' is a target separator on the historical
    tokenizer now used by the fallback (legacy regex returned None here)."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110/120/130")
    assert parsed is not None
    assert [t["price"] for t in parsed["targets"]] == [110, 120, 130]


def test_spaced_bare_share_no_longer_binds(parser):
    """F-59 declared change vs 9f739433: '120 @ 50' (spaced, no %) is NOT a
    share; matches main. The legacy-preference rule counts tokens, so this case
    resolves through the historical set."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120 @ 50")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 100.0)]


@pytest.mark.parametrize("text", [
    "ETHUSDT LONG entry 100 sl 90 TP 110 120 @ 150%",
    "ETHUSDT LONG entry 100 sl 90 TP 110@-5% 120",
])
def test_out_of_range_percents_reject(parser, text):
    """F-59 declared rejection: a typed percent outside 0-100 rejects the whole
    parse (main parsed these)."""
    assert _fallback(parser, text) is None


def test_historical_tokenizer_share_tokens_before_after(parser):
    """F-59 declared historical-path change (also affects historical import of
    NEW signals): before this PR the follow-on target in 'Targets: 3100@50%
    3200@50%' was dropped entirely; now the share token survives. A typed
    invalid marker stays bound ('120@abc'), never silently fillable."""
    tokens = parser._target_tokens_historical("Targets: 3100@50% 3200@50%")
    assert tokens == ["3100@50%", "3200@50%"]
    tokens = parser._target_tokens_historical("TP 110 120@abc")
    assert tokens == ["110", "120@abc"]


def test_first_target_glued_decimal_without_percent_keeps_the_chain(parser):
    """F-59 follow-up regression (their probes): a FIRST target carrying a glued
    decimal without % must be consumed but not bound, so follow-on targets are
    not dropped ('TP 110@49.5 120 130' kept only 110 before this fix)."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110@49.5 120 130")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 0.0), (130, 100.0)]
    assert parser._target_tokens_historical("TP 110@49.5 120 130") == ["110", "120", "130"]
    assert parser._target_tokens_historical("Targets: 110@12.5, 120@12.5, 130@12.5") == ["110", "120", "130"]
    assert parser._target_tokens_historical("TP 110@49.5 120@50%") == ["110", "120@50%"]
    assert parser._target_tokens_historical("TP 120@12.5 130@12.5%") == ["120", "130@12.5%"]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110@12.5, 120@12.5, 130@12.5")
    assert _prices_pct(parsed) == [(110, 0.0), (120, 0.0), (130, 100.0)]
