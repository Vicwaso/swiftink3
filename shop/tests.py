import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import Customer, Order, OrderItem, Payment, PriceTier, Product, StockItem, normalize_phone
from .services import RuleError


def make_order(total_qty=100, price=10, **kw):
    c, _ = Customer.objects.get_or_create(phone="0712345678", defaults={"name": "Jane Wanjiru"})
    o = Order.objects.create(customer=c, **kw)
    p, _ = Product.objects.get_or_create(name="Flyers")
    OrderItem.objects.create(order=o, product=p, quantity=total_qty, unit_price=price)
    return o


class RulesTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner", password="x")
        self.op = User.objects.create_user("op", password="x", is_staff=True)

    def test_phone(self):
        for raw in ("0712345678", "254712345678", "+254 712 345 678", "712345678"):
            self.assertEqual(normalize_phone(raw), "254712345678")
        with self.assertRaises(ValueError):
            normalize_phone("12345")

    def test_numbers_and_deposit(self):
        o = make_order(3, Decimal("333.33"))  # 999.99 -> 40% = 399.996 -> 400
        self.assertEqual(o.number, f"SI-{1000 + o.pk}")
        self.assertEqual(o.deposit_due, Decimal("400"))
        self.assertEqual(Order.pk_from_number("si-1001"), 1)

    def test_tier_lookup(self):
        p = Product.objects.create(name="Cards")
        PriceTier.objects.create(product=p, min_quantity=1, unit_price=10)
        PriceTier.objects.create(product=p, min_quantity=100, unit_price=6)
        self.assertEqual(p.price_for(99), 10)
        self.assertEqual(p.price_for(100), 6)

    def test_deposit_rule_and_override(self):
        o = make_order()  # total 1000, deposit 400
        with self.assertRaises(RuleError):
            services.change_stage(o, "printing", self.op)
        with self.assertRaises(RuleError):  # operator cannot override
            services.change_stage(o, "printing", self.op, "x", override=True)
        with self.assertRaises(RuleError):  # owner needs a note
            services.change_stage(o, "printing", self.owner, "", override=True)
        services.change_stage(o, "artwork", self.op)  # artwork needs no deposit
        services.change_stage(o, "printing", self.owner, "Regular client", override=True)
        self.assertEqual(o.stage, "printing")
        self.assertTrue(o.logs.filter(customer_visible=False, note__contains="overridden").exists())

    def test_completed_needs_zero_balance_and_payments(self):
        o = make_order()
        services.record_payment(o, 400, "cash", self.op)
        self.assertTrue(o.deposit_paid)
        services.change_stage(o, "ready", self.op)
        with self.assertRaises(RuleError):
            services.change_stage(o, "completed", self.op)
        with self.assertRaises(RuleError):
            services.record_payment(o, 700, "cash", self.op)  # over balance
        services.record_payment(o, 600, "bank", self.op)
        services.change_stage(o, "completed", self.op)
        self.assertEqual(o.stage, "completed")

    def test_hold_resume_back_cancel(self):
        o = make_order()
        services.change_stage(o, "artwork", self.op)
        services.hold(o, self.op)
        self.assertEqual(o.stage, "hold")
        services.resume(o, self.op)
        self.assertEqual(o.stage, "artwork")
        services.move_back(o, self.op)
        self.assertEqual(o.stage, "received")
        services.record_payment(o, 100, "cash", self.op)
        services.cancel(o, self.op)
        self.assertEqual(o.stage, "cancelled")
        self.assertEqual(o.payments.count(), 1)  # kept

    def test_late_flag(self):
        o = make_order(due_date=timezone.localdate() - timedelta(days=1))
        self.assertTrue(o.is_late)
        o.stage = "completed"
        self.assertFalse(o.is_late)

    def test_stk_callback(self):
        o = make_order()
        with mock.patch("shop.mpesa.stk_push", return_value="ws_CO_1"):
            pay = services.request_stk(o, "deposit")
        self.assertEqual(pay.amount, 400)
        body = {"Body": {"stkCallback": {"CheckoutRequestID": "ws_CO_1", "ResultCode": 0, "CallbackMetadata": {
            "Item": [{"Name": "Amount", "Value": 400}, {"Name": "MpesaReceiptNumber", "Value": "QWE123"}]}}}}
        services.handle_stk_callback(body)
        services.handle_stk_callback(body)  # idempotent
        pay.refresh_from_db()
        self.assertEqual((pay.status, pay.mpesa_receipt), ("confirmed", "QWE123"))
        self.assertEqual(o.paid, 400)

    def test_stk_failure(self):
        o = make_order()
        with mock.patch("shop.mpesa.stk_push", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuleError):
                services.request_stk(o, "deposit")
        self.assertEqual(Payment.objects.get().status, "failed")
        self.assertEqual(o.paid, 0)

    def test_stock(self):
        s = StockItem.objects.create(name="Card", quantity=10, reorder_level=5)
        services.record_stock(s, -6, "job", None, self.op)
        self.assertTrue(s.is_low)
        with self.assertRaises(RuleError):
            services.record_stock(s, -100, "", None, self.op)


