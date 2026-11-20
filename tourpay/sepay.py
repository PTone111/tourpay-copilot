"""SePay payment gateway (VietQR bank transfer) - sandbox only.

Sources (read 2026-11-20, see README 'SePay sources'):
  https://developer.sepay.vn/vi/cong-thanh-toan/sandbox                          sandbox hosts, credentials
  https://developer.sepay.vn/vi/cong-thanh-toan/API/don-hang/form-thanh-toan    checkout form fields + HMAC-SHA256 signature
  https://developer.sepay.vn/vi/cong-thanh-toan/IPN                              IPN payload, X-Secret-Key header, HTTP 200 ack
Two modes, always labelled:
  MOCK     - no credentials: an offline simulation that feeds IPN-shaped events through the very same verification code.
  SANDBOX  - SEPAY_MERCHANT_ID + SEPAY_SECRET_KEY (+ SEPAY_IPN_SECRET) set: the real checkout form targets pay-sandbox.sepay.vn.
There is no production switch: the checkout host is a constant, and a 'spsk_live_' secret key is refused at start-up.
Official SePay sandbox: a plain BANK_TRANSFER 500,000 VND order and its IPN were verified on 2026-11-20 (docs/evidence/sepay-official-sandbox-20261120.json).
NAPAS_BANK_TRANSFER only produced a sandbox VietQRGlobal QR; cross-border wallet scanning and settlement are NOT verified, and nothing here is production-ready."""
import base64, hashlib, hmac, json, os, re, urllib.parse
from decimal import Decimal

SANDBOX_CHECKOUT_URL = "https://pay-sandbox.sepay.vn/v1/checkout/init"      # constant on purpose: no production host in this code base
MOCK_IPN_SECRET = "mock-ipn-secret-local-demo"                               # not a real secret: only guards the offline simulation
SIGNED_FIELDS = ("order_amount", "merchant", "currency", "operation", "order_description", "order_invoice_number", "customer_id",
                 "payment_method", "success_url", "error_url", "cancel_url")   # order fixed by the docs; do not reorder
AMOUNT_RE = re.compile(r"^\d{1,15}(\.\d{1,4})?$")

class SePayConfigError(Exception):
    pass

class IpnError(Exception):
    def __init__(self, code, outcome, detail, ev=None):
        super().__init__(detail); self.code, self.outcome, self.detail, self.ev = code, outcome, detail, ev

def sign_fields(fields, secret):
    """HMAC-SHA256 over 'name=value' pairs joined by commas, base64. Empty values, 0 and "0" are left out (per the docs)."""
    parts = []
    for name in SIGNED_FIELDS:
        v = fields.get(name)
        if v is None or str(v) in ("", "0"): continue
        parts.append("%s=%s" % (name, v))
    return base64.b64encode(hmac.new(secret.encode(), ",".join(parts).encode(), hashlib.sha256).digest()).decode()

