"""Regression tests for two pre-publication review findings. All offline: no network, no keys.
1. capture_payment must stamp paid_at/paid_via only when the *capture itself* is COMPLETED (PayPal can return an order that is
   COMPLETED at the top level while the nested capture is still PENDING).
2. POST /api/deposit must answer 400, never drop the connection, for amounts that are not plain ASCII digits or are absurdly long."""
import json, os, sys, tempfile, threading, unittest, http.client
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from http.server import ThreadingHTTPServer
from tourpay import fx
from tourpay.agent import Agent
from tourpay.paypal_client import PayPal
from tourpay.sepay import SePay
from tourpay.server import make_handler
from tourpay.tools import Store, Tools

_orig_rates = fx.rates
def setUpModule(): fx.rates = lambda: ({"USD": 1.0, "VND": 25000.0}, "test")
def tearDownModule(): fx.rates = _orig_rates

class FakeWirePayPal(PayPal):
    """Non-mock client whose HTTP layer is replaced by canned PayPal Orders v2 responses."""
    def __init__(self, capture_status, order_status="COMPLETED"):
        super().__init__("id", "secret"); self.capture_status, self.order_status, self.calls = capture_status, order_status, []
    def _auth(self): return {}
    def _request(self, method, path, body=None, headers=None):
        self.calls.append((method, path, (headers or {}).get("PayPal-Request-Id")))
        cap = {"id": "CAP123"}
        if self.capture_status is not None: cap["status"] = self.capture_status
        return {"id": "ORD1", "status": self.order_status, "purchase_units": [{"payments": {"captures": [cap]}}]}

class CaptureClient(unittest.TestCase):
    def test_top_level_completed_with_pending_capture_is_not_completed(self):
        for nested in ("PENDING", "DECLINED", "FAILED", None):
            with self.subTest(nested=nested):
                r = FakeWirePayPal(nested).capture("ORD1")
                self.assertNotEqual(r["status"], "COMPLETED"); self.assertEqual(r["capture_id"], "CAP123")
    def test_completed_capture_is_completed_and_keeps_idempotency_key(self):
        pp = FakeWirePayPal("COMPLETED"); self.assertEqual(pp.capture("ORD1")["status"], "COMPLETED")
        self.assertEqual(pp.calls[0][2], "cap-ORD1")

class CaptureTools(unittest.TestCase):
    def tools_with_approved_order(self, pp):
        tools = Tools(pp, Store(os.path.join(tempfile.mkdtemp(), "o.json")), sepay=SePay("", "", ""))
        tools.store.orders["ORD1"] = {"id": "ORD1", "ref": "r", "amount_vnd": 500000, "currency": "USD", "value": "20.00", "vnd_per_unit": 25000,
                                      "rate_source": "t", "description": "d", "status": "APPROVED", "mock": False, "created": 1, "lang": "en", "channel": "paypal"}
        return tools
    def test_unfinished_capture_does_not_mark_order_paid(self):
        class P(FakeWirePayPal):
            def get_order(self, oid): return {"id": oid, "status": "APPROVED"}
        tools = self.tools_with_approved_order(P("PENDING"))
        r = tools.capture_payment("ORD1"); o = tools.store.orders["ORD1"]
        self.assertNotEqual(r["status"], "COMPLETED"); self.assertNotEqual(o["status"], "COMPLETED")
        self.assertNotIn("paid_at", o); self.assertNotIn("paid_via", o)
        self.assertEqual(tools.summary()["all"]["completed"], 0)
        self.assertIsNone(tools.refund_preview("ORD1"))                           # cannot be refunded before it is really paid
    def test_completed_capture_still_marks_paid_once(self):
        class P(FakeWirePayPal):
            def get_order(self, oid): return {"id": oid, "status": "APPROVED"}
        tools = self.tools_with_approved_order(P("COMPLETED"))
        tools.capture_payment("ORD1"); o = tools.store.orders["ORD1"]
        self.assertEqual((o["status"], o["paid_via"], o["capture_id"]), ("COMPLETED", "paypal", "CAP123")); self.assertTrue(o["paid_at"])

class StatefulWirePayPal(PayPal):
    """Non-mock client over canned PayPal Orders v2 JSON: GET order and POST capture both read the mutable fields below
    (https://developer.paypal.com/api/orders/v2/definitions/order_status/ : an order can be COMPLETED while its capture is PENDING)."""
    def __init__(self):
        super().__init__("id", "secret"); self.get_status, self.capture_status = "APPROVED", "PENDING"
    def _auth(self): return {}
    def _request(self, method, path, body=None, headers=None):
        top = "COMPLETED" if method == "POST" else self.get_status
        d = {"id": "ORD1", "status": top}
        if top == "COMPLETED": d["purchase_units"] = [{"payments": {"captures": [{"id": "CAP123", "status": self.capture_status}]}}]
        return d