@override_settings(MPESA_CALLBACK_SECRET="s3cret")
class WebTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner", password="x")
        self.op = User.objects.create_user("op", password="x", is_staff=True)
        self.o = make_order()

    def test_staff_pages_need_login(self):
        self.assertEqual(self.client.get("/").status_code, 302)
        self.client.login(username="op", password="x")
        for name, args in [("dashboard", []), ("orders", []), ("order", [self.o.pk]), ("customers", []),
                           ("stock", []), ("order_new", []), ("order_edit", [self.o.pk]), ("invoice", [self.o.pk])]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)
        self.assertEqual(self.client.get("/reports/").status_code, 403)  # owner only

    def test_owner_reports_and_exports(self):
        services.record_payment(self.o, 400, "cash", self.owner)
        self.client.login(username="owner", password="x")
        self.assertEqual(self.client.get("/reports/").status_code, 200)
        self.assertIn("SI-", self.client.get("/export/orders.csv").content.decode())
        r = self.client.get(reverse("receipt", args=[Payment.objects.get().pk]) + "?size=80")
        self.assertEqual(r.status_code, 200)

    def test_create_order_via_form(self):
        p = Product.objects.create(name="Cards")
        PriceTier.objects.create(product=p, min_quantity=1, unit_price=20)
        self.client.login(username="op", password="x")
        data = {"customer_text": "0712345678", "delivery_method": "collect", "delivery_fee": "0",
                "items-TOTAL_FORMS": "2", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000", "items-0-product": p.pk, "items-0-quantity": "50",
                "items-1-product": "", "items-1-quantity": "1", "items-1-extras_amount": "0", "items-0-extras_amount": "0"}
        r = self.client.post("/orders/new/", data)
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["formset"].errors)
        o = Order.objects.latest("pk")
        self.assertEqual(o.total, 1000)

    def test_order_form_rejects_no_tier(self):
        p = Product.objects.create(name="Odd")
        self.client.login(username="op", password="x")
        data = {"customer_text": "0712345678", "delivery_method": "collect", "delivery_fee": "0",
                "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000", "items-0-product": p.pk, "items-0-quantity": "5"}
        r = self.client.post("/orders/new/", data)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "No price tier matches")

    def test_tracking_lookup_and_lockout(self):
        for _ in range(5):
            self.client.post("/track/", {"number": self.o.number, "phone": "0000"})
        r = self.client.post("/track/", {"number": self.o.number, "phone": "5678"})
        self.assertContains(r, "Too many wrong attempts")

    def test_tracking_flow_and_proof(self):
        r = self.client.post("/track/", {"number": self.o.number, "phone": "5678"}, follow=True)
        self.assertContains(r, self.o.number)
        self.assertEqual(self.client.get("/track/view/").status_code, 200)
        with self.settings(MEDIA_ROOT="/tmp/si_media"):
            proof = services.add_proof(self.o, SimpleUploadedFile("a.png", b"x"), self.op)
            self.client.post(f"/track/proof/{proof.pk}/", {"answer": "changes", "comment": ""})
            proof.refresh_from_db(); self.assertEqual(proof.status, "awaiting")
            self.client.post(f"/track/proof/{proof.pk}/", {"answer": "changes", "comment": "Bigger logo"})
            proof.refresh_from_db(); self.assertEqual(proof.status, "changes")
        self.assertTrue(self.o.logs.filter(by_customer=True, note__contains="Bigger logo").exists())

    def test_hidden_notes_not_shown(self):
        services.log(self.o, self.op, "SECRET staff note", visible=False)
        self.client.post("/track/", {"number": self.o.number, "phone": "5678"})
        self.assertNotContains(self.client.get("/track/view/"), "SECRET staff note")

    def test_callback_secret(self):
        self.assertEqual(self.client.post("/mpesa/callback/wrong/", "{}", content_type="application/json").status_code, 404)
        r = self.client.post("/mpesa/callback/s3cret/", json.dumps({}), content_type="application/json")
        self.assertEqual(r.json()["ResultCode"], 0)
