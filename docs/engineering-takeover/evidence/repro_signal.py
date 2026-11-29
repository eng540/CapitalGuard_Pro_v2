import sys; sys.path.insert(0,'src')
from unittest.mock import MagicMock
from decimal import Decimal
from fastapi import FastAPI
from fastapi.testclient import TestClient
import capitalguard.interfaces.api.main  # avoid circular import (known F-13)
from capitalguard.interfaces.api.routers import webapp
app=FastAPI(); app.include_router(webapp.router)
r=TestClient(app)
# no services -> shows the route is reachable without any credential and fails open to ok:False with str(e)
app.state.services={"lifecycle_service":None,"price_service":None}
resp=r.get("/api/webapp/signal/1"); print("noauth status",resp.status_code, resp.text[:200])
resp=r.get("/api/webapp/price?symbol=BTCUSDT"); print("price noauth",resp.status_code, resp.text[:100])
