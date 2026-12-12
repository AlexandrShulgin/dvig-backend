from allauth.socialaccount.providers.oauth2.views import OAuth2LoginView, OAuth2CallbackView
from allauth.socialaccount.providers.yandex.views import YandexOAuth2Adapter


class YandexRuOAuth2Adapter(YandexOAuth2Adapter):
    """Адаптер Yandex OAuth с конечной точкой авторизации в зоне ru"""

    authorize_url = 'https://oauth.yandex.ru/authorize'


class YandexRuOAuth2LoginView(OAuth2LoginView):
    def get_provider(self):
        provider = super().get_provider()
        provider.oauth2_adapter_class = YandexRuOAuth2Adapter

        return provider


yandex_oauth2_login = YandexRuOAuth2LoginView.adapter_view(YandexRuOAuth2Adapter)
yandex_oauth2_callback = OAuth2CallbackView.adapter_view(YandexRuOAuth2Adapter)
