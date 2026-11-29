# F-80: WebCommandService idempotent replay returns the stored response, whose "replayed" is still False. No DB; fake session.
import sys; sys.path.insert(0,'src')
import capitalguard.application.services
from types import SimpleNamespace as NS
from unittest.mock import MagicMock
from capitalguard.application.services.web_command_service import WebCommandService as S
stored = NS(request_hash="h1", response_json={"ok": True, "batch_id": 7, "status": "VALIDATED", "replayed": False, "_meta": {"correlation_id": "k"}})
sess = MagicMock(); sess.execute.return_value.scalar_one_or_none.return_value = stored
print("first execution response has replayed:", False, "(L192)")
print("second call (cached) returns:", S._replay_or_reject(sess, idempotency_key="abcdefgh12", request_hash="h1"))
