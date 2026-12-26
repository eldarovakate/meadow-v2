from datetime import timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from website.models import Order, TelegramNotice
from website.payments import mark_order_paid
from website.telegram_queue import claim, deliver_one, enqueue, finish
from website.tests.test_payments import PaymentTestBase


class TelegramQueueTests(PaymentTestBase):
    def test_rolls_back_with_payment_and_duplicate_does_not_duplicate_event(self):
        order = self.make_order()
        with transaction.atomic():
            mark_order_paid(order)
            self.assertTrue(TelegramNotice.objects.filter(order=order, event="paid").exists())
            transaction.set_rollback(True)
        self.assertFalse(TelegramNotice.objects.exists())
        mark_order_paid(order)
        mark_order_paid(order)
        self.assertEqual(TelegramNotice.objects.filter(order=order, event="paid").count(), 1)

    @patch("website.telegram_queue._send_telegram", side_effect=[False, True])
    def test_failure_then_retry_no_duplicate(self, send):
        order = self.make_order()
        event = enqueue(order, "created")
        self.assertEqual(enqueue(order, "created").pk, event.pk)
        self.assertFalse(deliver_one())
        event.refresh_from_db()
        self.assertEqual(event.attempts, 1)
        self.assertIsNone(event.sent_at)
        self.assertIsNone(deliver_one())
        event.next_try = timezone.now() - timedelta(seconds=1)
        event.save()
        self.assertTrue(deliver_one())
        event.refresh_from_db()
        self.assertIsNotNone(event.sent_at)
        self.assertEqual(event.problem, "")
        self.assertIsNone(deliver_one())
        self.assertEqual(send.call_count, 2)

    def test_crashed_worker_stale_lease_cannot_ack(self):
        enqueue(self.make_order(), "created")
        original = claim()
        self.assertIsNone(claim())
        TelegramNotice.objects.update(next_try=timezone.now() - timedelta(seconds=1))
        second = claim()
        self.assertNotEqual(second.lease, original.lease)
        self.assertEqual(finish(original, True), 0)
        self.assertEqual(finish(second, True), 1)

    @override_settings(TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
    def test_unconfigured_delivery_is_not_marked_sent(self):
        notice = enqueue(self.make_order(), "created")
        self.assertFalse(deliver_one())
        notice.refresh_from_db()
        self.assertIsNone(notice.sent_at)

    @patch("website.telegram_queue._send_telegram", return_value=True)
    def test_delayed_message_does_not_claim_unpaid(self, send):
        order = self.make_order()
        enqueue(order, "created")
        Order.objects.filter(pk=order.pk).update(status=Order.STATUS_PAID)
        self.assertTrue(deliver_one())
        self.assertNotIn("ожидает оплаты", send.call_args.args[1])
        self.assertIn("Оплачен", send.call_args.args[1])
