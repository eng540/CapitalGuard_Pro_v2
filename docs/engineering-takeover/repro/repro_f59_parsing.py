# LOCAL, pure functions, no DB/network. Stubs spacy if absent.
import sys, types
try: import spacy
except Exception: sys.modules['spacy']=types.SimpleNamespace(load=lambda n: (_ for _ in ()).throw(OSError()))
from capitalguard.application.services.parsing_service import ParsingService
p=ParsingService(parsing_repo_class=object)
cases={
 "buy_first":"BUY BTC entry 60000 sl 59000 tp 61000 62000",
 "buy_pair":"Buy BTCUSDT entry 60000 sl 59000 tp 61000",
 "ar_slash":"شراء BTC دخول 60000 وقف 59000 هدف 61000",
 "long_word":"LONG ETH Entry: 3000 SL: 2900 Targets: 3100@50% 3200@50%",
 "mixed_sides":"Long BTCUSDT entry 100 sl 90 tp 110 (do not sell early)",
 "pct_over100":"BTCUSDT long entry 100 sl 90 tp 110@150%",
 "T1":"Signal: LONG #SOLUSDT entry 150 stop 140 tp1: 160 tp2: 170",
}
for k,t in cases.items():
    print(k, p._find_asset_and_side(p._normalize_text(t)), p._apply_ner_fallback(p._normalize_text(t)))
