"""Offline fingerprint of a complete, explicitly scoped public evidence export.

No network, DB, key, signing, anchoring, or publication side effects.
"""
import argparse
import hashlib
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
CODE = re.compile(r'[A-Z0-9-]{1,40}', re.ASCII)
CONTRACT = 'public_evidence_file_v1'


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _invalid_number(_):
    raise ValueError('JSON floats and non-finite values are forbidden: encode decimal rates as strings')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_pairs,
                      parse_float=_invalid_number, parse_constant=_invalid_number)


def _check_interoperable(value):
    if type(value) is str:
        value.encode('utf-8', errors='strict')  # reject lone surrogate encodings
    elif type(value) is int:
        if abs(value) > 2**53 - 1:
            raise ValueError('integer outside interoperable JSON range')
    elif isinstance(value, list):
        for item in value:
            _check_interoperable(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not key.isascii():
                raise ValueError('object keys must be ASCII')
            _check_interoperable(item)
    elif value is not None and type(value) is not bool:
        raise ValueError('unsupported value; decimal rates must be strings')


def canonical(value):
    _check_interoperable(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')


def _instant(value):
    if not isinstance(value, str):
        raise ValueError('missing UTC timestamp')
    result = datetime.fromisoformat(value)
    if result.utcoffset() != timedelta(0):
        raise ValueError('timestamp is not UTC')
    return result


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError('invalid count')
    return value


def _code(value):
    if not isinstance(value, str) or not CODE.fullmatch(value):
        raise ValueError('invalid approved subject code')
    return value


def build_manifest(*, day, captured_at, approved_scopes, reports):
    """Every expected per-channel report is required, including empty approved reports."""
    start = datetime.combine(date.fromisoformat(day), time.min, UTC)
    if start.date().isoformat() != day:
        raise ValueError('day must be YYYY-MM-DD')
    end = start + timedelta(days=1)
    capture = _instant(captured_at)
    if capture < end:
        raise ValueError('day must have ended by capture time')
    expected = [(_code(pair[0]), _code(pair[1])) for pair in approved_scopes
                if isinstance(pair, list) and len(pair) == 2]
    if not expected or len(expected) != len(approved_scopes) or len(set(expected)) != len(expected):
        raise ValueError('exact nonempty channel scope inventory required')
    files = {}
    for report in reports:
        if report.get('contract') != CONTRACT or report.get('method') != 'summary_c_v1':
            raise ValueError('unsupported public evidence contract')
        scope = report['scope']
        label = _code(scope['analyst_code']), _code(scope['channel_code'])
        if (label not in expected or label in files or scope['kind'] != 'channel'
                or scope['approved_channel_codes'] != [label[1]]
                or report['analyst']['code'] != label[0]
                or scope.get('population') != 'EXACT_SENT_CREATE_IN_APPROVED_CHANNELS'
                or scope.get('window_basis') != 'RECORD_CREATED_AT_UTC'):
            raise ValueError('unexpected, duplicate or mismatched channel scope')
        if (_instant(scope['created_from_inclusive']) != start or _instant(scope['created_before_exclusive']) != end
                or any(not start <= _instant(row['created_at']) < end for row in report['records'])):
            raise ValueError('wrong report or row window')
        performance = report['performance']
        received = _count(performance['received'])
        denominator = _count(performance['denominator'])
        excluded = {key: _count(value) for key, value in performance['exclusions'].items()}
        if (len(report['records']) != received or received != denominator + sum(excluded.values())
                or sum(_count(performance[key]) for key in ('wins', 'losses', 'ties')) != denominator):
            raise ValueError('unreconciled public evidence file')
        # Preserve multiplicity, not input ordering. A publicly projected row may lack a public ref.
        ordered_rows = sorted(report['records'], key=canonical)
        report_bytes = canonical({**report, 'records': ordered_rows})
        files[label] = {'analyst_code': label[0], 'channel_code': label[1], 'records': received,
                        'denominator': denominator, 'exclusions': excluded,
                        'sha256': hashlib.sha256(report_bytes).hexdigest(), 'canonical_bytes': len(report_bytes)}
    if set(files) != set(expected):
        raise ValueError('missing approved scope; no partial or empty-day stand-in')
    return {'contract': 'capitalguard_daily_fingerprint_v1', 'digest_algorithm': 'SHA-256',
            'encoding': 'CG-CANONICAL-JSON-1', 'day_utc': day, 'capture_declared_utc': capture.isoformat(),
            'created_from_inclusive': start.isoformat(), 'created_before_exclusive': end.isoformat(),
            'dataset_contract': CONTRACT, 'anchor_status': 'NOT_ANCHORED', 'signature_status': 'NOT_SIGNED',
            'scopes': [files[label] for label in sorted(files)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True)
    parser.add_argument('--captured-at', required=True)
    parser.add_argument('--approved-scopes', required=True, help='JSON array of exact [analyst, channel] codes')
    parser.add_argument('--evidence', nargs='+', required=True, help='Complete, owner-approved public projection files')
    parser.add_argument('--output', required=True, help='New manifest path; existing files are never overwritten')
    args = parser.parse_args()
    try:
        manifest = build_manifest(day=args.day, captured_at=args.captured_at,
            approved_scopes=load(args.approved_scopes), reports=[load(path) for path in args.evidence])
        data = canonical(manifest)
        with Path(args.output).open('xb') as file:
            file.write(data)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, OverflowError) as error:
        # Keep filenames and any source content out of diagnostics.
        parser.exit(2, f'cannot generate manifest ({type(error).__name__}); verify exact approved inputs and output path\n')
    print(hashlib.sha256(data).hexdigest())


if __name__ == '__main__':
    main()
