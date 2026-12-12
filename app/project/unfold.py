from copy import deepcopy
from datetime import time, datetime
from urllib.parse import urlencode

from django.conf import settings
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.templatetags.static import static
from django.utils.module_loading import import_string

from constance import config


def has_perm(perm: str):
    """Создаёт проверку одного права Django для текущего запроса"""

    return lambda request: request.user.has_perm(perm)


def has_any_perm(*perms: str):
    """Создаёт проверку, которая разрешает доступ при наличии любого права"""

    return lambda request: any(request.user.has_perm(perm) for perm in perms)


def view_perm(app_label: str, model_name: str) -> str:
    """Возвращает стандартное право Django на просмотр модели"""

    return f'{app_label}.view_{model_name}'


def has_view_perm(app_label: str, model_name: str):
    """Создаёт проверку стандартного права на просмотр модели"""

    return has_perm(view_perm(app_label, model_name))


def has_any_view_perm(app_label: str, *model_names: str):
    """Создаёт проверку раздела по праву просмотра любой указанной модели"""

    return has_any_perm(*(view_perm(app_label, model_name) for model_name in model_names))


def has_app_perm(app_label: str):
    """Создаёт проверку наличия любых прав приложения на уровне модуля"""

    return lambda request: request.user.has_module_perms(app_label)


def has_any_app_perm(*app_labels: str):
    """Создаёт проверку наличия прав на уровне модуля хотя бы для одного приложения"""

    return lambda request: any(request.user.has_module_perms(app_label) for app_label in app_labels)


def is_superuser(request) -> bool:
    """Разрешает доступ только суперпользователям для операционных разделов админки"""

    return request.user.is_superuser


def is_staff(request) -> bool:
    """Разрешает доступ staff-пользователям внутри админки Django"""

    return request.user.is_staff


def can_search_suppliers(request) -> bool:
    """Разрешает поиск сотрудникам с доступом хотя бы к одному поставщику"""

    return request.user.is_superuser or has_any_app_perm(
        'suppliers_common', 'autotrade', 'forum_auto', 'rossko', 'shatem'
    )(request)


def can_run_any_etl(request) -> bool:
    """Проверяет доступ к запуску хотя бы одного ETL"""

    if request.user.is_superuser:
        return True

    from etl.registry import get_registered_etls

    return any(etl_cls.has_run_permission(request.user) for etl_cls in get_registered_etls().values())


def can_run_any_report(request) -> bool:
    """Проверяет доступ к формированию хотя бы одного отчета"""

    if request.user.is_superuser:
        return True

    from report.registry import get_registered_reports

    return any(report_cls.has_run_permission(request.user) for report_cls in get_registered_reports().values())


def can_use_operation_shortcuts(request) -> bool:
    """Проверяет доступ к операционным быстрым действиям"""

    return can_run_any_etl(request) or can_run_any_report(request) or request.user.is_superuser


def can_access_pickup_admin(request) -> bool:
    """Проверяет доступ к рабочим разделам сетевого ПВЗ"""

    if not request.user.is_staff:
        return False
    has_pickup_view = has_any_view_perm('pickup', 'pickuppoint')(request)
    has_fulfillment_view = has_any_view_perm('fulfillment', 'fulfillmentunit')(request)
    if has_pickup_view or has_fulfillment_view:
        return True

    from pickup.permissions import get_user_pickup_points

    return get_user_pickup_points(request.user).exists()


def can_access_pickup_staff(request) -> bool:
    """Проверяет доступ к сотрудникам ПВЗ через стандартные или объектные права"""

    if has_view_perm('pickup', 'pickuppointmembership')(request):
        return True

    from pickup.permissions import PickupPointPermission, get_user_pickup_points, has_pickup_point_permission

    return any(
        has_pickup_point_permission(request.user, pickup_point, PickupPointPermission.STAFF_VIEW)
        for pickup_point in get_user_pickup_points(request.user)
    )


def can_access_pickup_finance(request) -> bool:
    """Проверяет доступ к договорам и начислениям ПВЗ"""

    if has_any_view_perm('pickup', 'pickuppointsellercontract', 'pickupservicecharge')(request):
        return True

    from pickup.permissions import PickupPointPermission, get_user_pickup_points, has_pickup_point_permission

    return any(
        has_pickup_point_permission(request.user, pickup_point, PickupPointPermission.FINANCE_VIEW)
        for pickup_point in get_user_pickup_points(request.user)
    )


SITE_DROPDOWN_DISABLED_ATTRS = {
    'aria-disabled': 'true',
    'tabindex': '-1',
    'onclick': 'return false;',
    'style': 'opacity: .45;',  # cursor: not-allowed;
}

