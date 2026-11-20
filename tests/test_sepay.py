"""SePay VietQR channel: signing, deposit orders, IPN verification, settle-once, mock/sandbox labelling, HTTP surface.
All offline. The IPN payload shape follows https://developer.sepay.vn/vi/cong-thanh-toan/IPN (see README, 'SePay sources')."""
import copy, json, os, sys, tempfile, threading, unittest, http.client, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from http.server import ThreadingHTTPServer
from tourpay import fx
from tourpay.agent import Agent
from tourpay.paypal_client import PayPal
from tourpay.sepay import SePay, SePayConfigError, sign_fields, MOCK_IPN_SECRET, SANDBOX_CHECKOUT_URL
from tourpay.server import make_handler
from tourpay.tools import Store, Tools

_orig_rates = fx.rates
def setUpModule():                      # patch only while this module runs, so other test modules' FX stubs are untouched
    fx.rates = lambda: ({"USD": 1.0, "VND": 25000.0, "EUR": 0.9, "JPY": 150.0}, "test")
def tearDownModule():
    fx.rates = _orig_rates

REAL = dict(merchant_id="MERCHANT_123", secret_key="spsk_test_dummysecret", ipn_secret="ipn-secret-for-tests")

def make(sepay=None, path=None):
    pp = PayPal("", "")
    store = Store(path or os.path.join(tempfile.mkdtemp(), "o.json"))
    sp = sepay or SePay("", "", "")
    tools = Tools(pp, store, sepay=sp)
    return pp, sp, tools

def ipn(invoice, amount="500000", txn="txn-0001", **over):
    """An IPN body shaped like the documented ORDER_PAID example, for our VND bank-transfer deposit."""
    p = {"timestamp": 1757058220, "notification_type": "ORDER_PAID",
         "order": {"id": "e2c195be-c721-47eb-b323-99ab24e52d85", "order_id": "NPSETVI00101000042R", "order_status": "CAPTURED",
                   "order_currency": "VND", "order_amount": amount + ".00", "order_invoice_number": invoice, "custom_data": [],
                   "order_description": "Homestay deposit"},
         "transaction": {"id": "384c66dd-41e6-4316-a544-b4141682595c", "payment_method": "BANK_TRANSFER", "transaction_id": txn,
                         "transaction_type": "PAYMENT", "transaction_date": "2026-11-20 10:00:15", "transaction_status": "APPROVED",
                         "transaction_amount": amount, "transaction_currency": "VND"},
         "customer": {"id": "bae12d2f-0580-4669-8841-cc35cf671613", "customer_id": ""}}
    for k, v in over.items():
        sect, _, field = k.partition("__")
        if field: p[sect][field] = v
        else: p[sect] = v
    return json.dumps(p).encode()

class Signing(unittest.TestCase):
    def test_matches_independent_openssl_vector(self):
        # expected value produced with: printf ... | openssl dgst -sha256 -hmac KEY -binary | base64
        f = {"merchant": "MERCHANT_123", "currency": "VND", "operation": "PURCHASE", "order_amount": "500000", "order_description": "Homestay deposit",
             "order_invoice_number": "TP-DEP-0001", "payment_method": "BANK_TRANSFER", "success_url": "https://example.test/ok"}
        self.assertEqual(sign_fields(f, "spsk_test_dummysecret"), "3yai8jpvjEsaC1jI8r2SQcfrhXlOO1ZIH7WUbAe8sHo=")
    def test_empty_and_zero_values_are_left_out_and_unknown_fields_ignored(self):
        base = {"merchant": "M", "currency": "VND", "operation": "PURCHASE", "order_amount": "500000", "order_description": "d", "order_invoice_number": "I"}
        s = sign_fields(base, "k")
        self.assertEqual(s, sign_fields({**base, "customer_id": "", "error_url": "0", "cancel_url": 0, "lang": "vi", "signature": "x"}, "k"))
        self.assertNotEqual(s, sign_fields({**base, "order_amount": "500001"}, "k"))

