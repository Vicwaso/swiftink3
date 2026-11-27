import csv
import hmac
import json
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db import transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import services
from .forms import (CustomerForm, NoteForm, OrderForm, OrderItemFormSet, PaymentForm, ProofForm,
                    StockItemForm, StockMoveForm)
from .models import (FLOW, STAGE_LABEL, STAGES, Customer, LookupAttempt, Order, OrderItem, Payment,
                     Proof, StockItem, normalize_phone)
from .services import RuleError


def staff(view):
    return login_required(user_passes_test(lambda u: u.is_active and u.is_staff)(view))


def owner(view):
    @staff
    def wrapped(request, *a, **k):
        if not request.user.is_superuser:
            return HttpResponseForbidden("Owner only.")
        return view(request, *a, **k)
    wrapped.__name__ = view.__name__
    return wrapped


def wa_link(phone, text):
    return f"https://wa.me/{phone}?text={quote(text)}"


def _orders():
    return Order.objects.select_related("customer").prefetch_related("items", "payments")


# ---------------------------------------------------------------- staff
@staff
def dashboard(request):
    active = [o for o in _orders().exclude(stage__in=["completed", "cancelled"])]
    counts = {code: 0 for code, _ in STAGES}
    for o in _orders():
        counts[o.stage] += 1
    return render(request, "shop/dashboard.html", {
        "stage_counts": [(label, counts[code], code) for code, label in STAGES],
        "due_today": [o for o in active if o.is_due_today],
        "late": sorted([o for o in active if o.is_late], key=lambda o: o.due_date),
        "low_stock": [s for s in StockItem.objects.all() if s.is_low],
    })


@staff
def order_list(request):
    qs = _orders()
    q = request.GET.get("q", "").strip()
    stage = request.GET.get("stage", "")
    if q:
        pk = Order.pk_from_number(q)
        cond = Q(customer__name__icontains=q) | Q(customer__phone__icontains=q)
        qs = qs.filter(cond | Q(pk=pk)) if pk else qs.filter(cond)
    if stage:
        qs = qs.filter(stage=stage)
    elif request.GET.get("open", "1") == "1":
        qs = qs.exclude(stage__in=["completed", "cancelled"])
    sort = request.GET.get("sort", "due")
    if sort == "due":
        qs = qs.order_by(F("due_date").asc(nulls_last=True), "-created")
    else:
        qs = qs.order_by("-created")
    return render(request, "shop/order_list.html", {"orders": qs, "q": q, "stage": stage, "sort": sort,
                                                   "stages": STAGES, "open": request.GET.get("open", "1")})