UNFOLD = {
    'SITE_TITLE': 'ДВИГ.РУ',
    'SITE_HEADER': 'ДВИГ.РУ',
    'SITE_URL': '/',
    'SITE_SYMBOL': 'warehouse',
    'SITE_FAVICONS': [
        {
            'rel': 'icon',
            'sizes': '32x32',
            'type': 'image/svg+xml',
            'href': lambda request: static('favicon.svg'),
        }
    ],
    'SITE_DROPDOWN': 'project.unfold.get_site_dropdown',
    'SHOW_HISTORY': True,
    'SHOW_BACK_BUTTON': True,
    'SHOW_VIEW_ON_SITE': True,
    'ENVIRONMENT': 'project.unfold.environment_callback',
    'DASHBOARD_CALLBACK': 'project.unfold.dashboard_callback',
    'STYLES': [
        lambda request: static('unfold/css/unfold-overrides.css'),
        # lambda request: static('css/test-stand.css'),
    ],
    'SCRIPTS': [
        lambda request: static('unfold/js/pwa.js'),
        lambda request: static('unfold/js/scroll_top.js'),
        lambda request: static('unfold/js/staff_news.js'),
    ],
    'STICKY_HEADER': False,
    'COMMAND': {
        'show_history': True,
        'search_models': 'project.unfold.search_models_callback',
    },
    'SIDEBAR': {
        'show_search': lambda request: request.user.is_superuser,
        'show_history': True,
        'command_search': False,
        'show_all_applications': lambda request: request.user.is_superuser,
        'navigation': [
            {
                'title': 'Главная',
                'collapsible': False,
                'permission': is_staff,
                'items': [
                    {
                        'title': 'ПВЗ',
                        'icon': 'dashboard',
                        'link': reverse_lazy('admin:index'),
                        'permission': can_access_pickup_admin,
                    },
                    {
                        'title': 'Чаты',
                        'icon': 'chat',
                        'link': reverse_lazy('admin:chat_chatroom_changelist'),
                        'permission': has_view_perm('chat', 'chatroom'),
                    },
                    {
                        'title': 'Заказы',
                        'icon': 'orders',
                        'link': reverse_lazy('admin:order_order_changelist'),
                        'permission': has_view_perm('order', 'order'),
                    },
                    {
                        'title': 'Новости',
                        'icon': 'newspaper',
                        'link': reverse_lazy('staff_news_list'),
                        'permission': is_staff,
                    },
                    {
                        'title': 'Инструкция',
                        'icon': 'menu_book',
                        'link': reverse_lazy('instructions_for_pvz_managers'),
                        'permission': can_access_pickup_admin,
                    },
                    {
                        'title': 'Исключения по заказам',
                        'icon': 'assignment_late',
                        'link': reverse_lazy('order_exception_queue'),
                        'permission': is_superuser,
                    },
                ],
            },
            {
                'title': 'Почта',
                'collapsible': True,
                'permission': has_any_perm(
                    view_perm('django_mailbox', 'mailbox'),
                    view_perm('django_mailbox', 'message'),
                    view_perm('django_mailbox', 'messageattachment'),
                    view_perm('core', 'mailimportroute'),
                    view_perm('core', 'mailimportrun'),
                ),
                'items': [
                    {
                        'title': 'Ящик',
                        'icon': 'inbox',
                        'link': reverse_lazy('admin:django_mailbox_mailbox_changelist'),
                        'permission': has_view_perm('django_mailbox', 'mailbox'),
                    },
                    {
                        'title': 'Сообщение',
                        'icon': 'mail',
                        'link': reverse_lazy('admin:django_mailbox_message_changelist'),
                        'permission': has_view_perm('django_mailbox', 'message'),
                    },
                    {
                        'title': 'Вложение',
                        'icon': 'attach_file',
                        'link': reverse_lazy('admin:django_mailbox_messageattachment_changelist'),
                        'permission': has_view_perm('django_mailbox', 'messageattachment'),
                    },
                    {
                        'title': 'Маршруты импорта',
                        'icon': 'route',
                        'link': reverse_lazy('admin:core_mailimportroute_changelist'),
                        'permission': has_view_perm('core', 'mailimportroute'),
                    },
                    {
                        'title': 'Запуски импорта',
                        'icon': 'move_to_inbox',
                        'link': reverse_lazy('admin:core_mailimportrun_changelist'),
                        'permission': has_view_perm('core', 'mailimportrun'),
                    },
                ],
            },
            {
                'title': 'Задачи',
                'collapsible': True,
                'permission': has_any_perm(
                    view_perm('django_celery_beat', 'clockedschedule'),
                    view_perm('django_celery_beat', 'crontabschedule'),
                    view_perm('django_celery_beat', 'intervalschedule'),
                    view_perm('django_celery_beat', 'periodictask'),
                    view_perm('django_celery_beat', 'solarschedule'),
                    view_perm('etl', 'etl'),
                    view_perm('report', 'report'),
                ),
                'items': [
                    {
                        'title': 'Время',
                        'icon': 'hourglass_bottom',
                        'link': reverse_lazy('admin:django_celery_beat_clockedschedule_changelist'),
                        'permission': has_view_perm('django_celery_beat', 'clockedschedule'),
                    },
                    {
                        'title': 'Crontab',
                        'icon': 'update',
                        'link': reverse_lazy('admin:django_celery_beat_crontabschedule_changelist'),
                        'permission': has_view_perm('django_celery_beat', 'crontabschedule'),
                    },
                    {
                        'title': 'Интервалы',
                        'icon': 'timer',
                        'link': reverse_lazy('admin:django_celery_beat_intervalschedule_changelist'),
                        'permission': has_view_perm('django_celery_beat', 'intervalschedule'),
                    },
                    {
                        'title': 'Периодические задачи',
                        'icon': 'task',
                        'link': reverse_lazy('admin:django_celery_beat_periodictask_changelist'),
                        'permission': has_view_perm('django_celery_beat', 'periodictask'),
                    },
                    {
                        'title': 'Астрономические события',
                        'icon': 'event',
                        'link': reverse_lazy('admin:django_celery_beat_solarschedule_changelist'),
                        'permission': has_view_perm('django_celery_beat', 'solarschedule'),
                    },
                    {
                        'title': 'История ETL',
                        'icon': 'history',
                        'link': reverse_lazy('admin:etl_etl_changelist'),
                        'permission': has_view_perm('etl', 'etl'),
                    },
                    {
                        'title': 'История отчетов',
                        'icon': 'description',
                        'link': reverse_lazy('admin:report_report_changelist'),
                        'permission': has_view_perm('report', 'report'),
                    },
                ],
            },
            {
                'title': 'Каталог',
                'collapsible': True,
                'permission': has_any_view_perm(
                    'catalog',
                    'brand',
                    'category',
                    'parttype',
                    'product',
                    'productvehiclefitment',
                ),
                'items': [
                    {
                        'title': 'Бренды',
                        'icon': 'factory',
                        'link': reverse_lazy('admin:catalog_brand_changelist'),
                        'permission': has_view_perm('catalog', 'brand'),
                    },
                    {
                        'title': 'Категории',
                        'icon': 'category',
                        'link': reverse_lazy('admin:catalog_category_changelist'),
                        'permission': has_view_perm('catalog', 'category'),
                    },
                    {
                        'title': 'Типы запчастей',
                        'icon': 'precision_manufacturing',
                        'link': reverse_lazy('admin:catalog_parttype_changelist'),
                        'permission': has_view_perm('catalog', 'parttype'),
                    },
                    {
                        'title': 'Товары',
                        'icon': 'inventory_2',
                        'link': reverse_lazy('admin:catalog_product_changelist'),
                        'permission': has_view_perm('catalog', 'product'),
                    },
                    {
                        'title': 'Совместимость с авто',
                        'icon': 'rule',
                        'link': reverse_lazy('admin:catalog_productvehiclefitment_changelist'),
                        'permission': has_view_perm('catalog', 'productvehiclefitment'),
                    },
                ],
            },
            {
                'title': 'Платежи',
                'collapsible': True,
                'permission': has_any_view_perm('payment', 'orderpayment', 'savedcard', 'paymentrefund'),
                'items': [
                    {
                        'title': 'Платежи заказов',
                        'icon': 'credit_card',
                        'link': reverse_lazy('admin:payment_orderpayment_changelist'),
                        'permission': has_view_perm('payment', 'orderpayment'),
                    },
                    {
                        'title': 'Сохранённые карты',
                        'icon': 'credit_score',
                        'link': reverse_lazy('admin:payment_savedcard_changelist'),
                        'permission': has_view_perm('payment', 'savedcard'),
                    },
                    {
                        'title': 'Возвраты платежей',
                        'icon': 'currency_exchange',
                        'link': reverse_lazy('admin:payment_paymentrefund_changelist'),
                        'permission': has_view_perm('payment', 'paymentrefund'),
                    },
                ],
            },
            {
                'title': 'Финансы',
                'collapsible': True,
                'permission': has_any_view_perm(
                    'finance',
                    'financeaccount',
                    'financecategory',
                    'financeoperation',
                    'cashflow',
                    'employeeledgerentry',
                    'employeerewardrule',
                ),
                'items': [
                    {
                        'title': 'Операции',
                        'icon': 'receipt_long',
                        'link': reverse_lazy('admin:finance_financeoperation_changelist'),
                        'permission': has_view_perm('finance', 'financeoperation'),
                    },
                    {
                        'title': 'ДДС',
                        'icon': 'payments',
                        'link': reverse_lazy('admin:finance_cashflow_changelist'),
                        'permission': has_view_perm('finance', 'cashflow'),
                    },
                    {
                        'title': 'Расчёты с сотрудниками',
                        'icon': 'badge',
                        'link': reverse_lazy('admin:finance_employeeledgerentry_changelist'),
                        'permission': has_view_perm('finance', 'employeeledgerentry'),
                    },
                    {
                        'title': 'Расчёты с поставщиками',
                        'icon': 'local_shipping',
                        'link': reverse_lazy('admin:finance_supplierledgerentry_changelist'),
                        'permission': has_view_perm('finance', 'supplierledgerentry'),
                    },
                    {
                        'title': 'Счета',
                        'icon': 'account_balance_wallet',
                        'link': reverse_lazy('admin:finance_financeaccount_changelist'),
                        'permission': has_view_perm('finance', 'financeaccount'),
                    },
                    {
                        'title': 'Статьи учёта',
                        'icon': 'category',
                        'link': reverse_lazy('admin:finance_financecategory_changelist'),
                        'permission': has_view_perm('finance', 'financecategory'),
                    },
                    {
                        'title': 'Правила вознаграждений',
                        'icon': 'price_check',
                        'link': reverse_lazy('admin:finance_employeerewardrule_changelist'),
                        'permission': has_view_perm('finance', 'employeerewardrule'),
                    },
                ],
            },
            {
                'title': 'Магазины',
                'collapsible': True,
                'permission': has_any_view_perm('seller', 'seller', 'sellerbranch', 'warehouse', 'store'),
                'items': [
                    {
                        'title': 'Продавцы',
                        'icon': 'business_center',
                        'link': reverse_lazy('admin:seller_seller_changelist'),
                        'permission': has_view_perm('seller', 'seller'),
                    },
                    {
                        'title': 'Филиалы',
                        'icon': 'account_tree',
                        'link': reverse_lazy('admin:seller_sellerbranch_changelist'),
                        'permission': has_view_perm('seller', 'sellerbranch'),
                    },
                    {
                        'title': 'Склады',
                        'icon': 'warehouse',
                        'link': reverse_lazy('admin:seller_warehouse_changelist'),
                        'permission': has_view_perm('seller', 'warehouse'),
                    },
                    {
                        'title': 'Магазины',
                        'icon': 'storefront',
                        'link': reverse_lazy('admin:seller_store_changelist'),
                        'permission': has_view_perm('seller', 'store'),
                    },
                ],
            },
            {
                'title': 'Транспорт',
                'collapsible': True,
                'permission': has_any_view_perm(
                    'vehicle',
                    'mark',
                    'model',
                    'generation',
                    'generationstage',
                    'body',
                    'engine',
                    'modification',
                    'complectation',
                ),
                'items': [
                    {
                        'title': 'Марки',
                        'icon': 'branding_watermark',
                        'link': reverse_lazy('admin:vehicle_mark_changelist'),
                        'permission': has_view_perm('vehicle', 'mark'),
                    },
                    {
                        'title': 'Модели',
                        'icon': 'view_module',
                        'link': reverse_lazy('admin:vehicle_model_changelist'),
                        'permission': has_view_perm('vehicle', 'model'),
                    },
                    {
                        'title': 'Поколения',
                        'icon': 'directions_car',
                        'link': reverse_lazy('admin:vehicle_generation_changelist'),
                        'permission': has_view_perm('vehicle', 'generation'),
                    },
                    {
                        'title': 'Периоды поколений',
                        'icon': 'event_repeat',
                        'link': reverse_lazy('admin:vehicle_generationstage_changelist'),
                        'permission': has_view_perm('vehicle', 'generationstage'),
                    },
                    {
                        'title': 'Кузова',
                        'icon': 'commute',
                        'link': reverse_lazy('admin:vehicle_body_changelist'),
                        'permission': has_view_perm('vehicle', 'body'),
                    },
                    {
                        'title': 'Двигатели',
                        'icon': 'settings_input_component',
                        'link': reverse_lazy('admin:vehicle_engine_changelist'),
                        'permission': has_view_perm('vehicle', 'engine'),
                    },
                    {
                        'title': 'Модификации',
                        'icon': 'tune',
                        'link': reverse_lazy('admin:vehicle_modification_changelist'),
                        'permission': has_view_perm('vehicle', 'modification'),
                    },
                    {
                        'title': 'Комплектации',
                        'icon': 'format_list_bulleted',
                        'link': reverse_lazy('admin:vehicle_complectation_changelist'),
                        'permission': has_view_perm('vehicle', 'complectation'),
                    },
                ],
            },
            {
                'title': 'Поставщики',
                'collapsible': True,
                'permission': lambda request: (
                    has_any_app_perm('suppliers_common', 'rossko', 'shatem', 'autotrade', 'forum_auto', 'japancar')(
                        request
                    )
                    or can_access_pickup_admin(request)
                ),
                'items': [
                    {
                        'title': 'Статистика каталога',
                        'icon': 'monitoring',
                        'link': reverse_lazy('admin:suppliers_statistics'),
                        'permission': is_superuser,
                    },
                    {
                        'title': 'Поиск запчастей',
                        'icon': 'search',
                        'link': reverse_lazy('supplier_search'),
                        'permission': can_search_suppliers,
                    },
                    {
                        'title': 'Заказы поставщикам',
                        'icon': 'shopping_cart_checkout',
                        'link': reverse_lazy('admin:suppliers_common_supplierorder_changelist'),
                        'permission': has_view_perm('suppliers_common', 'supplierorder'),
                    },
                    {
                        'title': 'Возвраты поставщикам',
                        'icon': 'keyboard_return',
                        'link': reverse_lazy('admin:fulfillment_supplierreturn_changelist'),
                        'permission': is_superuser,
                    },
                    {
                        'title': 'Rossko',
                        'link': reverse_lazy(viewname='admin:app_list', kwargs={'app_label': 'rossko'}),
                        'permission': has_app_perm('rossko'),
                    },
                    {
                        'title': 'ShateM',
                        'link': reverse_lazy(viewname='admin:app_list', kwargs={'app_label': 'shatem'}),
                        'permission': has_app_perm('shatem'),
                    },
                    {
                        'title': 'AutoTrade',
                        'link': reverse_lazy(viewname='admin:app_list', kwargs={'app_label': 'autotrade'}),
                        'permission': has_app_perm('autotrade'),
                    },
                    {
                        'title': 'ForumAuto',
                        'link': reverse_lazy(viewname='admin:app_list', kwargs={'app_label': 'forum_auto'}),
                        'permission': has_app_perm('forum_auto'),
                    },
                    {
                        'title': 'JapanCar',
                        'link': reverse_lazy(viewname='admin:app_list', kwargs={'app_label': 'japancar'}),
                        'permission': has_app_perm('japancar'),
                    },
                ],
            },
            {
                'title': 'Города и страны',
                'collapsible': True,
                'permission': has_any_view_perm('geo', 'country', 'district', 'region', 'city'),
                'items': [
                    {
                        'title': 'Страны',
                        'icon': 'flag',
                        'link': reverse_lazy('admin:geo_country_changelist'),
                        'permission': has_view_perm('geo', 'country'),
                    },
                    {
                        'title': 'Федеральные округа',
                        'icon': 'map',
                        'link': reverse_lazy('admin:geo_district_changelist'),
                        'permission': has_view_perm('geo', 'district'),
                    },
                    {
                        'title': 'Регионы',
                        'icon': 'terrain',
                        'link': reverse_lazy('admin:geo_region_changelist'),
                        'permission': has_view_perm('geo', 'region'),
                    },
                    {
                        'title': 'Города',
                        'icon': 'location_city',
                        'link': reverse_lazy('admin:geo_city_changelist'),
                        'permission': has_view_perm('geo', 'city'),
                    },
                ],
            },
            {
                'title': 'Партнерские ПВЗ',
                'collapsible': True,
                'permission': can_access_pickup_admin,
                'items': [
                    {
                        'title': 'ПВЗ',
                        'icon': 'storefront',
                        'link': reverse_lazy('admin:pickup_pickuppoint_changelist'),
                        'permission': can_access_pickup_admin,
                    },
                    {
                        'title': 'Сотрудники ПВЗ',
                        'icon': 'badge',
                        'link': reverse_lazy('admin:pickup_pickuppointmembership_changelist'),
                        'permission': can_access_pickup_staff,
                    },
                    {
                        'title': 'Договоры',
                        'icon': 'contract',
                        'link': reverse_lazy('admin:pickup_pickuppointsellercontract_changelist'),
                        'permission': can_access_pickup_finance,
                    },
                    {
                        'title': 'Типы ПВЗ',
                        'icon': 'category',
                        'link': reverse_lazy('admin:pickup_pickuppointtype_changelist'),
                        'permission': has_view_perm('pickup', 'pickuppointtype'),
                    },
                    {
                        'title': 'Единицы заказа',
                        'icon': 'inventory',
                        'link': reverse_lazy('admin:fulfillment_fulfillmentunit_changelist'),
                        'permission': can_access_pickup_admin,
                    },
                    {
                        'title': 'Начисления ПВЗ',
                        'icon': 'payments',
                        'link': reverse_lazy('admin:pickup_pickupservicecharge_changelist'),
                        'permission': can_access_pickup_finance,
                    },
                ],
            },
            {
                'title': 'Пользователи и группы',
                'collapsible': True,
                'permission': has_any_perm(
                    view_perm('core', 'user'),
                    view_perm('socialaccount', 'socialaccount'),
                    view_perm('socialaccount', 'socialapp'),
                    view_perm('socialaccount', 'socialtoken'),
                    view_perm('mfa', 'authenticator'),
                    view_perm('usersessions', 'usersession'),
                ),
                'items': [
                    {
                        'title': 'Группы',
                        'icon': 'groups',
                        'link': reverse_lazy('admin:auth_group_changelist'),
                        'permission': is_superuser,
                    },
                    {
                        'title': 'Пользователи',
                        'icon': 'account_circle',
                        'link': reverse_lazy('admin:core_user_changelist'),
                        'permission': has_view_perm('core', 'user'),
                    },
                    {
                        'title': 'Аккаунты социальных сетей',
                        'icon': 'people',
                        'link': reverse_lazy('admin:socialaccount_socialaccount_changelist'),
                        'permission': has_view_perm('socialaccount', 'socialaccount'),
                    },
                    {
                        'title': 'Социальные приложения',
                        'icon': 'apps',
                        'link': reverse_lazy('admin:socialaccount_socialapp_changelist'),
                        'permission': has_view_perm('socialaccount', 'socialapp'),
                    },
                    {
                        'title': 'Токены социальных приложений',
                        'icon': 'vpn_key',
                        'link': reverse_lazy('admin:socialaccount_socialtoken_changelist'),
                        'permission': has_view_perm('socialaccount', 'socialtoken'),
                    },
                    {
                        'title': 'Многофакторная аутентификация (MFA)',
                        'icon': 'qr_code',
                        'link': reverse_lazy('admin:mfa_authenticator_changelist'),
                        'permission': has_view_perm('mfa', 'authenticator'),
                    },
                    {
                        'title': 'Сеансы пользователей',
                        'icon': 'devices',
                        'link': reverse_lazy('admin:usersessions_usersession_changelist'),
                        'permission': has_view_perm('usersessions', 'usersession'),
                    },
                ],
            },
            {
                'title': 'Транспортные компании',
                'collapsible': True,
                'permission': has_any_app_perm('transport_common', 'cdek'),
                'items': [
                    {
                        'title': 'Карта ПВЗ перевозчиков',
                        'icon': 'map',
                        'link': reverse_lazy('admin:transport_common_carrierpickuppoint_map'),
                        'permission': has_view_perm('transport_common', 'carrierpickuppoint'),
                    },
                    {
                        'title': 'ПВЗ перевозчиков',
                        'icon': 'location_on',
                        'link': reverse_lazy('admin:transport_common_carrierpickuppoint_changelist'),
                        'permission': has_view_perm('transport_common', 'carrierpickuppoint'),
                    },
                    {
                        'title': 'Маршруты перевозчиков',
                        'icon': 'route',
                        'link': reverse_lazy('admin:transport_common_deliveryroute_changelist'),
                        'permission': has_view_perm('transport_common', 'deliveryroute'),
                    },
                    {
                        'title': 'CDEK',
                        'link': reverse_lazy(viewname='admin:app_list', kwargs={'app_label': 'cdek'}),
                        'permission': has_app_perm('cdek'),
                    },
                ],
            },
            {
                'separator': True,
                'collapsible': False,
                'permission': can_use_operation_shortcuts,
                'items': [
                    {
                        'title': 'Отчеты',
                        'icon': 'description',
                        'link': reverse_lazy('admin:report_report_run_list'),
                        'permission': can_run_any_report,
                    },
                    {
                        'title': 'Запуск ETL',
                        'icon': 'play_circle',
                        'link': reverse_lazy('admin:etl_etl_run_list'),
                        'permission': can_run_any_etl,
                    },
                    {
                        'title': 'Профиль',
                        'icon': 'account_circle',
                        'link': reverse_lazy('admin_profile'),
                        'permission': is_staff,
                    },
                    {
                        'title': 'Настройки',
                        'icon': 'settings',
                        'link': reverse_lazy('admin:constance_config_changelist'),
                        'permission': is_superuser,
                    },
                ],
            },
        ],
    },
}