class Config(unittest.TestCase):
    def test_no_credentials_is_mock(self):
        sp = SePay("", "", ""); self.assertTrue(sp.mock); self.assertEqual(sp.label, "MOCK (simulated)")
    def test_credentials_make_official_sandbox(self):
        sp = SePay(**REAL); self.assertFalse(sp.mock); self.assertEqual(sp.label, "SANDBOX (official)")
    def test_live_key_is_refused(self):
        with self.assertRaises(SePayConfigError): SePay("MERCHANT_123", "spsk_live_abc", "x")
    def test_checkout_form_is_signed_and_points_only_at_sandbox(self):
        sp = SePay(**REAL, public_base="https://abc.example")
        _, _, tools = make(sp)
        rec = tools.create_deposit("sepay", 500000, "vi")
        form = sp.checkout_form(rec)
        self.assertEqual(form["action"], SANDBOX_CHECKOUT_URL); self.assertEqual(SANDBOX_CHECKOUT_URL, "https://pay-sandbox.sepay.vn/v1/checkout/init")
        f = form["fields"]
        self.assertEqual((f["merchant"], f["currency"], f["operation"], f["order_amount"], f["order_invoice_number"], f["payment_method"]),
                         ("MERCHANT_123", "VND", "PURCHASE", "500000", rec["id"], "BANK_TRANSFER"))
        self.assertEqual(f["success_url"], "https://abc.example/sepay/return?order=" + rec["id"])
        self.assertEqual(f["signature"], sign_fields(f, REAL["secret_key"]))
        self.assertNotIn(REAL["secret_key"], json.dumps(form))
    def test_mock_has_no_checkout_form(self):
        _, sp, tools = make()
        with self.assertRaises(SePayConfigError): sp.checkout_form(tools.create_deposit("sepay", 500000, "en"))

class Deposits(unittest.TestCase):
    def test_two_independent_deposits_one_per_channel(self):
        pp, sp, tools = make()
        a = tools.create_deposit("paypal", 500000, "en"); b = tools.create_deposit("sepay", 500000, "vi")
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual((a["channel"], a["amount_vnd"], a["currency"], a["mock"]), ("paypal", 500000, "USD", True))
        self.assertEqual((b["channel"], b["amount_vnd"], b["currency"], b["value"], b["status"], b["mock"]), ("sepay", 500000, "VND", "500000", "PENDING", True))
        self.assertEqual(len(tools.list_orders()), 2)
    def test_bad_channel_and_amounts_are_refused(self):
        _, _, tools = make()
        for args in (("card", 500000), ("sepay", 0), ("sepay", -5), ("paypal", 10 ** 12)):
            with self.assertRaises(ValueError): tools.create_deposit(*args, "en")
        self.assertEqual(tools.list_orders(), [])
    def test_instructions_in_three_languages_name_channel_amount_and_mode(self):
        _, _, tools = make()
        for ch, name in (("sepay", "VietQR"), ("paypal", "PayPal")):
            ins = tools.create_deposit(ch, 500000, "vi")["instructions"]
            self.assertEqual(set(ins), {"vi", "zh", "en"})
            for lang, mark in (("vi", "MÔ PHỎNG"), ("zh", "模拟"), ("en", "SIMULATED")):
                self.assertIn(name, ins[lang]); self.assertIn("500,000", ins[lang]); self.assertIn(mark, ins[lang])
        self.assertIn("Đặt cọc", tools.create_deposit("sepay", 500000, "vi")["instructions"]["vi"])
        self.assertIn("订金", tools.create_deposit("sepay", 500000, "zh")["instructions"]["zh"])
    def test_simulated_sepay_instructions_say_click_simulated_payment_not_scan_with_a_bank_app(self):
        _, _, tools = make()
        ins = tools.create_deposit("sepay", 500000, "vi")["instructions"]
        for lang, click in (("vi", "bấm"), ("zh", "点击"), ("en", "click")):
            self.assertIn(click, ins[lang]); self.assertIn("Pay exactly 500,000 VND", ins[lang])
            for bad in ("quét mã VietQR", "扫描", "scan the VietQR", "banking app and pay", "用银行 App 扫"): self.assertNotIn(bad, ins[lang])
    def test_official_sandbox_sepay_instructions_follow_the_test_page_only(self):
        _, _, tools = make(SePay(**REAL))
        ins = tools.create_deposit("sepay", 500000, "vi")["instructions"]
        for lang, mark in (("vi", "trang thử nghiệm sandbox"), ("zh", "沙盒测试页"), ("en", "sandbox test page")):
            self.assertIn(mark, ins[lang]); self.assertNotIn("Pay exactly", ins[lang])
            for bad in ("quét mã VietQR", "扫描", "scan the VietQR", "banking app and pay"): self.assertNotIn(bad, ins[lang])
    def test_real_sandbox_instructions_say_official_sandbox_not_simulated(self):
        _, _, tools = make(SePay(**REAL))
        ins = tools.create_deposit("sepay", 500000, "en")["instructions"]["en"]
        self.assertIn("OFFICIAL SANDBOX", ins); self.assertNotIn("SIMULATED", ins)

