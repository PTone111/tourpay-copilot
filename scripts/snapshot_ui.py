#!/usr/bin/env python3
"""Write a self-contained HTML snapshot of the REAL UI (static/index.html) filled with the live API responses of a running TourPay,
so it can be screenshotted headlessly (the live page loads its data after the 'load' event, which a one-shot screenshot misses).
It creates one extra pending SePay deposit on the running server to show the instruction panel. Local only; no external calls.
Usage: python3 scripts/snapshot_ui.py http://127.0.0.1:8080 out.html"""
import json, os, sys, urllib.parse, urllib.request
base, out = sys.argv[1].rstrip("/"), sys.argv[2]
if urllib.parse.urlparse(base).hostname not in ("127.0.0.1", "localhost"): sys.exit("local servers only")
def get(path): return json.load(urllib.request.urlopen(base + path, timeout=10))
dep = json.load(urllib.request.urlopen(urllib.request.Request(base + "/api/deposit", json.dumps({"channel": "sepay", "lang": "vi"}).encode(), {"Content-Type": "application/json"}), timeout=10))
data = {p: get(p) for p in ("/api/health", "/api/orders", "/api/summary", "/api/events")}; data["/api/deposit"] = dep
html = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "index.html"), encoding="utf-8").read()
pre = "<script>const __D=%s;window.fetch=(u,o)=>Promise.resolve({ok:true,json:()=>Promise.resolve(__D[String(u).split('?')[0]])});</script>" % json.dumps(data).replace("</", "<\\/")
post = "<script>document.querySelector('#dc').onclick();setTimeout(()=>{},0)</script>"
html = html.replace("<main>", pre + "<main>", 1).replace("</script></body>", "</script>" + post + "</body>", 1)
html = html.replace("setInterval(()=>{orders();summary();events()},4000);", "")
open(out, "w", encoding="utf-8").write(html); print("wrote", out)
