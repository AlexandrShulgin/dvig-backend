from functools import wraps
from ipaddress import ip_address, ip_network

from django.conf import settings
from django.http import HttpResponse, HttpResponseForbidden
from django.urls import path, include
from django.contrib import admin
from django.shortcuts import render
from django.views.generic import RedirectView, TemplateView

from django_prometheus import exports

from core.views import (
    debug_index,
    ProfileView,
    debug_db_audit,
    debug_api_console,
    StaffNewsListView,
    StaffNewsDetailView,
    debug_db_reset_stats,
    debug_db_vacuum_full,
    debug_phone_auth_reset,
    debug_websocket_console,
    InstructionsForPvzManagersView,
)
from suppliers.views import SupplierSearchView
from common.autocomplete import DependentAutocompleteJsonView
from order.admin_exceptions import order_exception_queue
from services.telegram.views import telegram_webhook

from .api import api, superuser_required
from .sitemaps import fast_sitemap, sitemap_index
from .site_metadata import (
    llms_txt,
    pwa_asset,
    humans_txt,
    robots_txt,
    security_txt,
    manifest_json,
    opensearch_xml,
    assetlinks_json,
    change_password,
    passkey_endpoints,
)
from .socialaccount import yandex_oauth2_login, yandex_oauth2_callback
from .phone_auth_views import (
    PhoneStartView,
    PhoneConfirmView,
    phone_auth_status,
    PhoneAuthStatusView,
    PhoneAuthVerifyView,
    PhoneRegistrationView,
    PhoneAuthConfirmLoginView,
    smsaero_mobile_id_webhook,
)

from allauth.headless import app_settings as headless_settings


def _parse_networks(values) -> list:
    networks = []
    for value in values or ():
        try:
            networks.append(ip_network(str(value).strip(), strict=False))
        except ValueError:
            continue

    return networks


def _ip_in_networks(networks, ip_obj) -> bool:
    return any(ip_obj in network for network in networks)


def _resolve_untrusted_client_ip(request, trusted_networks):
    """Возвращает реальный IP клиента, устойчивый к подмене X-Forwarded-For.

    Идём от ближайшего узла (REMOTE_ADDR) наружу по X-Forwarded-For справа налево,
    пропуская только доверенные прокси. Первый недоверенный адрес — настоящий клиент;
    подставить «внутренний» IP слева в XFF нельзя, до него разбор не дойдёт.
    """
    forwarded = request.headers.get('x-forwarded-for', '') or ''
    chain = [part.strip() for part in forwarded.split(',') if part.strip()]
    remote_addr = (request.META.get('REMOTE_ADDR') or '').strip()
    if remote_addr:
        chain.append(remote_addr)

    for candidate in reversed(chain):
        try:
            ip_obj = ip_address(candidate)
        except ValueError:
            continue
        if _ip_in_networks(trusted_networks, ip_obj):
            continue
        return ip_obj

    return None


