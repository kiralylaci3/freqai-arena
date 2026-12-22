#!/usr/bin/env python3
# FreqAI AI API Gateway - Bearer token (API Generator kulcsok), csak 127.0.0.1 + Tailscale (100.64.0.0/10)
import os, json, hmac, glob, re, sqlite3, subprocess, ipaddress, threading, time, sys
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
PORT = int(os.environ.get("FREQAI_API_PORT", "8091"))
D = os.path.expanduser(os.environ.get("FREQAI_SECRETS_DIR", "~/.config/freqai-secrets"))
FT = os.path.expanduser(os.environ.get("FREQTRADE_DIR", "~/freqtrade"))
BOTS = {"spot": ("freqtrade.service", "user_data/config.json"), "futures": ("freqtrade-futures.service", "user_data/config_futures_paper.json")}
TS_NET = ipaddress.ip_network("100.64.0.0/10")
SAFE_CFG = ("dry_run", "trading_mode", "stake_currency", "stake_amount", "max_open_trades", "strategy", "timeframe", "db_url")
REDACT = re.compile(r"(?i)(key|secret|token|password|passwd|bearer)\S*\s*[:=]?\s*\S+")
def allowed_ip(ip):
    try:
        a = ipaddress.ip_address(ip); return a.is_loopback or a in TS_NET
    except ValueError: return False
def tokens():
    try:
        with open(os.path.join(D, "generated_apis.json")) as f: return json.load(f)
    except Exception: return []
def auth(header):
    if not header.startswith("Bearer "): return None
    t = header[7:].strip().encode(); hit = None
    for g in tokens():
        if hmac.compare_digest(t, str(g.get("token", "")).encode()): hit = g
    return hit
def run(cmd, timeout=10):
    try: return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e: return None
def cfg(path):
    try:
        with open(os.path.join(FT, path)) as f: c = json.load(f)
    except Exception: return {}
    out = {k: c.get(k) for k in SAFE_CFG if k in c}
    if "db_url" in out and "@" in str(out["db_url"]): out["db_url"] = "(rejtve)"
    return out
def active(svc):
    for cmd in (["systemctl", "--user", "is-active", svc], ["systemctl", "is-active", svc]):
        r = run(cmd)
        if r and r.stdout.strip() == "active": return "active"
    return r.stdout.strip() if r and r.stdout.strip() else "ismeretlen"
def bots():
    return {n: {"service": s, "state": active(s), "config": cfg(c)} for n, (s, c) in BOTS.items()}
def dbs():
    return sorted(glob.glob(os.path.join(FT, "user_data", "*.sqlite")) + glob.glob(os.path.join(FT, "*.sqlite")))
def trades(limit=50):
    res = {}
    for p in dbs():
        try:
            con = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=3)
            cols = [r[1] for r in con.execute("PRAGMA table_info(trades)")]
            want = [c for c in ("id","pair","is_short","is_open","open_date","close_date","open_rate","close_rate","amount","stake_amount","close_profit","close_profit_abs","exit_reason","enter_tag","strategy") if c in cols]
            rows = con.execute("SELECT %s FROM trades ORDER BY id DESC LIMIT %d" % (",".join(want), limit)).fetchall()
            res[os.path.basename(p)] = [dict(zip(want, r)) for r in rows]; con.close()
        except Exception as e: res[os.path.basename(p)] = {"error": type(e).__name__}
    return res
def logs(n=80):
    out = {}
    for name, (svc, _) in BOTS.items():
        r = run(["journalctl", "-u", svc, "-n", str(n), "--no-pager", "-o", "short-iso"])
        lines = (r.stdout if r and r.returncode == 0 else "").splitlines()
        out[name] = [REDACT.sub(r"\1=[REJTVE]", l) for l in lines] or ["(a napló nem olvasható ezzel a felhasználóval)"]
    return out
def experiments():
    fs = glob.glob(os.path.join(FT, "user_data", "backtest_results", "*.json"))
    fs = [f for f in fs if not f.endswith(".meta.json") and ".last_result" not in f]
    fs.sort(key=os.path.getmtime, reverse=True)
    return [{"file": os.path.basename(f), "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(f)))} for f in fs[:30]]
def restart(bot):
    svc = BOTS[bot][0]
    for cmd in (["systemctl", "--user", "restart", svc], ["sudo", "-n", "systemctl", "restart", svc]):
        r = run(cmd, 60)
        if r and r.returncode == 0: return 200, {"ok": True, "bot": bot, "state": active(svc)}
    return 500, {"ok": False, "error": "Nincs jogosultság az újraindításhoz (sudo -n / systemctl)."}
class H(BaseHTTPRequestHandler):
    server_version = "FreqAI-API/1.0"; sys_version = ""
    def log_message(self, *a): pass
    def js(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def handle_req(self, method):
        if not allowed_ip(self.client_address[0]): return self.js(403, {"error": "Csak helyi vagy Tailscale hálózatról."})
        path = self.path.split("?")[0].rstrip("/")
        if path == "/api/v1/health": return self.js(200, {"status": "ok", "time": time.strftime("%Y-%m-%d %H:%M:%S")})
        if not path.startswith("/api/v1/"): return self.js(404, {"error": "Nincs ilyen végpont."})
        k = auth(self.headers.get("Authorization", ""))
        if not k: return self.js(401, {"error": "Érvénytelen vagy hiányzó Bearer token."})
        scope = k.get("scope", "read")
        if method == "GET":
            if path == "/api/v1/status": return self.js(200, {"key": k.get("name"), "scope": scope, "bots": {n: v["state"] for n, v in bots().items()}})
            if path == "/api/v1/bots": return self.js(200, bots())
            if path == "/api/v1/trades": return self.js(200, trades())
            if path == "/api/v1/logs": return self.js(200, logs())
            if path == "/api/v1/experiments": return self.js(200, experiments())
            return self.js(404, {"error": "Nincs ilyen végpont."})
        m = re.fullmatch(r"/api/v1/bots/(spot|futures)/restart", path)
        if method == "POST" and m:
            if scope != "control": return self.js(403, {"error": "Ehhez 'Vezérlés' jogosultságú kulcs kell."})
            return self.js(*restart(m.group(1)))
        return self.js(405 if method == "POST" else 404, {"error": "Nem támogatott."})
    def do_GET(self): self.handle_req("GET")
    def do_POST(self): self.handle_req("POST")
def addrs():
    a = ["127.0.0.1"]
    if os.environ.get("FREQAI_API_LOCAL_ONLY"): return a
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "tailscale0"], capture_output=True, text=True).stdout
        a += re.findall(r"inet (100\.\d+\.\d+\.\d+)/", out)
    except Exception: pass
    return a
if __name__ == "__main__":
    ths = []
    for ip in addrs():
        srv = ThreadingHTTPServer((ip, PORT), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True); t.start(); ths.append(t)
        print("figyel: %s:%d" % (ip, PORT), flush=True)
    while True: time.sleep(3600)
