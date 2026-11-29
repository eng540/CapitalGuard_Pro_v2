# F-80: standalone model modules redefine tables already defined in models/recommendation.py. Import-only, no DB.
import sys; sys.path.insert(0,'src')
import importlib
import capitalguard.application.services
import capitalguard.infrastructure.db.models as m
print("package exports Channel from:", m.Channel.__module__)
for mod in ("channel", "published_message", "recommendation_event"):
    try:
        importlib.import_module(f"capitalguard.infrastructure.db.models.{mod}")
        print(mod, "-> imported OK")
    except Exception as e:
        print(mod, "->", type(e).__name__, str(e)[:110])
import capitalguard.infrastructure.db as d, os
print("models.py shim shadowed by package:", os.path.isdir(os.path.join(os.path.dirname(d.__file__), "models")))
