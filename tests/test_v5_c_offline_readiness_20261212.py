from pathlib import Path
import json
import subprocess
import sys

import pytest

from scripts.v5_c_offline_readiness import ATTESTATIONS, NOTICES, WORK, inspect_fixture


@pytest.fixture
def record():
    return {'scope': 'SYNTHETIC_ONLY', 'expected_head': 'a' * 40, 'generation': 3,
            'writers': [{'head': 'a' * 40, 'generation': 3, 'compatible': True}],
            'in_flight': dict.fromkeys(WORK, 0), **dict.fromkeys(ATTESTATIONS, True),
            'notification_mode': 'HELD', 'intent_cannot_enter_outbox': True}


def test_held_route_and_compatible_workers_pass_offline_checks_only(record):
    assert inspect_fixture(record) == {'status': 'FIXTURE_CHECKS_PASS', 'scope': 'OFFLINE_ONLY', 'reasons': []}


@pytest.mark.parametrize('key,value,reason', [
    ('scope', 'PRODUCTION', 'SYNTHETIC_SCOPE_REQUIRED'),
    ('writer_inventory_complete', None, 'UNVERIFIED:writer_inventory_complete'),
    ('old_restart_blocked', False, 'UNVERIFIED:old_restart_blocked'),
    ('writers', [], 'WRITERS_UNOBSERVED'),
    ('writers', [{'head':'b'*40,'compatible':True,'generation':3}], 'WRITER_NOT_EXACT_OR_COMPATIBLE'),
    ('writers', [{'head':'a'*40,'compatible':True,'generation':2}], 'WRITER_NOT_EXACT_OR_COMPATIBLE'),
    ('intent_cannot_enter_outbox', False, 'UNROUTED_INTENT_NOT_PROVEN_HELD'),
    ('notification_mode', 'ROUTING', 'NOTICE_RECEIPTS_UNRESOLVED'),
])
def test_unproven_cutover_or_notification_is_held(record, key, value, reason):
    record[key] = value
    result = inspect_fixture(record)
    assert result['scope'] == 'OFFLINE_ONLY' and result['status'] == 'HOLD' and reason in result['reasons']


@pytest.mark.parametrize('category', WORK)
def test_every_inflight_class_must_be_proven_clear(record, category):
    record['in_flight'][category] = 1
    assert f'IN_FLIGHT_NOT_PROVEN_CLEAR:{category}' in inspect_fixture(record)['reasons']
    record['in_flight'][category] = False
    assert inspect_fixture(record)['status'] == 'HOLD'
    del record['in_flight'][category]
    assert 'IN_FLIGHT_INVENTORY_INCOMPLETE' in inspect_fixture(record)['reasons']


def test_routing_requires_independent_per_destination_and_receipt_controls(record):
    record.update(notification_mode='ROUTING', unresolved_receipts=0, **dict.fromkeys(NOTICES, True))
    assert inspect_fixture(record)['status'] == 'FIXTURE_CHECKS_PASS'
    record['unresolved_receipts'] = 1
    record['ambiguous_receipt_stays_held'] = False
    assert set(inspect_fixture(record)['reasons']) == {'UNVERIFIED:ambiguous_receipt_stays_held', 'NOTICE_RECEIPTS_UNRESOLVED'}


def test_cli_invalid_input_is_held_and_nonzero(tmp_path):
    bad = tmp_path / 'fixture.json'
    bad.write_text('{')
    script = Path(__file__).parents[1] / 'scripts' / 'v5_c_offline_readiness.py'
    result = subprocess.run([sys.executable, str(script), str(bad)], check=False, capture_output=True, text=True)
    assert result.returncode == 2
    assert json.loads(result.stdout) == {'status':'HOLD','scope':'OFFLINE_ONLY','reasons':['FIXTURE_UNREADABLE']}
