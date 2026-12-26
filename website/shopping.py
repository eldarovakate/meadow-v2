"""Persist one basket per account, with an independent, expiring guest basket."""
import uuid
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db import transaction
from django.dispatch import receiver
from django.utils import timezone

GUEST_REF = "shopping_guest"
LEGACY = ("cart", "favorite_product_ids", "cart_revision")


def _expiry():
    return timezone.now() + timedelta(seconds=settings.SESSION_COOKIE_AGE)


def _identity(request):
    if request.user.is_authenticated:
        return {"user_id": request.user.pk}
    if GUEST_REF not in request.session:
        # Seed on a rendered page so the first two parallel button clicks agree.
        request.session[GUEST_REF] = uuid.uuid4().hex
    return {"guest_id": request.session[GUEST_REF]}


def _locked(request):
    from .models import ShoppingState
    owner = _identity(request)
    guest = "guest_id" in owner
    defaults = {"expires_at": _expiry()} if guest else {}
    row, _ = ShoppingState.objects.select_for_update().get_or_create(**owner, defaults=defaults)
    if guest and row.expires_at <= timezone.now():
        row.cart, row.favorites, row.revision = {}, [], uuid.uuid4()
    return row


def _merge(row, cart, favorites, *, limit):
    from .models import ProductPage
    merged = dict(row.cart)
    for key, quantity in cart.items():
        pid, sep, size = key.partition(":")
        if not (sep and pid.isdecimal() and len(pid) <= 10 and size and type(quantity) is int):
            continue
        if quantity <= 0:
            continue
        merged[key] = max(merged.get(key, 0), quantity)
    if limit and merged:
        products = ProductPage.objects.live().filter(
            pk__in={int(key.split(":")[0]) for key in merged}
        ).prefetch_related("size_stocks")
        stocks = {p.pk: {s.size: s.quantity for s in p.size_stocks.all()} for p in products}
        for key in list(merged):
            pid, size = key.split(":", 1)
            sizes = stocks.get(int(pid))
            if sizes is None:
                del merged[key]
                continue
            if sizes or size != "-":
                merged[key] = min(merged[key], sizes.get(size, 0))
            if not merged[key]:
                del merged[key]
    if merged != row.cart:
        row.revision = uuid.uuid4()
    row.cart = merged
    row.favorites = sorted(set(row.favorites).union(i for i in favorites if type(i) is int and i > 0))


def _import_session(request):
    """Import old sessions on first use and consume the guest row once on login."""
    from .models import ShoppingState
    ref = request.session.get(GUEST_REF) if request.user.is_authenticated else None
    if not ref and not any(k in request.session for k in LEGACY):
        return
    with transaction.atomic():
        guest = None
        if ref:
            guest = ShoppingState.objects.select_for_update().filter(guest_id=ref, user=None).first()
        if guest or request.session.get("cart") or request.session.get("favorite_product_ids"):
            row = _locked(request)
            _merge(row, request.session.get("cart", {}), request.session.get("favorite_product_ids", []), limit=False)
            if guest:
                if guest.expires_at > timezone.now():
                    _merge(row, guest.cart, guest.favorites, limit=True)
                guest.delete()
            row.save()
    if ref:
        request.session.pop(GUEST_REF, None)
    for key in LEGACY:
        request.session.pop(key, None)
    request.__dict__.pop("_shop_data", None)


@receiver(user_logged_out, dispatch_uid="website.save_legacy_basket")
@receiver(user_logged_in, dispatch_uid="website.merge_guest_basket")
def merge_on_login(sender, request, user, **kwargs):
    if request is not None and user is not None:
        request.user = user
        _import_session(request)


def state(request):
    """Read through once per request. Counts and visible lists use the same set."""
    from .models import ProductPage, ShoppingState
    if hasattr(request, "_shop_data"):
        return request._shop_data
    _import_session(request)
    fresh = request.user.is_anonymous and GUEST_REF not in request.session
    owner = _identity(request)
    row = None if fresh else ShoppingState.objects.filter(**owner).first()
    if row is None or (row.expires_at and row.expires_at <= timezone.now()):
        row = ShoppingState(**owner)
    ids = set(row.favorites) | {int(key.split(":")[0]) for key in row.cart}
    if ids:
        live = set(ProductPage.objects.live().filter(pk__in=ids).values_list("pk", flat=True))
        row.cart = {k: v for k, v in row.cart.items() if int(k.split(":")[0]) in live}
        row.favorites = sorted(live.intersection(row.favorites))
    request._shop_data = row
    return row


@contextmanager
def edit_state(request):
    """Read-modify-write under one database lock, including across login sessions."""
    _import_session(request)
    with transaction.atomic():
        row = _locked(request)
        before = dict(row.cart)
        yield row
        if row.cart != before:
            row.revision = uuid.uuid4()
        if row.guest_id:
            row.expires_at = _expiry()
            request.session.modified = True
        row.save()
    request.__dict__.pop("_shop_data", None)
