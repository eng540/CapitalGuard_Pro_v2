from capitalguard.application.services.historical_semantic_materialization_service import semantic_sanity_issues as f


def codes(c):
    return {i["code"] for i in f(c)}


def test_receipt_104_wrong_side_targets_flagged():
    assert "TARGET_WRONG_SIDE" in codes({"direction": "LONG", "entry": "92000.00", "stop_loss": "91000.00", "targets": ["91500.00", "91700.00"]})


def test_receipt_101_hour_value_flagged_as_implausible():
    assert "TARGET_IMPLAUSIBLE" in codes({"direction": "LONG", "entry": "88246.80", "stop_loss": "87000", "targets": ["11", "89000", "90000"]})


def test_clean_long_and_short_pass():
    assert codes({"direction": "LONG", "entry": "100", "stop_loss": "95", "targets": ["105", "110"]}) == set()
    assert codes({"direction": "SHORT", "entry": "100", "stop_loss": "105", "targets": ["95", "90"]}) == set()


def test_stop_wrong_side_and_unreadable_values_never_raise():
    assert "STOP_WRONG_SIDE" in codes({"direction": "SHORT", "entry": "100", "stop_loss": "95", "targets": ["90"]})
    assert f({"direction": "LONG", "entry": "abc", "targets": None}) == []
    assert f({}) == []
