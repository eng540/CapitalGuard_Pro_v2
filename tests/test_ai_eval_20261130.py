import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("ai_eval", Path(__file__).resolve().parents[1] / "scripts/ai_eval/evaluate.py")
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

REF = [
    {"id": "a", "kind": "new_signal", "expected": {"asset": "BTCUSDT", "side": "LONG", "entry": "64200", "stop_loss": "63100",
     "targets": ["65500", "67000"], "close_percents": [50, 50]}},
    {"id": "b", "kind": "update", "expected": {}, "links_to": "a"},
    {"id": "c", "kind": "non_signal", "expected": {}},
]


def test_per_field_accuracy_counts_wrong_missed_and_extra():
    got = [
        {"id": "a", "method": "ai", "kind": "new_signal", "final": {"asset": "btcusdt", "side": "SHORT", "entry": "64,200",
         "stop_loss": None, "targets": ["65500", "67000"], "close_percents": [60, 40]}},
        {"id": "b", "method": "ai", "kind": "update", "final": {}, "links_to": "zzz"},
        {"id": "c", "method": "ai", "kind": "new_signal", "final": {"asset": "ETHUSDT"}},
    ]
    r = ev.evaluate(REF, got, "ai")
    f = r["fields"]
    assert f["asset"]["right"] == 1 and f["asset"]["extra"] == 1
    assert f["side"]["wrong"] == 1 and f["entry"]["right"] == 1
    assert f["stop_loss"]["missed"] == 1 and f["targets"]["right"] == 1
    assert f["close_percents"]["wrong"] == 1
    assert r["link_accuracy"] == 0.0 and r["kind_accuracy"] == round(2 / 3, 4)


def test_unread_and_method_filter_and_invention_rate():
    got = [{"id": "a", "method": "local_parser", "kind": "new_signal", "final": {}},
           {"id": "a", "method": "ai", "kind": "new_signal", "final": {}, "contract": {"fields": {
               "entry": {"value": "1", "status": "INFERRED"}, "asset": {"value": "X", "status": "EXTRACTED"}}}}]
    r = ev.evaluate(REF, got, "ai")
    assert r["unread"] == 2 and r["invention_rate"] == 0.5
    assert ev.evaluate(REF, got, "local_parser")["invention_rate"] is None


def test_thresholds_are_proposals_only():
    assert "PROPOSED_thresholds_for_owner_approval" in ev.evaluate(REF, [])
