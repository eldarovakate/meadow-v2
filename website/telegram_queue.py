"""Queue Telegram events in the order transaction; send them from a separate process."""
from datetime import timedelta
import uuid

from django.db import transaction
from django.utils import timezone

from .models import Order, TelegramNotice
from .notifications import _send_telegram


def enqueue(order, event):
    return TelegramNotice.objects.get_or_create(order=order, event=event)[0]


def claim():
    now = timezone.now()
    with transaction.atomic():
        notice = (
            TelegramNotice.objects.select_for_update(skip_locked=True)
            .filter(sent_at=None, next_try__lte=now)
            .order_by("next_try", "pk").first()
        )
        if notice is None:
            return None
        notice.lease = uuid.uuid4()
        notice.next_try = now + timedelta(minutes=3)
        notice.attempts += 1
        notice.save(update_fields=["lease", "next_try", "attempts"])
        return notice


def finish(notice, ok):
    # A slow worker must not settle a newer worker's lease.
    fields = {"lease": None}
    now = timezone.now()
    if ok:
        fields.update(sent_at=now, problem="")
    else:
        minutes = min(60, 2 ** min(notice.attempts - 1, 6))
        fields.update(next_try=now + timedelta(minutes=minutes), problem="delivery_failed")
    return TelegramNotice.objects.filter(
        pk=notice.pk, lease=notice.lease, sent_at=None
    ).update(**fields)


def deliver_one():
    notice = claim()
    if notice is None:
        return None
    order = notice.order
    if notice.event == "paid":
        headline = f"Оплата подтверждена за заказ №{order.pk}"
    elif order.is_preorder:
        headline = f"Предзаказ №{order.pk} создан, оплата не запрашивалась"
    elif order.status == Order.STATUS_NEW:
        headline = f"Заказ №{order.pk} создан, ожидает оплаты"
    else:
        # The payment can settle before the worker gets the initial event.
        headline = f"Заказ №{order.pk} создан. Текущий статус — {order.get_status_display()}"
    ok = _send_telegram(order, headline)
    finish(notice, ok)
    return ok
