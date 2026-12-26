#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/image_parsing_service.py ---
# src/capitalguard/application/services/image_parsing_service.py (v1.1 - Timeout Increase)
"""
This service acts as a client for the AI microservice's image parsing endpoint.
✅ THE FIX: Increased HTTP timeout to 60 seconds to handle Railway 'cold starts'.
"""

import logging
import httpx
from typing import Dict, Any, Optional

from capitalguard.config import settings

log = logging.getLogger(__name__)

# httpx logs every request line at INFO, and the Telegram getFile URL contains the bot token in its path.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Constants retrieved from settings
AI_SERVICE_URL = settings.AI_SERVICE_URL # e.g., http://ai-service:8001/ai/parse
BOT_TOKEN = settings.TELEGRAM_BOT_TOKEN
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

class ImageParsingService:
    """
    Service responsible for orchestrating the parsing of image-based signals.
    """

    def __init__(self):
        if not AI_SERVICE_URL or not BOT_TOKEN:
            log.critical(
                "ImageParsingService FATAL: AI_SERVICE_URL or TELEGRAM_BOT_TOKEN is not set."
            )
            self.base_ai_url = None
            self.parse_image_url = None
        else:
            # Construct the URL for the new image parsing endpoint
            self.base_ai_url = AI_SERVICE_URL.rsplit('/', 1)[0]
            self.parse_image_url = f"{self.base_ai_url}/parse_image"
        
        # ✅ FIX: Increased timeout to 60s for cold starts
        self.http_client = httpx.AsyncClient(timeout=60.0)

    async def _get_telegram_file_url(self, file_id: str) -> Optional[str]:
        """Uses the Telegram Bot API to get a temporary download URL."""
        if not BOT_TOKEN: return None
        get_file_url = f"{TELEGRAM_API_BASE}/getFile"
        try:
            response = await self.http_client.post(get_file_url, params={'file_id': file_id})
            response.raise_for_status()
            data = response.json()
            if data.get("ok") and data.get("result", {}).get("file_path"):
                file_path = data["result"]["file_path"]
                return f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
            else:
                log.error(f"Failed to get file path: {data.get('description')}")
                return None
        except Exception as e:
            # Type only: httpx messages and tracebacks carry the request URL, which contains the bot token.
            log.error("HTTP error getting file from Telegram (%s)", type(e).__name__)
            return None

    async def chart_levels_from_file_id(self, user_db_id: int, file_id: str) -> Dict[str, Any]:
        """Lab/eval only (design v5 Part 3): the ai-service /ai/chart_levels endpoint, which runs the
        chart-levels pass directly and is independent of CHART_READING_ENABLED. Read-only, same proxy rules."""
        if not self.base_ai_url:
            return {"status": "error", "error_code": "image_service_not_configured", "error": "خدمة تحليل الصور غير مهيأة حاليًا؛ لم تُقرأ الصورة."}
        file_download_url = await self._get_telegram_file_url(file_id)
        if not file_download_url:
            return {"status": "error", "error_code": "telegram_file_unavailable", "error": "Failed to retrieve file from Telegram."}
        try:
            from capitalguard.application.services.ai_service_auth import ai_service_headers
            response = await self.http_client.post(
                f"{self.base_ai_url}/chart_levels",
                json={"user_id": user_db_id, "image_url": file_download_url},
                headers=ai_service_headers(),
            )
            if response.status_code >= 400:
                sc = response.status_code
                code = "provider_rate_limited" if sc == 429 else "provider_unavailable" if (sc >= 500 or sc == 408) else "ai_http_error"
                return {"status": "error", "error_code": code, "error": "Chart levels read failed."}
            return response.json()
        except Exception as e:
            log.error("Chart-levels proxy failed (%s)", type(e).__name__)
            return {"status": "error", "error_code": "ai_unreachable", "error": "Image analysis service is unreachable."}

    async def parse_image_from_file_id(self, user_db_id: int, file_id: str, caption: Optional[str] = None) -> Dict[str, Any]:
        """Main method: Proxies request to AI service."""
        if not self.parse_image_url:
            return {"status": "error", "error_code": "image_service_not_configured", "error": "خدمة تحليل الصور غير مهيأة حاليًا؛ لم تُقرأ الصورة."}

        file_download_url = await self._get_telegram_file_url(file_id)
        if not file_download_url:
            return {"status": "error", "error_code": "telegram_file_unavailable", "error": "Failed to retrieve file from Telegram."}

        log.debug(f"Sending image to AI service (User: {user_db_id})")
        try:
            from capitalguard.application.services.ai_service_auth import ai_service_headers
            response = await self.http_client.post(
                self.parse_image_url,
                headers=ai_service_headers(),
                json=({"user_id": user_db_id, "image_url": file_download_url, "caption": str(caption).strip()[:4000]}
                      if caption and str(caption).strip() else {"user_id": user_db_id, "image_url": file_download_url})
            )
            
            if response.status_code >= 400:
                log.error("AI Service returned HTTP %s", response.status_code)
                # Provider detail is never returned, logged or stored. 503 and 429 are the ai-service saying its providers are
                # busy (it answers 503 when every route failed or was limited): keep that cause so the caller can retry once
                # and word the reply honestly, instead of folding it into a generic HTTP error.
                sc = response.status_code
                code = "provider_rate_limited" if sc == 429 else "provider_unavailable" if (sc >= 500 or sc == 408) else "ai_http_error"  # 4xx stays permanent
                out = {"status": "error", "error_code": code, "error": "Image analysis failed."}
                try:
                    nsr = int(response.headers.get("x-no-signal-routes") or 0)
                except (TypeError, ValueError):
                    nsr = 0
                if nsr >= 2 and code in ("provider_rate_limited", "provider_unavailable"):
                    # The ai-service read the image on >=2 independent routes and found no complete signal; the rest
                    # were only busy. A plain count for the retry queue's shortened verdict; never provider text.
                    out["no_signal_routes"] = nsr
                return out

            return response.json()

        except httpx.RequestError as e:
            log.error("HTTP request to AI Service failed (%s)", type(e).__name__)
            return {"status": "error", "error_code": "ai_unreachable", "error": "Image analysis service is unreachable."}
        except Exception as e:
            log.error("Critical error in image proxy (%s)", type(e).__name__)
            return {"status": "error", "error_code": "ai_unexpected", "error": "An unexpected error occurred."}

# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/image_parsing_service.py ---