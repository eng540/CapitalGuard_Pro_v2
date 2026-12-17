"""Obtain a real internal preview proof for isolated persistence fixtures."""
from capitalguard.config import settings
from capitalguard.domain.preview_binding import (
    issue_preview_token, recommendation_content_hash, verify_recommendation_preview,
)


async def persist_reviewed_fixture(writer, user_id, db_session, **terms):
    reviewed = terms.get('_web_venue_market_quote')
    entry = format(reviewed.price, 'f') if reviewed is not None else None
    payload = {key: value for key, value in terms.items() if not key.startswith('_')}
    token = terms.pop('_signed_market_preview_token', None)
    key = settings.API_KEY or settings.TELEGRAM_BOT_TOKEN
    if token is None:
        token = issue_preview_token(key, int(user_id), recommendation_content_hash(payload, entry))
    proof = verify_recommendation_preview(key, token, int(user_id), payload, entry)
    return await writer.create_and_publish_recommendation_async(user_id, db_session, _review_proof=proof, **terms)
