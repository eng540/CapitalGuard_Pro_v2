"""Card text and gate for the lab-only chart-levels review (design v6 part 3b).

Exact wording is fixed here and snapshot-tested. The card never says "verified"; the header always keeps
"غير مؤكدة". Source is always the image; nothing is simulated, staged or executed."""
from __future__ import annotations

import os
import re
from typing import Any

ROLE_AR = {"entry": "دخول", "stop_loss": "وقف", "target": "هدف", "unknown": "بدون وصف"}
CLEAN_LINE = "لا تعارض ظاهر مع السعر وقت المنشور"
# Reviewer LOW 5: "numbers seen on a chart", never trade levels.
HEADER = "📊 أرقام شوهدت على صورة شارت (غير مؤكدة)"
FOOTER = "المصدر: صورة. للمراجعة فقط: لم تُحفظ كتوصية ولم تُحاكَ ولم تُنفّذ."


def chart_levels_chat_ids() -> frozenset[int]:
    """CHART_LEVELS_REVIEW_CHAT_IDS: comma separated chat ids. Empty/unset (prod default) = nobody."""
    raw = os.getenv("CHART_LEVELS_REVIEW_CHAT_IDS", "")
    out = set()
    for part in re.split(r"[,\s]+", raw.strip()):
        if re.fullmatch(r"-?\d{1,20}", part):
            out.add(int(part))
    return frozenset(out)


def chart_levels_allowed_for(chat_id: Any) -> bool:
    try:
        return int(chat_id) in chart_levels_chat_ids()
    except (TypeError, ValueError):
        return False


def _independence_line(chart_levels: dict) -> str:
    # Follows the REAL flag (reviewer item 1): never claim independence when both reads used one route.
    if chart_levels.get("independent_routes") is True:
        return "قراءتان مستقلتان متفقتان: نعم"
    return "قراءتان من نفس المسار"


def _reason_line(plaus: dict) -> str:
    status = plaus.get("status")
    market = plaus.get("market") or "Futures"
    if status == "FLAGGED":
        parts = []
        if plaus.get("out_of_band"):
            parts.append("أسعار خارج [0.5×، 2.0×] من السعر المرجعي: " + "، ".join(map(str, plaus["out_of_band"])))
        if plaus.get("geometry") == "broken":
            parts.append("ترتيب الدخول/الوقف/الأهداف غير متسق")
        return "⚠️ تعارض ظاهر: " + " | ".join(parts) + f" (مرجع {market}: {plaus.get('reference_price') or '-'})"
    if status == "OK":
        return f"{CLEAN_LINE} (مرجع {market}: {plaus.get('reference_price')})"
    if status == "NO_ASSET":
        return "تعذّر التحقق: الأصل غير مقروء أو غير قابل للتحويل"
    if plaus.get("reason") == "no_timestamp":
        return "تعذّر التحقق: لا طابع زمني للمنشور"
    return "تعذّر التحقق: لا سعر مرجعي وقت المنشور"


def build_chart_levels_card(chart_levels: dict, plaus: dict) -> str:
    levels = chart_levels.get("levels") or []
    lines = [HEADER, f"الأصل: {chart_levels.get('asset') or '-'}"]
    for lvl in levels:
        role = ROLE_AR.get(str(lvl.get("role")), "بدون وصف")
        cls = "موصوف" if lvl.get("level_class") == "LABELED" else "سعر فقط"
        lines.append(f"• {lvl.get('price')} ({role}، {cls})")
    lines.append(_independence_line(chart_levels))
    lines.append(_reason_line(plaus or {}))
    lines.append(FOOTER)
    return "\n".join(lines)


def build_record_blobs(chart_levels: dict, plaus: dict) -> tuple[dict, dict]:
    """Storage isolation: levels only as text inside one blob. No entry/stop/target keys anywhere."""
    levels = [
        {"price": str(l.get("price")), "role_text": str(l.get("role")), "level_class": str(l.get("level_class"))}
        for l in (chart_levels.get("levels") or [])
        if isinstance(l, dict)
    ]
    levels_blob = {
        "asset_text": chart_levels.get("asset"),
        "levels": levels,
        "independent_routes": bool(chart_levels.get("independent_routes")),
        "source": "image",
    }
    plaus_blob = {k: (v if not isinstance(v, (list, dict)) else [str(x) for x in v]) for k, v in (plaus or {}).items()}
    return levels_blob, plaus_blob
