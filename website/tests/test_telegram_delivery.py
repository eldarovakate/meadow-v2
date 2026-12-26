from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from requests.exceptions import Timeout

from website.telegram_queue import enqueue, deliver_one
from website.tests.test_payments import PaymentTestBase


@override_settings(
    TELEGRAM_BOT_TOKEN="test-only-secret", TELEGRAM_CHAT_ID="test-chat",
    SITE_URL="https://shop.example.invalid/",
)
@patch("website.notifications.requests.post")
class TelegramDeliveryTests(PaymentTestBase):
    def send(self, order, event):
        notice = enqueue(order, event)
        if notice.attempts:
            from django.utils import timezone
            notice.next_try = timezone.now()
            notice.save()
        return deliver_one()

    def test_only_status_amount_and_admin_link_are_sent(self, post):
        order = self.make_order()
        order.comment = "PRIVATE-NOTE" * 1000
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"ok": True}
        self.send(order, "created")
        self.send(order, "paid")
        self.assertEqual(post.call_count, 2)
        for call, status in zip(post.call_args_list, ("ожидает оплаты", "Оплата подтверждена")):
            data = call.kwargs["data"]
            text = data["text"]
            self.assertIn(status, text)
            self.assertIn(str(order.total), text)
            self.assertIn("https://shop.example.invalid" + reverse("admin:website_order_change", args=[order.pk]), text)
            self.assertLess(len(text), 300)
            self.assertTrue(data["disable_web_page_preview"])
            for secret in (order.full_name, order.phone, order.email, order.city, order.street, "PRIVATE-NOTE"):
                self.assertNotIn(secret, text)

    def test_forbidden_api_error_and_broken_json_are_detected(self, post):
        order = self.make_order()
        for code, result in ((403, {"ok": True}), (200, {"ok": False}), (200, []), (200, None)):
            post.return_value.status_code = code
            post.return_value.json.return_value = result
            with self.assertLogs("website.notifications", level="WARNING") as logs:
                self.send(order, "created")
            self.assertIn(f"№{order.pk}", logs.output[0])
            self.assertNotIn("test-only-secret", logs.output[0])
        post.return_value.json.side_effect = ValueError("test-only-secret")
        with self.assertLogs("website.notifications", level="WARNING") as logs:
            self.send(order, "created")
        self.assertNotIn("test-only-secret", str(logs.output))

    def test_network_exception_does_not_log_url_token_or_contact_details(self, post):
        order = self.make_order()
        post.side_effect = Timeout(f"https://api.telegram.org/bottest-only-secret/sendMessage {order.phone}")
        with self.assertLogs("website.notifications", level="WARNING") as logs:
            self.send(order, "paid")
        self.assertEqual(len(logs.records), 1)
        self.assertIsNone(logs.records[0].exc_info)
        for secret in ("test-only-secret", order.phone, "api.telegram.org", "test-chat"):
            self.assertNotIn(secret, str(logs.output))
