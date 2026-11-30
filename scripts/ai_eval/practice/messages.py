# Practice set: hand-written messages in realistic styles with the expected reading. NOT real traffic.
# (id, text, expected or None for non-signal)
E = lambda asset, side, entry, sl, tps, lev=None, pcts=None: {"asset": asset, "side": side, "entry": entry, "stop_loss": sl, "targets": tps, "close_percents": pcts, "leverage": lev}
SET = [
 ("p01", "BTCUSDT LONG\nEntry: 64200\nSL: 63100\nTP1: 65500\nTP2: 67000", E("BTCUSDT", "LONG", "64200", "63100", ["65500", "67000"])),
 ("p02", "ETHUSDT SHORT\nEntry 3200\nStop 3300\nTargets: 3100, 3000, 2900", E("ETHUSDT", "SHORT", "3200", "3300", ["3100", "3000", "2900"])),
 ("p03", "SOL/USDT long\nدخول: 85\nوقف: 80\nهدف 1: 90\nهدف 2: 95", E("SOLUSDT", "LONG", "85", "80", ["90", "95"])),
 ("p04", "#BTC LONG 20x\nEntry: 71000\nTP: 74200\nSL: 70800", E("BTCUSDT", "LONG", "71000", "70800", ["74200"], "20")),
 ("p05", "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%", E("BTCUSDT", "LONG", "100", "90", ["110", "120"], None, ["30", "70"])),
 ("p06", "ETHUSDT SHORT\nEntry: 3200\nSL: 3300\nTP1: 3100 50%\nTP2: 3000 50%", E("ETHUSDT", "SHORT", "3200", "3300", ["3100", "3000"], None, ["50", "50"])),
 ("p07", "شراء BTCUSDT\nالدخول 64494.90\nوقف الخسارة 64000\nالهدف الأول 64500\nالهدف الثاني 64700", E("BTCUSDT", "LONG", "64494.90", "64000", ["64500", "64700"])),
 ("p08", "بيع ETHUSDT عند 3150\nستوب 3250\nاهداف 3050 و 2950", E("ETHUSDT", "SHORT", "3150", "3250", ["3050", "2950"])),
 ("p09", "BNBUSDT LONG entry 600 sl 580 tp 640", E("BNBUSDT", "LONG", "600", "580", ["640"])),
 ("p10", "XRPUSDT SHORT\nEntry: 0.6200\nSL: 0.6500\nTP1: 0.6000\nTP2: 0.5800", E("XRPUSDT", "SHORT", "0.6200", "0.6500", ["0.6000", "0.5800"])),
 ("p11", "DOGEUSDT LONG\nEntry: 0.1520\nSL: 0.1450\nTP1: 0.1600", E("DOGEUSDT", "LONG", "0.1520", "0.1450", ["0.1600"])),
 ("p12", "BTCUSDT LONG\nEntry: 65000 - 64800\nSL: 64000\nTP1: 66000", None),  # range entry: expected is review, scored as non-signal-safe
 ("p13", "Good morning everyone, market looks bullish today", None),
 ("p14", "تحديث: تم الوصول للهدف الأول في صفقة BTC", None),
 ("p15", "Move SL to entry on ETH", None),
 ("p16", "Cancel the SOL setup", None),
 ("p17", "BTCUSDT LONG\nEntry: 65000\nTarget 1: 65000\nSL: 64000", None),  # entry equals target: contradictory, review
 ("p18", "ADAUSDT LONG\nEntry: 0.45\nSL: 0.43\nTP1: 0.48\nTP2: 0.50\nTP3: 0.55", E("ADAUSDT", "LONG", "0.45", "0.43", ["0.48", "0.50", "0.55"])),
 ("p19", "LINKUSDT SHORT\nEntry: 14.20\nSL: 14.80\nTP1: 13.50", E("LINKUSDT", "SHORT", "14.20", "14.80", ["13.50"])),
 ("p20", "AVAXUSDT LONG 10x\nEntry: 35.5\nSL: 34\nTP1: 37\nTP2: 39", E("AVAXUSDT", "LONG", "35.5", "34", ["37", "39"], "10")),
]