class GetOrderClient(unittest.TestCase):
    def test_get_order_applies_the_same_nested_capture_rule(self):
        pp = StatefulWirePayPal()
        self.assertEqual(pp.get_order("ORD1")["status"], "APPROVED")
        pp.get_status = "COMPLETED"
        for nested in ("PENDING", "DECLINED", "FAILED"):
            pp.capture_status = nested; self.assertEqual(pp.get_order("ORD1")["status"], nested)
        pp.capture_status = "COMPLETED"; r = pp.get_order("ORD1"); self.assertEqual((r["status"], r["capture_id"]), ("COMPLETED", "CAP123"))

class StatusQuery(unittest.TestCase):
    def setUp(self):
        self.pp = StatefulWirePayPal(); self.tools = CaptureTools.tools_with_approved_order(self, self.pp); self.o = self.tools.store.orders["ORD1"]
    def test_pending_capture_stays_unpaid_through_status_queries_then_confirms(self):
        self.tools.capture_payment("ORD1"); self.pp.get_status = "COMPLETED"            # PayPal now says: order COMPLETED, capture PENDING
        for _ in range(2):
            r = self.tools.check_payment("ORD1"); self.assertNotEqual(r["status"], "COMPLETED")
            self.assertNotEqual(self.o["status"], "COMPLETED"); self.assertNotIn("paid_at", self.o)
            self.assertEqual(self.tools.summary()["all"]["completed"], 0); self.assertIsNone(self.tools.refund_preview("ORD1"))
        self.pp.capture_status = "COMPLETED"                                              # funds arrive later
        r = self.tools.check_payment("ORD1"); paid_at = self.o["paid_at"]
        self.assertEqual((r["status"], self.o["status"], self.o["paid_via"], self.o["capture_id"]), ("COMPLETED", "COMPLETED", "paypal", "CAP123"))
        self.assertEqual(self.tools.summary()["all"]["completed"], 1); self.assertIsNotNone(self.tools.refund_preview("ORD1"))
        self.tools.check_payment("ORD1"); self.assertEqual(self.o["paid_at"], paid_at)   # stamped once
    def test_status_query_alone_can_confirm_an_order_that_was_never_captured_here(self):
        self.pp.get_status, self.pp.capture_status = "COMPLETED", "COMPLETED"
        self.tools.check_payment("ORD1"); self.assertEqual((self.o["status"], self.o["capture_id"]), ("COMPLETED", "CAP123")); self.assertTrue(self.o["paid_at"])
    def test_refunded_order_is_never_rolled_back_by_a_status_query(self):
        self.o.update(status="REFUNDED", capture_id="CAP123", refund_id="R1", paid_at=5, paid_via="paypal"); self.pp.get_status, self.pp.capture_status = "COMPLETED", "COMPLETED"
        self.tools.check_payment("ORD1"); self.assertEqual((self.o["status"], self.o["paid_at"]), ("REFUNDED", 5))
    def test_mock_and_legacy_orders_behave_as_before(self):
        pp = PayPal("", ""); tools = Tools(pp, Store(os.path.join(tempfile.mkdtemp(), "o.json")), sepay=SePay("", "", ""))
        o = tools.create_payment(500000, "USD", "d"); pp.mock_approve(o["id"]); tools.capture_payment(o["id"]); rec = tools.store.orders[o["id"]]; paid_at = rec["paid_at"]
        self.assertEqual(tools.check_payment(o["id"])["status"], "COMPLETED"); self.assertEqual(rec["paid_at"], paid_at); self.assertTrue(rec["capture_id"])
        legacy = tools.create_payment(500000, "USD", "d"); pp.mock_approve(legacy["id"]); pp._mock_orders[legacy["id"]]["status"] = "COMPLETED"   # completed before paid_at existed
        tools.check_payment(legacy["id"]); self.assertEqual(tools.store.orders[legacy["id"]]["status"], "COMPLETED")

class DepositAmountHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pp = PayPal("", ""); tools = Tools(pp, Store(os.path.join(tempfile.mkdtemp(), "o.json")), sepay=SePay("", "", ""))
        cls.tools = tools; cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(pp, tools, Agent(tools, None)))
        cls.port = cls.srv.server_address[1]; threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
    @classmethod
    def tearDownClass(cls): cls.srv.shutdown(); cls.srv.server_close()
    def post(self, amount):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/deposit", json.dumps({"channel": "sepay", "amount_vnd": amount}), {"Content-Type": "application/json"})
        r = c.getresponse(); r.read(); c.close(); return r.status
    def test_non_ascii_digits_and_overlong_values_are_400_not_a_dropped_connection(self):
        for bad in ("²", "①", "٥٠٠", "５００", "1" * 5000, "9" * 400, "-5", "5e5", " 500000", "500000.0", 10 ** 30):
            with self.subTest(amount=bad): self.assertEqual(self.post(bad), 400)
    def test_plain_digit_string_and_int_still_work(self):
        self.assertEqual(self.post("500000"), 200); self.assertEqual(self.post(500000), 200)

if __name__ == "__main__": unittest.main()
