import os, hmac, hashlib, json, time
from urllib.parse import urlencode
os.environ.update(DATABASE_URL="sqlite:///:memory:", TELEGRAM_BOT_TOKEN="123:fake_test_token", ENV="test")
import capitalguard.boot
from capitalguard.interfaces.api.routers.webapp import validate_telegram_data
tok="123:fake_test_token"
def sign(fields):
    dcs="\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    sk=hmac.new(b"WebAppData",tok.encode(),hashlib.sha256).digest()
    fields=dict(fields); fields["hash"]=hmac.new(sk,dcs.encode(),hashlib.sha256).hexdigest()
    return urlencode(fields)
old=int(time.time())-3*365*86400   # 3 years old, synthetic
init=sign({"auth_date":str(old),"query_id":"AAtest","user":json.dumps({"id":111,"first_name":"Test"})})
print("3-year-old synthetic initData ->", validate_telegram_data(init,tok))
bad=init.replace("hash=","hash=0")
try: validate_telegram_data(bad,tok); print("tampered accepted!")
except Exception as e: print("tampered hash rejected:", getattr(e,'status_code',e))
noauth=sign({"user":json.dumps({"id":222})})
print("initData with NO auth_date ->", validate_telegram_data(noauth,tok))
