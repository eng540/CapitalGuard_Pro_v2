"""Local repro (pure function): the forward-review session recovery rebuilds targets as 'price@close_percent' strings; a stored close_percent of None becomes the text 'None'."""
import capitalguard.application.services  # import-cycle guard
from capitalguard.interfaces.telegram.parsers import parse_targets_list
raw = {"targets": [{"price": "105", "close_percent": None}, {"price": "110", "close_percent": 0}, {"price": "120", "close_percent": 50.0}]}
items = [f"{t.get('price')}@{t.get('close_percent')}" for t in raw["targets"]]
print("strings:", items)
try:
    print("parsed:", parse_targets_list(items))
except Exception as e:
    print("raised:", type(e).__name__, e)
