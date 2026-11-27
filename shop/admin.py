from django.contrib import admin
from .models import (Customer, LookupAttempt, Order, OrderItem, Payment, PriceTier, Product, Proof,
                     StatusLog, StockItem, StockMovement)


class NoDelete:
    def has_delete_permission(self, request, obj=None):
        return False


class TierInline(admin.TabularInline):
    model = PriceTier
    extra = 2


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ["name", "active"]
    inlines = [TierInline]


@admin.register(StockItem)
class StockItemAdmin(admin.ModelAdmin):
    list_display = ["name", "unit", "quantity", "reorder_level"]


@admin.register(Customer)
class CustomerAdmin(NoDelete, admin.ModelAdmin):
    list_display = ["name", "phone", "email"]
    search_fields = ["name", "phone"]


class ItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0


@admin.register(Order)
class OrderAdmin(NoDelete, admin.ModelAdmin):
    list_display = ["number", "customer", "stage", "due_date"]
    inlines = [ItemInline]


@admin.register(Payment)
class PaymentAdmin(NoDelete, admin.ModelAdmin):
    list_display = ["receipt_no", "order", "amount", "method", "status", "mpesa_receipt"]


@admin.register(StatusLog)
class StatusLogAdmin(NoDelete, admin.ModelAdmin):
    list_display = ["order", "stage", "note", "user", "created"]
    readonly_fields = ["order", "stage", "stage_change", "note", "customer_visible", "user",
                       "by_customer"]


admin.site.register([Proof, StockMovement, LookupAttempt])
