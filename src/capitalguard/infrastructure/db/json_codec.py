"""Shared database JSON encoding; Decimal values retain their exact text."""
import json
from decimal import Decimal


def _custom_json_serializer(obj):
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")


def dumps_decimal_json(obj):
    return json.dumps(obj, default=_custom_json_serializer)
