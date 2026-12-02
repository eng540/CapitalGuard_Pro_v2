import os
import subprocess


def test_gate_exits_non_zero_when_a_layer_fails():
    env = {**os.environ, "PYTHON": "false"}  # `false -m pytest ...` fails like a red test run
    p = subprocess.run(["bash", "scripts/predeploy_check.sh"], capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode != 0
    assert "GATE FAILED at layer: 1 staging" in p.stdout
