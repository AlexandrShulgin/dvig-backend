from django.utils.deprecation import MiddlewareMixin


UTM_PARAMS: list[str] = [
    'utm_term',
    'utm_source',
    'utm_medium',
    'utm_content',
    'utm_campaign',
]

AD_PARAMS: list[str] = [
    'aclk',  # Bing ad click
    'yclid',  # Yandex ad click
    'gclid',  # Google ad click
    'fbclid',  # Facebook ad click
    'twclid',  # Twitter ad click
    'msclkid',  # MSFT ad click (non-Bing)
]


class UTMMiddleware(MiddlewareMixin):
    """Middleware для сохранения utm меток в сессию и последующее их использование"""

    # utm = request.session.get('utm')

    def __call__(self, request):
        utm_data: dict = {}

        for key in UTM_PARAMS + AD_PARAMS:
            if value := request.GET.get(key):
                utm_data[key] = value

        # сохраняем только если есть UTM и их ещё нет
        if utm_data and not request.session.get('utm'):
            request.session['utm'] = utm_data

        return self.get_response(request)


class UTMCookieMiddleware(MiddlewareMixin):
    """Middleware для сохранения utm меток в cookie и последующее их использование"""

    # utm_source = request.COOKIES.get('utm_source')

    def __call__(self, request):
        response = self.get_response(request)

        for key in UTM_PARAMS + AD_PARAMS:
            if key in request.GET and not request.COOKIES.get(key):
                response.set_cookie(
                    key=key,
                    value=request.GET[key],
                    max_age=60 * 60 * 24 * 30,
                    secure=True,
                    samesite='Lax',
                )

        return response
