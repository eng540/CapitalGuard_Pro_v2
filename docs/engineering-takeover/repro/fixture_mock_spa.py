# SYNTHETIC UI FIXTURE SERVER (local only): serves the built SPA and answers /api/trpc with fake data. No real session, no Core, no Telegram.
import http.server, os, json, urllib.parse
ROOT=os.path.expanduser('~/cg/frontend/dist/public')
USER={"id":1,"openId":"tg:999000001","name":"SYNTHETIC FIXTURE USER","email":None,"loginMethod":"telegram","role":"admin","createdAt":"2026-01-01T00:00:00.000Z","updatedAt":"2026-01-01T00:00:00.000Z","lastSignedIn":"2026-01-01T00:00:00.000Z"}
FIX={"auth.me":USER,"capitalguard.historicalWallet":{"as_of":"2026-11-28T20:00:00Z","items":[]},"capitalguard.historicalIntakeList":{"batches":[]}}
class H(http.server.SimpleHTTPRequestHandler):
    def translate_path(self,p): return os.path.join(ROOT, os.path.normpath(urllib.parse.urlparse(p).path).lstrip('/'))
    def do_GET(self):
        u=urllib.parse.urlparse(self.path)
        if u.path.startswith('/api/trpc/'):
            names=u.path[len('/api/trpc/'):].split(',')
            out=[{"result":{"data":{"json":FIX.get(n,{"items":[]})}}} for n in names]
            b=json.dumps(out).encode(); self.send_response(200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        p=self.translate_path(self.path)
        if not os.path.isfile(p): self.path='/index.html'
        return super().do_GET()
    def log_message(self,*a): pass
http.server.ThreadingHTTPServer(('127.0.0.1',4174),H).serve_forever()
