from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from website.models import Order, ProductPage, ProductSizeStock
from website.tests.test_launch_hardening import checkout_payload
from website.tests.test_payments import PaymentTestBase, make_payment
from website.utils import parse_price_to_int


class PriceParsingTests(SimpleTestCase):
    def test_existing_prices_and_whole_rubles(self):
        for value in (4800, "4800", "4 800,00 ₽", "4\u00a0800.00", "4\u202f800 руб.", "4800₽"):
            self.assertEqual(parse_price_to_int(value), 4800)

    def test_ambiguous_prices_cannot_be_charged(self):
        for value in (None, "", "0", "4,800", "4800.20", "-4800", "48 00", "4800/4900", "2147483648"):
            self.assertIsNone(parse_price_to_int(value))


@override_settings(CHECKOUT_ENABLED=True)
@patch("website.payments.yookassa_client")
class CheckoutConfirmationTests(PaymentTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.add()

    def add(self):
        self.client.post(reverse("cart_add", args=[self.product.pk]), {"size": "M"})

    def assert_reconfirm(self, data, api):
        response = self.client.post("/checkout/", data)
        self.assertContains(response, "Проверьте состав и сумму заказа ещё раз")
        self.assertFalse(Order.objects.exists())
        self.assertEqual(ProductSizeStock.objects.get(page=self.product).quantity, 5)
        api.create_payment.assert_not_called()
        return response

    def test_admin_rejects_fractional_prices(self, api):
        self.product.price = "4 800,20 ₽"
        with self.assertRaises(ValidationError) as error:
            self.product.clean()
        self.assertIn("price", error.exception.message_dict)

    def test_price_change_requires_another_confirmation(self, api):
        data = checkout_payload(self.client)
        ProductPage.objects.filter(pk=self.product.pk).update(price="1 750,00 ₽")
        page = self.assert_reconfirm(data, api)
        self.assertEqual(page.context["total"], 1750)
        data["checkout_token"] = page.context["form"]["checkout_token"].value()
        api.create_payment.return_value = make_payment("current", "pending", "1750.00", order_id=1)
        self.client.post("/checkout/", data)
        order = Order.objects.get()
        self.assertEqual(order.total, 1750)
        self.assertEqual(order.items.get().subtotal, order.total)
        self.assertEqual(api.create_payment.call_args.args[0]["amount"]["value"], "1750.00")

    def test_cart_change_requires_another_confirmation(self, api):
        data = checkout_payload(self.client)
        self.add()
        page = self.assert_reconfirm(data, api)
        self.assertEqual(page.context["total"], 3000)

    def test_mode_change_requires_another_confirmation(self, api):
        with self.settings(SALES_MODE="preorder"):
            data = checkout_payload(self.client)
        self.assert_reconfirm(data, api)

    def test_missing_and_invalid_tokens_cannot_create_orders(self, api):
        data = checkout_payload(self.client)
        data.pop("checkout_token")
        self.assert_reconfirm(data, api)
        self.assert_reconfirm(dict(data, checkout_token="old"), api)

    def test_two_tabs_one_order_new_purchase_gets_a_different_token(self, api):
        first = checkout_payload(self.client)
        second = checkout_payload(self.client)
        self.assertEqual(first["checkout_token"], second["checkout_token"])
        api.create_payment.return_value = make_payment("one", "pending", "1500.00", order_id=1)
        self.client.post("/checkout/", first)
        other = self.client.post("/checkout/", second)
        self.assertEqual(other.url, reverse("order_success", args=[Order.objects.get().pk]))
        self.assertEqual(ProductSizeStock.objects.get(page=self.product).quantity, 4)
        api.create_payment.assert_called_once()
        self.add()
        self.assertNotEqual(first["checkout_token"], checkout_payload(self.client)["checkout_token"])