@staff
def order_edit(request, pk=None):
    order = get_object_or_404(Order, pk=pk) if pk else None
    if order and order.stage in ("completed", "cancelled"):
        messages.error(request, "Closed orders cannot be edited.")
        return redirect("order", pk=order.pk)
    form = OrderForm(request.POST or None, instance=order)
    formset = OrderItemFormSet(request.POST or None, instance=order)
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        live = [f for f in formset.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        if not live:
            messages.error(request, "Add at least one item.")
        else:
            with transaction.atomic():
                new = order is None
                saved = form.save(commit=False)
                if new:
                    saved.created_by = request.user
                saved.save()
                formset.instance = saved
                formset.save()
                services.log(saved, request.user,
                             "Order received." if new else "Order edited.", visible=new,
                             stage_change=new)
            messages.success(request, f"Order {saved.number} saved. Deposit due: KES {saved.deposit_due:,.0f}")
            return redirect("order", pk=saved.pk)
    return render(request, "shop/order_form.html", {
        "form": form, "formset": formset, "order": order,
        "customers": Customer.objects.all()[:3000]})


@staff
def order_detail(request, pk):
    order = get_object_or_404(_orders(), pk=pk)
    first = order.customer.first_name
    wa = wa_link(order.customer.phone,
                 f"Hi {first}, your SwiftInk order {order.number} is now: {order.stage_label}.")
    return render(request, "shop/order_detail.html", {
        "order": order, "logs": order.logs.select_related("user"),
        "proofs": order.proofs.all(), "payments": order.payments.all(), "wa": wa,
        "pay_form": PaymentForm(), "note_form": NoteForm(), "proof_form": ProofForm()})


@staff
@require_POST
def order_action(request, pk):
    order = get_object_or_404(Order, pk=pk)
    act, note = request.POST.get("action"), request.POST.get("note", "")
    try:
        if act == "advance":
            services.change_stage(order, request.POST.get("stage", ""), request.user, note,
                                  override=bool(request.POST.get("override")))
        elif act == "back":
            services.move_back(order, request.user, note)
        elif act == "hold":
            services.hold(order, request.user, note)
        elif act == "resume":
            services.resume(order, request.user, note)
        elif act == "cancel":
            services.cancel(order, request.user, note)
        else:
            raise RuleError("Unknown action.")
        messages.success(request, "Done.")
    except RuleError as e:
        messages.error(request, str(e))
    return redirect("order", pk=pk)


@staff
@require_POST
def order_note(request, pk):
    order = get_object_or_404(Order, pk=pk)
    f = NoteForm(request.POST)
    if f.is_valid():
        services.log(order, request.user, f.cleaned_data["note"], visible=f.cleaned_data["customer_visible"])
        messages.success(request, "Note added.")
    return redirect("order", pk=pk)


@staff
@require_POST
def order_payment(request, pk):
    order = get_object_or_404(Order, pk=pk)
    f = PaymentForm(request.POST)
    if f.is_valid():
        try:
            services.record_payment(order, f.cleaned_data["amount"], f.cleaned_data["method"],
                                    request.user, f.cleaned_data["mpesa_receipt"])
            messages.success(request, "Payment recorded.")
        except RuleError as e:
            messages.error(request, str(e))
    else:
        messages.error(request, "Check the payment details.")
    return redirect("order", pk=pk)


@staff
@require_POST
def order_stk(request, pk):
    order = get_object_or_404(Order, pk=pk)
    try:
        services.request_stk(order, request.POST.get("kind", "deposit"), request.user)
        messages.success(request, f"M-Pesa prompt sent to {order.customer.phone}.")
    except RuleError as e:
        messages.error(request, str(e))
    return redirect("order", pk=pk)


@staff
@require_POST
def order_proof(request, pk):
    order = get_object_or_404(Order, pk=pk)
    f = ProofForm(request.POST, request.FILES)
    if f.is_valid():
        p = services.add_proof(order, f.cleaned_data["file"], request.user)
        messages.success(request, f"Proof v{p.version} uploaded.")
    else:
        messages.error(request, "; ".join(e for errs in f.errors.values() for e in errs))
    return redirect("order", pk=pk)


@staff
def order_whatsapp(request, pk):
    order = get_object_or_404(Order, pk=pk)
    return redirect(wa_link(order.customer.phone,
                            f"Hi {order.customer.first_name}, your SwiftInk order {order.number} is now: {order.stage_label}."))


@staff
def invoice(request, pk):
    order = get_object_or_404(_orders(), pk=pk)
    return render(request, "shop/invoice.html", {"order": order, "size": request.GET.get("size", "a4")})


@staff
def receipt(request, pk):
    pay = get_object_or_404(Payment.objects.select_related("order__customer"), pk=pk, status="confirmed")
    return render(request, "shop/receipt.html", {"p": pay, "order": pay.order,
                                                 "size": request.GET.get("size", "a4")})


@staff
def customer_list(request):
    q = request.GET.get("q", "").strip()
    qs = Customer.objects.all()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(phone__icontains=q))
    return render(request, "shop/customer_list.html", {"customers": qs[:300], "q": q})


@staff
def customer_edit(request, pk=None):
    c = get_object_or_404(Customer, pk=pk) if pk else None
    form = CustomerForm(request.POST or None, instance=c)
    if request.method == "POST" and form.is_valid():
        c = form.save()
        messages.success(request, "Customer saved.")
        return redirect("customer", pk=c.pk)
    return render(request, "shop/form.html", {"form": form, "title": "Edit customer" if c else "New customer",
                                              "back": "customers"})


