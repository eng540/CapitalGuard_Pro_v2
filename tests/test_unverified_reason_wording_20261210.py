"""The refusal for an unverified replay names the real reason (no complete minute candle yet / last minutes unchecked) ."""
from capitalguard.interfaces.telegram import historical_forwarding_handler as h


def test_unverified_reason_names_the_failed_checks_without_guessing():
    text = h._GATE_REASON_AR["REPLAY_EVIDENCE_UNVERIFIED"]
    assert "شموع الدقيقة" in text
    assert "وقت الضغط" in text and "حديثة" not in text
    assert "تعذر التحقق من المحاكاة حتى هذه اللحظة" not in text


def test_gate_logic_code_unchanged():
    from capitalguard.application.services.continuum_handoff_gate import ContinuumHandoffGate
    assert "REPLAY_EVIDENCE_UNVERIFIED" in __import__("inspect").getsource(ContinuumHandoffGate.evaluate)
