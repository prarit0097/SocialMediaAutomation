from django.contrib import admin

from .models import SubscriptionOrder


@admin.register(SubscriptionOrder)
class SubscriptionOrderAdmin(admin.ModelAdmin):
    list_display = ("order_id", "user", "plan_key", "amount_paise", "currency", "status", "consumed_at", "refunded_at", "created_at")
    list_filter = ("status", "plan_key")
    search_fields = ("order_id", "razorpay_payment_id", "user__username", "user__email")
    # Payment records: read-only so the admin can't fake an activation by editing a row.
    readonly_fields = [f.name for f in SubscriptionOrder._meta.fields]
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False
