# --- tests/test_parsing.py ---
import pytest
from decimal import Decimal
from unittest.mock import MagicMock, AsyncMock

# Assuming ParsingService is now in the correct location
from capitalguard.application.services.parsing_service import ParsingService
# Import repository class for potential mocking or setup
from capitalguard.infrastructure.db.repository import ParsingRepository
from capitalguard.infrastructure.db.models import ParsingTemplate # Import model for fixture setup

@pytest.fixture
def mock_parsing_repo():
    """Provides a mock ParsingRepository."""
    mock = MagicMock(spec=ParsingRepository)
    # Configure mock methods as needed for tests
    mock.get_active_templates.return_value = [] # Default: no templates
    mock.add_attempt.return_value = MagicMock(id=123) # Simulate adding attempt
    mock.update_attempt.return_value = None
    return mock

@pytest.fixture
def parsing_service(mock_parsing_repo):
    """Provides a ParsingService instance with a mocked repository."""
    # Pass the *class* type to the constructor if that's how it's designed
    # Or pass the mock instance if it expects an instance
    # Based on boot.py, it expects the class
    class MockParsingRepoClass:
        def __init__(self, session):
            self._mock = mock_parsing_repo

        def __getattr__(self, name):
            return getattr(self._mock, name)
    return ParsingService(parsing_repo_class=MockParsingRepoClass)


# --- Test Cases for Internal Helpers ---
@pytest.mark.parametrize("input_str, expected", [
    ("100", Decimal("100")), ("65k", Decimal("65000")), ("1.5M", Decimal("1500000")),
    ("0.5", Decimal("0.5")), ("1,500.50", Decimal("1500.50")), ("١٢٣", Decimal("123")),
    ("٢٥ك", Decimal("25000")), ("-100", None), ("0", None), ("abc", None), ("", None), (None, None),
    ("100.123456789", Decimal("100.123456789")), # Precision test
    ("1b", Decimal("1000000000")), # Test 'B' suffix
])
def test_parse_one_number(parsing_service: ParsingService, input_str, expected):
    """Tests the internal number parsing helper."""
    assert parsing_service._parse_one_number(input_str) == expected

@pytest.mark.parametrize("input_tokens, expected", [
    (["50k", "52k"], [{"price": Decimal("50000"), "close_percent": 0.0}, {"price": Decimal("52000"), "close_percent": 100.0}]),
    (["60000@50", "62000@50"], [{"price": Decimal("60000"), "close_percent": 50.0}, {"price": Decimal("62000"), "close_percent": 50.0}]),
    (["70000"], [{"price": Decimal("70000"), "close_percent": 100.0}]),
    (["Invalid", "50000"], [{"price": Decimal("50000"), "close_percent": 100.0}]), # Skip invalid
    ([], []),
    (["50k@"], [{"price": Decimal("50000"), "close_percent": 0.0}]), # Treat as 0% if percentage missing after @
    (["55.5@25.5"], [{"price": Decimal("55.5"), "close_percent": 25.5}]),
    (["٦٠٠٠٠@٥٠", "٦٢٠٠٠"], [{"price": Decimal("60000"), "close_percent": Decimal("50")}, {"price": Decimal("62000"), "close_percent": None}]), # Arabic numerals; bare = unstated
])
def test_parse_targets_list(parsing_service: ParsingService, input_tokens, expected):
    """Tests the internal target list parsing helper."""
    assert parsing_service._parse_targets_list(input_tokens) == expected

@pytest.mark.parametrize("input_text, expected_asset, expected_side", [
    ("Signal #BTCUSDT LONG Entry 60k", "BTCUSDT", "LONG"),
    ("Short ETHUSDT now", "ETHUSDT", "SHORT"),
    ("Buy #SOLANA at 150", "SOLANA", "LONG"), # Hashtagged non-standard
    ("#AVAXUSDT Sell target 30", "AVAXUSDT", "SHORT"),
    ("شراء بيتكوين عند 60000", None, "LONG"), # Side detected, asset not standard
    ("ETH/USDT LONG", "ETHUSDT", "LONG"), # Slash separator
    ("XRP-PERP SHORT", "XRPPERP", "SHORT"), # Dash separator
    ("Try LONG for LINKUSDT maybe?", "LINKUSDT", "LONG"), # Asset later in text
])
def test_find_asset_and_side(parsing_service: ParsingService, input_text, expected_asset, expected_side):
    """Tests the internal asset and side detection helper."""
    cleaned = parsing_service._clean_text(input_text)
    asset, side = parsing_service._find_asset_and_side(cleaned)
    assert asset == expected_asset
    assert side == expected_side

# Stage 8: extract_trade_data / NER fallback / regex templates are deleted;
# ParsingService is evidence marking only and has no reading decision.
def test_no_local_reading_decision(parsing_service):
    for name in ("extract_trade_data", "_apply_ner_fallback", "_apply_regex_template",
                 "suggest_template_save"):
        assert not hasattr(parsing_service, name), name


# --- Tests for Correction Recording (Optional but recommended) ---

# Mock data for correction tests
mock_attempt_id = 456
original_parsed_data_dict = {
    'asset': 'BTCUSDT', 'side': 'LONG', 'entry': Decimal('60000'),
    'stop_loss': Decimal('59000'), 'targets': [{'price': Decimal('61000'), 'close_percent': 100.0}]
}
corrected_data_dict = {
    'asset': 'BTCUSDT', 'side': 'LONG', 'entry': Decimal('60100'), # Corrected entry
    'stop_loss': Decimal('59000'), 'targets': [{'price': Decimal('61500'), 'close_percent': 100.0}] # Corrected target
}

# --- END of test_parsing.py ---


# The correction path the Telegram review flow actually calls (forward_parsing_handler._record_correction_local).
@pytest.mark.asyncio
async def test_handler_record_correction_local_writes_diff_and_commits(monkeypatch):
    import capitalguard.interfaces.telegram.forward_parsing_handler as fph
    repo = MagicMock()
    monkeypatch.setattr(fph, "ParsingRepository", MagicMock(return_value=repo))
    db = MagicMock()
    await fph._record_correction_local(db, mock_attempt_id, corrected_data_dict, original_parsed_data_dict)
    repo.update_attempt.assert_called_once()
    kw = repo.update_attempt.call_args.kwargs
    assert kw["attempt_id"] == mock_attempt_id and kw["was_corrected"] is True
    assert set(kw["corrections_diff"]) == {"entry", "targets"}
    db.commit.assert_called_once()
    db.rollback.assert_not_called()


@pytest.mark.asyncio
async def test_handler_record_correction_local_skips_when_nothing_changed(monkeypatch):
    import capitalguard.interfaces.telegram.forward_parsing_handler as fph
    repo = MagicMock()
    monkeypatch.setattr(fph, "ParsingRepository", MagicMock(return_value=repo))
    db = MagicMock()
    await fph._record_correction_local(db, mock_attempt_id, dict(original_parsed_data_dict), original_parsed_data_dict)
    await fph._record_correction_local(db, mock_attempt_id, corrected_data_dict, None)
    repo.update_attempt.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_handler_record_correction_local_rolls_back_on_repo_failure(monkeypatch):
    import capitalguard.interfaces.telegram.forward_parsing_handler as fph
    repo = MagicMock()
    repo.update_attempt.side_effect = RuntimeError("boom")
    monkeypatch.setattr(fph, "ParsingRepository", MagicMock(return_value=repo))
    db = MagicMock()
    await fph._record_correction_local(db, mock_attempt_id, corrected_data_dict, original_parsed_data_dict)
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
