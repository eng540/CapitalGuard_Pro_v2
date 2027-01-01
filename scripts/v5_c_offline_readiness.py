"""Review a synthetic v5 C compatibility/notification observation set only.

No collector, credentials, network, DB, launch action or authorization.
Success means only that the synthetic record meets this checklist.
"""
import argparse
import json
import re
from pathlib import Path


WORK = ('lifecycle', 'market_actions', 'activation_retries', 'follower_sync', 'reminders', 'outbox_claims')
ATTESTATIONS = ('writer_inventory_complete', 'legacy_ingress_closed', 'old_restart_blocked',
                'same_lock_admission_verified', 'hold_only_rollback_verified')
NOTICES = ('authorized_route', 'single_route_per_destination', 'ambiguous_receipt_stays_held')


def inspect_fixture(record):
    reasons = []
    if not isinstance(record, dict) or record.get('scope') != 'SYNTHETIC_ONLY':
        return {'status': 'HOLD', 'scope': 'OFFLINE_ONLY', 'reasons': ['SYNTHETIC_SCOPE_REQUIRED']}
    try:
        head = record['expected_head']
        generation = record['generation']
        if not isinstance(head, str) or re.fullmatch(r'[0-9a-f]{40}', head) is None:
            reasons.append('INVALID_EXPECTED_HEAD')
        if type(generation) is not int or generation <= 0:
            reasons.append('INVALID_GENERATION')
        writers = record['writers']
        if not isinstance(writers, list) or not writers:
            reasons.append('WRITERS_UNOBSERVED')
        elif any(not isinstance(w, dict) or w.get('head') != head
                 or type(w.get('generation')) is not int or w['generation'] != generation
                 or w.get('compatible') is not True for w in writers):
            reasons.append('WRITER_NOT_EXACT_OR_COMPATIBLE')
        for flag in ATTESTATIONS:
            if record.get(flag) is not True:
                reasons.append(f'UNVERIFIED:{flag}')
        work = record['in_flight']
        if not isinstance(work, dict) or set(work) != set(WORK):
            reasons.append('IN_FLIGHT_INVENTORY_INCOMPLETE')
        else:
            for category in WORK:
                if type(work[category]) is not int or work[category] != 0:
                    reasons.append(f'IN_FLIGHT_NOT_PROVEN_CLEAR:{category}')
        mode = record['notification_mode']
        if mode not in ('HELD', 'ROUTING'):
            reasons.append('NOTICE_MODE_UNVERIFIED')
        elif mode == 'HELD':
            if record.get('intent_cannot_enter_outbox') is not True:
                reasons.append('UNROUTED_INTENT_NOT_PROVEN_HELD')
        else:
            for flag in NOTICES:
                if record.get(flag) is not True:
                    reasons.append(f'UNVERIFIED:{flag}')
            if type(record.get('unresolved_receipts')) is not int or record['unresolved_receipts'] != 0:
                reasons.append('NOTICE_RECEIPTS_UNRESOLVED')
    except KeyError as exc:
        reasons.append(f'MISSING:{exc.args[0]}')
    return {'status': 'HOLD' if reasons else 'FIXTURE_CHECKS_PASS', 'scope': 'OFFLINE_ONLY', 'reasons': reasons}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixture', type=Path)
    args = parser.parse_args()
    try:
        with args.fixture.open('r', encoding='utf-8') as stream:
            record = json.load(stream)
        result = inspect_fixture(record)
    except (OSError, ValueError, RecursionError):
        result = {'status': 'HOLD', 'scope': 'OFFLINE_ONLY', 'reasons': ['FIXTURE_UNREADABLE']}
    print(json.dumps(result, sort_keys=True))
    return 0 if result['status'] == 'FIXTURE_CHECKS_PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())
