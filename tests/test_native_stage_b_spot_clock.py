from dataclasses import replace

import pytest

from capitalguard.application.services.native_stage_b_spot import OfflineSpotEvidenceReader
from capitalguard.application.services.native_stage_b_spot_clock import SpotServerTimeSample, bound_spot_acceptance_clock
from capitalguard.boot import build_services

T = 1797182130123000
BEFORE = SpotServerTimeSample(T-350, T-250, 100, T-290)
AFTER = SpotServerTimeSample(T+250, T+350, 100, T+300)
ARGS = dict(item_id=4, revision='r1', generation=1, acceptance_us=T,
            before=BEFORE, after=AFTER, verified_trade_clock_error_us=30)


def test_clock_uses_whole_independent_bracket_with_server_execution_uncertainty():
    bound = bound_spot_acceptance_clock(**ARGS)
    assert (bound.earliest_us, bound.latest_us) == (T-320, T+330)
    assert (bound.item_id, bound.revision, bound.generation) == (4, 'r1', 1)


@pytest.mark.parametrize('patch', [
    dict(verified_trade_clock_error_us=None), dict(verified_trade_clock_error_us=-1),
    dict(before=replace(BEFORE, received_utc_us=T+1)), dict(after=replace(AFTER, sent_utc_us=T-1)),
    dict(before=replace(BEFORE, elapsed_monotonic_us=1000)), dict(after=replace(AFTER, server_us=T//1000)),
    dict(after=replace(AFTER, server_us=BEFORE.server_us)), dict(acceptance_us=T+400),
    dict(revision='  '), dict(generation=True),
])
def test_clock_holds_when_bound_missing_or_ambiguous(patch):
    assert bound_spot_acceptance_clock(**{**ARGS, **patch}) is None


def test_boot_default_off_and_explicit_offline_reader_has_only_original_writer():
    default = build_services()
    assert default['alert_service'].native_stage_b_evidence_owner is None
    assert default['creation_service'].native_stage_b_acceptance_enabled is False
    reader = OfflineSpotEvidenceReader(load_anchor=lambda _: None, load_batch=lambda *_: None)
    isolated = build_services(offline_spot_evidence=reader)
    assert isolated['alert_service'].native_stage_b_evidence_owner is reader
    assert isolated['alert_service'].lifecycle_service is isolated['lifecycle_service']
    assert isolated['creation_service'].native_stage_b_acceptance_enabled is False
