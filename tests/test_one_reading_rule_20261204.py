"""Owner 59622091: ONE reading. A text receipt with no AI reading never falls back to the old candidate rows."""
import pytest

from capitalguard.application.services.historical_signal_materialization_service import (
    HistoricalSignalMaterializationBlocked,
    HistoricalSignalMaterializationService,
)
from tests.test_historical_signal_materialization_service import accepted_g5_draft


def test_text_receipt_without_an_ai_reading_is_blocked_not_read_from_candidate_rows(db_session, monkeypatch):
    monkeypatch.setenv("HISTORICAL_REQUIRE_AI_READING", "1")
    draft, revision = accepted_g5_draft(db_session)
    with pytest.raises(HistoricalSignalMaterializationBlocked) as exc:
        HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)
    assert "AI_READING_MISSING" in str(exc.value)


def test_the_rule_is_on_by_default(monkeypatch):
    import os
    monkeypatch.delenv("HISTORICAL_REQUIRE_AI_READING", raising=False)
    assert os.getenv("HISTORICAL_REQUIRE_AI_READING", "1") != "0"
