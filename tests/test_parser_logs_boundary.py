import logging
from decimal import Decimal
from unittest.mock import patch

from capitalguard.interfaces.telegram import parsers

SECRET = "s3cr3t-parser-DO-NOT-LEAK-77"


def test_parser_invalid_tokens_do_not_log_user_text(caplog):
    with caplog.at_level(logging.DEBUG):
        assert parsers.parse_number(SECRET) is None
        assert parsers.parse_targets_list([f"{SECRET}@50", "0@10"]) == []
        with patch.object(parsers, "parse_number", side_effect=ValueError(SECRET)):
            assert parsers.parse_targets_list([f"{SECRET}"]) == []
    assert caplog.records
    for r in caplog.records:
        assert SECRET not in r.getMessage()
        assert r.exc_info is None


def test_parser_behavior_preserved():
    assert parsers.parse_number("1.5K") == Decimal("1500")
    t = parsers.parse_targets_list(["60000@50", "62000"])
    assert [x["price"] for x in t] == [Decimal("60000"), Decimal("62000")]


def test_rec_and_editor_command_logs_do_not_echo_text(caplog):
    with caplog.at_level(logging.DEBUG):
        with patch.object(parsers, "parse_number", side_effect=ValueError(SECRET)):
            parsers.parse_rec_command(f"X LONG {SECRET} {SECRET} 1")
            parsers.parse_editor_command(f"entry: {SECRET}")
    warn = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warn) == 2, [r.getMessage() for r in caplog.records]
    for r in caplog.records:
        assert SECRET not in r.getMessage()
        assert r.exc_info is None


def test_parse_number_except_log_is_type_only(caplog):
    with caplog.at_level(logging.DEBUG):
        with patch.object(parsers, "_normalize_text", side_effect=ValueError(SECRET)):
            assert parsers.parse_number(SECRET) is None
    recs = [r for r in caplog.records if r.name == parsers.log.name]
    assert len(recs) == 1
    assert SECRET not in recs[0].getMessage() and recs[0].exc_info is None
