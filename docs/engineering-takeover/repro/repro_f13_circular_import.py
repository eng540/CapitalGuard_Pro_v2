# F-13: importing routers.webapp directly (without importing interfaces.api.main first) raises a circular import.
import subprocess, sys
p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0,'src'); import capitalguard.interfaces.api.routers.webapp"],
                   capture_output=True, text=True)
print("rc", p.returncode, (p.stderr.strip().splitlines() or [""])[-1][:200])
assert p.returncode != 0 and "import" in p.stderr.lower()
