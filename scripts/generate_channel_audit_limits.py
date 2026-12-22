#!/usr/bin/env python3
"""Build or check the Web mirror of the channel-audit scope limits.

channel_audit_scope.py is the single reference the reader and the receipt
record consume. The pre-audit UI promise must announce the same window, so
it imports this generated mirror instead of carrying its own numbers.
"""
import argparse
import json
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/capitalguard/application/services/channel_audit_scope.py"
DEST = ROOT / "frontend/shared/channel-audit-limits.generated.ts"


def generate(check: bool) -> None:
    scope = runpy.run_path(str(SOURCE))
    limits = {
        "maxPosts": scope["MAX_PUBLIC_POSTS"],
        "maxPages": scope["MAX_PUBLIC_PAGES"],
        "readBudgetSeconds": scope["PUBLIC_READ_BUDGET_SECONDS"],
    }
    rate = {
        "cooldownMinutes": scope["AUDIT_COOLDOWN_MINUTES"],
        "maxActivePerActor": scope["MAX_ACTIVE_AUDITS_PER_ACTOR"],
        "maxActiveGlobal": scope["MAX_ACTIVE_AUDITS_GLOBAL"],
        "maxPerActorPerDay": scope["MAX_AUDITS_PER_ACTOR_PER_DAY"],
        "dayWindowHours": scope["AUDIT_DAY_WINDOW_HOURS"],
        "maxReaderSendsPerPost": scope["MAX_READER_SENDS_PER_POST"],
    }
    windows = {
        "windowHours": scope["SIMULATION_WINDOW_HOURS"],
        "relativeWindowMinutes": scope["RELATIVE_SIMULATION_WINDOW_MINUTES"],
    }
    output = ("// Generated from channel_audit_scope.py; do not edit by hand.\n"
              f"export const channelAuditScopeLimits = {json.dumps(limits, indent=2)} as const;\n"
              f"export const channelAuditSimulationWindows = {json.dumps(windows, indent=2)} as const;\n"
              f"export const channelAuditRateLimits = {json.dumps(rate, indent=2)} as const;\n")
    if check:
        if not DEST.exists() or DEST.read_text(encoding="utf-8") != output:
            raise SystemExit("Channel audit limits mirror is out of sync; "
                             "run python scripts/generate_channel_audit_limits.py")
    else:
        DEST.write_text(output, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    generate(parser.parse_args().check)