SIDEBAR_NAVIGATION = UNFOLD['SIDEBAR']['navigation']
UNFOLD['SIDEBAR']['navigation'] = 'project.unfold.get_sidebar_navigation'

COMMAND_SEARCH_MODELS = (
    ('core', 'user', 'core.User'),
    ('order', 'order', 'order.Order'),
    ('order', 'orderitem', 'order.OrderItem'),
    ('catalog', 'brand', 'catalog.Brand'),
    ('catalog', 'category', 'catalog.Category'),
    ('catalog', 'parttype', 'catalog.PartType'),
    ('catalog', 'product', 'catalog.Product'),
    ('catalog', 'productvehiclefitment', 'catalog.ProductVehicleFitment'),
    ('catalog', 'productstock', 'catalog.ProductStock'),
    ('catalog', 'productanalogue', 'catalog.ProductAnalogue'),
    ('seller', 'seller', 'seller.Seller'),
    ('seller', 'sellerbranch', 'seller.SellerBranch'),
    ('seller', 'warehouse', 'seller.Warehouse'),
    ('seller', 'store', 'seller.Store'),
    ('pickup', 'pickuppointtype', 'pickup.PickupPointType'),
    ('pickup', 'pickuppoint', 'pickup.PickupPoint'),
    ('pickup', 'pickuppointmembership', 'pickup.PickupPointMembership'),
    ('pickup', 'pickuppointsellercontract', 'pickup.PickupPointSellerContract'),
    ('pickup', 'pickupservicecharge', 'pickup.PickupServiceCharge'),
    ('fulfillment', 'fulfillmentunit', 'fulfillment.FulfillmentUnit'),
    ('fulfillment', 'fulfillmentevent', 'fulfillment.FulfillmentEvent'),
    ('payment', 'orderpayment', 'payment.OrderPayment'),
    ('payment', 'savedcard', 'payment.SavedCard'),
    ('payment', 'paymentrefund', 'payment.PaymentRefund'),
    ('transport_common', 'carrierpickuppoint', 'transport_common.CarrierPickupPoint'),
    ('transport_common', 'deliveryroute', 'transport_common.DeliveryRoute'),
    ('vehicle', 'mark', 'vehicle.Mark'),
    ('vehicle', 'model', 'vehicle.Model'),
    ('vehicle', 'generation', 'vehicle.Generation'),
    ('vehicle', 'generationstage', 'vehicle.GenerationStage'),
    ('vehicle', 'body', 'vehicle.Body'),
    ('vehicle', 'engine', 'vehicle.Engine'),
    ('vehicle', 'modification', 'vehicle.Modification'),
    ('vehicle', 'complectation', 'vehicle.Complectation'),
    ('geo', 'country', 'geo.Country'),
    ('geo', 'region', 'geo.Region'),
    ('geo', 'city', 'geo.City'),
    ('etl', 'etl', 'etl.ETL'),
    ('finance', 'financeaccount', 'finance.FinanceAccount'),
    ('finance', 'financecategory', 'finance.FinanceCategory'),
    ('finance', 'financeoperation', 'finance.FinanceOperation'),
    ('finance', 'cashflow', 'finance.CashFlow'),
    ('finance', 'employeeledgerentry', 'finance.EmployeeLedgerEntry'),
    ('finance', 'supplierledgerentry', 'finance.SupplierLedgerEntry'),
    ('finance', 'employeerewardrule', 'finance.EmployeeRewardRule'),
    ('django_mailbox', 'mailbox', 'django_mailbox.Mailbox'),
    ('django_mailbox', 'message', 'django_mailbox.Message'),
    ('core', 'mailimportroute', 'core.MailImportRoute'),
    ('core', 'mailimportrun', 'core.MailImportRun'),
    ('suppliers_common', 'supplierorder', 'suppliers_common.SupplierOrder'),
    ('suppliers_common', 'supplierorderitem', 'suppliers_common.SupplierOrderItem'),
    ('autotrade', 'atbrand', 'autotrade.ATBrand'),
    ('autotrade', 'atpart', 'autotrade.ATPart'),
    ('autotrade', 'atwarehouse', 'autotrade.ATWarehouse'),
    ('autotrade', 'atcar', 'autotrade.ATCar'),
    ('rossko', 'rsbrand', 'rossko.RSBrand'),
    ('rossko', 'rsproduct', 'rossko.RSProduct'),
    ('rossko', 'rswarehouse', 'rossko.RSWarehouse'),
    ('forum_auto', 'fabrand', 'forum_auto.FABrand'),
    ('forum_auto', 'faproduct', 'forum_auto.FAProduct'),
    ('forum_auto', 'fawarehouse', 'forum_auto.FAWarehouse'),
    ('forum_auto', 'fastock', 'forum_auto.FAStock'),
    ('japancar', 'jcseller', 'japancar.JCSeller'),
    ('japancar', 'jcproduct', 'japancar.JCProduct'),
    ('japancar', 'jcmark', 'japancar.JCMark'),
    ('japancar', 'jcmodel', 'japancar.JCModel'),
)


