from django.conf import settings
from django.http import HttpResponseRedirect


class StorefrontDomainMiddleware:
    """New visitors share one hostname. Keep old www sessions and payment callbacks intact."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.method in ("GET", "HEAD")
            and request.get_host().lower() == "www.meadowshore.ru"
            and not request.COOKIES.get(settings.SESSION_COOKIE_NAME)
            and not request.path.startswith(("/checkout/", "/payments/", "/admin/", "/django-admin/"))
        ):
            response = HttpResponseRedirect("https://meadowshore.ru" + request.get_full_path())
            response["Cache-Control"] = "private, no-store"
            return response
        return self.get_response(request)
