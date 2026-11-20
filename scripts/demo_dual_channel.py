#!/usr/bin/env python3
"""Offline demo of the two-channel deposit scenario, over real HTTP, with a throw-away store (nothing is written to data/).
Everything here is SIMULATED: mock PayPal + simulated SePay VietQR; no network, no credentials, no money.
Run: python3 scripts/demo_dual_channel.py"""
import json, os, sys, tempfile, threading, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from http.server import ThreadingHTTPServer
from tourpay import fx
from tourpay.agent import Agent
from tourpay.paypal_client import PayPal
from tourpay.sepay import SePay
from tourpay.server import make_handler
from tourpay.tools import Store, Tools

fx.rates = lambda: ({"USD": 1.0, "VND": 25000.0}, "fixed demo rate 25,000 VND/USD")      # deterministic, offline
pp, sp = PayPal("", ""), SePay("", "", "")
tools = Tools(pp, Store(os.path.join(tempfile.mkdtemp(), "orders.json")), sepay=sp)
srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(pp, tools, Agent(tools, None)))
base = "http://127.0.0.1:%d" % srv.server_address[1]; threading.Thread(target=srv.serve_forever, daemon=True).start()

def call(path, obj=None):
    req = urllib.request.Request(base + path, json.dumps(obj).encode() if obj is not None else None, {"Content-Type": "application/json"})
    try: r = urllib.request.urlopen(req, timeout=10); return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

print("health:", call("/api/health")[1]["paypal"], "|", call("/api/health")[1]["sepay"])
a = call("/api/deposit", {"channel": "paypal", "lang": "en"})[1]; b = call("/api/deposit", {"channel": "sepay", "lang": "vi"})[1]
print("\n[1] two independent 500,000 VND deposit orders:\n   ", a["id"], a["channel"], a["mode"], "\n   ", b["id"], b["channel"], b["mode"])
print("\n[2] sample instructions for the SePay order (vi / zh / en):")
for l in ("vi", "zh", "en"): print("   [%s] %s" % (l, b["instructions"][l]))
urllib.request.urlopen(base + "/mock/confirm?id=" + a["id"])                          # simulated payer approves on PayPal -> return -> capture
print("\n[3] PayPal order approved + captured by the app")
for action in ("wrong_amount", "pay", "replay", "pay"):
    code, r = call("/mock/sepay/simulate", {"id": b["id"], "action": action})
    print("[4] SePay IPN '%s' -> HTTP %s %s: %s" % (action, code, r["outcome"], r["detail"]))
print("\n[5] merchant view (same list, both channels):")
print("   %-18s %-13s %-9s %12s %-12s %s" % ("order", "channel", "mode", "original VND", "charged", "status"))
for o in reversed(call("/api/orders")[1]):
    print("   %-18s %-13s %-9s %12s %-12s %s" % (o["id"], o["channel"], o["mode"], "{:,}".format(o["amount_vnd"]), o["value"] + " " + o["currency"], o["status"]))
s = call("/api/summary")[1]["all"]
print("   paid orders: %d, original VND of paid orders: %s, by channel (original VND, field vnd_collected): %s" % (s["completed"], "{:,}".format(s["vnd_collected"]), s["by_channel"]))
print("\n[6] gateway event log (newest first):")
for e in call("/api/events")[1]: print("   HTTP %s %-16s %s" % (e["http"], e["outcome"], e["detail"]))
srv.shutdown()
