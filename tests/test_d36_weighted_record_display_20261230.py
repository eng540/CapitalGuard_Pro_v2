"""D36: the Web recommendation record shows the whole weighted entry
plan (every level with its share, the completion average and the plan
tag), matching the signed preview and the channel card, instead of the
first level alone. Acceptance values are the reported live cases:
ETH 1530/1525 at 60/40 (average 1528) and BTC 48400/48300 at 60/40
(average 48360). Single MARKET and zone records keep their faces."""
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services.recommendation_record import (
    _entry_plan_view, read_recommendation_record,
)
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_publication_outbox import _recommendation


def _terms(legs):
    return {"legs": legs, "close_interval_ms": None, "close_inclusive": True}


ETH_TERMS = _terms([
    {"kind": "LIMIT", "price": "1530", "weight": "60", "price_to": None},
    {"kind": "LIMIT", "price": "1525", "weight": "40", "price_to": None},
])
BTC_TERMS = _terms([
    {"kind": "LIMIT", "price": "48400", "weight": "60", "price_to": None},
    {"kind": "LIMIT", "price": "48300", "weight": "40", "price_to": None},
])


def _plan_row(terms, kind="PLAN"):
    return SimpleNamespace(entry_plan_terms=terms, native_order_kind=kind)


def test_eth_weighted_plan_view_shows_both_levels_shares_and_average():
    view = _entry_plan_view(_plan_row(ETH_TERMS), require_plan_kind=True)
    assert view["kind"] == "weighted"
    assert "Weighted" in view["label_ar"]
    assert [(leg["label"], leg["price"], leg["share"]) for leg in view["legs"]] == [
        ("Entry 1", "1530", "60%"), ("Entry 2", "1525", "40%")]
    assert view["average_entry"] == "1528"
    assert view["planned_share"] == "100%"
    assert view["unfunded_share"] is None


def test_btc_weighted_plan_view_shows_both_levels_shares_and_average():
    view = _entry_plan_view(_plan_row(BTC_TERMS), require_plan_kind=True)
    assert [(leg["price"], leg["share"]) for leg in view["legs"]] == [
        ("48400", "60%"), ("48300", "40%")]
    assert view["average_entry"] == "48360"


def test_follower_record_carries_the_whole_weighted_plan(db_session):
    analyst = UserRepository(db_session).find_or_create(
        telegram_id=820101, is_active=True, user_type=UserType.ANALYST)
    rec = _recommendation(db_session)
    rec.analyst_id = analyst.id
    rec.public_ref = "REC-D36-ETH"
    rec.entry = Decimal("1530")  # scalar entry is only the first level
    rec.entry_plan_terms = ETH_TERMS
    rec.native_order_kind = "PLAN"
    db_session.flush()
    out = read_recommendation_record(db_session, "REC-D36-ETH", actor=analyst)
    body = out["record"]
    assert body["entry"] == "1530"
    assert body["entry_plan"]["average_entry"] == "1528"
    assert [leg["price"] for leg in body["entry_plan"]["legs"]] == ["1530", "1525"]
    assert [leg["share"] for leg in body["entry_plan"]["legs"]] == ["60%", "40%"]


def test_single_market_entry_has_no_plan_block():
    row = SimpleNamespace(entry_plan_terms=None, native_order_kind=None)
    assert _entry_plan_view(row, require_plan_kind=True) is None


def test_zone_shows_both_edges_and_no_average():
    terms = _terms([{"kind": "LIMIT", "price": "1530", "weight": "100",
                     "price_to": "1520"}])
    view = _entry_plan_view(_plan_row(terms), require_plan_kind=True)
    assert view["kind"] == "zone" and "Zone" in view["label_ar"]
    assert view["legs"][0]["price"] == "1530"
    assert view["legs"][0]["price_to"] == "1520"
    assert view["average_entry"] is None


def test_partial_planned_share_declares_unfunded_remainder():
    terms = _terms([
        {"kind": "LIMIT", "price": "1530", "weight": "30", "price_to": None},
        {"kind": "LIMIT", "price": "1525", "weight": "30", "price_to": None},
    ])
    view = _entry_plan_view(_plan_row(terms), require_plan_kind=True)
    assert view["planned_share"] == "60%"
    assert view["unfunded_share"] == "40%"
    # Average of the planned legs only, never normalized to 100%.
    assert view["average_entry"] == "1527.5"


def test_unstated_weights_invent_no_average():
    terms = _terms([
        {"kind": "LIMIT", "price": "1530", "weight": None, "price_to": None},
        {"kind": "LIMIT", "price": "1525", "weight": None, "price_to": None},
    ])
    view = _entry_plan_view(_plan_row(terms), require_plan_kind=True)
    assert [leg["share"] for leg in view["legs"]] == [None, None]
    assert view["average_entry"] is None
    assert view["planned_share"] is None


def test_unreadable_terms_are_declared_unavailable_not_first_level_only():
    view = _entry_plan_view(_plan_row({"legs": "broken"}),
                            require_plan_kind=True)
    assert view["kind"] == "unavailable" and view["legs"] == []
    # Terms without the stored PLAN kind are not presented as a plan.
    view = _entry_plan_view(_plan_row(ETH_TERMS, kind=None),
                            require_plan_kind=True)
    assert view["kind"] == "unavailable"
