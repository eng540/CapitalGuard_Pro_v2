from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S

FET = "Asset: FET / USDT (Spot)\n\nEntry Zone: $0.1510 – $0.1930\n\nInvalidation (SL): Daily close below $0.1440"


def test_dollar_sign_and_long_dash_range():
    assert S._text_entry_range_second(FET, "0.151") == "0.1930"
    assert S._text_entry_range_second("Entry: 59,800 - 59,950", "59800") == "59950"
    assert S._text_entry_range_second("Entry: 100", "100") is None
