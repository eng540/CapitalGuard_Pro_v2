"""Offline fingerprint of a complete, explicitly scoped public evidence export.

No network, DB, key, signing, anchoring, or publication side effects.
"""
import argparse
import hashlib
import hmac
from io import BytesIO
import json
import re
import subprocess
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
            if not isinstance(key, str) or not key.isascii():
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


_KEYS = {
    'report': frozenset('contract method scope analyst performance limits records'.split()),
    'scope': frozenset(('kind analyst_code channel_code approved_channel_codes population window_basis '
                        'created_from_inclusive created_before_exclusive outside_population').split()),
    'analyst': frozenset('code public_name'.split()),
    'performance': frozenset(('received denominator denominator_basis exclusions wins losses ties basis_mix '
                              'public_minimum sample_status win_rate_pct').split()),
    'row': frozenset(('ref asset side market state lifecycle_bucket created_at closed_at result_pct result_basis '
                      'result_unavailable_reason price_source_status lifecycle_price_sources').split()),
    'source': frozenset('venue market kind'.split()),
}
_DECIMAL_STRING = re.compile(r'-?[0-9]+(?:\.[0-9]+)?', re.ASCII)


def _object(value, shape):
    if type(value) is not dict or value.keys() != _KEYS[shape]:
        raise ValueError(f'invalid {shape} schema')
    return value


def _list(value):
    if type(value) is not list:
        raise ValueError('expected a list')
    return value


def _text(value, *, nullable=False):
    if type(value) is not str and not (nullable and value is None):
        raise ValueError('invalid text field')


def _decimal_or_none(value):
    if value is not None and (type(value) is not str or not _DECIMAL_STRING.fullmatch(value)):
        raise ValueError('invalid decimal field')


def _count_map(value):
    if type(value) is not dict:
        raise ValueError('invalid count map')
    for key, count in value.items():
        _text(key)
        _count(count)


def _validate_report(report):
    _object(report, 'report')
    _text(report['contract']); _text(report['method'])
    scope = _object(report['scope'], 'scope')
    for key in ('kind', 'analyst_code', 'channel_code', 'population', 'window_basis'):
        _text(scope[key])
    for group in (scope['approved_channel_codes'], scope['outside_population'], report['limits']):
        for item in _list(group):
            _text(item)
    _instant(scope['created_from_inclusive']); _instant(scope['created_before_exclusive'])
    analyst = _object(report['analyst'], 'analyst')
    _text(analyst['code']); _text(analyst['public_name'], nullable=True)
    perf = _object(report['performance'], 'performance')
    for key in ('received', 'denominator', 'wins', 'losses', 'ties', 'public_minimum'):
        _count(perf[key])
    _text(perf['denominator_basis']); _text(perf['sample_status'])
    _count_map(perf['exclusions']); _count_map(perf['basis_mix'])
    _decimal_or_none(perf['win_rate_pct'])
    for raw in _list(report['records']):
        row = _object(raw, 'row')
        for key in ('asset', 'side', 'state', 'lifecycle_bucket', 'price_source_status'):
            _text(row[key])
        for key in ('ref', 'market', 'result_basis', 'result_unavailable_reason'):
            _text(row[key], nullable=True)
        _instant(row['created_at'])
        if row['closed_at'] is not None:
            _instant(row['closed_at'])
        _decimal_or_none(row['result_pct'])
        for raw_source in _list(row['lifecycle_price_sources']):
            source = _object(raw_source, 'source')
            if (type(source['venue']) is not str or source['venue'] != 'BINANCE'
                    or type(source['market']) is not str or source['market'] not in ('Spot', 'Futures')
                    or type(source['kind']) is not str or source['kind'] not in ('LIVE_AGGTRADE', 'ORDERED_REPLAY_AGGTRADE')):
                raise ValueError('invalid lifecycle price source')


