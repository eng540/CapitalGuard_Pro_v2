"""Verify the dedicated historical study proposal against source-labelled terms.

The model supplies a candidate only. A failed proof never enters replay.
"""
from __future__ import annotations

import re

from .historical_target_observations import TargetTerm, _positive

_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_ENTRY = re.compile(rf"(?im)^\s*(?:entry|الدخول|دخول)\s*[:：]\s*({_NUMBER})\s*$")
_TARGET = re.compile(rf"(?im)^\s*(?:tp\s*[0-9]*|target\s*[0-9]*|(?:ال)?هدف\s*[0-9]*)\s*[:：]\s*({_NUMBER})\s*$")
# A percent distance is proven only when the wording states what it measures:
# an explicit price move, or a signed/labelled profit percent. A bare
# "TP1: 10%" is ambiguous (move, profit or share) and never proven here.
_DISTANCE = re.compile(rf"(?im)^\s*(?:(?:target\s+price\s+(?:move|change)|حركة\s+سعر\s+الهدف)\s*[:：]?\s*\+?({_NUMBER})\s*[%٪]|(?:tp\s*[0-9]*|target\s*[0-9]*|(?:ال)?هدف\s*[0-9]*)\s*[:：]?\s*\+({_NUMBER})\s*[%٪]\s*(?:profit|ربح)|(?:tp\s*[0-9]*|target\s*[0-9]*|(?:ال)?هدف\s*[0-9]*)\s*[:：]\s*({_NUMBER})\s*[%٪]\s+(?:profit|ربح))\s*$")
_PLAIN_STOP = re.compile(rf"(?im)^\s*(?:sl|stop(?:\s*loss)?|(?:ال)?وقف(?:\s+الخسارة)?|ستوب)\s*[:：]\s*({_NUMBER})\s*$")
_STOP = re.compile(r"(?i)(?<!\w)(?:sl|stop(?:\s*loss)?|(?:ال)?وقف(?:\s+الخسارة)?|ستوب)(?!\w)")
_DIRECTION = re.compile(r"(?i)(?<!\w)(LONG|SHORT|شراء|بيع)(?!\w)")
_MARKET = re.compile(r"(?i)(?<!\w)(SPOT|FUTURES|سبوت|فيوتشر)(?!\w)")
_ASSET = re.compile(r"(?im)(?:^\s*(?:asset|symbol|الرمز)\s*[:：]\s*|(?<!\w)[#$])([A-Z0-9]{2,20})(?!\w)")
_SIDE_MAP = {"LONG": "LONG", "SHORT": "SHORT", "شراء": "LONG", "بيع": "SHORT"}
_MARKET_MAP = {"SPOT": "SPOT", "FUTURES": "FUTURES", "سبوت": "SPOT", "فيوتشر": "FUTURES"}


def validate_target_study_candidate(raw_text: str, candidate: object) -> dict | None:
    """Accept only the same terms in a single explicit plan with a genuinely absent stop."""
    if not isinstance(candidate, dict) or not isinstance(raw_text, str):
        return None
    candidate = {k: v for k, v in candidate.items() if k != "stop_loss" or v is not None}
    required = {"asset", "side", "market", "entry", "stop_state", "targets"}
    mode = candidate.get("stop_state")
    if mode not in ("ABSENT", "STATED") or set(candidate) != (required | ({"stop_loss"} if mode == "STATED" else set())):
        return None
    stop = None
    if mode == "ABSENT":
        # A negated stop is accepted only if the complete line explicitly says no stop.
        check = re.sub(r"(?im)^\s*(?:no\s+stop(?:\s+loss)?|بلا\s+وقف(?:\s+خسارة)?)\s*$", "", raw_text)
        if _STOP.search(check):
            return None
    else:
        levels = _PLAIN_STOP.findall(raw_text)
        stop = _positive(candidate.get("stop_loss"))
        if (len(levels) != 1 or stop is None or stop != _positive(levels[0])
                or _STOP.search(_PLAIN_STOP.sub("", raw_text))):
            return None
    assets = {value.upper() for value in _ASSET.findall(raw_text)}
    sides = {_SIDE_MAP[x.upper()] for x in _DIRECTION.findall(raw_text)}
    markets = {_MARKET_MAP[x.upper()] for x in _MARKET.findall(raw_text)}
    entries = _ENTRY.findall(raw_text)
    asset, side, market = (candidate[key] for key in ("asset", "side", "market"))
    if not all(isinstance(value, str) for value in (asset, side, market)):
        return None
    if assets != {asset} or sides != {side} or markets != {market} or market not in {"SPOT", "FUTURES"}:
        return None
    # Require an explicitly quoted venue symbol. Do not append a guessed quote currency.
    if not re.fullmatch(r"[A-Z0-9]{2,15}(?:USDT|USDC)", asset):
        return None
    entry = _positive(candidate["entry"])
    if len(entries) != 1 or entry is None or entry != _positive(entries[0]):
        return None
    wanted = []
    for pattern, unit in ((_TARGET, "PRICE"), (_DISTANCE, "PRICE_MOVE_PCT")):
        wanted.extend((match.start(), unit, _positive(next(g for g in match.groups() if g))) for match in pattern.finditer(raw_text))
    wanted.sort()
    targets = candidate.get("targets")
    if not isinstance(targets, list) or not wanted or len(targets) != len(wanted) or len(wanted) > 16:
        return None
    verified = []
    for (_, unit, value), proposal in zip(wanted, targets):
        if not isinstance(proposal, dict) or set(proposal) != {"unit", "value"} or value is None:
            return None
        if proposal["unit"] != unit or _positive(proposal["value"]) != value:
            return None
        verified.append({"unit": unit, "value": format(value, "f")})
    # If any other actionable numeric clause is present, do not silently drop or flatten it.
    covered = _ENTRY.sub("", raw_text)
    covered = _TARGET.sub("", covered)
    covered = _DISTANCE.sub("", covered)
    covered = _ASSET.sub("", covered)
    if stop is not None:
        covered = _PLAIN_STOP.sub("", covered)
        if len(verified) != 1 or verified[0]["unit"] != "PRICE_MOVE_PCT" or (stop >= entry if side == "LONG" else stop <= entry):
            return None
    if re.search(r"\d", covered) or re.search(r"(?i)\bladder\b|\bzone\b|نطاق|منطقة", raw_text):
        return None
    return {"asset": asset, "side": side, "market": market, "entry": format(entry, "f"),
            "stop_state": mode, "targets": verified, **({"stop_loss": format(stop, "f")} if stop is not None else {})}


def target_terms(candidate: dict) -> list[TargetTerm]:
    return [TargetTerm(term["unit"], _positive(term["value"])) for term in candidate["targets"]]
