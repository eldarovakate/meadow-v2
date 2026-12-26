from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from wagtail.models import Site

from website.models import Order, ProductSizeStock
from website.payments import create_order_payment
from website.tests.test_payments import PaymentTestBase, make_payment


@override_settings(CHECKOUT_ENABLED=False)
@patch("website.payments.yookassa_client")
class StorePauseTests(PaymentTestBase):
    def setUp(self):
        super().setUp()
        site = Site.objects.get(is_default_site=True)
        site.root_page = self.catalog.get_parent()
        site.save()

    def add_product(self):
        response = self.client.post(
            reverse("cart_add", args=[self.product.pk]), {"size": "M"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.json()["cart_count"], 1)

    def test_guest_catalog_cart_and_favorites_remain_available(self, api):
        self.add_product()
        response = self.client.post(
            reverse("favorite_toggle", args=[self.product.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertTrue(response.json()["is_favorite"])
        for url in (self.catalog.url, self.product.url, reverse("cart"), reverse("favorites")):
            page = self.client.get(url)
            self.assertContains(page, "Приём заказов временно приостановлен")
            self.assertContains(page, self.product.title)
            self.assertNotContains(page, 'href="/checkout/"')
            self.assertNotContains(page, "рассчитывается при оформлении")
        api.create_payment.assert_not_called()

    def test_guest_cannot_start_checkout(self, api):
        for url in (reverse("checkout"), reverse("order_payment_retry", args=[1])):
            for method in (self.client.get, self.client.post):
                response = method(url)
                self.assertRedirects(response, reverse("cart"), fetch_redirect_response=False)
                self.assertIn("no-store", response["Cache-Control"])
        api.create_payment.assert_not_called()

    def test_old_form_cannot_create_order_or_preorder(self, api):
        self.client.force_login(self.user)
        self.add_product()
        for mode in ("preorder", "sales"):
            with self.settings(SALES_MODE=mode):
                data = dict(full_name="Test Buyer", phone="+79990000000", email=self.user.email,
                            city="Moscow", street="Test street", house="2", postal_code="123456",
                            checkout_token="a" * 32)
                response = self.client.post(reverse("checkout"), data, follow=True)
                self.assertEqual(response.redirect_chain, [(reverse("cart"), 302)])
                self.assertContains(response, self.product.title)
                self.assertContains(response, "Оформление и оплата временно недоступны")
                self.assertNotContains(response, "Открытие продаж")
                self.assertFalse(Order.objects.exists())
                self.assertEqual(ProductSizeStock.objects.get(page=self.product).quantity, 5)
        api.create_payment.assert_not_called()

    def test_retry_cannot_reserve_stock_or_create_payment(self, api):
        self.client.force_login(self.user)
        order = self.make_order(reserve=False)
        order.status = Order.STATUS_CANCELLED
        order.save()
        self.assertNotContains(self.client.get(reverse("order_success", args=[order.pk])), "/retry/")
        response = self.client.post(reverse("order_payment_retry", args=[order.pk]))
        self.assertRedirects(response, reverse("cart"), fetch_redirect_response=False)
        with self.assertRaisesMessage(RuntimeError, "Checkout is disabled"):
            create_order_payment(order, "https://example.com/")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS_CANCELLED)
        self.assertFalse(order.payment_idempotence_key)
        self.assertEqual(ProductSizeStock.objects.get(page=self.product).quantity, 5)
        api.create_payment.assert_not_called()

    def test_previous_payment_can_settle_but_link_is_hidden(self, api):
        self.client.force_login(self.user)
        order = self.make_order()
        order.payment_id = "pay_previous"
        order.save()
        api.find_payment.return_value = make_payment(order.payment_id, "pending", "1500.00", order_id=order.pk)
        status_url = reverse("order_success", args=[order.pk])
        page = self.client.get(status_url)
        self.assertContains(page, "Оплата пока не подтверждена")
        self.assertNotContains(page, "https://yookassa.ru/pay/fake")
        self.assertIsNone(page.context["payment_url"])
        api.find_payment.return_value = make_payment(order.payment_id, "succeeded", "1500.00", order_id=order.pk)
        response = self.client.post(
            reverse("yookassa_webhook"),
            {"event": "payment.succeeded", "object": {"id": order.payment_id}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS_PAID)
        self.assertContains(self.client.get(status_url), "Спасибо за заказ")
        api.create_payment.assert_not_called()