def build_manifest(*, day, captured_at, approved_scopes, reports):
    """Every expected per-channel report is required, including empty approved reports."""
    _text(day)
    _list(approved_scopes)
    _list(reports)
    start = datetime.combine(date.fromisoformat(day), time.min, UTC)
    if start.date().isoformat() != day:
        raise ValueError('day must be YYYY-MM-DD')
    try:
        end = start + timedelta(days=1)
    except OverflowError:
        raise ValueError('day has no representable UTC end') from None
    capture = _instant(captured_at)
    if capture < end:
        raise ValueError('day must have ended by capture time')
    expected = [(_code(pair[0]), _code(pair[1])) for pair in approved_scopes
                if isinstance(pair, list) and len(pair) == 2]
    if not expected or len(expected) != len(approved_scopes) or len(set(expected)) != len(expected):
        raise ValueError('exact nonempty channel scope inventory required')
    files = {}
    for report in reports:
        _validate_report(report)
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


def build_snapshot(*, day, captured_at, approved_scopes, reports):
    """Package the existing complete UTC-day projection without changing manifest v1."""
    manifest = build_manifest(day=day, captured_at=captured_at,
                              approved_scopes=approved_scopes, reports=reports)
    ordered = sorted(reports, key=lambda r: (r['scope']['analyst_code'], r['scope']['channel_code']))
    projected = [{**report, 'records': sorted(report['records'], key=canonical)} for report in ordered]
    data = canonical({'contract': 'capitalguard_daily_snapshot_v1', 'manifest': manifest, 'reports': projected})
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('complete snapshot exceeds the verifier file limit; refusing truncation')
    return data


def verify_manifest(manifest_bytes, *, expected_sha256, day, captured_at, approved_scopes, reports):
    """Verify only an unsigned, unanchored local reproduction against an external digest.

    The caller supplies the expected scope, day and digest independently of the
    files under test. A match does not authenticate that reference or its sender.
    """
    if type(manifest_bytes) is not bytes or type(expected_sha256) is not str or not re.fullmatch(r'[a-fA-F0-9]{64}', expected_sha256):
        raise ValueError('exact manifest bytes and independent SHA-256 required')
    reproduced = canonical(build_manifest(day=day, captured_at=captured_at, approved_scopes=approved_scopes, reports=reports))
    if not hmac.compare_digest(manifest_bytes, reproduced):
        raise ValueError('canonical reconstruction mismatch')
    digest = hashlib.sha256(reproduced).hexdigest()
    if not hmac.compare_digest(digest, expected_sha256.lower()):
        raise ValueError('independent SHA-256 mismatch')
    return digest


def verify_snapshot(snapshot_bytes, *, expected_sha256, **scope):
    """Reproduce the complete approved snapshot and check its separate digest."""
    if type(expected_sha256) is not str or not re.fullmatch(r'[a-fA-F0-9]{64}', expected_sha256):
        raise ValueError('independent snapshot SHA-256 required')
    reproduced = build_snapshot(**scope)
    if not hmac.compare_digest(reproduced, snapshot_bytes):
        raise ValueError('canonical snapshot reconstruction mismatch')
    digest = hashlib.sha256(reproduced).hexdigest()
    if not hmac.compare_digest(digest, expected_sha256.lower()):
        raise ValueError('independent snapshot SHA-256 mismatch')
    return digest


def verify_snapshot_timestamp(snapshot_bytes, *, expected_sha256, response, trusted_ca, **scope):
    """Check a detached RFC 3161 response under separately supplied TSA trust."""
    digest = verify_snapshot(snapshot_bytes, expected_sha256=expected_sha256, **scope)
    for local_file in (response, trusted_ca):
        if not local_file.is_file() or not 0 < local_file.stat().st_size <= 1024 * 1024:
            raise ValueError('bounded local response and separate local trust file required')
    # Use a locally derived SHA-256 query rather than only comparing the imprint
    # bytes. This also makes OpenSSL check the token's imprint algorithm.
    query = subprocess.run(['openssl', 'ts', '-query', '-sha256', '-digest', digest, '-no_nonce'],
                           check=True, capture_output=True, timeout=10).stdout
    subprocess.run(['openssl', 'ts', '-verify', '-queryfile', '/dev/stdin',
                    '-in', str(response.resolve()), '-CAfile', str(trusted_ca.resolve()), '-auth_level', '2'],
                   input=query, check=True, capture_output=True, timeout=10)
    return digest