def allow_from_internal_only(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        trusted_networks = _parse_networks(getattr(settings, 'METRICS_TRUSTED_PROXIES', ()))
        allowed_networks = _parse_networks(getattr(settings, 'METRICS_ALLOWED_CIDRS', ()))
        client_ip = _resolve_untrusted_client_ip(request, trusted_networks)
        if client_ip is not None and _ip_in_networks(allowed_networks, client_ip):
            return view_func(request, *args, **kwargs)

        return HttpResponseForbidden('Forbidden')

    return wrapped


def index_now_key_txt(_request):
    return HttpResponse(content=settings.INDEX_NOW_KEY, content_type='text/plain')


def server_error(request):
    return render(request, template_name='500.html', status=500)


handler500 = 'project.urls.server_error'


admin_urlpatterns = [
    path('admin/dj-urls-panel/', include('dj_urls_panel.urls')),
    path('admin/dj-redis-panel/', include('dj_redis_panel.urls')),
    path('admin/dj-cache-panel/', include('dj_cache_panel.urls')),
    path('admin/dj-celery-panel/', include('dj_celery_panel.urls')),
    path('admin/dj-signals-panel/', include('dj_signals_panel.urls')),
    path('admin/dj-control-room/', include('dj_control_room.urls')),
    # Кастомный autocomplete с поддержкой forward-параметров для связанных полей.
    # Должен быть до admin.site.urls, чтобы перехватить /admin/autocomplete/
    path(
        'admin/autocomplete/', DependentAutocompleteJsonView.as_view(admin_site=admin.site), name='admin_autocomplete'
    ),
    path(
        'admin/order/exceptions/',
        admin.site.admin_view(order_exception_queue),
        {'admin_site': admin.site},
        name='order_exception_queue',
    ),
    path(
        'admin/instructions_for_pvz_managers/',
        admin.site.admin_view(InstructionsForPvzManagersView.as_view(admin_site=admin.site)),
        name='instructions_for_pvz_managers',
    ),
    path(
        'admin/suppliers/part-search/',
        admin.site.admin_view(SupplierSearchView.as_view(admin_site=admin.site)),
        name='supplier_search',
    ),
    path(
        'admin/profile/',
        admin.site.admin_view(ProfileView.as_view(admin_site=admin.site)),
        name='admin_profile',
    ),
    path(
        'admin/staff-news/',
        admin.site.admin_view(StaffNewsListView.as_view(admin_site=admin.site)),
        name='staff_news_list',
    ),
    path(
        'admin/staff-news/<int:pk>/',
        admin.site.admin_view(StaffNewsDetailView.as_view(admin_site=admin.site)),
        name='staff_news_detail',
    ),
    path('admin/', admin.site.urls),
    path('hijack/', include('hijack.urls')),
]

if settings.USE_SQL_EXPLORER:
    from explorer.urls import urlpatterns as explorer_urlpatterns

    from .sql_explorer import sql_explorer_admin_view

    sql_explorer_urlpatterns = [
        path(str(pattern.pattern), sql_explorer_admin_view(pattern.callback), name=pattern.name)
        for pattern in explorer_urlpatterns
        if str(pattern.pattern).partition('/')[0] not in {'assistant', 'connections', 'table-descriptions'}
    ]
    admin_urlpatterns.insert(0, path('admin/sql-explorer/', include(sql_explorer_urlpatterns)))

auth_urlpatterns = [
    path('accounts/phone/status/', phone_auth_status, name='phone-auth-status'),
    *[
        path(f'_allauth/{client}/v1/auth/{suffix}', view.as_api_view(client=client))
        for client in headless_settings.CLIENTS
        for suffix, view in (
            ('code/confirm', PhoneAuthConfirmLoginView),
            ('phone/verify', PhoneAuthVerifyView),
            ('phone/status', PhoneAuthStatusView),
            ('phone/start', PhoneStartView),
            ('phone/confirm', PhoneConfirmView),
            ('phone/register', PhoneRegistrationView),
        )
    ],
    path('accounts/yandex/login/callback/', yandex_oauth2_callback, name='yandex_callback'),
    path('accounts/yandex/login/', yandex_oauth2_login, name='yandex_login'),
    path('accounts/', include('allauth.urls')),
    path('_allauth/', include('allauth.headless.urls')),
]

api_urlpatterns = [
    path(
        'api/chat/websocket-docs/',
        superuser_required(TemplateView.as_view(template_name='dev/chat_websocket_docs.html')),
        name='chat-websocket-docs',
    ),
    path('api/', api.urls),
]

webhook_urlpatterns = [
    path('webhooks/smsaero/mobile-id/', smsaero_mobile_id_webhook, name='smsaero-mobile-id-webhook'),
    path('webhooks/telegram/', telegram_webhook, name='telegram-webhook'),
]

metadata_urlpatterns = [
    path('robots.txt', robots_txt, name='robots.txt'),
    path('humans.txt', humans_txt, name='humans.txt'),
    path('opensearch.xml', opensearch_xml, name='opensearch.xml'),
    path('manifest.json', manifest_json, name='manifest.json'),
    path('manifest.webmanifest', manifest_json, name='manifest.webmanifest'),
    path(
        'sitemap.xml',
        sitemap_index,
        name='django.contrib.sitemaps.views.index',
    ),
    path(
        'sitemap-<section>.xml',
        fast_sitemap,
        name='django.contrib.sitemaps.views.sitemap',
    ),
    path(f'{settings.INDEX_NOW_KEY}.txt', index_now_key_txt, name='index-now-key'),
    path('llms.txt', llms_txt, name='llms.txt'),
    path('.well-known/change-password', change_password, name='change-password'),
    path('.well-known/passkey-endpoints', passkey_endpoints, name='passkey-endpoints'),
    path('.well-known/security.txt', security_txt, name='security.txt'),
    path('.well-known/assetlinks.json', assetlinks_json, name='assetlinks.json'),
    path('.well-known/llms.txt', llms_txt, name='well_known_llms_txt'),
    path('pwa/<path:asset>', pwa_asset, name='pwa-asset'),
]

urlpatterns = [
    *admin_urlpatterns,
    *auth_urlpatterns,
    *api_urlpatterns,
    *webhook_urlpatterns,
    *metadata_urlpatterns,
    path('cc/<str:key>/', include('shortlinks.urls')),
    path('pvz/', include('pickup.urls')),
    path('order/', include('order.urls')),
    path(
        'prometheus/metrics',
        allow_from_internal_only(exports.ExportToDjangoView),
        name='prometheus-django-metrics',
    ),
    path('', RedirectView.as_view(pattern_name='admin:index'), name='index'),
]

if settings.DEV_PAGES:
    urlpatterns += [
        path('dev/', debug_index, name='debug-index'),
        path('dev/phone-auth/reset/', debug_phone_auth_reset, name='debug-phone-auth-reset'),
        path('dev/ws/', debug_websocket_console, name='debug-websocket-console'),
        path('dev/api-console/', debug_api_console, name='debug-api-console'),
        path('dev/db-audit/', debug_db_audit, name='debug-db-audit'),
        path('dev/db-audit/vacuum-full/', debug_db_vacuum_full, name='debug-db-vacuum-full'),
        path('dev/db-audit/reset-stats/', debug_db_reset_stats, name='debug-db-reset-stats'),
    ]

if settings.USE_DDT:
    import debug_toolbar

    urlpatterns += [
        path('__debug__/', include(debug_toolbar.urls, namespace='djdt')),
    ]

if settings.USE_ORBIT:
    urlpatterns += [path('orbit/', include('orbit.urls'))]
