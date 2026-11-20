"""Tiny standard-library web server: chat UI, JSON API, PayPal return handler, and a mock PayPal approval page."""
import json, os, sys, urllib.parse
from html import escape as esc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from . import fx
from .agent import Agent, llm_from_env
from .paypal_client import PayPal
from .sepay import SePay, SePayConfigError, MOCK_IPN_SECRET
from .tools import Store, Tools, DEPOSIT_VND, DEMO_LIMIT_VND

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def load_env_file():
    p = os.path.join(ROOT, ".env")
    if os.path.exists(p):
        with open(p) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1); os.environ.setdefault(k.strip(), v.strip().strip('"'))

MOCK_SEPAY_PAGE = """<!doctype html><meta charset="utf-8"><title>SePay VietQR (simulated)</title>
<body style="font:15px/1.5 system-ui,sans-serif;max-width:640px;margin:24px auto;padding:0 12px">
<div style="background:#e0a030;color:#000;padding:10px;border-radius:8px;font-weight:700">SIMULATED - not SePay. Offline demo page; no gateway is contacted and no money moves.</div>
<h2>SePay VietQR payment (simulation)</h2><p>Order <b>@@ID@@</b> &middot; <b>@@VND@@ VND</b> &middot; payment_method BANK_TRANSFER</p>
<div style="border:2px dashed #888;padding:36px;text-align:center;color:#666">[ simulated VietQR code - not scannable ]</div>
<p>Each button sends an IPN-shaped event to this app's verified IPN pipeline (same code path as a real <code>POST /sepay/ipn</code>).</p>
<button onclick="go('pay')">Pay exactly @@VND@@ VND</button> <button onclick="go('replay')">Replay the same notification</button>
<button onclick="go('wrong_amount')">Send a wrong amount</button>
<pre id="out" style="background:#111;color:#cfe;padding:10px;border-radius:8px;white-space:pre-wrap">(no event sent yet)</pre>
<p><a href="/?sepay_return=@@ID@@#merchant">Back to the merchant view</a></p>
<script>async function go(a){const r=await fetch('/mock/sepay/simulate',{method:'POST',body:JSON.stringify({id:'@@ID@@',action:a})});
document.getElementById('out').textContent='HTTP '+r.status+'\n'+JSON.stringify(await r.json(),null,1)}</script></body>"""

CHECKOUT_PAGE = """<!doctype html><meta charset="utf-8"><title>SePay sandbox checkout</title>
<body style="font:15px/1.5 system-ui,sans-serif;max-width:640px;margin:24px auto;padding:0 12px">
<div style="background:#2f9e7a;color:#fff;padding:10px;border-radius:8px;font-weight:700">OFFICIAL SANDBOX - this form posts to SePay's sandbox host. Test environment, no real money.</div>
<h2>Continue to SePay (sandbox)</h2><p>Deposit <b>@@VND@@ VND</b></p>
<form method="POST" action="@@ACTION@@">@@INPUTS@@<button>Pay with SePay VietQR (sandbox)</button></form>
<p>The order becomes paid only when SePay's IPN reaches this app and passes verification, not when you come back from this page.</p></body>"""

def build(port):
    pp = PayPal(return_url="http://localhost:%d/paypal/return" % port, cancel_url="http://localhost:%d/paypal/cancel" % port)
    sp = SePay(public_base=os.environ.get("SEPAY_PUBLIC_BASE_URL") or "http://localhost:%d" % port)
    tools = Tools(pp, Store(os.path.join(ROOT, "data", "orders.json")), sepay=sp)
    return pp, tools, Agent(tools, llm_from_env())