def verify_snapshot_bitcoin(snapshot_bytes, *, expected_sha256, proof, header, height, block_hash, **scope):
    """Match a detached OTS proof to an independently trusted local Bitcoin header."""
    from bitcoin.core import CBlockHeader, b2lx
    from bitcoin.core.serialize import SerializationError
    from opentimestamps.core.notary import BitcoinBlockHeaderAttestation, VerificationError
    from opentimestamps.core.op import OpAppend, OpPrepend, OpSHA256
    from opentimestamps.core.serialize import DeserializationError, StreamDeserializationContext
    from opentimestamps.core.timestamp import DetachedTimestampFile

    digest = verify_snapshot(snapshot_bytes, expected_sha256=expected_sha256, **scope)
    if type(height) is not int or not 0 <= height < 2**32 or not re.fullmatch(r'[a-fA-F0-9]{64}', block_hash):
        raise ValueError('independent Bitcoin height and block hash required')
    if not proof.is_file() or not header.is_file():
        raise ValueError('local proof and header files required')
    with proof.open('rb') as source:
        proof_bytes = source.read(64 * 1024 + 1)
    with header.open('rb') as source:
        header_bytes = source.read(81)
    if not 0 < len(proof_bytes) <= 64 * 1024 or len(header_bytes) != 80:
        raise ValueError('invalid proof or header size')
    try:
        proof_stream = BytesIO(proof_bytes)
        detached = DetachedTimestampFile.deserialize(StreamDeserializationContext(proof_stream))
        if proof_stream.tell() != len(proof_bytes):
            raise ValueError('trailing bytes after detached proof')
        block = CBlockHeader.deserialize(header_bytes)
    except (DeserializationError, SerializationError) as error:
        raise ValueError('malformed proof or header') from error
    if type(detached.file_hash_op) is not OpSHA256 or not hmac.compare_digest(detached.file_digest, bytes.fromhex(digest)):
        raise ValueError('incorrect snapshot imprint')
    if not hmac.compare_digest(b2lx(block.GetHash()), block_hash.lower()):
        raise ValueError('incorrect independent Bitcoin block hash')
    # Only concatenate data or hash it with SHA-256 along an accepted Bitcoin path.
    candidates = [detached.timestamp]
    while candidates:
        node = candidates.pop()
        candidates.extend(child for operation, child in node.ops.items()
                          if type(operation) in (OpAppend, OpPrepend, OpSHA256))
        for attestation in node.attestations:
            if type(attestation) is BitcoinBlockHeaderAttestation and attestation.height == height:
                try:
                    return digest, attestation.verify_against_blockheader(node.msg, block)
                except VerificationError:
                    continue
    raise ValueError('no matching Bitcoin block attestation')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True)
    parser.add_argument('--captured-at', required=True)
    parser.add_argument('--approved-scopes', required=True, help='JSON array of exact [analyst, channel] codes')
    parser.add_argument('--evidence', nargs='+', required=True, help='Complete, owner-approved public projection files')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--output', help='New manifest path; existing files are never overwritten')
    mode.add_argument('--output-snapshot', help='New complete downloadable JSON snapshot; does not publish it')
    mode.add_argument('--verify-manifest', help='Read an existing unsigned manifest; write nothing')
    mode.add_argument('--verify-snapshot', type=Path, help='Preflight an existing unsigned snapshot; write nothing')
    mode.add_argument('--verify-snapshot-timestamp', type=Path, help='Read an existing canonical snapshot; write nothing')
    mode.add_argument('--verify-snapshot-bitcoin', type=Path, help='Match an OTS proof to a local trusted Bitcoin header')
    parser.add_argument('--ots-proof', type=Path, help='Detached OpenTimestamps proof file, already upgraded')
    parser.add_argument('--bitcoin-header', type=Path, help='80-byte raw Bitcoin header from a trusted node')
    parser.add_argument('--bitcoin-height', type=int, help='Separately confirmed Bitcoin block height')
    parser.add_argument('--bitcoin-block-hash', help='Separately confirmed Bitcoin block hash')
    parser.add_argument('--expected-sha256', help='Independent reference digest for the artifact being verified')
    parser.add_argument('--rfc3161-response', type=Path, help='Detached RFC 3161 TimeStampResp file')
    parser.add_argument('--trusted-tsa-ca', type=Path, help='Separately trusted local TSA CA PEM file')
    args = parser.parse_args()
    snapshot_path = args.verify_snapshot or args.verify_snapshot_timestamp or args.verify_snapshot_bitcoin
    verifying = args.verify_manifest or snapshot_path
    if bool(verifying) != bool(args.expected_sha256):
        parser.error('verification and --expected-sha256 must be provided together')
    if bool(args.verify_snapshot_timestamp) != bool(args.rfc3161_response and args.trusted_tsa_ca) or (
            not args.verify_snapshot_timestamp and (args.rfc3161_response or args.trusted_tsa_ca)):
        parser.error('snapshot timestamp verification requires both --rfc3161-response and --trusted-tsa-ca')
    bitcoin_inputs = (args.ots_proof, args.bitcoin_header, args.bitcoin_height, args.bitcoin_block_hash)
    if args.verify_snapshot_bitcoin:
        if any(value is None for value in bitcoin_inputs):
            parser.error('Bitcoin proof verification requires a local proof and header, independent height and block hash')
    elif any(value is not None for value in bitcoin_inputs):
        parser.error('Bitcoin proof options require --verify-snapshot-bitcoin')
    try:
        inputs = dict(day=args.day, captured_at=args.captured_at,
                      approved_scopes=load(args.approved_scopes), reports=[load(path) for path in args.evidence])
        if args.verify_manifest:
            digest = verify_manifest(Path(args.verify_manifest).read_bytes(), expected_sha256=args.expected_sha256, **inputs)
            print('VERIFIED_UNSIGNED_UNANCHORED', digest)
            return
        if snapshot_path:
            with snapshot_path.open('rb') as snapshot:
                data = snapshot.read(8 * 1024 * 1024 + 1)
            if args.verify_snapshot_timestamp:
                digest = verify_snapshot_timestamp(data, expected_sha256=args.expected_sha256,
                    response=args.rfc3161_response, trusted_ca=args.trusted_tsa_ca, **inputs)
                print('RFC3161_RESPONSE_VERIFIED_FOR_SNAPSHOT_SHA256', digest)
            elif args.verify_snapshot_bitcoin:
                digest, epoch = verify_snapshot_bitcoin(data, expected_sha256=args.expected_sha256,
                    proof=args.ots_proof, header=args.bitcoin_header, height=args.bitcoin_height,
                    block_hash=args.bitcoin_block_hash, **inputs)
                block_time = datetime.fromtimestamp(epoch, UTC).isoformat()
                print('OTS_PROOF_MATCHES_SUPPLIED_BITCOIN_HEADER', digest, args.bitcoin_height, block_time)
            else:
                digest = verify_snapshot(data, expected_sha256=args.expected_sha256, **inputs)
                print('SNAPSHOT_BYTES_VERIFIED_UNSIGNED_UNANCHORED', digest)
            return
        data = build_snapshot(**inputs) if args.output_snapshot is not None else canonical(build_manifest(**inputs))
        with Path(args.output_snapshot or args.output).open('xb') as file:
            file.write(data)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, OverflowError, ImportError, RecursionError, subprocess.SubprocessError) as error:
        # Keep filenames and any source content out of diagnostics.
        if args.verify_snapshot_bitcoin:
            parser.exit(2, 'Bitcoin timestamp unavailable or not verified; no external proof accepted\n')
        if args.verify_snapshot_timestamp:
            parser.exit(2, 'snapshot timestamp unavailable or not verified; no external proof accepted\n')
        if args.verify_snapshot:
            parser.exit(2, 'snapshot preflight failed; no matching complete scoped snapshot verified\n')
        if args.verify_manifest:
            parser.exit(2, f'cannot verify unsigned manifest ({type(error).__name__}); check the independent digest and exact scope inputs\n')
        parser.exit(2, f'cannot generate manifest ({type(error).__name__}); verify exact approved inputs and output path\n')
    print(hashlib.sha256(data).hexdigest())


if __name__ == '__main__':
    main()