class IpnAcceptance(unittest.TestCase):
    def setUp(self):
        self.pp, self.sp, self.tools = make(); self.o = self.tools.create_deposit("sepay", 500000, "vi"); self.inv = self.o["id"]
    def send(self, body, secret=MOCK_IPN_SECRET): return self.tools.process_sepay_ipn(secret, body)
    def order(self): return self.tools.store.orders[self.inv]
    def test_correct_payment_settles_once_with_channel_and_vnd(self):
        code, r = self.send(ipn(self.inv))
        self.assertEqual((code, r["outcome"]), (200, "accepted"))
        o = self.order()
        self.assertEqual((o["status"], o["paid_via"], o["amount_vnd"], o["settle_event"]), ("COMPLETED", "sepay", 500000, "ORDER_PAID:txn-0001"))
        self.assertTrue(o["paid_at"])
        s = self.tools.summary()["all"]
        self.assertEqual((s["completed"], s["vnd_collected"]), (1, 500000))
        self.assertEqual(s["by_channel"]["sepay"], {"orders": 1, "completed": 1, "vnd_collected": 500000})
    def test_same_event_again_is_acknowledged_but_never_settles_twice(self):
        self.send(ipn(self.inv)); before = copy.deepcopy(self.order())
        code, r = self.send(ipn(self.inv))
        self.assertEqual((code, r["outcome"]), (200, "duplicate")); self.assertEqual(self.order(), before)
        self.assertEqual(self.tools.summary()["all"]["vnd_collected"], 500000)
    def test_second_different_transaction_for_a_settled_order_is_not_counted(self):
        self.send(ipn(self.inv)); before = copy.deepcopy(self.order())
        code, r = self.send(ipn(self.inv, txn="txn-0002"))
        self.assertEqual((code, r["outcome"]), (200, "already_settled")); self.assertEqual(self.order(), before)
        self.assertEqual(self.tools.summary()["all"]["vnd_collected"], 500000)
        self.assertEqual(self.tools.list_events()[0]["outcome"], "already_settled")      # flagged for the merchant to review
    def test_wrong_amount_is_rejected_and_does_not_poison_the_order(self):
        for body in (ipn(self.inv, "499000"), ipn(self.inv, "500000", order__order_amount="1000.00"), ipn(self.inv, "500000", transaction__transaction_amount="1"),
                     ipn(self.inv, "500000", transaction__transaction_amount="500000.5")):
            code, r = self.send(body); self.assertEqual((code, r["outcome"]), (409, "amount_mismatch"))
            self.assertEqual(self.order()["status"], "PENDING")
        self.assertEqual(self.tools.summary()["all"]["vnd_collected"], 0)
        self.assertEqual(self.send(ipn(self.inv))[1]["outcome"], "accepted")               # a later correct event still settles
    def test_wrong_currency_or_unpaid_status_is_rejected(self):
        for body, out in ((ipn(self.inv, order__order_currency="USD"), "amount_mismatch"), (ipn(self.inv, transaction__transaction_currency="USD"), "amount_mismatch"),
                           (ipn(self.inv, order__order_status="CANCELLED"), "not_paid"), (ipn(self.inv, transaction__transaction_status="DECLINED"), "not_paid")):
            code, r = self.send(body); self.assertEqual((code, r["outcome"]), (422 if out == "not_paid" else 409, out)); self.assertEqual(self.order()["status"], "PENDING")
    def test_unknown_order_is_rejected_and_creates_nothing(self):
        n = len(self.tools.store.orders)
        code, r = self.send(ipn("TP-DEP-DOESNOTEXIST")); self.assertEqual((code, r["outcome"]), (404, "unknown_order"))
        self.assertEqual(len(self.tools.store.orders), n)
    def test_paypal_order_id_cannot_be_settled_through_sepay(self):
        pay = self.tools.create_deposit("paypal", 500000, "en")
        code, r = self.send(ipn(pay["id"])); self.assertEqual((code, r["outcome"]), (404, "unknown_order"))
        self.assertEqual(self.tools.store.orders[pay["id"]]["status"], "CREATED")
    def test_missing_or_wrong_secret_is_refused_before_anything_is_read(self):
        for s in (None, "", "wrong", MOCK_IPN_SECRET + "x"):
            code, r = self.send(ipn(self.inv), s); self.assertEqual((code, r["outcome"]), (401, "unauthorized"))
        self.assertEqual(self.order()["status"], "PENDING")
    def test_sandbox_mode_without_ipn_secret_fails_closed(self):
        _, sp, tools = make(SePay("MERCHANT_123", "spsk_test_dummysecret", ""))
        inv = tools.create_deposit("sepay", 500000, "en")["id"]
        for s in ("", None, MOCK_IPN_SECRET, "anything"):
            code, r = tools.process_sepay_ipn(s, ipn(inv)); self.assertEqual((code, r["outcome"]), (503, "ipn_not_configured"))
        self.assertEqual(tools.store.orders[inv]["status"], "PENDING")
    def test_sandbox_mode_accepts_only_its_own_secret(self):
        _, sp, tools = make(SePay(**REAL)); inv = tools.create_deposit("sepay", 500000, "en")["id"]
        self.assertEqual(tools.process_sepay_ipn(MOCK_IPN_SECRET, ipn(inv))[0], 401)
        self.assertEqual(tools.process_sepay_ipn(REAL["ipn_secret"], ipn(inv))[1]["outcome"], "accepted")
    def test_malformed_bodies_are_400_and_change_nothing(self):
        for body in (b"", b"not json", b"[]", b"{}", json.dumps({"notification_type": "ORDER_PAID"}).encode(),
                     ipn(self.inv, transaction__transaction_id=""), ipn(self.inv, order__order_invoice_number=""), ipn(self.inv, order__order_amount="abc"),
                     ipn(self.inv, order__order_amount="-500000"), ipn(self.inv, order__order_amount="NaN")):
            code, r = self.send(body); self.assertEqual((code, r["outcome"]), (400, "bad_request"), body[:60])
        self.assertEqual(self.order()["status"], "PENDING")
    def test_void_notification_is_logged_but_not_processed(self):
        self.send(ipn(self.inv))
        code, r = self.send(ipn(self.inv, txn="txn-void", notification_type="TRANSACTION_VOID"))
        self.assertEqual((code, r["outcome"]), (200, "ignored")); self.assertEqual(self.order()["status"], "COMPLETED")
    def test_events_log_keeps_no_card_data_or_secrets(self):
        self.send(ipn(self.inv, transaction__card_number="4111XXXXXXXX1111", transaction__card_holder_name="NGUYEN VAN A"))
        ev = json.dumps(self.tools.list_events())
        self.assertNotIn("4111", ev); self.assertNotIn("NGUYEN", ev); self.assertNotIn(MOCK_IPN_SECRET, ev)
        self.assertIn(self.inv, ev)
    def test_concurrent_duplicates_settle_exactly_once(self):
        results = []
        def go(): results.append(self.send(ipn(self.inv))[1]["outcome"])
        ts = [threading.Thread(target=go) for _ in range(16)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual((results.count("accepted"), results.count("duplicate")), (1, 15))
        self.assertEqual(self.tools.summary()["all"]["vnd_collected"], 500000)
    def test_concurrent_duplicates_settle_once_even_when_the_race_window_is_widened(self):
        import time
        class SlowStatus(dict):                       # fault injection: reading the status stalls, so without an atomic check-and-settle several threads see PENDING
            def __getitem__(self, k):
                v = super().__getitem__(k)
                if k == "status": time.sleep(0.02)
                return v
        self.tools.store.orders[self.inv] = SlowStatus(self.tools.store.orders[self.inv])
        results = []
        ts = [threading.Thread(target=lambda: results.append(self.send(ipn(self.inv))[1]["outcome"])) for _ in range(8)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual((results.count("accepted"), results.count("duplicate")), (1, 7))
    def test_dedupe_survives_a_restart(self):
        self.send(ipn(self.inv))
        tools2 = Tools(PayPal("", ""), Store(self.tools.store.path), sepay=SePay("", "", ""))
        code, r = tools2.process_sepay_ipn(MOCK_IPN_SECRET, ipn(self.inv)); self.assertEqual(r["outcome"], "duplicate")
        self.assertEqual(tools2.summary()["all"]["vnd_collected"], 500000)

class SettleOnceAcrossChannels(unittest.TestCase):
    def test_paypal_capture_twice_records_one_payment(self):
        pp, sp, tools = make(); o = tools.create_deposit("paypal", 500000, "en"); pp.mock_approve(o["id"])
        tools.capture_payment(o["id"]); first = copy.deepcopy(tools.store.orders[o["id"]])
        self.assertEqual((first["status"], first["paid_via"]), ("COMPLETED", "paypal")); self.assertTrue(first["paid_at"])
        r = tools.capture_payment(o["id"])                                          # second return / second chat message
        self.assertEqual(tools.store.orders[o["id"]], first); self.assertEqual(tools.summary()["all"]["completed"], 1)
    def test_sepay_invoice_cannot_be_captured_checked_or_refunded_as_paypal(self):
        pp, sp, tools = make(); inv = tools.create_deposit("sepay", 500000, "en")["id"]
        self.assertIn("not a PayPal", tools.capture_payment(inv)["text"])
        self.assertIn("PENDING", tools.check_payment(inv)["text"])
        with self.assertRaises(Exception): tools.refund_payment(inv)
        self.assertEqual(tools.store.orders[inv]["status"], "PENDING")
    def test_demo_both_channels_reconcile_side_by_side(self):
        pp, sp, tools = make(); a = tools.create_deposit("paypal", 500000, "en"); b = tools.create_deposit("sepay", 500000, "vi")
        pp.mock_approve(a["id"]); tools.capture_payment(a["id"]); tools.process_sepay_ipn(MOCK_IPN_SECRET, ipn(b["id"]))
        s = tools.summary()["all"]
        self.assertEqual((s["completed"], s["vnd_collected"]), (2, 1000000))
        self.assertEqual(s["by_channel"], {"paypal": {"orders": 1, "completed": 1, "vnd_collected": 500000}, "sepay": {"orders": 1, "completed": 1, "vnd_collected": 500000}})
        rows = {o["channel"]: o for o in tools.list_orders()}
        self.assertEqual((rows["paypal"]["amount_vnd"], rows["paypal"]["status"], rows["paypal"]["mode"]), (500000, "COMPLETED", "SIMULATED"))
        self.assertEqual((rows["sepay"]["amount_vnd"], rows["sepay"]["status"], rows["sepay"]["mode"]), (500000, "COMPLETED", "SIMULATED"))
        csv_text = tools.export_csv().splitlines()
        self.assertTrue(csv_text[0].endswith(",channel,mode")); self.assertEqual(sum(l.endswith(",paypal,SIMULATED") or l.endswith(",sepay,SIMULATED") for l in csv_text[1:]), 2)
    def test_old_records_without_channel_are_treated_as_paypal(self):
        pp, sp, tools = make()
        tools.store.orders["MOCK-OLD"] = {"id": "MOCK-OLD", "mock": True, "created": 1, "amount_vnd": 1000, "value": "0.04", "currency": "USD", "status": "COMPLETED",
                                          "vnd_per_unit": 25000, "rate_source": "t", "description": "d"}
        row = tools.list_orders()[0]; self.assertEqual((row["channel"], row["mode"]), ("paypal", "SIMULATED"))
        self.assertIn("paypal", tools.export_csv())
    def test_modes_are_filtered_per_channel(self):
        pp, sp, tools = make(SePay(**REAL))                      # PayPal mock, SePay sandbox
        tools.create_deposit("paypal", 500000, "en"); tools.create_deposit("sepay", 500000, "en")
        tools.store.orders["TP-DEP-MOCKLEFT"] = {"id": "TP-DEP-MOCKLEFT", "channel": "sepay", "mock": True, "created": 1, "amount_vnd": 1, "value": "1", "currency": "VND",
                                                 "status": "PENDING", "vnd_per_unit": 1, "rate_source": "n/a", "description": "d"}
        rows = tools.list_orders(); self.assertEqual(sorted((o["channel"], o["mode"]) for o in rows), [("paypal", "SIMULATED"), ("sepay", "OFFICIAL SANDBOX")])
        self.assertEqual(tools.process_sepay_ipn(REAL["ipn_secret"], ipn("TP-DEP-MOCKLEFT", "1"))[1]["outcome"], "unknown_order")

class HttpSurface(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pp, cls.sp, cls.tools = make()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.pp, cls.tools, Agent(cls.tools, None)))
        cls.port = cls.srv.server_address[1]; threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
    @classmethod
    def tearDownClass(cls): cls.srv.shutdown(); cls.srv.server_close()
    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"}; h.update(headers or {})
        if isinstance(body, (dict, list)): body = json.dumps(body)
        c.request(method, path, body, h); r = c.getresponse(); raw = r.read(); c.close()
        try: return r.status, json.loads(raw)
        except ValueError: return r.status, raw.decode("utf-8", "replace")
    def deposit(self, channel, lang="vi"): return self.req("POST", "/api/deposit", {"channel": channel, "lang": lang})
    def test_health_labels_each_channel_simulated(self):
        _, h = self.req("GET", "/api/health")
        self.assertEqual(h["paypal"], "MOCK (no credentials)"); self.assertEqual(h["sepay"], "MOCK (simulated)")
    def test_deposit_api_defaults_to_500000_and_returns_all_languages_and_a_pay_link(self):
        code, d = self.deposit("sepay"); self.assertEqual(code, 200)
        self.assertEqual((d["amount_vnd"], d["channel"], d["mode"]), (500000, "sepay", "SIMULATED")); self.assertEqual(set(d["instructions"]), {"vi", "zh", "en"})
        self.assertEqual(d["pay_url"], "/mock/sepay?id=" + d["id"])
        code, d = self.deposit("paypal"); self.assertEqual((code, d["channel"], d["pay_url"].startswith("/mock/approve?id=")), (200, "paypal", True))
        self.assertEqual(self.deposit("card")[0], 400); self.assertEqual(self.req("POST", "/api/deposit", {"channel": "sepay", "amount_vnd": "abc"})[0], 400)
        self.assertEqual(self.req("POST", "/api/deposit", {"channel": "sepay", "amount_vnd": True})[0], 400)
    def test_simulated_sepay_page_and_the_full_demo_path(self):
        _, d = self.deposit("sepay"); inv = d["id"]
        code, page = self.req("GET", "/mock/sepay?id=" + inv)
        self.assertEqual(code, 200); self.assertIn("SIMULATED", page); self.assertIn("500,000", page)
        # the simulated payer pays: the page's button posts here, and it goes through the same verified IPN pipeline
        code, r = self.req("POST", "/mock/sepay/simulate", {"id": inv, "action": "wrong_amount"}); self.assertEqual((code, r["outcome"]), (409, "amount_mismatch"))
        code, r = self.req("POST", "/mock/sepay/simulate", {"id": inv, "action": "pay"}); self.assertEqual((code, r["outcome"]), (200, "accepted"))
        code, r = self.req("POST", "/mock/sepay/simulate", {"id": inv, "action": "replay"}); self.assertEqual((code, r["outcome"]), (200, "duplicate"))
        row = next(o for o in self.req("GET", "/api/orders")[1] if o["id"] == inv)
        self.assertEqual((row["status"], row["channel"], row["amount_vnd"], row["mode"]), ("COMPLETED", "sepay", 500000, "SIMULATED"))
        outs = [e["outcome"] for e in self.req("GET", "/api/events")[1] if e["invoice"] == inv]
        self.assertEqual(sorted(outs), ["accepted", "amount_mismatch", "duplicate"])
        self.assertEqual(self.req("POST", "/mock/sepay/simulate", {"id": inv, "action": "nope"})[0], 400)
        self.assertEqual(self.req("POST", "/mock/sepay/simulate", {"id": "TP-DEP-NOPE", "action": "pay"})[0], 404)
    def test_replay_without_a_prior_payment_is_refused(self):
        _, d = self.deposit("sepay"); self.assertEqual(self.req("POST", "/mock/sepay/simulate", {"id": d["id"], "action": "replay"})[0], 409)
    def test_ipn_endpoint_verifies_secret_and_amount(self):
        _, d = self.deposit("sepay"); inv = d["id"]
        self.assertEqual(self.req("POST", "/sepay/ipn", ipn(inv).decode())[0], 401)
        self.assertEqual(self.req("POST", "/sepay/ipn", ipn(inv).decode(), {"X-Secret-Key": "bad"})[0], 401)
        self.assertEqual(self.req("POST", "/sepay/ipn", ipn(inv, "1").decode(), {"X-Secret-Key": MOCK_IPN_SECRET})[0], 409)
        code, r = self.req("POST", "/sepay/ipn", ipn(inv).decode(), {"X-Secret-Key": MOCK_IPN_SECRET}); self.assertEqual((code, r["success"], r["outcome"]), (200, True, "accepted"))
        code, r = self.req("POST", "/sepay/ipn", ipn(inv).decode(), {"X-Secret-Key": MOCK_IPN_SECRET}); self.assertEqual((code, r["outcome"]), (200, "duplicate"))
    def test_ipn_rejects_foreign_host_unless_that_one_host_is_allowed_for_ipn_only(self):
        _, d = self.deposit("sepay")
        self.assertEqual(self.req("POST", "/sepay/ipn", ipn(d["id"]).decode(), {"Host": "abc.example", "X-Secret-Key": MOCK_IPN_SECRET})[0], 403)
    def test_return_url_never_confirms_payment(self):
        _, d = self.deposit("sepay")
        c = http.client.HTTPConnection("127.0.0.1", self.port); c.request("GET", "/sepay/return?order=" + d["id"]); r = c.getresponse(); r.read()
        self.assertEqual(r.status, 302); self.assertIn("sepay_return=" + d["id"], r.getheader("Location"))
        self.assertEqual(self.tools.store.orders[d["id"]]["status"], "PENDING")
    def test_simulation_pages_do_not_exist_for_the_paypal_checkout_route(self):
        self.assertEqual(self.req("GET", "/sepay/checkout?id=whatever")[0], 404)            # mock mode: no official checkout form
    def test_ui_exposes_merchant_view_both_channels_and_sample_instructions(self):
        _, html = self.req("GET", "/")
        self.assertNotIn("Collected today", html); self.assertIn("Paid orders, original VND", html); self.assertIn("Actually charged", html)
        for needle in ("id=\"merchant\"", "SePay VietQR", "PayPal", "/api/deposit", "tiếng Việt", "中文", "English", "Channel"):
            self.assertIn(needle, html)

class HttpSandboxMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pp, cls.sp, cls.tools = make(SePay(**REAL, ipn_host="abc.example", public_base="https://abc.example"))
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.pp, cls.tools, Agent(cls.tools, None)))
        cls.port = cls.srv.server_address[1]; threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
    @classmethod
    def tearDownClass(cls): cls.srv.shutdown(); cls.srv.server_close()
    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10); h = {"Content-Type": "application/json"}; h.update(headers or {})
        c.request(method, path, json.dumps(body) if isinstance(body, dict) else body, h); r = c.getresponse(); raw = r.read(); c.close()
        try: return r.status, json.loads(raw)
        except ValueError: return r.status, raw.decode("utf-8", "replace")
    def test_health_says_official_sandbox_and_simulation_routes_are_gone(self):
        self.assertEqual(self.req("GET", "/api/health")[1]["sepay"], "SANDBOX (official)")
        inv = self.req("POST", "/api/deposit", {"channel": "sepay"})[1]["id"]
        self.assertEqual(self.req("GET", "/mock/sepay?id=" + inv)[0], 404)
        self.assertEqual(self.req("POST", "/mock/sepay/simulate", {"id": inv, "action": "pay"})[0], 404)
        self.assertEqual(self.tools.store.orders[inv]["status"], "PENDING")
    def test_checkout_page_posts_a_signed_form_to_the_sandbox_host_only(self):
        d = self.req("POST", "/api/deposit", {"channel": "sepay"})[1]; self.assertEqual(d["pay_url"], "/sepay/checkout?id=" + d["id"]); self.assertEqual(d["mode"], "OFFICIAL SANDBOX")
        code, page = self.req("GET", d["pay_url"])
        self.assertEqual(code, 200); self.assertIn('action="https://pay-sandbox.sepay.vn/v1/checkout/init"', page); self.assertIn('name="signature"', page)
        self.assertNotIn(REAL["secret_key"], page); self.assertNotIn(REAL["ipn_secret"], page)
        self.assertEqual(self.req("GET", "/sepay/checkout?id=TP-DEP-NOPE")[0], 404)
    def test_only_the_configured_tunnel_host_reaches_the_ipn_route(self):
        inv = self.req("POST", "/api/deposit", {"channel": "sepay"})[1]["id"]; sec = {"X-Secret-Key": REAL["ipn_secret"]}
        self.assertEqual(self.req("POST", "/sepay/ipn", ipn(inv).decode(), {**sec, "Host": "evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/api/orders", None, {"Host": "abc.example"})[0], 403)                     # the tunnel host sees nothing else
        self.assertEqual(self.req("POST", "/api/chat", {"message": "hi"}, {"Host": "abc.example"})[0], 403)
        self.assertEqual(self.req("POST", "/sepay/ipn", ipn(inv).decode(), {**sec, "Host": "abc.example", "Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req("POST", "/sepay/ipn", ipn(inv).decode(), {"Host": "abc.example"})[0], 401)
        code, r = self.req("POST", "/sepay/ipn", ipn(inv).decode(), {**sec, "Host": "abc.example"}); self.assertEqual((code, r["outcome"]), (200, "accepted"))
    def test_ipn_body_size_is_limited(self):
        self.assertEqual(self.req("POST", "/sepay/ipn", "x" * 30000, {"X-Secret-Key": REAL["ipn_secret"]})[0], 413)

if __name__ == "__main__":
    unittest.main()
