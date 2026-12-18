from hashlib import sha256
from io import BytesIO
import socket

import pytest

from scripts.daily_public_manifest import build_snapshot, canonical, main
from tests.test_daily_public_manifest import ARGS, _reports


def test_offline_bitcoin_proof_binds_snapshot_to_separately_trusted_block(tmp_path, monkeypatch, capsys):
    pytest.importorskip('bitcoin.core', reason='install optional archive verification wheels for detached OTS tests')
    pytest.importorskip('opentimestamps.core.timestamp', reason='install optional archive verification wheels for detached OTS tests')
    from bitcoin.core import CBlockHeader, b2lx
    from opentimestamps.core.notary import BitcoinBlockHeaderAttestation, PendingAttestation
    from opentimestamps.core.op import OpAppend, OpReverse, OpSHA256
    from opentimestamps.core.serialize import StreamSerializationContext
    from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp

    monkeypatch.setattr(socket, 'create_connection', lambda *a, **kw: pytest.fail('offline verifier tried to connect'))
    monkeypatch.setattr(socket.socket, 'connect', lambda *a, **kw: pytest.fail('offline verifier tried to connect'))

    def put(name, data):
        path = tmp_path / name
        path.write_bytes(data)
        return str(path)

    reports = _reports()
    snapshot = build_snapshot(**ARGS, reports=reports)
    ref = sha256(snapshot).hexdigest()
    snapshot_path = put('day.json', snapshot)
    approvals = put('approved.json', canonical(ARGS['approved_scopes']))
    sources = [put(f'report{i}.json', canonical(report)) for i, report in enumerate(reports)]
    height = 42

    def proof(name, imprint, *, pending=False, merkle_suffix=b'left', attested_height=height, alternate_path=False):
        initial = Timestamp(bytes.fromhex(imprint))
        if pending:
            initial.attestations.add(PendingAttestation('https://calendar.invalid'))
            root = initial.msg
        else:
            branch = initial.ops.add(OpReverse()) if alternate_path else initial
            leaf = branch.ops.add(OpAppend(merkle_suffix)).ops.add(OpSHA256())
            leaf.attestations.add(BitcoinBlockHeaderAttestation(attested_height))
            root = leaf.msg
        buffer = BytesIO()
        DetachedTimestampFile(OpSHA256(), initial).serialize(StreamSerializationContext(buffer))
        return put(name, buffer.getvalue()), root

    valid, root = proof('good.ots', ref)
    pending, _ = proof('pending.ots', ref, pending=True)
    wrong, _ = proof('wrong.ots', 'a' * 64)
    wrong_root, _ = proof('wrongroot.ots', ref, merkle_suffix=b'right')
    wrong_height, _ = proof('wrongheight.ots', ref, attested_height=height + 1)
    unsupported, unsupported_root = proof('unsupported.ots', ref, alternate_path=True)
    # Synthetic fixture header. It is not a real or validated mainnet block.
    header = CBlockHeader(hashMerkleRoot=root, nTime=1735689600)
    block_hash = b2lx(header.GetHash())
    trusted = put('trusted.header', header.serialize())
    alternate_header = CBlockHeader(hashMerkleRoot=unsupported_root, nTime=1735689600)
    unsupported_header = put('unsupported.header', alternate_header.serialize())
    altered_header = put('altered.header', CBlockHeader(hashMerkleRoot=root, nTime=1735689601).serialize())

    def verify(*, artifact=snapshot_path, proof_path=valid, header_path=trusted, hash_ref=block_hash):
        monkeypatch.setattr('sys.argv', ['daily_public_manifest.py', '--day', ARGS['day'],
            '--captured-at', ARGS['captured_at'], '--approved-scopes', approvals, '--evidence', *sources,
            '--verify-snapshot-bitcoin', artifact, '--expected-sha256', ref, '--ots-proof', proof_path,
            '--bitcoin-header', header_path, '--bitcoin-height', str(height), '--bitcoin-block-hash', hash_ref])
        main()

    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    verify()
    assert capsys.readouterr().out.strip() == f'OTS_PROOF_MATCHES_SUPPLIED_BITCOIN_HEADER {ref} 42 2025-01-01T00:00:00+00:00'
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    for case in [dict(proof_path=pending), dict(proof_path=wrong), dict(proof_path=wrong_root), dict(proof_path=wrong_height),
                 dict(proof_path=unsupported, header_path=unsupported_header, hash_ref=b2lx(alternate_header.GetHash())),
                 dict(header_path=altered_header), dict(hash_ref='b' * 64), dict(proof_path=put('bad.ots', b'not a proof')),
                 dict(artifact=put('changed.json', snapshot+b' ')), dict(header_path=put('bad.header', b'bad'))]:
        with pytest.raises(SystemExit) as exc:
            verify(**case)
        assert exc.value.code == 2
        result = capsys.readouterr()
        assert not result.out and 'no external proof accepted' in result.err
        assert ref not in result.err and str(tmp_path) not in result.err
