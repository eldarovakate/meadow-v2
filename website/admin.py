from django.contrib import admin

from .models import Order, OrderItem, TelegramNotice


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ["product", "product_title", "size", "quantity", "unit_price"]
    can_delete = False


class TelegramInline(admin.TabularInline):
    model = TelegramNotice
    verbose_name = "Уведомление Telegram"
    verbose_name_plural = "Уведомления Telegram"
    fields = readonly_fields = ("event", "created_at", "attempts", "sent_at", "problem")
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ["id", "created_at", "full_name", "phone", "status", "is_preorder", "total"]
    list_filter = ["status", "is_preorder", "created_at"]
    search_fields = ["full_name", "phone", "email"]
    readonly_fields = ["created_at", "user", "total", "payment_id", "payment_idempotence_key"]
    inlines = [OrderItemInline, TelegramInline]