class SePay:
    def __init__(self, merchant_id=None, secret_key=None, ipn_secret=None, public_base=None, ipn_host=None):
        env = os.environ.get
        self.merchant_id = merchant_id if merchant_id is not None else env("SEPAY_MERCHANT_ID", "")
        self.secret_key = secret_key if secret_key is not None else env("SEPAY_SECRET_KEY", "")
        self.ipn_secret = ipn_secret if ipn_secret is not None else env("SEPAY_IPN_SECRET", "")
        self.public_base = (public_base if public_base is not None else env("SEPAY_PUBLIC_BASE_URL", "http://localhost:8080")).rstrip("/")
        host = ipn_host if ipn_host is not None else env("SEPAY_IPN_HOST", "")
        self.ipn_host = ((urllib.parse.urlparse(host).hostname if "://" in host else host.split(":")[0]) or "").lower()
        if self.secret_key.startswith("spsk_live_"):
            raise SePayConfigError("SEPAY_SECRET_KEY looks like a production key (spsk_live_...). This project is sandbox-only; use the sandbox key (spsk_test_...).")
        self.mock = not (self.merchant_id and self.secret_key)

    @property
    def label(self): return "MOCK (simulated)" if self.mock else "SANDBOX (official)"
    @property
    def mode(self): return "SIMULATED" if self.mock else "OFFICIAL SANDBOX"

    # ---- checkout (official sandbox only)
    def checkout_form(self, rec):
        if self.mock: raise SePayConfigError("no SePay sandbox credentials configured: the offline simulation has no checkout form")
        oid = urllib.parse.quote(rec["id"])
        f = {"order_amount": str(rec["amount_vnd"]), "merchant": self.merchant_id, "currency": "VND", "operation": "PURCHASE",
             "order_description": rec["description"][:200], "order_invoice_number": rec["id"], "payment_method": "BANK_TRANSFER",
             "success_url": "%s/sepay/return?order=%s" % (self.public_base, oid), "error_url": "%s/sepay/return?order=%s&result=error" % (self.public_base, oid),
             "cancel_url": "%s/sepay/return?order=%s&result=cancel" % (self.public_base, oid)}
        f["lang"] = "vi" if rec.get("lang") == "vi" else "en"
        f["signature"] = sign_fields(f, self.secret_key)
        return {"action": SANDBOX_CHECKOUT_URL, "fields": f}

    # ---- IPN authentication
    def check_ipn_secret(self, header):
        """'ok' | 'unauthorized' | 'unconfigured'. Real mode accepts only its own configured secret and fails closed without one."""
        expected = MOCK_IPN_SECRET if self.mock else self.ipn_secret
        if not expected: return "unconfigured"
        if not header: return "unauthorized"
        return "ok" if hmac.compare_digest(header.encode("utf-8"), expected.encode("utf-8")) else "unauthorized"

    # ---- offline simulation: an IPN-shaped event (field names as in the documented example)
    def mock_payload(self, rec, txn_id, amount=None):
        amt = str(rec["amount_vnd"] if amount is None else amount)
        return json.dumps({"timestamp": 0, "notification_type": "ORDER_PAID",
                           "order": {"id": "sim-" + txn_id, "order_id": "SIM" + txn_id.upper(), "order_status": "CAPTURED", "order_currency": "VND",
                                     "order_amount": amt + ".00", "order_invoice_number": rec["id"], "custom_data": [], "order_description": rec["description"]},
                           "transaction": {"id": "sim-" + txn_id, "payment_method": "BANK_TRANSFER", "transaction_id": txn_id, "transaction_type": "PAYMENT",
                                           "transaction_status": "APPROVED", "transaction_amount": amt, "transaction_currency": "VND"},
                           "customer": {"customer_id": ""}}).encode()

def _amount(v, what):
    if isinstance(v, bool) or not isinstance(v, (str, int)) or not AMOUNT_RE.match(str(v)):
        raise IpnError(400, "bad_request", "%s is not a plain non-negative amount" % what)
    return Decimal(str(v))

def _text(v, what, n=100):
    if isinstance(v, int) and not isinstance(v, bool): v = str(v)
    if not isinstance(v, str) or not v.strip() or len(v) > n: raise IpnError(400, "bad_request", "%s missing or invalid" % what)
    return v.strip()

def parse_ipn(body):
    """Shape/status validation only (no order lookup, no state). Returns the few fields we use; raises IpnError.
    Anything else in the payload (card data etc.) is dropped here and never stored."""
    try: j = json.loads(body if isinstance(body, (str, bytes)) and body else "null")
    except Exception: raise IpnError(400, "bad_request", "body is not JSON")
    if not isinstance(j, dict): raise IpnError(400, "bad_request", "body is not a JSON object")
    ntype, order, txn = j.get("notification_type"), j.get("order"), j.get("transaction")
    if ntype not in ("ORDER_PAID", "TRANSACTION_VOID"): raise IpnError(400, "bad_request", "unknown notification_type")
    if not isinstance(order, dict) or not isinstance(txn, dict): raise IpnError(400, "bad_request", "order/transaction missing")
    ev = {"notification_type": ntype, "invoice": _text(order.get("order_invoice_number"), "order.order_invoice_number"),
          "txn_id": _text(txn.get("transaction_id"), "transaction.transaction_id")}
    ev["event_key"] = "%s:%s" % (ntype, ev["txn_id"])
    ev["order_amount"], ev["txn_amount"] = _amount(order.get("order_amount"), "order.order_amount"), _amount(txn.get("transaction_amount"), "transaction.transaction_amount")
    ev["order_currency"], ev["txn_currency"] = str(order.get("order_currency")), str(txn.get("transaction_currency"))
    if ntype == "ORDER_PAID" and not (order.get("order_status") == "CAPTURED" and txn.get("transaction_status") == "APPROVED"
                                      and txn.get("transaction_type", "PAYMENT") == "PAYMENT"):
        raise IpnError(422, "not_paid", "order/transaction status is not CAPTURED/APPROVED payment", ev)
    return ev
