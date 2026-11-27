import re
import uuid
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.db import models
from django.utils import timezone

ZERO = Decimal("0")

STAGES = [
    ("received", "Received"), ("artwork", "Artwork approval"), ("printing", "Printing"),
    ("finishing", "Finishing"), ("ready", "Ready"), ("completed", "Completed"),
    ("hold", "On hold"), ("cancelled", "Cancelled"),
]
STAGE_LABEL = dict(STAGES)
FLOW = ["received", "artwork", "printing", "finishing", "ready", "completed"]
NEEDS_DEPOSIT = {"printing", "finishing", "ready", "completed"}


def normalize_phone(raw):
    """Accepts 07.., 01.., 7.., +254.. or 254.. and returns 254XXXXXXXXX. Raises ValueError."""
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 10 and d[0] == "0":
        d = "254" + d[1:]
    elif len(d) == 9 and d[0] in "17":
        d = "254" + d
    if not re.fullmatch(r"254[17]\d{8}", d):
        raise ValueError("Enter a valid Kenyan phone number, e.g. 0712345678")
    return d


class Customer(models.Model):
    name = models.CharField(max_length=200)
    phone = models.CharField(max_length=12, unique=True)
    email = models.EmailField(blank=True)
    notes = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def save(self, *a, **k):
        self.phone = normalize_phone(self.phone)
        super().save(*a, **k)

    @property
    def first_name(self):
        return self.name.split()[0] if self.name.strip() else "there"

    def __str__(self):
        return f"{self.name} ({self.phone})"


class Product(models.Model):
    name = models.CharField(max_length=200, unique=True)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def price_for(self, qty):
        t = self.tiers.filter(min_quantity__lte=qty).order_by("-min_quantity").first()
        return t.unit_price if t else None

    def __str__(self):
        return self.name


class PriceTier(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="tiers")
    min_quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering = ["product", "min_quantity"]
        unique_together = [("product", "min_quantity")]

    def __str__(self):
        return f"{self.product} {self.min_quantity}+ @ {self.unit_price}"


class Order(models.Model):
    COLLECT, DELIVER = "collect", "deliver"
    DELIVERY = [(COLLECT, "Collect"), (DELIVER, "Deliver")]

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="orders")
    stage = models.CharField(max_length=12, choices=STAGES, default="received")
    held_from = models.CharField(max_length=12, blank=True)
    due_date = models.DateField(null=True, blank=True)
    delivery_method = models.CharField(max_length=8, choices=DELIVERY, default=COLLECT)
    address = models.TextField(blank=True)
    delivery_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    internal_notes = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                   related_name="+")

    @property
    def number(self):
        # Primary keys are never reused, so numbers run on from SI-1001 and are never reused.
        return f"SI-{1000 + self.pk}"

    @staticmethod
    def pk_from_number(text):
        m = re.fullmatch(r"\s*(?:SI-?)?\s*(\d+)\s*", (text or "").upper())
        if not m or int(m.group(1)) <= 1000:
            return None
        return int(m.group(1)) - 1000

    @property
    def items_total(self):
        return sum((i.line_total for i in self.items.all()), ZERO)

    @property
    def total(self):
        return self.items_total + (self.delivery_fee or ZERO)

    @property
    def paid(self):
        return sum((p.amount for p in self.payments.all() if p.status == "confirmed"), ZERO)

    @property
    def balance(self):
        return self.total - self.paid

    @property
    def deposit_due(self):
        pct = Decimal(settings.DEPOSIT_PERCENT) / 100
        return (self.total * pct).quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    @property
    def deposit_remaining(self):
        return max(self.deposit_due - self.paid, ZERO)

    @property
    def deposit_paid(self):
        return self.total > 0 and self.paid >= self.deposit_due

    @property
    def is_late(self):
        return bool(self.due_date and self.due_date < timezone.localdate()
                    and self.stage not in ("completed", "cancelled"))

    @property
    def is_due_today(self):
        return bool(self.due_date == timezone.localdate()
                    and self.stage not in ("completed", "cancelled"))

    @property
    def stage_label(self):
        return STAGE_LABEL[self.stage]

    @property
    def next_stages(self):
        if self.stage not in FLOW:
            return []
        return [(s, STAGE_LABEL[s]) for s in FLOW[FLOW.index(self.stage) + 1:]]

    @property
    def can_go_back(self):
        return self.stage in FLOW and FLOW.index(self.stage) > 0

    def __str__(self):
        return self.number


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    extras_note = models.CharField("Extras (foil, lamination, rush)", max_length=200, blank=True)
    extras_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    specification = models.TextField(blank=True)

    @property
    def line_total(self):
        return self.quantity * self.unit_price + (self.extras_amount or ZERO)

    def __str__(self):
        return f"{self.quantity} x {self.product}"


class Payment(models.Model):
    METHODS = [("mpesa", "M-Pesa"), ("cash", "Cash"), ("bank", "Bank")]
    STATUS = [("pending", "Pending"), ("confirmed", "Confirmed"), ("failed", "Failed")]
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payments")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=6, choices=METHODS)
    status = models.CharField(max_length=10, choices=STATUS, default="confirmed")
    mpesa_receipt = models.CharField(max_length=30, blank=True)
    checkout_request_id = models.CharField(max_length=100, blank=True, db_index=True)
    phone = models.CharField(max_length=12, blank=True)
    failure_reason = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="+")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]

    @property
    def receipt_no(self):
        return f"R-{self.pk:05d}"

    def __str__(self):
        return f"{self.receipt_no} {self.amount}"


def proof_path(instance, filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    return f"proofs/{uuid.uuid4().hex}.{ext}"


class Proof(models.Model):
    STATUS = [("awaiting", "Awaiting customer"), ("approved", "Approved"),
              ("changes", "Changes asked")]
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="proofs")
    file = models.FileField(upload_to=proof_path)
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=STATUS, default="awaiting")
    customer_comment = models.TextField(blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                    related_name="+")
    created = models.DateTimeField(auto_now_add=True)
    responded = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version"]
        unique_together = [("order", "version")]

    @property
    def is_image(self):
        return self.file.name.lower().rsplit(".", 1)[-1] in ("png", "jpg", "jpeg", "gif", "webp")


class StatusLog(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="logs")
    stage = models.CharField(max_length=12, choices=STAGES)
    stage_change = models.BooleanField(default=False)
    note = models.TextField(blank=True)
    customer_visible = models.BooleanField(default=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                             on_delete=models.SET_NULL, related_name="+")
    by_customer = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created", "-id"]

    @property
    def who(self):
        return "Customer" if self.by_customer else (self.user.get_username() if self.user else "System")


class StockItem(models.Model):
    name = models.CharField(max_length=200, unique=True)
    unit = models.CharField(max_length=30, default="sheets")
    quantity = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    reorder_level = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    class Meta:
        ordering = ["name"]

    @property
    def is_low(self):
        return self.quantity <= self.reorder_level

    def __str__(self):
        return self.name


class StockMovement(models.Model):
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="movements")
    change = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.CharField(max_length=200, blank=True)
    order = models.ForeignKey(Order, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                             related_name="+")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]


class LookupAttempt(models.Model):
    """Failed public tracking lookups, used to block repeated wrong attempts per device/IP."""
    ip = models.CharField(max_length=64, db_index=True)
    created = models.DateTimeField(auto_now_add=True)