@staff
def customer_detail(request, pk):
    c = get_object_or_404(Customer, pk=pk)
    return render(request, "shop/customer_detail.html", {
        "c": c, "orders": c.orders.prefetch_related("items", "payments").order_by("-created")})


@staff
def stock_list(request):
    return render(request, "shop/stock.html", {"items": StockItem.objects.all()})


@staff
def stock_new(request):
    form = StockItemForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        return redirect("stock")
    return render(request, "shop/form.html", {"form": form, "title": "New stock item", "back": "stock"})


@staff
def stock_move(request, pk):
    item = get_object_or_404(StockItem, pk=pk)
    form = StockMoveForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            services.record_stock(item, d["amount"] if d["kind"] == "in" else -d["amount"],
                                  d["reason"], d["order_number"], request.user)
            return redirect("stock")
        except RuleError as e:
            form.add_error(None, str(e))
    return render(request, "shop/form.html", {
        "form": form, "title": f"Stock: {item.name} (on hand {item.quantity} {item.unit})",
        "back": "stock", "extra": item.movements.select_related("user", "order")[:15]})


def _range(request):
    today = timezone.localdate()
    try:
        start = timezone.datetime.strptime(request.GET.get("from", ""), "%Y-%m-%d").date()
    except ValueError:
        start = today.replace(day=1)
    try:
        end = timezone.datetime.strptime(request.GET.get("to", ""), "%Y-%m-%d").date()
    except ValueError:
        end = today
    return start, end


@owner
def reports(request):
    start, end = _range(request)
    pays = Payment.objects.filter(status="confirmed", created__date__gte=start, created__date__lte=end)
    by_day = {}
    for p in pays:
        d = by_day.setdefault(timezone.localtime(p.created).date(), {"mpesa": 0, "cash": 0, "bank": 0})
        d[p.method] += p.amount
    takings = [{"day": d, **v, "total": sum(v.values())} for d, v in sorted(by_day.items())]
    methods = {m: sum((p.amount for p in pays if p.method == m), 0) for m, _ in Payment.METHODS}
    open_orders = [o for o in _orders().exclude(stage="cancelled") if o.balance > 0]
    line = ExpressionWrapper(F("quantity") * F("unit_price") + F("extras_amount"),
                             output_field=DecimalField())
    sales = (OrderItem.objects.exclude(order__stage="cancelled")
             .filter(order__created__date__gte=start, order__created__date__lte=end)
             .values("product__name").annotate(qty=Sum("quantity"), value=Sum(line)).order_by("-value"))
    counts = {code: 0 for code, _ in STAGES}
    for o in Order.objects.all():
        counts[o.stage] += 1
    active = [o for o in _orders().exclude(stage__in=["completed", "cancelled"])]
    return render(request, "shop/reports.html", {
        "start": start, "end": end, "takings": takings, "methods": methods,
        "grand": sum(methods.values()), "open_orders": open_orders,
        "owed": sum((o.balance for o in open_orders), 0),
        "late": [o for o in active if o.is_late], "due_today": [o for o in active if o.is_due_today],
        "stage_counts": [(label, counts[code]) for code, label in STAGES],
        "sales": sales, "low_stock": [s for s in StockItem.objects.all() if s.is_low]})


@owner
def export_csv(request, what):
    start, end = _range(request)
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="swiftink-{what}-{start}-{end}.csv"'
    w = csv.writer(resp)
    if what == "orders":
        w.writerow(["order", "created", "customer", "phone", "stage", "due", "delivery", "total", "paid", "balance"])
        for o in _orders().filter(created__date__gte=start, created__date__lte=end):
            w.writerow([o.number, timezone.localtime(o.created).strftime("%Y-%m-%d %H:%M"), o.customer.name,
                        o.customer.phone, o.stage_label, o.due_date or "", o.delivery_method, o.total, o.paid,
                        o.balance])
    elif what == "payments":
        w.writerow(["receipt", "date", "order", "amount", "method", "status", "mpesa_receipt", "recorded_by"])
        for p in Payment.objects.select_related("order", "recorded_by").filter(
                created__date__gte=start, created__date__lte=end):
            w.writerow([p.receipt_no, timezone.localtime(p.created).strftime("%Y-%m-%d %H:%M"), p.order.number,
                        p.amount, p.method, p.status, p.mpesa_receipt,
                        p.recorded_by.get_username() if p.recorded_by else "customer/system"])
    else:
        raise Http404
    return resp


