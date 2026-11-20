#!/usr/bin/env python3
"""Send ONE IPN-shaped test event to a locally running TourPay (default http://127.0.0.1:8080/sepay/ipn).
Use it to exercise the IPN endpoint: correct payment, a repeat (same --txn), a wrong --amount, an unknown --invoice, a bad --secret.
It only talks to localhost; it never contacts SePay. In offline-simulation mode the default secret is the app's built-in mock secret;
in sandbox mode set SEPAY_IPN_SECRET (the IPN secret you chose in the SePay dashboard) in the environment or pass --secret."""
import argparse, json, os, sys, urllib.error, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tourpay.sepay import MOCK_IPN_SECRET

ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
ap.add_argument("--invoice", required=True, help="order id shown in the app, e.g. TP-DEP-1A2B3C4D5E")
ap.add_argument("--amount", default="500000", help="VND amount to claim (default 500000)")
ap.add_argument("--txn", default="LOCAL-TEST-0001", help="transaction_id: reuse it to send a duplicate")
ap.add_argument("--secret", default=os.environ.get("SEPAY_IPN_SECRET") or MOCK_IPN_SECRET)
ap.add_argument("--url", default="http://127.0.0.1:8080/sepay/ipn")
a = ap.parse_args()
host = urllib.parse.urlparse(a.url).hostname
if host not in ("127.0.0.1", "localhost", "::1"): sys.exit("refusing: this helper only posts to localhost (got %s)" % host)
body = {"timestamp": 0, "notification_type": "ORDER_PAID",
        "order": {"id": "local-test", "order_id": "LOCALTEST", "order_status": "CAPTURED", "order_currency": "VND", "order_amount": a.amount + ".00",
                  "order_invoice_number": a.invoice, "custom_data": [], "order_description": "local IPN test"},
        "transaction": {"id": "local-test", "payment_method": "BANK_TRANSFER", "transaction_id": a.txn, "transaction_type": "PAYMENT",
                        "transaction_status": "APPROVED", "transaction_amount": a.amount, "transaction_currency": "VND"},
        "customer": {"customer_id": ""}}
req = urllib.request.Request(a.url, json.dumps(body).encode(), {"Content-Type": "application/json", "X-Secret-Key": a.secret}, method="POST")
try: r = urllib.request.urlopen(req, timeout=10); code, raw = r.status, r.read()
except urllib.error.HTTPError as e: code, raw = e.code, e.read()
print("HTTP", code, raw.decode())
