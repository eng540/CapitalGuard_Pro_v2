# F-77: HistoricalParserService label regexes have no word boundary. Pure parser, no network/DB.
import sys; sys.path.insert(0,'src')
import capitalguard.application.services
from unittest.mock import MagicMock
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.application.services.historical_parser_service import HistoricalParserService
p = HistoricalParserService(ParsingService(MagicMock()))
cases = {
 "baseline": "BTCUSDT LONG\nEntry 65000\nSL 64000\nTP1 66000\nTP2 67000",
 "word 'Bitcoin' before a number": "Bitcoin 65000 BTCUSDT LONG\nEntry 65100\nSL 64000\nTP1 66000",
 "'SL' inside a word": "BTCUSDT LONG\nEntry 65000\nSlow 63000 trend\nSL 64000\nTP1 66000",
 "'close' as price label": "BTCUSDT LONG\nEntry 65000\nSL 64000\nTP1 66000\nWill close 65500 if weak",
}
for k, t in cases.items():
    r = p.parse(t)
    d = r.data
    print(f"{k}: status={r.parse_status} entry={d['entry']} stop={d['stop_loss']} exit_price={d['exit_price']} errors={r.errors}")
