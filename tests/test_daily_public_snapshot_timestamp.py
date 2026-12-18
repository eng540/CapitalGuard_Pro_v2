from hashlib import sha256
import shutil
import subprocess

import pytest

from scripts.daily_public_manifest import build_snapshot, canonical, main
from tests.test_daily_public_manifest import ARGS, _reports


def test_snapshot_timestamp_requires_exact_artifact_and_separately_trusted_tsa(tmp_path, monkeypatch, capsys):
    openssl = shutil.which('openssl')
    assert openssl, 'OpenSSL required to verify the offline RFC 3161 fixture'

    def run(*args):
        return subprocess.run([openssl, *args], cwd=tmp_path, check=True, capture_output=True)

    def put(name, data):
        path = tmp_path / name
        path.write_bytes(data)
        return str(path)

    reports = _reports()
    snapshot = build_snapshot(**ARGS, reports=reports)
    ref = sha256(snapshot).hexdigest()
    outputs = put('day.json', snapshot)
    approvals = put('approvals.json', canonical(ARGS['approved_scopes']))
    sources = [put(f'report{i}.json', canonical(report)) for i, report in enumerate(reports)]
    run('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=Fixture Root',
        '-keyout', 'root.key', '-out', 'root.pem')
    run('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=Wrong Root',
        '-keyout', 'wrong.key', '-out', 'wrong.pem')
    run('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=Fixture TSA', '-keyout', 'tsa.key', '-out', 'tsa.csr')
    put('extensions.cnf', b'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=critical,timeStamping\n')
    run('x509', '-req', '-in', 'tsa.csr', '-CA', 'root.pem', '-CAkey', 'root.key', '-CAcreateserial',
        '-days', '1', '-out', 'tsa.pem', '-extfile', 'extensions.cnf')
    put('tsa.cnf', b'[tsa]\ndefault_tsa=fixture\n[fixture]\nserial=tsaserial\nsigner_cert=tsa.pem\ncerts=root.pem\n'
        b'signer_key=tsa.key\nsigner_digest=sha256\ndefault_policy=1.2.3.4\ndigests=sha256,sha3-256\n')
    put('tsaserial', b'01\n')

    def response(name, imprint, algorithm='-sha256'):
        run('ts', '-query', algorithm, '-digest', imprint, '-cert', '-out', 'request.tsq')
        run('ts', '-reply', '-config', 'tsa.cnf', '-queryfile', 'request.tsq', '-out', name)
        return str(tmp_path / name)

    valid = response('good.tsr', ref)
    wrong_imprint = response('wrong.tsr', 'a' * 64)
    wrong_algorithm = response('wrong-algorithm.tsr', ref, '-sha3-256')
    root = str(tmp_path / 'root.pem')
    common = ['daily_public_manifest.py', '--day', ARGS['day'], '--captured-at', ARGS['captured_at'],
              '--approved-scopes', approvals, '--evidence', *sources, '--verify-snapshot-timestamp']

    def verify(*, data=outputs, proof=valid, trust=root, digest=ref):
        argv = [*common, data, '--expected-sha256', digest, '--rfc3161-response', proof, '--trusted-tsa-ca', trust]
        monkeypatch.setattr('sys.argv', argv)
        main()

    monkeypatch.setenv('SSL_CERT_FILE', root)
    monkeypatch.setenv('SSL_CERT_DIR', str(tmp_path))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    verify()
    assert capsys.readouterr().out.strip() == f'RFC3161_RESPONSE_VERIFIED_FOR_SNAPSHOT_SHA256 {ref}'
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    snapshot_before = (tmp_path / 'day.json').read_bytes()
    assert snapshot_before == snapshot and b'NOT_ANCHORED' in snapshot_before and b'NOT_SIGNED' in snapshot_before
    for kwargs in [dict(proof=wrong_imprint), dict(proof=wrong_algorithm), dict(proof=str(tmp_path / 'missing.tsr')),
                   dict(trust=str(tmp_path / 'wrong.pem')), dict(digest='b' * 64),
                   dict(data=put('altered.json', snapshot + b' ')), dict(proof=put('bad.tsr', b'not a response'))]:
        with pytest.raises(SystemExit) as exc:
            verify(**kwargs)
        assert exc.value.code == 2
        out = capsys.readouterr()
        assert not out.out and 'no external proof accepted' in out.err
        assert str(tmp_path) not in out.err and ref not in out.err
