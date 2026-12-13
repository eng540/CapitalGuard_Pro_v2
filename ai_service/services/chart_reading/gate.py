"""Classification gate: labeled-signal image vs chart-analysis image vs neither.

Pure response handling for the gate's vision reply. The reply contract is a
single JSON object {"kind": "labeled_signal" | "chart_analysis" | "neither"}.
Anything else is malformed: treated as NEITHER with a reason, never guessed.
"""
from __future__ import annotations

from typing import Any, Dict

from .models import GateKind, GateVerdict

_ALLOWED = {k.value for k in GateKind}


def classify_reply(reply: Any) -> GateVerdict:
    """Validate one gate reply and return the verdict.

    The model's verdict is content, not authority: a malformed reply is not a
    chart and is not a signal.
    """
    if not isinstance(reply, dict):
        return GateVerdict(GateKind.NEITHER, "malformed_reply")
    kind = reply.get("kind")
    if kind not in _ALLOWED:
        return GateVerdict(GateKind.NEITHER, "malformed_reply")
    return GateVerdict(GateKind(kind), "model_verdict")
