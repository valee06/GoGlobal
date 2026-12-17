from django.utils import translation
from django.utils.cache import patch_vary_headers


class AuthLanguageMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        language = request.session.get("auth_ui_language", "ru")

        requested_language = request.GET.get("lang")
        if requested_language in ("ru", "en"):
            language = requested_language

        buddy_context = request.GET.get("role") == "buddy" or (
            request.user.is_authenticated and request.user.role == "buddy"
        )
        if buddy_context:
            if requested_language in ("ru", "en"):
                request.session["buddy_ui_language"] = requested_language
            language = request.session.get("buddy_ui_language", "en")

        if language not in ("ru", "en"):
            language = "ru"

        if request.session.get("auth_ui_language") != language:
            request.session["auth_ui_language"] = language

        request.ui_language = language
        request.LANGUAGE_CODE = language

        with translation.override(language):
            response = self.get_response(request)

        response.headers["Content-Language"] = language
        patch_vary_headers(response, ("Cookie",))

        return response