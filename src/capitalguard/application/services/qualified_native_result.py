"""Candidate handoff from trusted evidence claims to the isolated native writer.

Neither this module nor its types attest venue observations. A future caller
must independently establish the accepted policy and verified claim.
"""
from dataclasses import dataclass
import re

from capitalguard.application.services.native_result_writer import AcceptedNativeContract, stage_final, stage_partial
from capitalguard.domain.native_result_evidence import EvidenceClaim, qualify
from capitalguard.domain.native_result_intake import ExitIntent, IntakeResult, Status


@dataclass(frozen=True)
class AcceptedEvidenceScope:
    contract: AcceptedNativeContract
    revision: str
    series: tuple[str, str, str, str, int]
    original_cut: int
    accepted_terms: str | None = None


@dataclass(frozen=True)
class QualifiedEffectClaim:
    evidence: EvidenceClaim
    intent: ExitIntent
    evaluated_terms: str | None = None


def stage_qualified_exit(session, *, scope, intent, claim=None, closed_at=None, record_notice_intent=False):
    if (type(scope) is not AcceptedEvidenceScope or type(scope.contract) is not AcceptedNativeContract
            or not isinstance(scope.revision, str) or not scope.revision.strip()
            or type(scope.original_cut) is not int or scope.original_cut < 0):
        return IntakeResult(Status.REJECTED, 'INVALID_EVIDENCE_SCOPE')
    if claim is not None and (type(claim) is not QualifiedEffectClaim or claim.intent != intent or claim.evidence is None):
        return IntakeResult(Status.REJECTED, 'EVIDENCE_EFFECT_MISMATCH')
    evidence = qualify(identity=scope.contract.identity, revision=scope.revision, series=scope.series,
                       original_cut=scope.original_cut, claim=claim.evidence if claim is not None else None)
    if evidence is None:
        return IntakeResult(Status.REJECTED, 'CONFLICTING_EVIDENCE_SCOPE')
    if not isinstance(scope.accepted_terms, str) or re.fullmatch(r'[0-9a-f]{64}', scope.accepted_terms) is None:
        return IntakeResult(Status.PENDING, 'ACCEPTED_EVALUATION_TERMS_MISSING')
    if claim is not None and claim.evaluated_terms != scope.accepted_terms:
        return IntakeResult(Status.PENDING, 'EVIDENCE_EVALUATION_TERMS_MISMATCH')
    if closed_at is None:
        if record_notice_intent is not False:
            return IntakeResult(Status.REJECTED, 'INVALID_NOTICE_POLICY')
        return stage_partial(session, contract=scope.contract, intent=intent, evidence=evidence,
                             accepted_terms=scope.accepted_terms)
    return stage_final(session, contract=scope.contract, intent=intent, evidence=evidence,
                       closed_at=closed_at, record_notice_intent=record_notice_intent, accepted_terms=scope.accepted_terms)


def stage_from_current_market_queue(session, *, scope, intent, observation, closed_at=None,
                                    record_notice_intent=False):
    """Current queue envelopes are observations, never native eligibility claims.

    Intentionally do not derive a claim from price points, windows, sequence
    IDs or extra keys in this envelope. A future verified producer belongs on
    a separate entry point, not a heuristic inside this compatibility path.
    """
    if not isinstance(observation, dict):
        return IntakeResult(Status.REJECTED, 'INVALID_MARKET_ENVELOPE')
    return stage_qualified_exit(session, scope=scope, intent=intent, closed_at=closed_at,
                               record_notice_intent=record_notice_intent)
