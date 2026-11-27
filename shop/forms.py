import re
from django import forms
from django.forms import inlineformset_factory

from .models import (Customer, Order, OrderItem, Payment, Product, Proof, StockItem, normalize_phone)


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["name", "phone", "email", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}

    def clean_phone(self):
        try:
            phone = normalize_phone(self.cleaned_data["phone"])
        except ValueError as e:
            raise forms.ValidationError(str(e))
        clash = Customer.objects.filter(phone=phone).exclude(pk=self.instance.pk).first()
        if clash:
            raise forms.ValidationError(f"Already saved as {clash.name}.")
        return phone


class OrderForm(forms.ModelForm):
    customer_text = forms.CharField(label="Customer (type a name or phone)", max_length=250)

    class Meta:
        model = Order
        fields = ["due_date", "delivery_method", "address", "delivery_fee", "internal_notes"]
        widgets = {"due_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "address": forms.Textarea(attrs={"rows": 2}),
                   "internal_notes": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        if self.instance.pk:
            self.fields["customer_text"].initial = str(self.instance.customer)
        self.order_fields(["customer_text"] + list(self.Meta.fields))

    def clean_customer_text(self):
        s = self.cleaned_data["customer_text"].strip()
        found = None
        m = re.search(r"\((\d{12})\)\s*$", s)
        try:
            found = Customer.objects.filter(phone=normalize_phone(m.group(1) if m else s)).first()
        except ValueError:
            pass
        if not found:
            q = Customer.objects.filter(name__iexact=re.sub(r"\s*\(\d+\)\s*$", "", s))
            if q.count() == 1:
                found = q.first()
            elif q.count() > 1:
                raise forms.ValidationError("Several customers share that name. Use the phone number.")
        if not found:
            raise forms.ValidationError("No saved customer matches. Add the customer first.")
        self._customer = found
        return s

    def clean(self):
        d = super().clean()
        if d.get("delivery_method") == Order.DELIVER and not (d.get("address") or "").strip():
            self.add_error("address", "Delivery orders need an address.")
        if d.get("delivery_method") == Order.COLLECT:
            d["delivery_fee"] = 0
        return d

    def save(self, commit=True):
        self.instance.customer = self._customer
        return super().save(commit)


class OrderItemForm(forms.ModelForm):
    class Meta:
        model = OrderItem
        fields = ["product", "quantity", "unit_price", "extras_note", "extras_amount", "specification"]
        widgets = {"specification": forms.Textarea(attrs={"rows": 1}),
                   "unit_price": forms.NumberInput(attrs={"placeholder": "auto from price list"})}

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.fields["unit_price"].required = False
        self.fields["extras_amount"].required = False
        self.fields["product"].queryset = Product.objects.filter(active=True)

    def clean(self):
        d = super().clean()
        if self.errors or not d.get("product"):
            return d
        if d.get("unit_price") in (None, ""):
            price = d["product"].price_for(d.get("quantity") or 0)
            if price is None:
                self.add_error("unit_price", "No price tier matches this quantity. Enter a price.")
            else:
                d["unit_price"] = price
        if d.get("extras_amount") in (None, ""):
            d["extras_amount"] = 0
        return d


OrderItemFormSet = inlineformset_factory(Order, OrderItem, form=OrderItemForm, extra=2, can_delete=True)


class PaymentForm(forms.Form):
    amount = forms.DecimalField(min_value=1, max_digits=12, decimal_places=2)
    method = forms.ChoiceField(choices=Payment.METHODS)
    mpesa_receipt = forms.CharField(label="M-Pesa / bank reference", required=False, max_length=30)


class NoteForm(forms.Form):
    note = forms.CharField(widget=forms.Textarea(attrs={"rows": 2}))
    customer_visible = forms.BooleanField(required=False, label="Show to customer")


class ProofForm(forms.ModelForm):
    class Meta:
        model = Proof
        fields = ["file"]

    def clean_file(self):
        f = self.cleaned_data["file"]
        ext = f.name.lower().rsplit(".", 1)[-1]
        if ext not in ("png", "jpg", "jpeg", "gif", "webp", "pdf"):
            raise forms.ValidationError("Upload a PNG, JPG, WEBP or PDF.")
        if f.size > 15 * 1024 * 1024:
            raise forms.ValidationError("File is over 15 MB.")
        return f


class StockItemForm(forms.ModelForm):
    class Meta:
        model = StockItem
        fields = ["name", "unit", "quantity", "reorder_level"]


class StockMoveForm(forms.Form):
    KIND = [("in", "Stock in"), ("out", "Stock used")]
    kind = forms.ChoiceField(choices=KIND)
    amount = forms.DecimalField(min_value=0.01, max_digits=12, decimal_places=2)
    reason = forms.CharField(required=False, max_length=200)
    order_number = forms.CharField(required=False, label="Order number (optional)")

    def clean_order_number(self):
        v = self.cleaned_data["order_number"].strip()
        if not v:
            return None
        pk = Order.pk_from_number(v)
        o = Order.objects.filter(pk=pk).first() if pk else None
        if not o:
            raise forms.ValidationError("No such order.")
        return o
