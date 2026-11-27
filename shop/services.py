"""Business rules. Views call these; nothing here is ever deleted from history."""
from decimal import Decimal

from django.db import transaction

from . import mpesa
from .models import (FLOW, NEEDS_DEPOSIT, STAGE_LABEL, Payment, Proof, StatusLog, StockMovement)


class RuleError(Exception):
    pass


def log(order, user=None, note="", visible=True, stage_change=False, by_customer=False):
    return StatusLog.objects.create(order=order, stage=order.stage, stage_change=stage_change,
                                    note=note, customer_visible=visible,
                                    user=user if getattr(user, "pk", None) else None,
                                    by_customer=by_customer)


def _uname(user):
    return user.get_username() if user else "system"


@transaction.atomic
def change_stage(order, new, user, note="", override=False):
    if order.stage in ("hold", "cancelled"):
        raise RuleError("Resume the job first." if order.stage == "hold" else "A cancelled order cannot move.")
    if new not in FLOW or FLOW.index(new) <= FLOW.index(order.stage):
        raise RuleError("Pick a later stage. To go back use 'Move back one stage'.")
    if new in NEEDS_DEPOSIT and not order.deposit_paid:
        if not override:
            raise RuleError(f"Deposit of KES {order.deposit_due:,.0f} is needed before {STAGE_LABEL[new]}.")
        if not user.is_superuser:
            raise RuleError("Only the owner can override the deposit rule.")
        if not note.strip():
            raise RuleError("An override needs a note explaining why.")
        log(order, user, f"Deposit rule overridden by {_uname(user)}: {note}", visible=False)
    if new == "completed" and order.balance > 0:
        raise RuleError(f"Balance of KES {order.balance:,.0f} is still owing.")
    order.stage = new
    order.save(update_fields=["stage"])
    log(order, user, f"Moved to {STAGE_LABEL[new]}." + (f" {note}" if note.strip() and not override else ""),
        stage_change=True)


@transaction.atomic
def move_back(order, user, note=""):
    if not order.can_go_back:
        raise RuleError("This job cannot move back.")
    prev = FLOW[FLOW.index(order.stage) - 1]
    order.stage = prev
    order.save(update_fields=["stage"])
    log(order, user, f"Moved back to {STAGE_LABEL[prev]} (correction). {note}".strip(), stage_change=True)


@transaction.atomic
def hold(order, user, note=""):
    if order.stage not in FLOW or order.stage == "completed":
        raise RuleError("This job cannot be put on hold.")
    order.held_from, order.stage = order.stage, "hold"
    order.save(update_fields=["stage", "held_from"])
    log(order, user, f"Put on hold. {note}".strip(), stage_change=True)


@transaction.atomic
def resume(order, user, note=""):
    if order.stage != "hold" or order.held_from not in FLOW:
        raise RuleError("This job is not on hold.")
    order.stage, order.held_from = order.held_from, ""
    order.save(update_fields=["stage", "held_from"])
    log(order, user, f"Resumed at {STAGE_LABEL[order.stage]}. {note}".strip(), stage_change=True)


@transaction.atomic
def cancel(order, user, note=""):
    if order.stage in ("completed", "cancelled"):
        raise RuleError("This order is already closed.")
    order.stage = "cancelled"
    order.save(update_fields=["stage"])
    log(order, user, f"Order cancelled. {note}".strip(), stage_change=True)


@transaction.atomic
def record_payment(order, amount, method, user, receipt=""):
    amount = Decimal(amount)
    if amount <= 0:
        raise RuleError("Amount must be above zero.")
    if order.stage == "cancelled":
        raise RuleError("This order is cancelled.")
    if amount > order.balance:
        raise RuleError(f"That is more than the balance of KES {order.balance:,.0f}.")
    p = Payment.objects.create(order=order, amount=amount, method=method, status="confirmed",
                               mpesa_receipt=receipt, recorded_by=user)
    log(order, user, f"Payment of KES {amount:,.0f} received ({p.get_method_display()}).")
    return p


def request_stk(order, kind, user=None):
    """kind is 'deposit' or 'balance'. Sends the prompt to the phone on the order."""
    if order.stage == "cancelled":
        raise RuleError("This order is cancelled.")
    amount = order.deposit_remaining if kind == "deposit" else order.balance
    if amount <= 0:
        raise RuleError("Nothing is due for that.")
    pay = Payment.objects.create(order=order, amount=amount, method="mpesa", status="pending",
                                 phone=order.customer.phone,
                                 recorded_by=user if getattr(user, "pk", None) else None)
    try:
        pay.checkout_request_id = mpesa.stk_push(order.customer.phone, amount, order.number,
                                                 f"SwiftInk {kind}")
        pay.save(update_fields=["checkout_request_id"])
    except Exception as e:  # network, auth or Daraja rejection
        pay.status, pay.failure_reason = "failed", str(e)[:200]
        pay.save(update_fields=["status", "failure_reason"])
        raise RuleError("Could not send the M-Pesa prompt. Please try again shortly.")
    return pay


@transaction.atomic
def handle_stk_callback(body):
    cb = (body or {}).get("Body", {}).get("stkCallback", {})
    pay = Payment.objects.select_for_update().filter(
        checkout_request_id=cb.get("CheckoutRequestID", "-"), status="pending").first()
    if not pay:
        return
    if cb.get("ResultCode") == 0:
        items = {i.get("Name"): i.get("Value") for i in cb.get("CallbackMetadata", {}).get("Item", [])}
        pay.status = "confirmed"
        pay.mpesa_receipt = str(items.get("MpesaReceiptNumber", ""))[:30]
        if items.get("Amount"):
            pay.amount = Decimal(str(items["Amount"]))
        pay.save()
        log(pay.order, None, f"Payment of KES {pay.amount:,.0f} received by M-Pesa ({pay.mpesa_receipt}).")
    else:
        pay.status = "failed"
        pay.failure_reason = str(cb.get("ResultDesc", ""))[:200]
        pay.save()
        log(pay.order, None, "An M-Pesa payment prompt was cancelled or failed.", visible=False)


@transaction.atomic
def add_proof(order, file, user):
    last = order.proofs.order_by("-version").first()
    proof = Proof.objects.create(order=order, file=file, version=(last.version + 1) if last else 1,
                                 uploaded_by=user)
    log(order, user, f"Artwork proof v{proof.version} is ready for your approval.")
    return proof


@transaction.atomic
def respond_to_proof(proof, approve, comment):
    if proof.status != "awaiting":
        raise RuleError("This proof has already been answered.")
    if not approve and not comment.strip():
        raise RuleError("Please say what you would like changed.")
    from django.utils import timezone
    proof.status = "approved" if approve else "changes"
    proof.customer_comment = comment.strip()
    proof.responded = timezone.now()
    proof.save()
    verb = "approved" if approve else "asked for changes to"
    log(proof.order, None, f"Customer {verb} proof v{proof.version}. {proof.customer_comment}".strip(),
        by_customer=True)


@transaction.atomic
def record_stock(item, change, reason, order, user):
    change = Decimal(change)
    if item.quantity + change < 0:
        raise RuleError("That would take stock below zero.")
    item.quantity += change
    item.save(update_fields=["quantity"])
    return StockMovement.objects.create(item=item, change=change, reason=reason, order=order, user=user)
