"""Deterministic tools the agent can call. Money maths is done here, never by the language model."""
import json, os, threading, time, uuid
from decimal import Decimal
from . import fx
from .i18n import t
from .paypal_client import PayPal, PayPalError
from .sepay import SePay, IpnError, parse_ipn, MOCK_IPN_SECRET

DEMO_LIMIT_VND = 50_000_000
# Probed against the real PayPal sandbox on 2026-10-31: these 12 were accepted; CNY was rejected (CURRENCY_NOT_SUPPORTED).
EVENT_LOG_MAX = 200
DEPOSIT_VND = 500_000                    # the demo scenario: a homestay deposit
CHANNELS = ("paypal", "sepay")
PAYPAL_CURRENCIES = {"USD", "EUR", "GBP", "AUD", "CAD", "SGD", "HKD", "JPY", "THB", "TWD", "MYR", "PHP"}

class Store:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.events_path = os.path.splitext(path)[0] + ".events.json"
        try:
            with open(path) as f: self.orders = json.load(f)
        except Exception: self.orders = {}
        try:
            with open(self.events_path) as f: self.events = json.load(f)
        except Exception: self.events = []
    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "w") as f: json.dump(self.orders, f, indent=1, ensure_ascii=False)
    def save_events(self):
        del self.events[:-EVENT_LOG_MAX]
        os.makedirs(os.path.dirname(self.events_path) or ".", exist_ok=True)
        with open(self.events_path, "w") as f: json.dump(self.events, f, indent=1, ensure_ascii=False)

