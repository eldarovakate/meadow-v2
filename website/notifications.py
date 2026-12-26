import logging

import requests
from django.conf import settings
from django.core.mail import send_mail
from django.urls import reverse

logger = logging.getLogger(__name__)


def _build_order_summary(order, headline):
    lines = [
        headline,
        f"Сумма: {order.total} руб.",
        "",
        f"ФИО: {order.full_name}",
        f"Телефон: {order.phone}",
    ]
    if order.email:
        lines.append(f"Email: {order.email}")
    lines.append(f"Адрес: {order.city}, {order.street}, {order.house}" + (f", {order.postal_code}" if order.postal_code else ""))
    if order.comment:
        lines.append(f"Комментарий: {order.comment}")
    lines.append("")
    lines.append("Товары:")
    for item in order.items.all():
        size_part = f", размер {item.size}" if item.size else ""
        lines.append(f"— {item.product_title}{size_part} x {item.quantity} = {item.subtotal} руб.")
    return "\n".join(lines)


def send_order_notifications(order):
    """Первое уведомление: заказ создан, но НЕ оплачен (оплата подтверждается отдельным сообщением)."""
    if order.is_preorder:
        headline = f"Предзаказ №{order.id} создан, оплата не запрашивалась"
    else:
        headline = f"Заказ №{order.id} создан, ожидает оплаты"
    summary = _build_order_summary(order, headline)

    try:
        send_mail(
            subject=f"{headline} — Meadow Shore",
            message=summary,
            from_email=None,
            recipient_list=[settings.ORDER_NOTIFICATION_EMAIL],
        )
    except Exception:
        logger.exception("Не удалось отправить email-уведомление о заказе №%s", order.id)

    _send_telegram(order, headline)


def send_payment_confirmed_notification(order):
    """Отправляется ровно один раз — вызывается только из идемпотентного перехода NEW -> PAID."""
    message = _build_order_summary(order, f"Оплата подтверждена: заказ №{order.id}")

    try:
        send_mail(
            subject=f"Заказ №{order.id} оплачен — Meadow Shore",
            message=message,
            from_email=None,
            recipient_list=[settings.ORDER_NOTIFICATION_EMAIL],
        )
    except Exception:
        logger.exception("Не удалось отправить email-уведомление об оплате заказа №%s", order.id)

    _send_telegram(order, f"Оплата подтверждена за заказ №{order.pk}")


def _send_telegram(order, headline):
    """Keep buyer data in the authenticated admin. Never log the Bot API URL."""
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_CHAT_ID:
        return

    try:
        path = reverse("admin:website_order_change", args=[order.pk])
        link = settings.SITE_URL.rstrip("/") + path
        response = requests.post(
            f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage",
            data={
                "chat_id": settings.TELEGRAM_CHAT_ID,
                "text": f"{headline}\nСумма {order.total} ₽\n{link}",
                "disable_web_page_preview": True,
            },
            timeout=5,
            allow_redirects=False,
            proxies={"http": None, "https": None},
        )
        result = response.json() if response.status_code == 200 else None
        if not isinstance(result, dict) or result.get("ok") is not True:
            logger.warning("Telegram не принял уведомление по заказу №%s (HTTP %s)", order.pk, response.status_code)
    except Exception:
        # requests includes the complete URL (and hence the bot token) in some exceptions.
        logger.warning("Сбой отправки уведомления Telegram по заказу №%s", order.pk)
