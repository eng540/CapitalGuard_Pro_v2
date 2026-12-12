"""Checks trusted, normalized claims before use in a native result. No source attestation here."""
from dataclasses import dataclass

from capitalguard.domain.native_result_intake import Evidence, RecommendationIdentity


@dataclass(frozen=True)
class EvidenceClaim:
    identity: RecommendationIdentity
    revision: str
    series: tuple[str, str, str, str, int]
    original_cut: int
    covered_after: int
    covered_through: int
    effect_sequence: int
    observed_ambiguity: bool = False


def qualify(*, identity, revision, series, original_cut, claim):
    """Return None for invalid/conflicting input; missing coverage remains pending."""
    if claim is None:
        return Evidence.INSUFFICIENT
    if (type(claim) is not EvidenceClaim or (claim.identity, claim.revision, claim.series, claim.original_cut)
            != (identity, revision, series, original_cut)):
        return None
    if (any(type(v) is not int or v < 0 for v in (claim.original_cut, claim.covered_after,
                                                claim.covered_through, claim.effect_sequence))
            or claim.covered_after < claim.original_cut or claim.covered_through < claim.covered_after
            or claim.effect_sequence <= claim.original_cut or type(claim.observed_ambiguity) is not bool):
        return None
    if claim.covered_after != claim.original_cut or claim.effect_sequence > claim.covered_through:
        return Evidence.INSUFFICIENT
    return Evidence.AMBIGUOUS if claim.observed_ambiguity else Evidence.PROVEN
