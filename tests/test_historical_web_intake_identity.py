from copy import deepcopy

import pytest

from capitalguard.application.services.historical_web_intake_identity import historical_web_intake_identity
from capitalguard.interfaces.api.routers.webapp import HistoricalWebIntakeCommand

KEY = 'fixture-request-20261214'
BODY = {'actor_telegram_id': 8020101, 'input_mode': 'UPLOAD', 'source_kind': 'TELEGRAM_EXPORT',
        'items': [{'item_key': '1', 'raw_text': 'one', 'source_chat_id': -100123, 'source_message_id': 1,
                   'source_message_timestamp': '2025-01-01T00:00:00Z', 'media': {'b': 2, 'a': 1}},
                  {'item_key': '2', 'raw_text': 'two', 'related_item_key': '1'}]}


def _identity(body=None, actor=41, key=KEY):
    payload = HistoricalWebIntakeCommand.model_validate(BODY if body is None else body).model_dump(
        mode='json', exclude={'actor_telegram_id', 'idempotency_key'},
    )
    return historical_web_intake_identity(authenticated_actor_id=actor, idempotency_key=key, validated_payload=payload)


def test_identical_operation_retries_resolve_same_identity_but_new_intent_gets_own_key():
    original = _identity()
    alternate = deepcopy(BODY)
    alternate['items'][0]['media'] = {'a': 1, 'b': 2}
    assert _identity(alternate) == original
    assert _identity(actor=42).storage_key != original.storage_key
    assert _identity(actor=42).payload_fingerprint != original.payload_fingerprint
    assert _identity(key='other-fixture-request-20261214').storage_key != original.storage_key
    assert _identity(key='other-fixture-request-20261214').payload_fingerprint == original.payload_fingerprint
    assert KEY not in original.storage_key and 'one' not in original.payload_fingerprint


@pytest.mark.parametrize('edit', [
    lambda b: b.update(is_partial=True),
    lambda b: b.update(batch_label='label'),
    lambda b: b.update(input_mode='PASTE'),
    lambda b: b.update(source_kind='MANUAL_ADMIN_IMPORT'),
    lambda b: b['items'].reverse(),
    lambda b: b['items'][0].update(raw_text='changed'),
    lambda b: b['items'][0].update(source_message_id=11),
    lambda b: b['items'][0].update(source_message_timestamp='2025-01-02T00:00:00Z'),
    lambda b: b['items'][0]['media'].update(a=3),
    lambda b: b['items'][1].update(related_item_key='x'),
])
def test_same_key_cannot_hide_changed_exact_request(edit):
    body = deepcopy(BODY)
    edit(body)
    assert _identity(body).storage_key == _identity().storage_key
    assert _identity(body).payload_fingerprint != _identity().payload_fingerprint


@pytest.mark.parametrize('actor,key,payload', [(True, KEY, {}), (0, KEY, {}), (41, 'short', {}),
                                               (41, ' spaces-are-invalid', {}),
                                               (41, KEY, {'actor_telegram_id': 9}),
                                               (41, KEY, {'media': {'metric': float('nan')}})])
def test_unusable_envelope_fails_closed(actor, key, payload):
    with pytest.raises(ValueError):
        historical_web_intake_identity(authenticated_actor_id=actor, idempotency_key=key, validated_payload=payload)