def _check_permission(request, permission) -> bool:
    """Проверяет значение permission из конфига Unfold для текущего запроса"""

    if permission is None:
        return True
    if isinstance(permission, bool):
        return permission
    if isinstance(permission, str):
        permission = import_string(permission)
    if callable(permission):
        return bool(permission(request))

    return False


def _without_permission(item: dict) -> dict:
    """Возвращает элемент конфига без внутреннего ключа permission перед передачей в Unfold"""

    return {key: value for key, value in item.items() if key != 'permission'}


def _filter_sidebar_items(request, items: list[dict]) -> list[dict]:
    """Рекурсивно фильтрует группы и элементы боковой навигации по проверкам прав"""

    filtered_items = []

    for raw_item in items:
        if not _check_permission(request, raw_item.get('permission')):
            continue

        item = _without_permission(raw_item)
        if 'items' in item:
            item['items'] = _filter_sidebar_items(request, item['items'])
            if not item['items'] and not item.get('link'):
                continue

        filtered_items.append(item)

    return filtered_items


def get_sidebar_navigation(request) -> list[dict]:
    """Собирает боковую навигацию Unfold для текущего пользователя админки"""

    return _filter_sidebar_items(request, deepcopy(SIDEBAR_NAVIGATION))


def environment_callback(request) -> tuple[str, str]:
    """Возвращает бейдж окружения для шапки админки Unfold"""

    if settings.ENVIRONMENT == 'dev':
        return 'Stage: DEV', 'danger'
    if settings.ENVIRONMENT == 'test':
        return 'Stage: TEST', 'warning'
    if settings.ENVIRONMENT == 'prod':
        return 'Stage: PROD', 'success'
    return '???', 'info'


