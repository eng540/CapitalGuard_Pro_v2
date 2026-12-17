from copy import deepcopy
from hashlib import sha256
import json

import pytest

from scripts.daily_public_manifest import build_manifest, canonical
from tests.test_daily_public_manifest import ARGS, _reports


def test_existing_archive_cli_exports_reproducible_complete_download(tmp_path, monkeypatch, capsys):
    from scripts.daily_public_manifest import main
    reports = _reports()
    expected = build_manifest(**ARGS, reports=reports)
    sources = [tmp_path / name for name in ('a.json','b.json')]
    for path, report in zip(sources, reports):
        path.write_bytes(canonical(report))
    approvals = tmp_path / 'approved.json'
    approvals.write_bytes(canonical(ARGS['approved_scopes']))

    def make(name, inputs):
        output = tmp_path / name
        argv = ['daily_public_manifest.py', '--day', ARGS['day'], '--captured-at', ARGS['captured_at'],
                '--approved-scopes', str(approvals), '--evidence', *map(str,inputs), '--output-snapshot', str(output)]
        monkeypatch.setattr('sys.argv',argv)
        main()
        return output.read_bytes()

    first = make('day.json', sources)
    assert capsys.readouterr().out.strip() == sha256(first).hexdigest()
    order_changed = deepcopy(reports[0])
    order_changed['records'].reverse()
    sources[0].write_bytes(canonical(order_changed))
    assert first == make('same.json', sources[::-1])
    package = json.loads(first)
    assert package['manifest'] == expected
    assert [len(report['records']) for report in package['reports']] == [2, 0]
    assert package['manifest']['signature_status'] == 'NOT_SIGNED'
    assert package['manifest']['anchor_status'] == 'NOT_ANCHORED'
    assert 'UNAPPROVED_OR_UNVERIFIED_PUBLICATION' in package['reports'][0]['scope']['outside_population']
    for name, inputs in [('missing.json', sources[:1]), ('duplicate.json', [sources[0], *sources])]:
        with pytest.raises(SystemExit) as exc:
            make(name, inputs)
        assert exc.value.code == 2
        assert not (tmp_path / name).exists()
    order_changed['scope']['created_before_exclusive'] = '2026-12-19T00:00:00+00:00'
    sources[0].write_bytes(canonical(order_changed))
    with pytest.raises(SystemExit) as exc:
        make('wrong.json', sources)
    assert exc.value.code == 2 and not (tmp_path / 'wrong.json').exists()
