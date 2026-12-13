"""Assert the additive connector is unreferenced by all app modules."""
import ast
from pathlib import Path
from unittest.mock import Mock

from capitalguard.interfaces.telegram.display_opt_in import DisplayOptIn, display_order_for


def test_compatibility_modules_are_not_connected_to_runtime():
    tree = Path(__file__).parents[1] / 'src' / 'capitalguard'
    modules = {'shared_display_lease', 'display_opt_in'}
    found = []
    for path in sorted(tree.rglob('*.py')):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or '', *(a.name for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            if any(name.rsplit('.',1)[-1] in modules for name in names):
                found.append(path.relative_to(tree).as_posix())
    assert found == ['interfaces/telegram/display_opt_in.py']


def test_disabled_adapter_does_not_create_or_use_a_shared_sender():
    read = Mock(side_effect=AssertionError('disabled reader must not run'))
    engine = Mock()
    legacy = Mock()
    assert display_order_for(DisplayOptIn(engine=engine, read_generation=read), legacy) is legacy
    assert engine.mock_calls == read.mock_calls == legacy.mock_calls == []