def search_models_callback(request) -> list[str]:
    """Возвращает список моделей для командного поиска с учётом прав на просмотр"""

    return [
        model_label
        for app_label, model_name, model_label in COMMAND_SEARCH_MODELS
        if request.user.has_perm(view_perm(app_label, model_name))
    ]


def get_site_dropdown(request) -> list[dict]:
    """Собирает ссылки выпадающего меню сайта для текущего пользователя админки"""

    items = [
        {
            'icon': 'api',
            'title': 'API',
            'link': '/api/docs',
            'attrs': {'target': '_blank'},
            'permission': is_superuser,
        },
        {
            'icon': 'developer_mode',
            'title': 'DEV',
            'link': '/dev/',
            'attrs': ({'target': '_blank'} if settings.DEV_PAGES else SITE_DROPDOWN_DISABLED_ATTRS),
            'permission': is_superuser,
        },
        {
            'icon': 'bug_report',
            'title': 'Hawk',
            'link': 'https://garage.hawk.so/',
            'attrs': {'target': '_blank'},
            'permission': is_superuser,
        },
        {
            'icon': 'planet',
            'title': 'Orbit',
            'link': f'https://{settings.DOMAIN}/orbit/',
            'attrs': ({'target': '_blank'} if settings.USE_ORBIT else SITE_DROPDOWN_DISABLED_ATTRS),
            'permission': is_superuser,
        },
        {
            'icon': 'terminal',
            'title': 'Dozzle',
            'link': f'https://dozzle.{settings.DOMAIN}/',
            'attrs': {'target': '_blank'},
            'permission': is_superuser,
        },
        {
            'icon': 'lan',
            'title': 'Traefik',
            'link': f'https://traefik.{settings.DOMAIN}/',
            'attrs': {'target': '_blank'},
            'permission': is_superuser,
        },
        {
            'icon': 'list_alt_add',
            'title': 'Flower',
            'link': f'https://flower.{settings.DOMAIN}/',
            'attrs': {'target': '_blank'},
            'permission': is_superuser,
        },
        {
            'icon': 'area_chart',
            'title': 'Grafana',
            'link': f'https://grafana.{settings.DOMAIN}/',
            'attrs': SITE_DROPDOWN_DISABLED_ATTRS,
            'permission': is_superuser,
        },
        {
            'icon': 'database',
            'title': 'PG Admin',
            'link': f'https://pgadmin.{settings.DOMAIN}/',
            'attrs': SITE_DROPDOWN_DISABLED_ATTRS,
            'permission': is_superuser,
        },
        {
            'icon': 'mode_heat',
            'title': 'Prometheus',
            'link': f'https://prometheus.{settings.DOMAIN}/',
            'attrs': SITE_DROPDOWN_DISABLED_ATTRS,
            'permission': is_superuser,
        },
        {
            'icon': 'database_search',
            'title': 'OpenSearch',
            'link': f'https://opensearch.{settings.DOMAIN}/',
            'attrs': SITE_DROPDOWN_DISABLED_ATTRS,
            'permission': is_superuser,
        },
    ]

    if settings.USE_SQL_EXPLORER:
        from .sql_explorer import has_sql_explorer_access

        items.append(
            {
                'icon': 'database_search',
                'title': 'SQL Explorer',
                'link': reverse('explorer_index'),
                'permission': has_sql_explorer_access,
            }
        )

    return [_without_permission(item) for item in items if _check_permission(request, item.get('permission'))]


