import logging
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.forms import AddressForm, ProfileForm
from accounts.models import Profile

from .cart import (
    add_item,
    checkout_token_for,
    clear_cart,
    find_line,
    get_cart_count,
    get_cart_lines,
    get_cart_summary,
    line_payload,
    remove_item,
    update_quantity,
)
from .favorites import get_favorite_count, get_favorite_ids, toggle_favorite
from .forms import CheckoutForm
from .models import Order, OrderItem, ProductPage
from .notifications import send_order_notifications
from .payments import (
    PaymentAPIUnavailable,
    WebhookMalformed,
    create_order_payment,
    mark_order_cancelled,
    process_webhook_event,
    sync_order_payment,
)
from .stock import InsufficientStockError, is_product_sellable, reserve_stock_for_lines
from .utils import MAX_RUBLES
from .telegram_queue import enqueue

logger = logging.getLogger(__name__)


def favorites_view(request):
    favorite_ids = get_favorite_ids(request)
    products = ProductPage.objects.filter(id__in=favorite_ids).live()
    catalog_products = ProductPage.objects.live().exclude(id__in=favorite_ids).order_by('-first_published_at')
    return render(request, "website/favorites_page.html", {
        "products": products,
        "favorite_ids": favorite_ids,
        "catalog_products": catalog_products,
    })


def account_view(request):
    if not request.user.is_authenticated:
        return render(request, "website/account_page.html")

    profile, _ = Profile.objects.get_or_create(user=request.user)
    action = request.POST.get("action") if request.method == "POST" else None

    profile_form = ProfileForm(
        request.POST if action == "profile" else None,
        initial={
            "last_name": request.user.last_name,
            "first_name": request.user.first_name,
            "patronymic": profile.patronymic,
            "phone": profile.phone,
        },
    )
    address_form = AddressForm(
        request.POST if action == "address" else None,
        initial={
            "city": profile.city,
            "street": profile.street,
            "house": profile.house,
            "postal_code": profile.postal_code,
        },
    )
    password_form = PasswordChangeForm(
        request.user,
        request.POST if action == "password" else None,
    )

    if action == "profile" and profile_form.is_valid():
        request.user.last_name = profile_form.cleaned_data["last_name"]
        request.user.first_name = profile_form.cleaned_data["first_name"]
        request.user.save(update_fields=["last_name", "first_name"])
        profile.patronymic = profile_form.cleaned_data["patronymic"]
        profile.phone = profile_form.cleaned_data["phone"]
        profile.save(update_fields=["patronymic", "phone"])
        messages.success(request, "Личные данные обновлены.")
        return redirect("account")

    if action == "address" and address_form.is_valid():
        profile.city = address_form.cleaned_data["city"]
        profile.street = address_form.cleaned_data["street"]
        profile.house = address_form.cleaned_data["house"]
        profile.postal_code = address_form.cleaned_data.get("postal_code", "")
        profile.save(update_fields=["city", "street", "house", "postal_code"])
        messages.success(request, "Адрес сохранён.")
        return redirect("account")

    if action == "password" and password_form.is_valid():
        user = password_form.save()
        update_session_auth_hash(request, user)
        messages.success(request, "Пароль изменён.")
        return redirect("account")

    orders = request.user.orders.all().prefetch_related('items__product__main_image')

    return render(request, "website/account_page.html", {
        "profile_form": profile_form,
        "address_form": address_form,
        "password_form": password_form,
        "orders": orders,
    })


def _cart_json(request, product_id=None, size=None, **extra):
    """Общий JSON-ответ корзины: счётчик, итоги и (если есть) изменённая позиция."""
    lines = get_cart_lines(request)
    line = find_line(lines, product_id, size) if product_id is not None else None
    return JsonResponse({
        "ok": True,
        "cart_count": get_cart_count(request),
        "summary": get_cart_summary(lines),
        "item": line_payload(line) if line else None,
        **extra,
    })


