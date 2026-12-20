#!/usr/bin/env python3
"""Build or check the checked-in Web mirror without a runtime service dependency."""
import argparse
import json
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/capitalguard/interfaces/formatting/arabic_user_copy.py"
DEST = ROOT / "frontend/shared/arabic-user-copy.generated.ts"


def generate(check: bool) -> None:
    dictionary = runpy.run_path(str(SOURCE))
    exports = {
        "replayCoverageCopy": "REPLAY_COVERAGE",
        "replayEventCopy": "REPLAY_EVENTS",
        "publicLedgerCopy": "PUBLIC_LEDGER",
        "analystDashboardCopy": "ANALYST_DASHBOARD",
        "recordedPriceLevelsCopy": "RECORDED_PRICE_LEVELS",
        "channelAuditCopy": "CHANNEL_AUDIT",
        "historicalIntakeCopy": "HISTORICAL_INTAKE",
        "traderRecommendationStatusCopy": "TRADER_RECOMMENDATION_STATUS",
        "traderPositionSnapshotCopy": "TRADER_POSITION_SNAPSHOT",
    }
    output = "// Generated from arabic_user_copy.py; do not edit by hand.\n" + "".join(
        f"export const {name} = {json.dumps(dictionary[key], ensure_ascii=False, indent=2)} as const;\n"
        for name, key in exports.items()
    )
    if check:
        if not DEST.exists() or DEST.read_text(encoding="utf-8") != output:
            raise SystemExit("Arabic Web copy is out of sync; run python scripts/generate_arabic_user_copy.py")
    else:
        DEST.write_text(output, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    generate(parser.parse_args().check)
