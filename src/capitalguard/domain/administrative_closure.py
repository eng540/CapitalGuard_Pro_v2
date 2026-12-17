"""Shared domain vocabulary for a terminal outcome that is not a market result."""
EVENT = 'ADMINISTRATIVE_CLOSE'
STATE = 'ADMINISTRATIVELY_CLOSED'
REASON = 'PRIOR_SPOT_FEED_OUTAGE'
EXCLUSION = 'ADMINISTRATIVE_CLOSE_NO_MARKET_RESULT'


def is_administratively_closed(record):
    status = getattr(record, 'status', None)
    return getattr(status, 'value', status) == 'CLOSED' and any(
        getattr(event, 'event_type', None) == EVENT for event in (getattr(record, 'events', None) or ())
    )
