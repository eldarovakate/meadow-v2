from datetime import timedelta

from django.test import Client, override_settings
from django.utils import timezone

from website.models import ShoppingState, ProductSizeStock, ProductPage
from .test_product_page import ServedProductBase

AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


@override_settings(CHECKOUT_ENABLED=False)
class ShoppingTests(ServedProductBase):
    def setUp(self):
        super().setUp()
        self.key = f"{self.product.pk}:M"

    def add(self, c, size="M"):
        return c.post(f"/cart/add/{self.product.pk}/", {"size": size}, **AJAX).json()

    def favorite(self, c, flag="1"):
        return c.post(f"/favorites/toggle/{self.product.pk}/", {"favorite": flag}, **AJAX).json()

    def check(self, c, count, favorite):
        resp = c.get("/cart/")
        self.assertEqual(resp.context["cart_item_count"], count)
        self.assertEqual(resp.context["summary"]["count"], count)
        self.assertNotContains(resp, 'href="/checkout/"')
        resp = c.get("/favorites/")
        self.assertEqual(resp.context["favorite_count"], int(favorite))
        self.assertEqual(len(resp.context["products"]), int(favorite))

    def test_guest_login_logout_second_device_and_account_isolation(self):
        self.client.get(self.product.url)
        self.add(self.client)
        self.favorite(self.client)
        self.check(self.client, 1, True)
        self.assertEqual(ShoppingState.objects.filter(user=None).count(), 1)
        self.client.post("/account/login/", {"email": self.user.email, "password": "pw12345!"})
        self.assertFalse(ShoppingState.objects.filter(user=None).exists())
        self.check(self.client, 1, True)
        self.client.get("/account/logout/")
        self.check(self.client, 0, False)
        self.client.force_login(self.other_user)
        self.check(self.client, 0, False)
        phone = Client()
        phone.force_login(self.user)
        self.check(phone, 1, True)
        self.add(phone)
        self.favorite(phone, "0")
        self.client.logout()
        self.client.force_login(self.user)
        self.check(self.client, 2, False)
        phone.post(f"/cart/remove/{self.product.pk}/M/", **AJAX)
        self.check(self.client, 0, False)

    def test_guest_merge_is_union_and_max_not_a_duplicate(self):
        self.client.force_login(self.user)
        self.add(self.client)
        self.add(self.client)
        self.favorite(self.client)
        ProductSizeStock.objects.create(page=self.product, size="L", quantity=2)
        phone = Client()
        self.add(phone)
        self.add(phone, "L")
        self.favorite(phone)
        phone.force_login(self.user)
        expected = {self.key: 2, f"{self.product.pk}:L": 1}
        self.assertEqual(ShoppingState.objects.get(user=self.user).cart, expected)
        self.check(self.client, 3, True)
        phone.logout()
        phone.force_login(self.user)
        self.check(phone, 3, True)

    def test_star_is_idempotent_and_does_not_change_cart_token(self):
        self.client.force_login(self.user)
        self.add(self.client)
        revision = ShoppingState.objects.get(user=self.user).revision
        for _ in range(2):
            self.assertTrue(self.favorite(self.client)["is_favorite"])
        self.assertEqual(ShoppingState.objects.get(user=self.user).revision, revision)
        self.check(self.client, 1, True)

    def test_legacy_session_migrates_once(self):
        s = self.client.session
        s["cart"] = {self.key: 2}
        s["favorite_product_ids"] = [self.product.pk]
        s.save()
        self.check(self.client, 2, True)
        self.assertNotIn("cart", self.client.session)
        self.client.force_login(self.user)
        self.check(self.client, 2, True)
        self.client.logout()
        self.client.force_login(self.user)
        self.check(self.client, 2, True)

    def test_unpublished_product_no_longer_counts(self):
        self.add(self.client)
        self.favorite(self.client)
        ProductPage.objects.filter(pk=self.product.pk).update(live=False)
        self.check(self.client, 0, False)

    def test_zero_stock_update_removes_line(self):
        self.add(self.client)
        ProductSizeStock.objects.filter(page=self.product).update(quantity=0)
        data = self.client.post(f"/cart/update/{self.product.pk}/M/", {"quantity": 3}, **AJAX).json()
        self.assertIsNone(data["item"])
        self.check(self.client, 0, False)
        self.assertEqual(ShoppingState.objects.get().cart, {})

    @override_settings(ALLOWED_HOSTS=["testserver", "www.meadowshore.ru", "meadowshore.ru"])
    def test_new_www_visitor_redirect_keeps_path_and_leaves_existing_cart_usable(self):
        response = self.client.get("/cart/?from=card", HTTP_HOST="www.meadowshore.ru")
        self.assertEqual(response.url, "https://meadowshore.ru/cart/?from=card")
        self.add(self.client)
        page = self.client.get("/cart/", HTTP_HOST="www.meadowshore.ru")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["cart_item_count"], 1)

    def test_expired_guest_does_not_transfer(self):
        self.add(self.client)
        self.favorite(self.client)
        ShoppingState.objects.filter(user=None).update(expires_at=timezone.now() - timedelta(days=1))
        self.check(self.client, 0, False)
        self.client.force_login(self.user)
        self.check(self.client, 0, False)
