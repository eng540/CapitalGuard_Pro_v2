"""The bot's own logging setup keeps httpx/httpcore request lines (which carry the bot token in Telegram URLs) off INFO.
Run in a fresh interpreter so no other module's import side effect can satisfy it."""
import subprocess
import sys

CODE = (
    "import logging\n"
    "logging.getLogger().setLevel(logging.INFO)\n"  # root at INFO, as when an app configures INFO globally
    "for n in ('httpx','httpcore'): logging.getLogger(n).setLevel(logging.NOTSET)\n"
    "import importlib.util\n"  # load the file directly so no package import can set the level as a side effect
    "spec = importlib.util.spec_from_file_location('lc', 'src/capitalguard/logging_conf.py')\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "m.setup_logging()\n"
    "assert logging.getLogger('httpx').getEffectiveLevel() >= logging.WARNING\n"
    "assert logging.getLogger('httpcore').getEffectiveLevel() >= logging.WARNING\n"
    "print('OK')\n"
)


def test_setup_logging_alone_raises_httpx_and_httpcore_to_warning():
    out = subprocess.run([sys.executable, "-c", CODE], capture_output=True, text=True, env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"}, timeout=60)
    assert out.returncode == 0 and "OK" in out.stdout, out.stderr[-300:]
