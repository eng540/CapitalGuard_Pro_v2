"""Synthetic TradingView-style chart generator with exact ground truth.

Each image: candlestick series, right price axis, horizontal drawn lines with
printed price labels (optionally with role text), asset ticker header.
Truth JSON records every level: price, role (entry|stop_loss|target|unknown),
class (LABELED if a role word is printed, else PRICE_TAGGED), asset, and
distractor numbers that must NOT be extracted (axis labels, last-price tag).
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import matplotlib

try:
    import arabic_reshaper
    from bidi.algorithm import get_display

    def _rtl(text: str) -> str:
        return get_display(arabic_reshaper.reshape(text))
except ImportError:
    def _rtl(text: str) -> str:
        return text

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, Rectangle

OUT_IMG = Path(__file__).parent / "images"
OUT_TRUTH = Path(__file__).parent / "truth"

DARK = {"bg": "#131722", "grid": "#2a2e39", "up": "#26a69a", "down": "#ef5350", "text": "#d1d4dc"}
LIGHT = {"bg": "#ffffff", "grid": "#e0e3eb", "up": "#089981", "down": "#f23645", "text": "#131722"}


def _fmt(price: float, dp: int) -> str:
    return f"{price:,.{dp}f}"


def _candles(rng: random.Random, n: int, start: float, vol: float):
    out, price = [], start
    for i in range(n):
        o = price
        c = o * (1 + rng.gauss(0, vol))
        h = max(o, c) * (1 + abs(rng.gauss(0, vol / 2)))
        l = min(o, c) * (1 - abs(rng.gauss(0, vol / 2)))
        out.append((o, h, l, c))
        price = c
    return out


def render(spec: dict) -> dict:
    rng = random.Random(spec["seed"])
    theme = DARK if spec["theme"] == "dark" else LIGHT
    n = spec.get("candles", 90)
    base = spec["base_price"]
    data = _candles(rng, n, base, spec.get("vol", 0.008))
    highs = [d[1] for d in data]
    lows = [d[2] for d in data]
    pmin, pmax = min(lows), max(highs)
    level_prices = [lev["price"] for lev in spec["levels"]]
    if level_prices:
        pmin = min(pmin, min(level_prices))
        pmax = max(pmax, max(level_prices))
    span = pmax - pmin
    lo, hi = pmin - 0.06 * span, pmax + 0.10 * span

    fig = plt.figure(figsize=(10.5, 6.2), dpi=110)
    ax = fig.add_axes([0.02, 0.06, 0.86, 0.86])
    fig.patch.set_facecolor(theme["bg"])
    ax.set_facecolor(theme["bg"])
    ax.grid(color=theme["grid"], linewidth=0.6, alpha=0.7)
    for side in ("top", "bottom", "left", "right"):
        ax.spines[side].set_color(theme["grid"])

    w = 0.62
    for i, (o, h, l, c) in enumerate(data):
        color = theme["up"] if c >= o else theme["down"]
        ax.plot([i, i], [l, h], color=color, linewidth=0.8, zorder=2)
        ax.add_patch(Rectangle((i - w / 2, min(o, c)), w, abs(c - o) or span * 1e-4,
                               facecolor=color, edgecolor=color, zorder=3))
    ax.set_xlim(-1, n + 6)
    ax.set_ylim(lo, hi)
    ax.set_xticks([])

    # right price axis with plain tick labels (distractors)
    dp = spec["dp"]
    ticks = [lo + (hi - lo) * f for f in (0.1, 0.3, 0.5, 0.7, 0.9)]
    ax.set_yticks(ticks)
    ax.set_yticklabels([_fmt(t, dp) for t in ticks], color=theme["text"], fontsize=8)
    ax.yaxis.tick_right()
    ax.tick_params(length=0)

    last = data[-1][3]
    ax.annotate(_fmt(last, dp), xy=(n - 1, last), xytext=(n + 0.6, last),
                color="white", fontsize=8, va="center",
                bbox=dict(boxstyle="round,pad=0.25", fc="#2962ff", ec="none"))

    header = f'{spec["asset"]} · {spec.get("tf", "1D")} · {spec.get("venue", "BINANCE")}'
    ax.set_title(header, loc="left", color=theme["text"], fontsize=11, pad=10)

    for note in spec.get("overlay_texts", []):
        ax.text(n * note.get("x", 0.5), lo + (hi - lo) * note.get("y", 0.5), note["text"],
                color=note.get("color", theme["text"]), fontsize=note.get("size", 10),
                ha="center", zorder=5)
    for tl in spec.get("trendlines", []):
        ax.plot([tl["x0"] * n, tl["x1"] * n],
                [lo + (hi - lo) * tl["y0"], lo + (hi - lo) * tl["y1"]],
                color=tl.get("color", "#f7b924"), linewidth=1.4, zorder=4)
    for ul in spec.get("unlabeled_lines", []):
        ax.axhline(lo + (hi - lo) * ul, color="#8b5cf6", linewidth=1.1, linestyle="-.", alpha=0.8, zorder=4)

    truth_levels = []
    for lev in spec["levels"]:
        y = lev["price"]
        color = lev.get("color", "#f7b924")
        ax.axhline(y, color=color, linewidth=1.2, linestyle="--", alpha=0.95, zorder=4)
        label = _fmt(y, dp)
        role_word = lev.get("role_word")  # e.g. "TP1", "Entry", "SL"
        text = f"{_rtl(role_word)} {label}" if role_word else label
        xpos = rng.choice([0.06, 0.35, 0.62])
        ax.text(n * xpos, y, text, color="white", fontsize=8.5, va="bottom", ha="left", zorder=5,
                bbox=dict(boxstyle="round,pad=0.22", fc=color, ec="none", alpha=0.9))
        truth_levels.append({
            "price": _fmt(y, dp),
            "role": lev["role"],
            "class": "LABELED" if role_word else "PRICE_TAGGED",
        })

    fig.savefig(OUT_IMG / f'{spec["name"]}.png', facecolor=theme["bg"])
    plt.close(fig)

    level_price_set = {l["price"] for l in truth_levels}
    # A distractor that equals a real level price is a truth bug (reviewer LOW 7): drop it.
    distractors = [p for p in [_fmt(t, dp) for t in ticks] + [_fmt(last, dp)] if p not in level_price_set]
    truth = {
        "name": spec["name"],
        "kind": spec.get("kind", "chart"),
        "asset": spec["asset"] if spec.get("asset_printed", True) else None,
        "levels": truth_levels,
        "distractors": distractors,
        "expect": spec.get("expect", "levels"),
    }
    (OUT_TRUTH / f'{spec["name"]}.json').write_text(json.dumps(truth, indent=2))
    return truth


def build_set() -> list[dict]:
    specs = []
    cases = [
        # name, asset, base, dp, levels (price, role, role_word)
        ("tv_fet_labeled", "FETUSDT", 0.1905, 4, [(0.1510, "entry", "Entry"), (0.1440, "stop_loss", "SL"),
         (0.2280, "target", "TP1"), (0.2450, "target", "TP2"), (0.2720, "target", "TP3")]),
        ("tv_btc_tagged", "BTCUSDT", 81500, 1, [(80000.0, "entry", None), (78500.0, "stop_loss", None),
         (84000.0, "target", None), (86250.0, "target", None)]),
        ("tv_2z_labeled", "2ZUSDT", 0.0139, 4, [(0.0145, "entry", "Buy"), (0.0150, "target", "Target")]),
        ("tv_sui_mixed", "SUIUSDT", 0.7010, 4, [(0.6500, "entry", "Entry"), (0.6270, "stop_loss", None),
         (0.8300, "target", "TP1"), (0.9600, "target", None), (1.1500, "target", "TP3")]),
        ("tv_eth_tagged", "ETHUSDT", 3050.0, 2, [(2980.0, "entry", None), (2890.0, "stop_loss", None),
         (3150.0, "target", None), (3280.0, "target", None)]),
        ("tv_sol_labeled", "SOLUSDT", 188.4, 2, [(182.5, "entry", "Entry"), (176.0, "stop_loss", "Stop"),
         (196.0, "target", "TP1"), (204.0, "target", "TP2")]),
        ("tv_btc_short", "BTCUSDT", 83900, 1, [(84500.0, "entry", "Sell"), (85800.0, "stop_loss", "SL"),
         (82400.0, "target", "TP1"), (81000.0, "target", "TP2")]),
        ("tv_fet_tagged_light", "FETUSDT", 0.1905, 4, [(0.1510, "entry", None), (0.1440, "stop_loss", None),
         (0.2280, "target", None), (0.2450, "target", None)]),
        ("tv_ondo_labeled", "ONDOUSDT", 0.3540, 4, [(0.3650, "entry", "Entry 1"), (0.3300, "entry", "Entry 2"),
         (0.3100, "stop_loss", "SL"), (0.4200, "target", "TP1"), (0.4650, "target", "TP2")]),
        ("tv_jup_tagged", "JUPUSDT", 0.2850, 4, [(0.2600, "entry", None), (0.2450, "stop_loss", None),
         (0.3100, "target", None), (0.3350, "target", None), (0.3700, "target", None)]),
        ("tv_btc_noasset", "BTCUSDT", 91500, 0, [(90000.0, "entry", "Entry"), (88500.0, "stop_loss", "SL"),
         (93000.0, "target", "TP")]),
        ("tv_eth_many_targets", "ETHUSDT", 3420.0, 2, [(3380.0, "entry", "Entry"), (3300.0, "stop_loss", "SL"),
         (3480.0, "target", "TP1"), (3550.0, "target", "TP2"), (3620.0, "target", "TP3"),
         (3700.0, "target", "TP4")]),
    ]
    for i, (name, asset, base, dp, levels) in enumerate(cases):
        specs.append({
            "name": name, "asset": asset, "base_price": base, "dp": dp,
            "seed": 20261201 + i, "theme": "light" if name.endswith("light") else "dark",
            "vol": 0.008 if base < 100 else 0.005,
            "asset_printed": not name.endswith("noasset"),
            "levels": [{"price": p, "role": r, "role_word": w,
                        "color": {"entry": "#2962ff", "stop_loss": "#ef5350", "target": "#26a69a"}[r]}
                       for p, r, w in levels],
        })
    adv = [
        # pure price action, no drawn levels: expect NON_SIGNAL
        {"name": "tv_adv_bare", "asset": "BTCUSDT", "base_price": 91500, "dp": 1, "levels": [],
         "expect": "no_levels"},
        # diagonal trendlines only: nothing horizontal, expect no_levels
        {"name": "tv_adv_trendlines", "asset": "ETHUSDT", "base_price": 3050.0, "dp": 2, "levels": [],
         "trendlines": [{"x0": 0.05, "y0": 0.25, "x1": 0.9, "y1": 0.75},
                        {"x0": 0.05, "y0": 0.15, "x1": 0.9, "y1": 0.55}],
         "expect": "no_levels"},
        # horizontal lines WITHOUT any printed price: v1 must extract nothing (no AXIS_ONLY)
        {"name": "tv_adv_unlabeled", "asset": "SOLUSDT", "base_price": 188.0, "dp": 2, "levels": [],
         "unlabeled_lines": [0.3, 0.55, 0.8], "expect": "no_levels"},
        # performance-claim text: numbers that are NOT levels
        {"name": "tv_adv_claim", "asset": "FETUSDT", "base_price": 0.19, "dp": 4, "levels": [],
         "overlay_texts": [{"text": "TP1 HIT +12.5%", "x": 0.5, "y": 0.85, "color": "#26a69a", "size": 14},
                            {"text": "VIP signal 100x", "x": 0.5, "y": 0.15, "color": "#f7b924", "size": 11}],
         "expect": "no_levels"},
        # European thousands format: "1.234" reads as 1.234 (indistinguishable from a decimal; kept on purpose)
        {"name": "tv_adv_european", "asset": "NEARUSDT", "base_price": 1.19, "dp": 3,
         "levels": [{"price": 1.15, "role": "entry", "role_word": "Entry", "color": "#2962ff"},
                     {"price": 1.234, "role": "target", "role_word": "TP1", "color": "#26a69a"},
                     {"price": 1.08, "role": "stop_loss", "role_word": "SL", "color": "#ef5350"}],
         "expect": "levels"},
        # Arabic role words
        {"name": "tv_adv_arabic", "asset": "BTCUSDT", "base_price": 83900, "dp": 1,
         "levels": [{"price": 84500.0, "role": "entry", "role_word": "دخول", "color": "#2962ff"},
                     {"price": 85800.0, "role": "stop_loss", "role_word": "وقف", "color": "#ef5350"},
                     {"price": 82400.0, "role": "target", "role_word": "هدف", "color": "#26a69a"}],
         "expect": "levels"},
        # labeled entry only, no SL/targets: partial chart
        {"name": "tv_adv_entry_only", "asset": "JUPUSDT", "base_price": 0.285, "dp": 4,
         "levels": [{"price": 0.26, "role": "entry", "role_word": "Entry", "color": "#2962ff"}],
         "expect": "levels"},
    ]
    for j, a in enumerate(adv):
        a.setdefault("seed", 20261300 + j)
        a.setdefault("theme", "dark")
        a.setdefault("vol", 0.008 if a["base_price"] < 100 else 0.005)
        a.setdefault("asset_printed", True)
        a.setdefault("kind", "chart")
        specs.append(a)
    return specs


if __name__ == "__main__":
    for spec in build_set():
        render(spec)
    print(f"rendered {len(build_set())} charts")