def cart_view(request):
    lines = get_cart_lines(request)
    summary = get_cart_summary(lines)
    context = {
        "lines": lines,
        "total": summary["total"],
        "summary": summary,
        "favorite_ids": get_favorite_ids(request),
    }
    if not lines:
        context["catalog_products"] = ProductPage.objects.live().order_by('-first_published_at')
    return render(request, "website/cart_page.html", context)


def checkout_required(view):
    """Stop new orders and retries, including forms opened before a pause."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not settings.CHECKOUT_ENABLED:
            response = redirect("cart")
            response["Cache-Control"] = "no-store"
            return response
        return view(request, *args, **kwargs)

    return wrapped


@checkout_required
@login_required
def checkout_view(request):
    # Повторный POST той же формы (двойной клик / повторная отправка после того,
    # как первый запрос уже создал заказ и очистил корзину) — ведём на уже созданный заказ.
    checkout_token = request.POST.get("checkout_token", "") if request.method == "POST" else ""
    if checkout_token:
        existing = Order.objects.filter(user=request.user, checkout_token=checkout_token).first()
        if existing:
            return redirect("order_success", order_id=existing.id)

    lines = get_cart_lines(request)
    if not lines:
        return redirect("cart")

    total = sum(line["subtotal"] for line in lines)
    expected_token = checkout_token_for(request, lines)
    profile = Profile.objects.filter(user=request.user).first()

    initial = {
        "full_name": f"{request.user.last_name} {request.user.first_name}".strip(),
        "email": request.user.email,
        "phone": profile.phone if profile else "",
        "city": profile.city if profile else "",
        "street": profile.street if profile else "",
        "house": profile.house if profile else "",
        "postal_code": profile.postal_code if profile else "",
    }

    if request.method == "POST":
        # Никогда не создавать платёж на сумму, которую покупателю ещё не показали.
        if not constant_time_compare(checkout_token, expected_token):
            data = request.POST.copy()
            data["checkout_token"] = expected_token
            messages.error(request, "Проверьте состав и сумму заказа ещё раз. Заказ пока не создан.")
            return render(request, "website/checkout_page.html", {
                "form": CheckoutForm(data), "lines": lines, "total": total,
            })

        form = CheckoutForm(request.POST)
        if form.is_valid():
            # Единственный источник истины для preorder/sales — server-side settings.SALES_MODE,
            # а не что-либо в request. Ниже это единственная развилка, решающая, вызывать ли ЮKassa.
            is_preorder = settings.SALES_MODE == "preorder"
            order_data = dict(form.cleaned_data)
            checkout_token = order_data.pop("checkout_token")

            try:
                if not 0 < total <= MAX_RUBLES:
                    raise InsufficientStockError("Не удалось подтвердить сумму заказа. Свяжитесь с нами.")
                with transaction.atomic():
                    clear_cart(request)
                    reserve_stock_for_lines(lines)
                    # checkout_token уникален: если параллельный POST той же формы уже
                    # создал заказ, здесь будет IntegrityError и вся транзакция
                    # (включая резерв остатка выше) откатится.
                    order = Order.objects.create(
                        user=request.user,
                        total=total,
                        is_preorder=is_preorder,
                        checkout_token=checkout_token,
                        **order_data,
                    )
                    for line in lines:
                        OrderItem.objects.create(
                            order=order,
                            product=line["product"],
                            product_title=line["product"].title,
                            size=line["size"] or "",
                            quantity=line["quantity"],
                            unit_price=line["unit_price"],
                        )
                    enqueue(order, "created")
            except InsufficientStockError as exc:
                # A concurrent submission may already have reserved the last unit.
                existing = Order.objects.filter(user=request.user, checkout_token=checkout_token).first()
                if existing:
                    return redirect("order_success", order_id=existing.pk)
                messages.error(request, str(exc))
                return render(request, "website/checkout_page.html", {"form": form, "lines": lines, "total": total})
            except IntegrityError:
                existing = Order.objects.filter(user=request.user, checkout_token=checkout_token).first()
                if existing:
                    return redirect("order_success", order_id=existing.id)
                raise

            send_order_notifications(order)

            if is_preorder:
                # preorder = no payment: create_order_payment() (единственное место,
                # откуда вызывается ЮKassa для нового заказа) здесь не вызывается вовсе.
                return redirect("order_success", order_id=order.id)

            return_url = request.build_absolute_uri(reverse("order_success", args=[order.id]))
            try:
                payment_url = create_order_payment(order, return_url)
            except Exception:
                logger.exception("Не удалось создать платёж ЮKassa для заказа №%s", order.id)
                mark_order_cancelled(order)
                return redirect("order_success", order_id=order.id)

            return redirect(payment_url)
    else:
        form = CheckoutForm(initial={**initial, "checkout_token": expected_token})

    return render(request, "website/checkout_page.html", {"form": form, "lines": lines, "total": total})


@login_required
def order_success_view(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)

    if order.is_preorder:
        return render(request, "website/order_success_page.html", {
            "order": order,
            "payment_state": "preorder",
        })

    payment_state = None
    payment = None
    if order.status == Order.STATUS_NEW and order.payment_id:
        try:
            order, payment = sync_order_payment(order)
            if payment is None and order.status == Order.STATUS_NEW:
                payment_state = "unavailable"
        except PaymentAPIUnavailable:
            payment_state = "unavailable"

    if payment_state is None:
        if order.status in (Order.STATUS_PAID, Order.STATUS_SHIPPED, Order.STATUS_COMPLETED):
            payment_state = "paid"
        elif order.status == Order.STATUS_CANCELLED:
            payment_state = "cancelled" if order.payment_id else "create_failed"
        else:
            payment_state = "pending"

    # Покупатель вернулся из ЮKassa, не оплатив: даём вернуться к ТОМУ ЖЕ платежу
    # (confirmation_url из verified-ответа API) — без нового заказа и нового резерва.
    payment_url = None
    if (
        settings.CHECKOUT_ENABLED
        and payment_state == "pending"
        and getattr(payment, "status", None) == "pending"
    ):
        payment_url = getattr(getattr(payment, "confirmation", None), "confirmation_url", None)

    return render(request, "website/order_success_page.html", {
        "order": order,
        "payment_state": payment_state,
        "payment_url": payment_url,
    })


@checkout_required
@login_required
@require_POST
def order_payment_retry_view(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)

    if order.is_preorder:
        # Защита в глубину: даже прямой POST на этот эндпоинт не должен запускать
        # ЮKassa для предзаказа — тот же принцип, что и в checkout_view.
        messages.error(request, "Предзаказ не требует оплаты.")
        return redirect("order_success", order_id=order.id)

    if order.status == Order.STATUS_NEW and order.payment_id:
        try:
            order, _payment = sync_order_payment(order)
        except PaymentAPIUnavailable:
            messages.error(request, "Не удалось проверить оплату, попробуйте позже.")
            return redirect("order_success", order_id=order.id)

    if order.status != Order.STATUS_CANCELLED:
        messages.error(request, "Этот заказ нельзя повторно оплатить.")
        return redirect("order_success", order_id=order.id)

    # После ответа провайдера другой запрос уже мог изменить попытку оплаты.
    previous_attempt = (order.payment_id, order.payment_idempotence_key)
    try:
        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update(), pk=order_id, user=request.user
            )
            if (
                order.is_preorder
                or order.status != Order.STATUS_CANCELLED
                or (order.payment_id, order.payment_idempotence_key) != previous_attempt
            ):
                return redirect("order_success", order_id=order.pk)

            items = list(order.items.select_for_update().order_by("pk").prefetch_related("product"))
            if not items or any(item.product is None for item in items):
                raise InsufficientStockError("Товар из заказа недоступен. Проверьте заказ перед оплатой.")
            if order.total <= 0 or order.total != sum(item.subtotal for item in items):
                raise InsufficientStockError("Не удалось подтвердить сумму заказа. Свяжитесь с нами.")
            lines = [
                {"product": item.product, "size": item.size, "quantity": item.quantity,
                 "unit_price": item.unit_price}
                for item in items
            ]
            reserve_stock_for_lines(lines)
            # order.payment_id set = предыдущий Payment был реально создан и затем
            # достоверно подтверждён как canceled через sync_order_payment() выше —
            # это новая, независимая попытка оплаты, ей нужен новый Idempotence-Key.
            # order.payment_id пустой = create_order_payment() тогда упал с
            # исключением ДО получения payment.id (см. checkout_view/этот же view
            # чуть ниже) — итог того вызова на стороне ЮKassa неизвестен, поэтому
            # сохранённый payment_idempotence_key НЕ сбрасываем: если тот запрос
            # всё же дошёл до ЮKassa, повтор с тем же ключом вернёт тот же Payment
            # вместо создания дубликата.
            if order.payment_id:
                order.payment_idempotence_key = ""
            order.status = Order.STATUS_NEW
            order.payment_id = ""
            order.save(update_fields=["status", "payment_id", "payment_idempotence_key"])
    except InsufficientStockError as exc:
        messages.error(request, str(exc))
        return redirect("order_success", order_id=order.id)

    return_url = request.build_absolute_uri(reverse("order_success", args=[order.id]))
    try:
        payment_url = create_order_payment(order, return_url)
    except Exception:
        logger.exception("Не удалось создать повторный платёж ЮKassa для заказа №%s", order.id)
        mark_order_cancelled(order)
        return redirect("order_success", order_id=order.id)

    return redirect(payment_url)


@csrf_exempt
@require_POST
def yookassa_webhook_view(request):
    try:
        process_webhook_event(request.body)
    except WebhookMalformed:
        return HttpResponseBadRequest()
    except PaymentAPIUnavailable:
        logger.error("ЮKassa webhook: API временно недоступно, запрошен повтор доставки")
        return HttpResponse(status=502)
    except Exception:
        logger.exception("Ошибка обработки webhook ЮKassa")
        return HttpResponseBadRequest()
    return HttpResponse(status=200)


@require_POST
def cart_add_view(request, page_id):
    product = get_object_or_404(ProductPage, id=page_id)
    size = request.POST.get("size") or None
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

    if not is_product_sellable(product):
        if is_ajax:
            return JsonResponse({"ok": False, "error": "Товар сейчас недоступен для заказа"}, status=400)
        return redirect(product.url or "/catalog/")

    size_stocks = list(product.size_stocks.all())
    max_quantity = None
    if size_stocks:
        stock = next((s for s in size_stocks if s.size == size), None)
        max_quantity = stock.quantity if stock else 0
        if not size or not max_quantity:
            if is_ajax:
                return JsonResponse({"ok": False, "error": "Выберите доступный размер"}, status=400)
            return redirect(request.POST.get("next") or product.url)

    if not size_stocks and size:
        return JsonResponse({"ok": False, "error": "Размер недоступен"}, status=400)
    _, capped = add_item(request, product.id, size, quantity=1, max_quantity=max_quantity)

    if is_ajax:
        # capped: количество упёрлось в остаток — мини-корзина скажет об этом, а не сделает вид, что добавила
        return _cart_json(request, product.id, size, capped=capped)

    next_url = request.POST.get("next") or "/cart/"
    return redirect(next_url)


@require_POST
def cart_remove_view(request, page_id, size):
    remove_item(request, page_id, None if size == "-" else size)
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return _cart_json(request)
    return redirect(request.POST.get("next") or "cart")


@require_POST
def cart_update_view(request, page_id, size):
    size_value = None if size == "-" else size
    try:
        quantity = int(request.POST.get("quantity", 1))
    except ValueError:
        quantity = 1

    max_quantity = None
    product = ProductPage.objects.filter(id=page_id).first()
    if not product or not is_product_sellable(product):
        max_quantity = 0
    elif size_value:
        stock = product.size_stocks.filter(size=size_value).first()
        max_quantity = stock.quantity if stock else 0

    delta = {"1": 1, "-1": -1}.get(request.POST.get("delta"))
    update_quantity(request, page_id, size_value, quantity, max_quantity=max_quantity, delta=delta)
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return _cart_json(request, page_id, size_value)
    return redirect("cart")


@require_POST
def favorite_toggle_view(request, page_id):
    get_object_or_404(ProductPage.objects.live(), id=page_id)
    desired = {"1": True, "0": False}.get(request.POST.get("favorite"))
    is_favorite = toggle_favorite(request, page_id, desired=desired)

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"is_favorite": is_favorite, "favorite_count": get_favorite_count(request)})

    next_url = request.POST.get("next") or "/"
    return redirect(next_url)


def design_lab_home_blocks_view(request):
    """Internal, non-CMS showcase of 10 alternative homepage image-section
    layouts. Not linked from navigation, not a Wagtail page — pure dev route
    for comparing composition ideas before any of them are considered for
    the real homepage."""
    from wagtail.images.models import Image as WagtailImage

    def img(title):
        return WagtailImage.objects.filter(title=title).first()

    context = {
        "hero_image": img("PsuGkckF-ND-VxnaQdfUhUR35BIpCEETnXUuhR163Qdl0qhOz8oba4GxStPptuksTIQPFciaSKiEzRfIdUlV6Gj2"),
        "sunset_image": img("Закат в лесу, макро"),
        "fabric_detail_image": img("DSC06505"),
        "hanging_shirt_image": img("DSC06487"),
        "bird_embroidery_image": img("DSC06385"),
        "bird_on_garment_image": img("Певчая птица_вышивка_молочная_дома"),
        "bird_embroidery_flat_image": img("Вышивка. 04. Птица певчая_Вышивка_2.jpg"),
        "hedgehog_print_image": img("Вышивка. 01. Принт Ёж в яблоках. Молочные_3.jpg"),
        "hare_print_image": img("Вышивка. 02. Заяц коричневый_вышивка_1.jpg"),
        "model_field_image": img("DSC09128.jpg"),
        "model_back_squirrel_image": img("DSC09147.jpg"),
        "model_back_squirrel_close_image": img("DSC09171.jpg"),
        "model_bird_portrait_image": img("DSC09196.jpg"),
        "model_forest_wide_image": img("DSC09164.jpg"),
        "model_forest_world_image": img("DSC09103.jpg"),
        "model_arch_image": img("DSC09111.jpg"),
        "fabric_trail_image": img("DSC06548"),
        "garment_trail_image": img("DSC09177.jpg"),
        # Collection Statement Grid (11A-11E) — real photos from
        # "03. Фотосессии/Общие на сайт красивые", picked for these blocks specifically.
        "stmt_model_meadow_image": img("DSC08810.jpg"),
        "stmt_model_hedgehog_gold_image": img("DSC09092.jpg"),
        "stmt_model_hedgehog_gold_alt_image": img("DSC09093.jpg"),
        "stmt_model_hedgehog_gold_side_image": img("DSC08815.jpg"),
        "stmt_model_forest_34_image": img("DSC08785.jpg"),
        "stmt_model_arm_raised_image": img("DSC08793.jpg"),
        "stmt_model_backlit_image": img("DSC08811.jpg"),
        "stmt_moss_trunk_image": img("DSC01361.jpg"),
        "stmt_picnic_pines_image": img("DSC08317.jpg"),
        "stmt_fern_detail_image": img("DSC08420.jpg"),
        "stmt_autumn_lake_image": img("DSC01300.jpg"),
        "stmt_pine_branch_image": img("DSC08661.jpg"),
        "stmt_autumn_forest_image": img("DSC01398.jpg"),
        "stmt_geranium_image": img("DSC06249.jpg"),
        "stmt_moss_mushroom_image": img("DSC08540.jpg"),
        "stmt_willow_golden_image": img("DSC01258.jpg"),
        "stmt_willow_water_image": img("DSC09270.jpg"),
        "stmt_spiraea_image": img("DSC06113.jpg"),
    }
    return render(request, "website/design_lab_home_blocks.html", context)