def make_handler(pp, tools, agent):
    demo = os.environ.get("DEMO_CAPTIONS") == "1"          # off by default; used only to record the demo video
    caption = {"text": ""}
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _send(self, code, body, ctype="application/json; charset=utf-8", headers=None):
            b = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode()
            self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
            for k, v in (headers or {}).items(): self.send_header(k, v)
            self.end_headers(); self.wfile.write(b)
        def _redirect(self, url): self._send(302, b"", "text/plain", {"Location": url})
        def _guard(self, extra_host=None):
            """Localhost-only app: refuse foreign Host headers (DNS rebinding) and cross-site Origins (CSRF from other web pages).
            `extra_host` is one extra Host allowed for the single SePay IPN route only (the tunnel host the sandbox calls back)."""
            host = self.headers.get("Host", "")
            name = host.split("]")[0] + "]" if host.startswith("[") else host.split(":")[0]
            if name not in ("localhost", "127.0.0.1", "[::1]") and not (extra_host and name.lower() == extra_host):
                self._send(403, {"error": "forbidden host"}); return False
            origin = self.headers.get("Origin")
            if origin and (urllib.parse.urlparse(origin).hostname or "") not in ("localhost", "127.0.0.1", "::1"):
                self._send(403, {"error": "forbidden origin"}); return False
            return True
        def do_GET(self):
            if not self._guard(): return
            u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
            if u.path == "/":
                with open(os.path.join(ROOT, "static", "index.html"), "rb") as f: return self._send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/health":
                _, src = fx.rates()
                return self._send(200, {"paypal": "MOCK (no credentials)" if pp.mock else "SANDBOX", "sepay": tools.sepay.label, "brain": agent.llm.name if agent.llm else "rules", "fx": src, "captions": demo})
            if u.path == "/api/events": return self._send(200, tools.list_events())
            if u.path == "/api/caption": return self._send(200, {"text": caption["text"] if demo else ""})
            if u.path == "/api/orders": return self._send(200, tools.list_orders())
            if u.path == "/api/summary": return self._send(200, tools.summary())
            if u.path == "/api/export.csv":
                return self._send(200, tools.export_csv(), "text/csv; charset=utf-8", {"Content-Disposition": "attachment; filename=tourpay-orders.csv"})
            if u.path == "/paypal/return":
                oid = (q.get("token") or [""])[0]
                try: tools.capture_payment(oid)
                except Exception: pass
                return self._redirect("/?paid=" + urllib.parse.quote(oid))
            if u.path == "/paypal/cancel": return self._redirect("/?cancelled=1")
            if u.path == "/mock/approve" and pp.mock:
                oid = (q.get("id") or [""])[0]
                html = "<h2>Mock PayPal (sandbox simulation)</h2><p>Order %s</p><a href='/mock/confirm?id=%s'>Approve payment</a>" % (oid, oid)
                return self._send(200, html, "text/html; charset=utf-8")
            if u.path == "/mock/confirm" and pp.mock:
                oid = (q.get("id") or [""])[0]
                try: pp.mock_approve(oid)
                except KeyError: return self._send(404, {"error": "unknown order"})
                return self._redirect("/paypal/return?token=" + urllib.parse.quote(oid))
            if u.path == "/sepay/return":                                  # browser comes back from SePay: informational only, never settles
                oid = (q.get("order") or [""])[0]; res = (q.get("result") or [""])[0]
                return self._redirect("/?sepay_return=" + urllib.parse.quote(oid) + ("&result=" + urllib.parse.quote(res) if res else ""))
            if u.path == "/mock/sepay" and tools.sepay.mock:
                o = tools.store.orders.get((q.get("id") or [""])[0])
                if not o or o.get("channel") != "sepay" or not o.get("mock"): return self._send(404, {"error": "unknown order"})
                return self._send(200, MOCK_SEPAY_PAGE.replace("@@ID@@", esc(o["id"])).replace("@@VND@@", "{:,}".format(o["amount_vnd"])), "text/html; charset=utf-8")
            if u.path == "/sepay/checkout" and not tools.sepay.mock:
                o = tools.store.orders.get((q.get("id") or [""])[0])
                if not o or o.get("channel") != "sepay" or o.get("mock") or o["status"] != "PENDING": return self._send(404, {"error": "unknown or already settled order"})
                form = tools.sepay.checkout_form(o)
                inputs = "".join('<input type="hidden" name="%s" value="%s">' % (esc(k), esc(v, quote=True)) for k, v in form["fields"].items())
                return self._send(200, CHECKOUT_PAGE.replace("@@ACTION@@", esc(form["action"])).replace("@@INPUTS@@", inputs).replace("@@VND@@", "{:,}".format(o["amount_vnd"])),
                                  "text/html; charset=utf-8")
            return self._send(404, {"error": "not found"})
        def do_POST(self):
            ipn_route = self.path == "/sepay/ipn"
            if not self._guard(tools.sepay.ipn_host if ipn_route else None): return
            try: n = int(self.headers.get("Content-Length") or 0)
            except ValueError: return self._send(400, {"error": "bad content-length"})
            if n < 0 or n > 20_000: return self._send(413, {"error": "request too large"})
            raw = self.rfile.read(n)
            if ipn_route:                                                   # SePay IPN: authenticated and validated inside tools, 200 only means 'received'
                code, body = tools.process_sepay_ipn(self.headers.get("X-Secret-Key"), raw)
                return self._send(code, body)
            try: data = json.loads(raw or b"{}")
            except Exception: return self._send(400, {"error": "bad json"})
            if not isinstance(data, dict): return self._send(400, {"error": "bad json"})
            if self.path == "/api/caption" and demo:
                caption["text"] = str(data.get("text", ""))[:300]; return self._send(200, {"ok": True})
            if self.path == "/api/chat":
                return self._send(200, agent.handle(str(data.get("message", ""))[:1000]))
            if self.path == "/api/deposit":
                amt = data.get("amount_vnd", DEPOSIT_VND)
                if isinstance(amt, str):                                    # plain ASCII digits only ('²', '٥٠٠', 4000-digit strings are 400, never an exception)
                    if not (amt.isascii() and amt.isdigit() and len(amt) <= 15): return self._send(400, {"error": "amount_vnd must be a whole number of VND"})
                    amt = int(amt)
                try: return self._send(200, tools.create_deposit(str(data.get("channel", "")), amt, str(data.get("lang", "en"))))
                except ValueError as e: return self._send(400, {"error": str(e)})
            if self.path == "/mock/sepay/simulate" and tools.sepay.mock:
                try: code, body = tools.simulate_sepay(str(data.get("id", "")), str(data.get("action", "")))
                except KeyError: return self._send(404, {"error": "unknown order"})
                except ValueError as e: return self._send(400, {"error": str(e)})
                return self._send(code, body)
            return self._send(404, {"error": "not found"})
    return H

def main():
    load_env_file()
    port = int(os.environ.get("PORT", "8080"))
    try: pp, tools, agent = build(port)
    except SePayConfigError as e: sys.exit("config error: %s" % e)
    print("TourPay Copilot on http://localhost:%d | PayPal: %s | SePay: %s | brain: %s" % (port, "MOCK" if pp.mock else "SANDBOX", tools.sepay.label, agent.llm.name if agent.llm else "rules"))
    ThreadingHTTPServer(("127.0.0.1", port), make_handler(pp, tools, agent)).serve_forever()

if __name__ == "__main__":
    main()