def _admin_url(viewname: str, args: tuple | None = None, query: dict | None = None) -> str:
    """Строит URL админки и при необходимости добавляет параметры запроса"""

    url = reverse(viewname, args=args)
    if query:
        return f'{url}?{urlencode(query, doseq=True)}'

    return url


def _admin_changelist_url(app_label: str, model_name: str, query: dict | None = None) -> str:
    """Возвращает URL списка объектов модели в админке"""

    return _admin_url(f'admin:{app_label}_{model_name}_changelist', query=query)


def _format_int(value: int | None) -> str:
    """Форматирует целочисленную метрику для карточек дашборда"""

    return f'{int(value or 0):,}'.replace(',', ' ')


def _format_money(value: int | None) -> str:
    """Форматирует денежную метрику для карточек дашборда"""

    return f'{_format_int(value)} руб.'


def _month_name(dt) -> str:
    """Возвращает название месяца на русском (например «июнь»)"""

    return {
        1: 'январь',
        2: 'февраль',
        3: 'март',
        4: 'апрель',
        5: 'май',
        6: 'июнь',
        7: 'июль',
        8: 'август',
        9: 'сентябрь',
        10: 'октябрь',
        11: 'ноябрь',
        12: 'декабрь',
    }[dt.month]


def _local_day_start(day) -> datetime:
    """Возвращает timezone-aware начало локального календарного дня"""

    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def dashboard_callback(request, context: dict) -> dict:
    """Наполняет главную админки контекстом рабочего места выполнения заказов"""

    from django.db.models import Exists, OuterRef

    from pickup import services as pickup_services
    from order.models import DeliveryTypeChoices, CARRIER_DELIVERY_METHODS
    from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices
    from pickup.permissions import get_current_pickup_point

    user = request.user
    today_start = _local_day_start(timezone.localdate())

    pickup_points = list(pickup_services.get_accessible_pickup_points(user).order_by('city__name', 'name'))
    selected_pickup_point = None if user.is_superuser else get_current_pickup_point(request)

    unit_queryset = FulfillmentUnit.objects.none()
    if pickup_points:
        unit_queryset = FulfillmentUnit.objects.filter(
            is_active=True,
            delivery_method__in=(DeliveryTypeChoices.NETWORK_PICKUP_POINT, *CARRIER_DELIVERY_METHODS),
            network_pickup_point_id__in=[point.pk for point in pickup_points],
        )
        if selected_pickup_point:
            unit_queryset = unit_queryset.filter(network_pickup_point=selected_pickup_point)

    pickup_search_url = reverse_lazy('admin:fulfillment_fulfillmentunit_workplace_search')
    unit_filter_base = {}
    if selected_pickup_point:
        unit_filter_base['network_pickup_point__id__exact'] = selected_pickup_point.pk

    def unit_queue_url(queue: str) -> str:
        return _admin_changelist_url('fulfillment', 'fulfillmentunit', {**unit_filter_base, 'queue': queue})

    def order_count(*statuses: str) -> int:
        return unit_queryset.filter(status__in=statuses).values('order_id').distinct().count()

    def item_count(*statuses: str) -> int:
        return unit_queryset.filter(status__in=statuses).count()

    in_transit_orders = order_count(FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT)
    in_transit_items = item_count(FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT)
    not_delivered_units = FulfillmentUnit.objects.filter(is_active=True, order_id=OuterRef('order_id')).exclude(
        status=FulfillmentUnitStatusChoices.DELIVERED
    )
    ready_orders = (
        unit_queryset.filter(status=FulfillmentUnitStatusChoices.DELIVERED)
        .filter(~Exists(not_delivered_units))
        .values('order_id')
        .distinct()
        .count()
    )
    ready_items = item_count(FulfillmentUnitStatusChoices.DELIVERED)
    problem_orders = order_count(
        FulfillmentUnitStatusChoices.DAMAGED,
        FulfillmentUnitStatusChoices.RETURN_REJECTED,
        FulfillmentUnitStatusChoices.CANCELED,
        FulfillmentUnitStatusChoices.LOST,
    )
    problem_items = item_count(
        FulfillmentUnitStatusChoices.DAMAGED,
        FulfillmentUnitStatusChoices.RETURN_REJECTED,
        FulfillmentUnitStatusChoices.CANCELED,
        FulfillmentUnitStatusChoices.LOST,
    )
    return_pending_orders = order_count(FulfillmentUnitStatusChoices.RETURN_PENDING)
    return_pending_items = item_count(FulfillmentUnitStatusChoices.RETURN_PENDING)
    return_requested_orders = order_count(
        FulfillmentUnitStatusChoices.RETURN_REQUESTED,
        FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
    )
    return_requested_items = item_count(
        FulfillmentUnitStatusChoices.RETURN_REQUESTED,
        FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
    )
    issued_today_qs = unit_queryset.filter(
        status=FulfillmentUnitStatusChoices.ISSUED,
        issued_at__gte=today_start,
    )
    issued_today_orders = issued_today_qs.values('order_id').distinct().count()
    issued_today_items = issued_today_qs.count()

    cards = [
        {
            'title': 'В пути',
            'metric': f'{_format_int(in_transit_orders)} ({in_transit_items} тов.)',
            'description': 'Заказы с товарами, которые еще нужно принять',
            'href': reverse('admin:fulfillment_fulfillmentunit_receive'),
            'icon': 'local_shipping',
            'label': 'Приемка',
            'span_class': 'xl:col-span-2',
        },
        {
            'title': 'Готовы к выдаче',
            'metric': f'{_format_int(ready_orders)} ({ready_items} тов.)',
            'description': 'Есть доставленные товары для клиента',
            'href': unit_queue_url('ready'),
            'icon': 'package_2',
            'label': 'Выдача',
            'span_class': 'xl:col-span-2',
        },
        {
            'title': 'Возвраты клиентов',
            'metric': f'{_format_int(return_requested_orders)} ({return_requested_items} тов.)',
            'description': 'Ожидают приёмки от клиента, включая отправленные обратно',
            'href': reverse('admin:fulfillment_fulfillmentunit_customer_returns'),
            'icon': 'assignment_return',
            'label': 'Принять',
            'span_class': 'xl:col-span-2',
        },
        {
            'title': 'Проблемные',
            'metric': f'{_format_int(problem_orders)} ({problem_items} тов.)',
            'description': 'Брак, потеря или ручной разбор',
            'href': unit_queue_url('problem'),
            'icon': 'warning',
            'label': 'Контроль',
            'span_class': 'xl:col-span-2',
        },
        {
            'title': 'Ожидают возврата',
            'metric': f'{_format_int(return_pending_orders)} ({return_pending_items} тов.)',
            'description': 'Товары нужно вернуть поставщику',
            'href': reverse('admin:fulfillment_fulfillmentunit_supplier_returns'),
            'icon': 'keyboard_return',
            'label': 'Поставщику',
            'span_class': 'xl:col-span-2',
        },
        {
            'title': 'Выдано сегодня',
            'metric': f'{_format_int(issued_today_orders)} ({issued_today_items} тов.)',
            'description': 'Заказы, выданные клиентам сегодня',
            'href': unit_queue_url('issued_today'),
            'icon': 'task_alt',
            'label': 'Сегодня',
            'span_class': 'xl:col-span-2',
        },
    ]

    search_query = request.GET.get('q', '').strip()
    statistics_url = ''
    if user.is_superuser or any(point.owner_id == user.pk for point in pickup_points):
        statistics_url = reverse_lazy('admin:pickup_pickuppoint_statistics')

    context.update(
        {
            'pickup_mws': {
                'cards': cards,
                'pickup_points': pickup_points,
                'selected_pickup_point': selected_pickup_point,
                'search_query': search_query,
                'search_url': pickup_search_url,
                'statistics_url': statistics_url,
                'vapid_public_key': config.VAPID_PUBLIC_KEY,
            }
        }
    )

    return context