class Tools:
    def __init__(self, paypal: PayPal, store: Store, sepay: SePay = None):
        self.pp, self.store = paypal, store
        self.sepay = sepay if sepay is not None else SePay("", "", "")      # default: offline simulation, never reads the environment
        self._last_sim = {}                                                   # invoice -> last simulated 'pay' body (for the replay button)

    # ---- helpers
    def _channel(self, o): return o.get("channel", "paypal")                  # records from before SePay have no channel: they are PayPal
    def _is_mock(self, o): return bool(o.get("mock"))
    def _mode(self, o): return "SIMULATED" if self._is_mock(o) else "OFFICIAL SANDBOX"

    def quote_price(self, amount_vnd, currency="USD", lang="en"):
        q = fx.quote(amount_vnd, currency)
        q["text"] = t("quote", lang, vnd="{:,}".format(q["amount_vnd"]), value=q["value"], cur=q["currency"], rate="{:,}".format(q["vnd_per_unit"]), src=q["rate_source"])
        return q

    def create_payment(self, amount_vnd, currency="USD", description="Tourist payment", lang="en"):
        amount_vnd = int(amount_vnd)
        if amount_vnd <= 0: raise ValueError("amount must be positive")
        if amount_vnd > DEMO_LIMIT_VND: return {"error": "too_big", "text": t("too_big", lang, limit="{:,}".format(DEMO_LIMIT_VND))}
        currency = currency.upper()
        warn = ""
        if currency not in PAYPAL_CURRENCIES:
            warn, currency = t("usd_fallback", lang), "USD"
        q = fx.quote(amount_vnd, currency)
        if Decimal(q["value"]) <= 0:
            return {"error": "too_small", "text": t("too_small", lang, vnd="{:,}".format(amount_vnd), value=q["value"], cur=currency)}
        ref = "tp-" + uuid.uuid4().hex[:16]
        o = self.pp.create_order(q["value"], currency, description, ref)
        rec = {"id": o["id"], "ref": ref, "amount_vnd": amount_vnd, "currency": currency, "value": q["value"], "vnd_per_unit": q["vnd_per_unit"],
               "rate_source": q["rate_source"], "description": description, "status": o["status"], "approve_url": o["approve_url"], "mock": o.get("mock", False),
               "created": int(time.time()), "lang": lang, "channel": "paypal"}
        with self.store.lock:
            self.store.orders[o["id"]] = rec; self.store.save()
        rec["text"] = warn + t("created", lang, vnd="{:,}".format(amount_vnd), value=q["value"], cur=currency, oid=o["id"], url=o["approve_url"])
        return rec

    def check_payment(self, order_id, lang="en"):
        known = self.store.orders.get(order_id)
        if known and self._channel(known) != "paypal":                   # SePay orders are settled by IPN only; nothing to ask PayPal
            return {"id": order_id, "status": known["status"], "text": t("status", lang, oid=order_id, status=known["status"])}
        st = self.pp.get_order(order_id)
        with self.store.lock:
            o = self.store.orders.get(order_id)
            if o and o["status"] != "REFUNDED":          # PayPal still reports a refunded order's ORDER as COMPLETED
                o["status"] = st["status"]
                if st["status"] == "COMPLETED":          # a finished capture seen by a status query (e.g. PENDING earlier) counts as paid, once
                    if st.get("capture_id"): o["capture_id"] = st["capture_id"]
                    if not o.get("paid_at"): o.update(paid_at=int(time.time()), paid_via="paypal")
                self.store.save()
            shown = o["status"] if o else st["status"]
        return {"id": order_id, "status": shown, "text": t("status", lang, oid=order_id, status=shown)}

    def capture_payment(self, order_id, lang="en"):
        known = self.store.orders.get(order_id)
        if known and self._channel(known) != "paypal":
            return {"id": order_id, "status": known["status"], "text": t("not_paypal", lang, oid=order_id)}
        if known and known.get("paid_at"):                                # one business order is settled once
            return {"id": order_id, "status": known["status"], "text": t("already_paid", lang, oid=order_id)}
        st = self.pp.get_order(order_id)
        if st["status"] != "APPROVED":
            return {"id": order_id, "status": st["status"], "text": t("need_approval", lang, oid=order_id, status=st["status"])}
        c = self.pp.capture(order_id)
        with self.store.lock:
            if order_id in self.store.orders:
                o = self.store.orders[order_id]
                if not o.get("paid_at"):
                    o.update(status=c["status"], capture_id=c.get("capture_id"))
                    if c["status"] == "COMPLETED": o.update(paid_at=int(time.time()), paid_via="paypal")   # only a finished capture counts as paid
                self.store.save()
        if c["status"] != "COMPLETED":                                    # PENDING etc.: not received yet, do not say so
            return {**c, "text": t("status", lang, oid=order_id, status=c["status"])}
        return {**c, "text": t("captured", lang, oid=order_id, status=c["status"], cap=c.get("capture_id"))}

    def refund_preview(self, order_id):
        """Read-only: the stored order if it can be refunded now, else None. Never calls PayPal."""
        o = self.store.orders.get(order_id)
        if not o: raise PayPalError("unknown order")
        if self._channel(o) != "paypal": raise PayPalError("not a PayPal order")
        return o if (o["status"] == "COMPLETED" and o.get("capture_id")) else None

    def refund_payment(self, order_id, lang="en"):
        o = self.store.orders.get(order_id)
        if not o: raise PayPalError("unknown order")
        if self._channel(o) != "paypal": raise PayPalError("not a PayPal order")
        if o["status"] != "COMPLETED" or not o.get("capture_id"):
            return {"id": order_id, "status": o["status"], "text": t("cannot_refund", lang, oid=order_id, status=o["status"])}
        r = self.pp.refund(o["capture_id"])
        with self.store.lock:
            o.update(status="REFUNDED", refund_id=r.get("id")); self.store.save()
        return {"id": order_id, "status": "REFUNDED", "refund_id": r.get("id"),
                "text": t("refunded", lang, oid=order_id, value=o["value"], cur=o["currency"], rid=r.get("id"))}

    def summary(self):
        """Merchant reconciliation: today (Vietnam time, UTC+7) and all-time."""
        from datetime import datetime, timedelta, timezone
        vn = timezone(timedelta(hours=7)); today = datetime.now(vn).date(); orders = self.list_orders()
        def agg(os_):
            done = [o for o in os_ if o["status"] == "COMPLETED"]; ref = [o for o in os_ if o["status"] == "REFUNDED"]
            def by(lst):
                d = {}
                for o in lst: d[o["currency"]] = d.get(o["currency"], Decimal(0)) + Decimal(o["value"])
                return {k: float(v) for k, v in d.items()}
            chan = {c: {"orders": sum(o["channel"] == c for o in os_), "completed": sum(o["channel"] == c for o in done),
                        "vnd_collected": sum(o["amount_vnd"] for o in done if o["channel"] == c)} for c in CHANNELS}
            return {"orders": len(os_), "completed": len(done), "refunded": len(ref), "pending": len(os_) - len(done) - len(ref),
                    "vnd_collected": sum(o["amount_vnd"] for o in done), "collected_by_currency": by(done), "refunded_by_currency": by(ref), "by_channel": chan}
        return {"date": str(today), "timezone": "UTC+7 (Vietnam)", "today": agg([o for o in orders if datetime.fromtimestamp(o["created"], vn).date() == today]), "all": agg(orders)}

    def export_csv(self):
        import csv, io
        from datetime import datetime, timedelta, timezone
        vn = timezone(timedelta(hours=7)); buf = io.StringIO(); w = csv.writer(buf)
        w.writerow(["order_id", "created_vn_time", "amount_vnd", "currency", "charged", "vnd_per_unit", "rate_source", "status", "capture_id", "refund_id", "description", "channel", "mode"])
        for o in reversed(self.list_orders()):
            w.writerow([o["id"], datetime.fromtimestamp(o["created"], vn).strftime("%Y-%m-%d %H:%M:%S"), o["amount_vnd"], o["currency"], o["value"],
                        o["vnd_per_unit"], o["rate_source"], o["status"], o.get("capture_id", ""), o.get("refund_id", ""), o["description"], o["channel"], o["mode"]])
        return buf.getvalue()

    def receipt(self, order_id, lang="en"):
        o = self.store.orders.get(order_id)
        if not o: raise PayPalError("unknown order")
        return t("receipt", lang, oid=o["id"], vnd="{:,}".format(o["amount_vnd"]), value=o["value"], cur=o["currency"], status=o["status"],
                 rate="{:,}".format(o["vnd_per_unit"]), src=o["rate_source"])

    def payment_options(self, lang="en"):
        return t("options", lang)

    def list_orders(self):
        """Orders whose own channel is in its current mode (a mock PayPal order is hidden once real PayPal credentials are set, and vice versa;
        each channel is judged separately). Rows carry `channel` and `mode` so the merchant can tell them apart."""
        def live(o): return self._is_mock(o) == (self.sepay.mock if self._channel(o) == "sepay" else self.pp.mock)
        rows = [{**o, "channel": self._channel(o), "mode": self._mode(o)} for o in self.store.orders.values() if live(o)]
        return sorted(rows, key=lambda o: -o["created"])

    def list_events(self):
        """Gateway events received for the current SePay mode, newest first (audit trail of accepted / duplicate / rejected IPNs)."""
        return [e for e in reversed(self.store.events) if e.get("mock") == self.sepay.mock]

    # ---- deposits: the same business scenario on either channel
    def _instructions(self, rec):
        mode = {l: (t("mode_sim", l) if rec["mock"] else t("mode_real", l, ch="SePay" if rec["channel"] == "sepay" else "PayPal")) for l in ("vi", "zh", "en")}
        key = ("deposit_sepay_sim" if rec["mock"] else "deposit_sepay_real") if rec["channel"] == "sepay" else "deposit_paypal"
        return {l: t(key, l, vnd="{:,}".format(rec["amount_vnd"]), oid=rec["id"], mode=mode[l], value=rec["value"], cur=rec["currency"]) for l in ("vi", "zh", "en")}

    def create_deposit(self, channel, amount_vnd=DEPOSIT_VND, lang="en"):
        """One deposit order = one channel. The merchant picks PayPal (sandbox/mock) or SePay VietQR (sandbox/mock) per order."""
        if channel not in CHANNELS: raise ValueError("channel must be one of: " + ", ".join(CHANNELS))
        if isinstance(amount_vnd, bool) or not isinstance(amount_vnd, int) or amount_vnd <= 0: raise ValueError("amount_vnd must be a positive whole number")
        if amount_vnd > DEMO_LIMIT_VND: raise ValueError("amount is above the demo limit (%s VND)" % "{:,}".format(DEMO_LIMIT_VND))
        lang = lang if lang in ("vi", "zh", "en") else "en"
        desc = "Homestay deposit (VND %s)" % "{:,}".format(amount_vnd)
        if channel == "paypal":
            r = self.create_payment(amount_vnd, "USD", desc, lang)
            if "id" not in r: raise ValueError(r.get("text", "could not create the order"))
            rec = self.store.orders[r["id"]]; pay_url = rec["approve_url"]
        else:
            inv = "TP-DEP-" + uuid.uuid4().hex[:10].upper()
            pay_url = ("/mock/sepay?id=" if self.sepay.mock else "/sepay/checkout?id=") + inv
            rec = {"id": inv, "ref": inv, "channel": "sepay", "amount_vnd": amount_vnd, "currency": "VND", "value": str(amount_vnd), "vnd_per_unit": 1,
                   "rate_source": "n/a (VND)", "description": desc, "status": "PENDING", "approve_url": pay_url, "mock": self.sepay.mock,
                   "created": int(time.time()), "lang": lang}
            with self.store.lock:
                self.store.orders[inv] = rec; self.store.save()
        ins = self._instructions(rec)
        return {**{k: rec[k] for k in ("id", "channel", "amount_vnd", "currency", "value", "status", "mock", "created", "lang", "description")},
                "mode": self._mode(rec), "pay_url": pay_url, "instructions": ins, "text": ins[lang]}

    # ---- SePay IPN: the ONLY thing that can mark a SePay order paid
    def _log_event(self, code, outcome, detail, ev=None):
        e = {"ts": int(time.time()), "mock": self.sepay.mock, "http": code, "outcome": outcome, "detail": detail[:200], "invoice": (ev or {}).get("invoice"),
             "event_key": (ev or {}).get("event_key"), "notification_type": (ev or {}).get("notification_type"),
             "amount": str((ev or {}).get("txn_amount")) if ev and ev.get("txn_amount") is not None else None, "currency": (ev or {}).get("txn_currency")}
        with self.store.lock:
            self.store.events.append(e); self.store.save_events()
        return code, {"success": outcome in ("accepted", "duplicate", "already_settled", "ignored"), "outcome": outcome, "detail": detail[:200]}

    def process_sepay_ipn(self, secret_header, body):
        """Authenticate -> validate shape -> match our order -> check currency and exact amount -> settle at most once.
        HTTP-style result (code, body): 200 = received (accepted / duplicate / already_settled / ignored); 4xx/503 = refused, order untouched."""
        auth = self.sepay.check_ipn_secret(secret_header)
        if auth == "unconfigured": return self._log_event(503, "ipn_not_configured", "SEPAY_IPN_SECRET is not set; every IPN is refused")
        if auth != "ok": return self._log_event(401, "unauthorized", "missing or wrong X-Secret-Key")
        try: ev = parse_ipn(body)
        except IpnError as e: return self._log_event(e.code, e.outcome, e.detail, e.ev)
        if ev["notification_type"] != "ORDER_PAID":
            return self._log_event(200, "ignored", "%s is not processed by this demo (no refunds or voids)" % ev["notification_type"], ev)
        with self.store.lock:                                               # check-and-settle is one atomic step: concurrent duplicates settle once
            o = self.store.orders.get(ev["invoice"])
            if not o or self._channel(o) != "sepay" or self._is_mock(o) != self.sepay.mock:
                code, out, detail = 404, "unknown_order", "no SePay order with this order_invoice_number"
            elif ev["order_currency"] != "VND" or ev["txn_currency"] != "VND" or o["currency"] != "VND" \
                    or ev["order_amount"] != Decimal(o["amount_vnd"]) or ev["txn_amount"] != Decimal(o["amount_vnd"]):
                code, out, detail = 409, "amount_mismatch", "currency or amount differs from the order (%s VND)" % o["amount_vnd"]
            elif o["status"] == "COMPLETED":
                code, out, detail = (200, "duplicate", "this event was already applied") if o.get("settle_event") == ev["event_key"] \
                    else (200, "already_settled", "order was already paid by another event; not counted again, review in the gateway")
            else:
                o.update(status="COMPLETED", paid_at=int(time.time()), paid_via="sepay", settle_event=ev["event_key"], sepay_transaction_id=ev["txn_id"])
                self.store.save()
                code, out, detail = 200, "accepted", "order marked paid"
        return self._log_event(code, out, detail, ev)

    def simulate_sepay(self, invoice, action):
        """Offline simulation only (refused in sandbox mode): builds an IPN-shaped event and sends it through process_sepay_ipn with the local mock secret."""
        if not self.sepay.mock: raise PermissionError("simulation is disabled when SePay sandbox credentials are configured")
        o = self.store.orders.get(invoice)
        if not o or self._channel(o) != "sepay" or not self._is_mock(o): raise KeyError(invoice)
        if action == "replay":
            body = self._last_sim.get(invoice)
            if body is None: return 409, {"success": False, "outcome": "nothing_to_replay", "detail": "send a payment first"}
        elif action in ("pay", "wrong_amount"):
            txn = "SIM" + uuid.uuid4().hex[:12]
            amt = o["amount_vnd"] + (1000 if action == "wrong_amount" else 0)
            body = self.sepay.mock_payload(o, txn, amt)
            if action == "pay": self._last_sim[invoice] = body
        else: raise ValueError("action must be pay, replay or wrong_amount")
        return self.process_sepay_ipn(MOCK_IPN_SECRET, body)
