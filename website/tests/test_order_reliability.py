from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections, connections
from django.shortcuts import get_object_or_404
from django.test import Client, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from wagtail.models import Page

from website.models import CatalogPage, Order, OrderItem, ProductPage, ProductSizeStock
from website.payments import sync_order_payment
from website.stock import InsufficientStockError, reserve_stock_for_lines
from website.tests.test_payments import PaymentTestBase, User, make_payment


@override_settings(CHECKOUT_ENABLED=True)
@patch("website.payments.yookassa_client")
class RetrySafetyTests(PaymentTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.order = self.make_order(reserve=False)
        self.order.status = Order.STATUS_CANCELLED
        self.order.payment_id = "old-payment"
        self.order.save()
        self.retry_url = reverse("order_payment_retry", args=[self.order.pk])

    def assert_rejected(self, api):
        self.assertRedirects(
            self.client.post(self.retry_url),
            reverse("order_success", args=[self.order.pk]), fetch_redirect_response=False,
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_CANCELLED)
        self.assertEqual(self.order.payment_id, "old-payment")
        self.assertEqual(ProductSizeStock.objects.get(page=self.product).quantity, 5)
        api.create_payment.assert_not_called()

    def test_missing_product_in_one_of_two_items(self, api):
        OrderItem.objects.create(order=self.order, product=None, product_title="Unavailable",
                                 size="M", quantity=1, unit_price=1500)
        self.order.total = 3000
        self.order.save()
        self.assert_rejected(api)

    def test_order_without_items(self, api):
        self.order.items.all().delete()
        self.assert_rejected(api)

    def test_inconsistent_total(self, api):
        self.order.total = 900
        self.order.save()
        self.assert_rejected(api)

    def test_price_changed_since_cancellation(self, api):
        ProductPage.objects.filter(pk=self.product.pk).update(price="1700")
        self.assert_rejected(api)

    def test_reservation_rechecks_price_under_lock(self, api):
        ProductPage.objects.filter(pk=self.product.pk).update(price="1700")
        with self.assertRaises(InsufficientStockError):
            reserve_stock_for_lines([dict(product=self.product, size="M", quantity=1, unit_price=1500)])
        self.assertEqual(ProductSizeStock.objects.get(page=self.product).quantity, 5)

    def test_link_from_unverified_payment_is_hidden(self, api):
        self.order.status = Order.STATUS_NEW
        self.order.save()
        for value, currency, order_id in (("100.00", "RUB", self.order.pk),
                                          ("1500.00", "USD", self.order.pk),
                                          ("1500.00", "RUB", self.order.pk + 1)):
            api.find_payment.return_value = make_payment("old-payment", "pending", value, currency, order_id)
            response = self.client.get(reverse("order_success", args=[self.order.pk]))
            self.assertIsNone(response.context["payment_url"])
            self.assertNotContains(response, "https://yookassa.ru/pay/fake")
            self.assertEqual(response.context["payment_state"], "unavailable")

    def test_old_api_result_cannot_affect_a_new_attempt(self, api):
        self.order.status = Order.STATUS_NEW
        self.order.save()
        Order.objects.filter(pk=self.order.pk).update(payment_id="new-payment")
        for status in ("pending", "succeeded", "canceled"):
            api.find_payment.return_value = make_payment("old-payment", status, "1500.00", order_id=self.order.pk)
            order, payment = sync_order_payment(self.order)
            self.assertIsNone(payment)
            self.assertEqual(order.payment_id, "new-payment")
            self.assertEqual(order.status, Order.STATUS_NEW)
            self.assertEqual(ProductSizeStock.objects.get(page=self.product).quantity, 5)


@skipUnlessDBFeature("has_select_for_update")
@override_settings(CHECKOUT_ENABLED=True, SALES_MODE="sales", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
class ParallelRetryTests(TransactionTestCase):
    # Wagtail's initial tree is required by other TransactionTestCases too.
    serialized_rollback = True

    def setUp(self):
        root = Page.objects.get(pk=1)
        catalog = CatalogPage(title="Test Catalog", slug="parallel-catalog")
        root.add_child(instance=catalog)
        self.product = ProductPage(title="Test Shirt", slug="test-shirt", price="1500")
        catalog.add_child(instance=self.product)
        self.stock = ProductSizeStock.objects.create(page=self.product, size="M", quantity=4)
        self.user = User.objects.create_user(username="retry-buyer", password=None)

    def test_opposite_cart_order_locks_products_in_one_order(self):
        second = ProductPage(title="Test Shirt Two", slug="shirt-two", price="1500")
        self.product.get_parent().specific.add_child(instance=second)
        other = ProductSizeStock.objects.create(page=second, size="M", quantity=4)
        lines = [dict(product=p, size="M", quantity=1) for p in (self.product, second)]
        barrier = Barrier(2, timeout=10)

        def reserve(cart):
            close_old_connections()
            try:
                barrier.wait()
                reserve_stock_for_lines(cart)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(reserve, [lines, list(reversed(lines))]))
        self.stock.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((self.stock.quantity, other.quantity), (2, 2))

    @patch("website.payments.yookassa_client")
    def test_two_simultaneous_retries_reserve_and_pay_once(self, api):
        order = Order.objects.create(user=self.user, total=1500, status=Order.STATUS_CANCELLED,
                                     payment_id="previous", payment_idempotence_key="previous-key")
        OrderItem.objects.create(order=order, product=self.product, product_title=self.product.title,
                                 size="M", quantity=1, unit_price=1500)
        api.create_payment.return_value = make_payment("new", "pending", "1500.00", order_id=order.pk)
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(self.user)
        barrier = Barrier(2, timeout=10)

        def read_order(*args, **kwargs):
            result = get_object_or_404(*args, **kwargs)
            if args[0] is Order:  # Both requests see CANCELLED before the first row lock.
                barrier.wait()
            return result

        def submit(client):
            close_old_connections()
            try:
                return client.post(reverse("order_payment_retry", args=[order.pk])).url
            finally:
                connections.close_all()

        with patch("website.views.get_object_or_404", side_effect=read_order):
            with ThreadPoolExecutor(max_workers=2) as pool:
                urls = list(pool.map(submit, clients))

        self.stock.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.stock.quantity, 3)
        api.create_payment.assert_called_once()
        self.assertEqual(order.payment_id, "new")
        self.assertCountEqual(urls, ["https://yookassa.ru/pay/fake", reverse("order_success", args=[order.pk])])