# ---------------------------------------------------------------- public tracking
def _ip(request):
    fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return (fwd.split(",")[0].strip() or request.META.get("REMOTE_ADDR", "?"))[:64]


def _blocked(ip):
    since = timezone.now() - timedelta(minutes=settings.LOOKUP_WINDOW_MINUTES)
    return LookupAttempt.objects.filter(ip=ip, created__gte=since).count() >= settings.LOOKUP_MAX_FAILURES


def track_lookup(request):
    ctx = {}
    if request.method == "POST":
        ip = _ip(request)
        if _blocked(ip):
            ctx["error"] = f"Too many wrong attempts. Please wait {settings.LOOKUP_WINDOW_MINUTES} minutes and try again."
        else:
            pk = Order.pk_from_number(request.POST.get("number", ""))
            last4 = "".join(ch for ch in request.POST.get("phone", "") if ch.isdigit())[-4:]
            order = Order.objects.select_related("customer").filter(pk=pk).first() if pk else None
            if order and len(last4) == 4 and hmac.compare_digest(order.customer.phone[-4:], last4):
                request.session["track_order"] = order.pk
                return redirect("track_view")
            LookupAttempt.objects.create(ip=ip)
            ctx["error"] = "We could not match those details. Check the order number and the last 4 digits of the phone."
    return render(request, "shop/track_lookup.html", ctx)


def _tracked(request):
    pk = request.session.get("track_order")
    return Order.objects.select_related("customer").prefetch_related("items", "payments").filter(pk=pk).first() if pk else None


def track_view(request):
    order = _tracked(request)
    if not order:
        return redirect("track")
    logs = order.logs.all()
    return render(request, "shop/track_view.html", {
        "order": order, "stage_times": reversed([l for l in logs if l.stage_change]),
        "notes": [l for l in logs if l.customer_visible and l.note], "proofs": order.proofs.all(),
        "payments": [p for p in order.payments.all() if p.status == "confirmed"],
        "flow": [(s, STAGE_LABEL[s]) for s in FLOW],
        "wa": f"https://wa.me/{settings.SWIFTINK_WHATSAPP}?text={quote('Hi SwiftInk, about order ' + order.number)}"})


@require_POST
def track_pay(request):
    order = _tracked(request)
    if not order:
        return redirect("track")
    try:
        services.request_stk(order, request.POST.get("kind", "deposit"))
        messages.success(request, f"Check your phone ({order.customer.phone[:6]}***{order.customer.phone[-3:]}) and enter your M-Pesa PIN.")
    except RuleError as e:
        messages.error(request, str(e))
    return redirect("track_view")


@require_POST
def track_proof(request, pk):
    order = _tracked(request)
    if not order:
        return redirect("track")
    proof = get_object_or_404(Proof, pk=pk, order=order)
    try:
        services.respond_to_proof(proof, request.POST.get("answer") == "approve", request.POST.get("comment", ""))
        messages.success(request, "Thank you. We have your answer.")
    except RuleError as e:
        messages.error(request, str(e))
    return redirect("track_view")


# ---------------------------------------------------------------- M-Pesa
@csrf_exempt
def mpesa_callback(request, secret):
    if not hmac.compare_digest(secret, settings.MPESA_CALLBACK_SECRET):
        raise Http404
    if request.method == "POST":
        try:
            services.handle_stk_callback(json.loads(request.body or b"{}"))
        except (ValueError, KeyError):
            pass
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})
