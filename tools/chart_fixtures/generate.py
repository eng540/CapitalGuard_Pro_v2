"""Generate deterministic synthetic chart fixtures with exact ground truth.

Each fixture writes a PNG (for later live-vision verification) and a ground
truth JSON (consumed by the offline tests as mocked vision replies plus
assertion targets). Geometry is exact: tick pixel positions come from the
matplotlib display transform, drawn level prices are the prices we drew at.
"""
from __future__ import annotations

import json
import math
import random
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

OUT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "chart_reading"
FIGSIZE = (8, 5)
DPI = 100


def _walk(n: int, start: float, vol: float, seed: int) -> list[float]:
    rng = random.Random(seed)
    price = start
    out = []
    for _ in range(n):
        price *= 1 + rng.uniform(-vol, vol)
        out.append(price)
    return out


def _draw_chart(path: Path, title: str, prices: list[float], yscale: str,
                ticks: list[float], zones: list[float], watermark: str | None,
                crop_ticks: int | None) -> dict:
    fig, ax = plt.subplots(figsize=FIGSIZE, dpi=DPI)
    xs = list(range(len(prices)))
    ax.plot(xs, prices, color="#222222", linewidth=1)
    for z in zones:
        ax.axhline(z, color="#cc3333", linewidth=1, linestyle="--")
    ax.set_yscale(yscale)
    ax.set_yticks(ticks)
    ax.set_yticklabels([f"{t:,.2f}" for t in ticks])
    ax.set_title(title, loc="left", fontsize=11)
    ax.grid(alpha=0.2)
    if watermark:
        ax.text(0.5, 0.5, watermark, transform=ax.transAxes, fontsize=28,
                alpha=0.15, ha="center", va="center", rotation=20)
    fig.tight_layout()
    fig.canvas.draw()

    # Convert matplotlib display coords (bottom-up) to image coords (top-down),
    # matching the pixel_y convention the calibration code validates against.
    height_px = fig.get_size_inches()[1] * fig.dpi
    transform = ax.transData.transform
    tick_px = [height_px - transform((0, t))[1] for t in ticks]
    zone_px = [height_px - transform((0, z))[1] for z in zones]
    fig.savefig(path)
    plt.close(fig)

    visible = list(zip(tick_px, ticks))
    if crop_ticks is not None:
        visible = visible[:crop_ticks]
    return {
        "title_bar": title,
        "watermarks": [watermark] if watermark else [],
        "yscale": yscale,
        "ticks": [{"pixel_y": round(py, 2), "price": f"{t:.8f}".rstrip("0").rstrip(".")}
                  for py, t in visible],
        "zones": [{"pixel_y": round(py, 2), "price": f"{z:.8f}".rstrip("0").rstrip(".")}
                  for py, z in zip(zone_px, zones)],
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    fixtures = {}

    prices = _walk(120, 60000.0, 0.004, seed=7)
    fixtures["btc_linear_4h"] = {
        "expect": "ok",
        "asset": "BTCUSDT", "timeframe": "4h",
        **_draw_chart(OUT / "btc_linear_4h.png", "BTCUSDT · 4h · Binance Futures",
                      prices, "linear",
                      [59000.0, 59500.0, 60000.0, 60500.0, 61000.0],
                      [60070.0, 59870.0, 60520.0], None, None),
    }

    prices = _walk(180, 3000.0, 0.02, seed=11)
    fixtures["eth_log_1d"] = {
        "expect": "ok",
        "asset": "ETHUSDT", "timeframe": "1d",
        **_draw_chart(OUT / "eth_log_1d.png", "ETHUSDT · 1D · Binance Futures",
                      prices, "log",
                      [2500.0, 2800.0, 3200.0, 3600.0],
                      [3100.0, 2950.0], None, None),
    }

    fixtures["cropped_axis"] = {
        "expect": "rejected", "rejected_prefix": "calibration_too_few_ticks",
        "asset": "BTCUSDT", "timeframe": "4h",
        **_draw_chart(OUT / "cropped_axis.png", "BTCUSDT · 4h · Binance Futures",
                      _walk(60, 60000.0, 0.004, seed=13), "linear",
                      [59000.0, 60000.0, 61000.0], [60070.0], None, 2),
    }

    fixtures["watermark_conflict"] = {
        "expect": "rejected", "rejected_prefix": "conflicting_watermark",
        "asset": None, "timeframe": None,
        **_draw_chart(OUT / "watermark_conflict.png", "BTCUSDT · 4h · Binance Futures",
                      _walk(60, 60000.0, 0.004, seed=17), "linear",
                      [59000.0, 60000.0, 61000.0], [60070.0], "ETHUSDT", None),
    }

    # Collage: two axes in one figure; gate must classify it out (mocked reply),
    # truth records the expectation only.
    fig, axes = plt.subplots(1, 2, figsize=FIGSIZE, dpi=DPI)
    for ax, seed in zip(axes, (19, 23)):
        ax.plot(_walk(60, 60000.0, 0.004, seed=seed), linewidth=1)
        ax.set_title("BTCUSDT · 4h", fontsize=9)
    fig.tight_layout()
    fig.savefig(OUT / "collage_two_charts.png")
    plt.close(fig)
    fixtures["collage_two_charts"] = {
        "expect": "rejected", "rejected_prefix": "gate_",
        "title_bar": None, "watermarks": [], "yscale": "linear",
        "ticks": [], "zones": [],
    }

    truth_path = OUT / "ground_truth.json"
    truth_path.write_text(json.dumps(fixtures, indent=2), encoding="utf-8")
    print(f"wrote {len(fixtures)} fixtures -> {OUT}")


if __name__ == "__main__":
    main()
