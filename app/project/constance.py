from django.conf import settings

from unfold.contrib.constance.settings import UNFOLD_CONSTANCE_ADDITIONAL_FIELDS


CONSTANCE_BACKEND = 'constance.backends.database.DatabaseBackend'
CONSTANCE_DATABASE_PREFIX = f'{settings.PREFIX}:constance:'
CONSTANCE_DATABASE_CACHE_BACKEND = 'default'

CONSTANCE_SUPERUSER_ONLY = True

CONSTANCE_FILE_ROOT = 'constance'
CONSTANCE_PUBLIC_CACHE_KEY = 'api:system:constants'
CONSTANCE_PUBLIC_CACHE_TTL = 60 * 60 * 6

PROXY_TYPE_CHOICES = (
    ('http', 'HTTP'),
    ('socks5', 'SOCKS5'),
    ('socks5h', 'SOCKS5H'),
)

CONSTANCE_ADDITIONAL_FIELDS = {
    **UNFOLD_CONSTANCE_ADDITIONAL_FIELDS,
    'positive_int': [
        'django.forms.fields.IntegerField',
        {'widget': 'unfold.widgets.UnfoldAdminIntegerFieldWidget', 'min_value': 1},
    ],
    'positive_small_count': [
        'django.forms.fields.IntegerField',
        {'widget': 'unfold.widgets.UnfoldAdminIntegerFieldWidget', 'min_value': 1, 'max_value': 32768},
    ],
    'proxy_type_select': [
        'django.forms.fields.ChoiceField',
        {'widget': 'unfold.widgets.UnfoldAdminSelectWidget', 'choices': PROXY_TYPE_CHOICES},
    ],
    'auth_sms_template': [
        'project.sms_templates.AuthSMSTemplateField',
        {'widget': 'unfold.widgets.UnfoldAdminTextareaWidget'},
    ],
    'pickup_sms_template': [
        'project.sms_templates.PickupSMSTemplateField',
        {'widget': 'unfold.widgets.UnfoldAdminTextareaWidget'},
    ],
}

CONSTANCE_CONFIG = {
    # Trusted Web Application
    'TWA_ANDROID_PACKAGE_NAME': (
        '',
        'Идентификатор Android-приложения (applicationId)',
        str,
    ),
    'TWA_SHA256_CERT_FINGERPRINTS': (
        '',
        'SHA-256 отпечатки сертификатов подписи Android через запятую',
        str,
    ),
    # Контакты
    'CONTACT_PHONE': (None, 'Номер телефона', str),
    'CONTACT_VK': (None, 'Ссылка в ВКонтакте', str),
    'CONTACT_MAX': (None, 'Ссылка в MAX', str),
    'CONTACT_TELEGRAM': (None, 'Ссылка в Telegram', str),
    'CONTACT_WHATSAPP': (None, 'Ссылка в WhatsApp', str),
    # SMS Aero
    'SMSAERO_EMAIL': (None, 'SMS Aero Email', str),
    'SMSAERO_API_KEY': (None, 'SMS Aero Api Key', str),
    'SMSAERO_SIGNATURE': (None, 'SMS Aero Signature', str),
    'SMS_AUTH_TEMPLATE': (
        'Двиг.ру: код входа {code}. Никому не сообщайте код.',
        'SMS для входа. {code} обязателен; не более 70 единиц UTF-16 с кодом',
        'auth_sms_template',
    ),
    'SMS_REGISTRATION_TEMPLATE': (
        'Двиг.ру: код регистрации {code}. Никому не сообщайте код.',
        'SMS для регистрации. {code} обязателен; не более 70 единиц UTF-16 с кодом',
        'auth_sms_template',
    ),
    'SMS_STORE_READY_ENABLED': (False, 'Отправлять SMS о готовности заказа в магазине', bool),
    'SMS_STORE_READY_TEMPLATE': (
        'Двиг.ру: заказ №{order_number} готов к выдаче в магазине: {address}',
        'SMS для магазина. Переменные: {order_number}, {address}',
        'pickup_sms_template',
    ),
    'SMS_PICKUP_READY_ENABLED': (False, 'Отправлять SMS о готовности заказа в сетевом ПВЗ', bool),
    'SMS_PICKUP_READY_TEMPLATE': (
        'Двиг.ру: заказ №{order_number} готов к выдаче в пункте: {address}',
        'SMS для сетевого ПВЗ. Переменные: {order_number}, {address}',
        'pickup_sms_template',
    ),
    # VAPID
    'VAPID_PUBLIC_KEY': (None, 'Vapid Public Key', str),
    'VAPID_PRIVATE_KEY': (None, 'Vapid Secret Key', str),
    'VAPID_ADMIN_EMAIL': (None, 'Vapid Admin Email', str),
    # Proxy
    'PROXY_TYPE': ('socks5', 'Proxy Type', 'proxy_type_select'),
    'PROXY_HOST': (None, 'Proxy Host', str),
    'PROXY_PORT': (0, 'Proxy Port', int),
    'PROXY_USER': (None, 'Proxy User', str),
    'PROXY_PASSWORD': (None, 'Proxy Password', str),
    'PROXY_CHANGE_IP_URL': (None, 'Proxy Change IP URL', str),
    # Telegram
    'TELEGRAM_MAIN_CHAT_ID': (0, 'Telegram Main Chat ID', int),
    'TELEGRAM_LOGS_THREAD_ID': (0, 'Telegram Logs Thread ID', int),
    'TELEGRAM_CALLS_THREAD_ID': (0, 'Telegram Calls Thread ID', int),
    'TELEGRAM_ERRORS_THREAD_ID': (0, 'Telegram Errors Thread ID', int),
    'TELEGRAM_ORDERS_THREAD_ID': (0, 'Telegram Orders Thread ID', int),
    'TELEGRAM_CHATS_THREAD_ID': (0, 'Telegram Chats Thread ID', int),
    'TELEGRAM_SMS_THREAD_ID': (0, 'Telegram SMS Thread ID', int),
    'TELEGRAM_ADMIN_USER_IDS': ('', 'Telegram ID администраторов через запятую', str),
    # Runtime-ограничения магазина
    'SHOPPING_CART_ITEMS_LIMIT': (64, 'Корзина: максимум разных товаров', 'positive_int'),
    'SHOPPING_FAVORITE_ITEMS_LIMIT': (64, 'Избранное: максимум товаров', 'positive_int'),
    'SHOPPING_RECENTLY_VIEWED_LIMIT': (50, 'Недавно просмотренные: максимум товаров', 'positive_int'),
    'SHOPPING_GUEST_STATE_TTL_DAYS': (30, 'Гостевые данные: срок хранения, дней', 'positive_int'),
    'CART_SHARE_TTL_DAYS': (14, 'Общая корзина: срок действия ссылки, дней', 'positive_int'),
    'CART_SHARE_ACTIVE_LIMIT': (50, 'Общая корзина: максимум активных ссылок', 'positive_int'),
    # Runtime-ограничения чатов
    'CHAT_PINNED_ROOMS_LIMIT': (10, 'Чаты: максимум закреплённых комнат', 'positive_small_count'),
    'CHAT_DAILY_CREATED_ROOMS_LIMIT': (50, 'Чаты: максимум новых комнат в день', 'positive_int'),
    'CHAT_MESSAGES_PAGE_SIZE': (30, 'Чаты: сообщений на странице по умолчанию', 'positive_int'),
    'CHAT_MESSAGES_MAX_PAGE_SIZE': (100, 'Чаты: максимум сообщений на странице', 'positive_int'),
    'CHAT_ATTACHMENT_FILE_MAX_MB': (5, 'Чаты: максимум МБ для изображений и файлов', 'positive_int'),
    'CHAT_ATTACHMENT_MEDIA_MAX_MB': (25, 'Чаты: максимум МБ для аудио и видео', 'positive_int'),
    # Форматы вложений чатов
    'CHAT_ATTACHMENT_IMAGE_EXTENSIONS': ('jpg,jpeg,png,webp,gif', 'Чаты: расширения изображений через запятую', str),
    'CHAT_ATTACHMENT_FILE_EXTENSIONS': (
        'pdf,doc,docx,xls,xlsx,zip,rar,txt,csv',
        'Чаты: расширения документов через запятую',
        str,
    ),
    'CHAT_ATTACHMENT_AUDIO_EXTENSIONS': (
        'mp3,wav,ogg,m4a,aac,flac,opus',
        'Чаты: расширения аудио через запятую',
        str,
    ),
    'CHAT_ATTACHMENT_VIDEO_EXTENSIONS': ('mp4,mov,avi,webm', 'Чаты: расширения видео через запятую', str),
    # Runtime-ограничения каталога
    'CATALOG_PART_TYPE_SEARCH_LIMIT': (50, 'Каталог: максимум типов деталей в поиске', 'positive_int'),
    'CATALOG_SUGGEST_LIMIT': (10, 'Каталог: максимум подсказок', 'positive_int'),
    'CATALOG_PRODUCT_COLLECTION_LIMIT': (12, 'Каталог: максимум товаров в подборке', 'positive_int'),
    # Поставщики
    ## AutoTrade
    'AUTOTRADE_API_TOKEN': (None, 'AutoTrade API Token', str),
    ## ForumAuto
    'FORUM_AUTO_LOGIN': ('', 'ForumAuto: логин', str),
    'FORUM_AUTO_PASSWORD': ('', 'ForumAuto: пароль', str),
    ## Rossko
    'ROSSKO_FIRST_KEY': (None, 'Rossko First KEY', str),
    'ROSSKO_SECOND_KEY': (None, 'Rossko Second KEY', str),
    'ROSSKO_USE_PROXY': (True, 'Использовать общий proxy для web API Rossko', bool),
    ## Шате-М
    'SHATEM_API_KEY': (None, 'Shate-M API Key', str),
    # Транспортные компании
    ## CDEK
    'CDEK_ACCOUNT': (None, 'CDEK Account (TEST для тестового контура)', str),
    'CDEK_PASSWORD': (None, 'CDEK Password', str),
    'CDEK_SENDER_CITY_CODE': (0, 'CDEK: код города отправления', int),
    'CDEK_TARIFF_CODE': (136, 'CDEK: код тарифа (136 = дверь–дверь)', int),
    'CDEK_SENDER_NAME': (None, 'CDEK: имя/название отправителя', str),
    'CDEK_SENDER_PHONE': (None, 'CDEK: телефон отправителя', str),
    'CDEK_SENDER_ADDRESS': (None, 'CDEK: адрес отправителя', str),
    ## Деловые линии
    'DELLIN_APPKEY': (None, 'Деловые линии: ключ приложения', str),
    # Заказы (значения по умолчанию для ручного создания заказа в админке)
    'DEFAULT_ORDER_SELLER_ID': (1, 'Заказ: ID продавца по умолчанию', int),
    'DEFAULT_ORDER_CITY_ID': (1, 'Заказ: ID города по умолчанию', int),
    # AI сервисы
    'OPENAI_KEY': ('', 'Совместимый OpenAI token', str),
    'OPENAI_URL': ('', 'Совместимый OpenAI endpoint', str),
}

CONSTANCE_CONFIG_FIELDSETS = {
    'PWA и TWA': ('TWA_ANDROID_PACKAGE_NAME', 'TWA_SHA256_CERT_FINGERPRINTS'),
    'Контакты': ('CONTACT_PHONE', 'CONTACT_VK', 'CONTACT_MAX', 'CONTACT_TELEGRAM', 'CONTACT_WHATSAPP'),
    'VAPID': ('VAPID_PUBLIC_KEY', 'VAPID_PRIVATE_KEY', 'VAPID_ADMIN_EMAIL'),
    'SMSAero': ('SMSAERO_EMAIL', 'SMSAERO_API_KEY', 'SMSAERO_SIGNATURE'),
    'Шаблоны SMS': (
        'SMS_AUTH_TEMPLATE',
        'SMS_REGISTRATION_TEMPLATE',
        'SMS_STORE_READY_ENABLED',
        'SMS_STORE_READY_TEMPLATE',
        'SMS_PICKUP_READY_ENABLED',
        'SMS_PICKUP_READY_TEMPLATE',
    ),
    'Proxy': ('PROXY_TYPE', 'PROXY_HOST', 'PROXY_PORT', 'PROXY_USER', 'PROXY_PASSWORD', 'PROXY_CHANGE_IP_URL'),
    'Telegram': (
        'TELEGRAM_MAIN_CHAT_ID',
        'TELEGRAM_LOGS_THREAD_ID',
        'TELEGRAM_CALLS_THREAD_ID',
        'TELEGRAM_ERRORS_THREAD_ID',
        'TELEGRAM_ORDERS_THREAD_ID',
        'TELEGRAM_CHATS_THREAD_ID',
        'TELEGRAM_SMS_THREAD_ID',
        'TELEGRAM_ADMIN_USER_IDS',
    ),
    'Ограничения: магазин': (
        'SHOPPING_CART_ITEMS_LIMIT',
        'SHOPPING_FAVORITE_ITEMS_LIMIT',
        'SHOPPING_RECENTLY_VIEWED_LIMIT',
        'SHOPPING_GUEST_STATE_TTL_DAYS',
        'CART_SHARE_TTL_DAYS',
        'CART_SHARE_ACTIVE_LIMIT',
    ),
    'Ограничения: чаты': (
        'CHAT_PINNED_ROOMS_LIMIT',
        'CHAT_DAILY_CREATED_ROOMS_LIMIT',
        'CHAT_MESSAGES_PAGE_SIZE',
        'CHAT_MESSAGES_MAX_PAGE_SIZE',
        'CHAT_ATTACHMENT_FILE_MAX_MB',
        'CHAT_ATTACHMENT_MEDIA_MAX_MB',
    ),
    'Форматы файлов чатов': (
        'CHAT_ATTACHMENT_IMAGE_EXTENSIONS',
        'CHAT_ATTACHMENT_FILE_EXTENSIONS',
        'CHAT_ATTACHMENT_AUDIO_EXTENSIONS',
        'CHAT_ATTACHMENT_VIDEO_EXTENSIONS',
    ),
    'Ограничения: каталог': (
        'CATALOG_PART_TYPE_SEARCH_LIMIT',
        'CATALOG_SUGGEST_LIMIT',
        'CATALOG_PRODUCT_COLLECTION_LIMIT',
    ),
    'AutoTrade': ('AUTOTRADE_API_TOKEN',),
    'ForumAuto': ('FORUM_AUTO_LOGIN', 'FORUM_AUTO_PASSWORD'),
    'Rossko': ('ROSSKO_FIRST_KEY', 'ROSSKO_SECOND_KEY', 'ROSSKO_USE_PROXY'),
    'Шате-М': ('SHATEM_API_KEY',),
    'CDEK': (
        'CDEK_ACCOUNT',
        'CDEK_PASSWORD',
        'CDEK_SENDER_CITY_CODE',
        'CDEK_TARIFF_CODE',
        'CDEK_SENDER_NAME',
        'CDEK_SENDER_PHONE',
        'CDEK_SENDER_ADDRESS',
    ),
    'Деловые линии': ('DELLIN_APPKEY',),
    'Заказы': ('DEFAULT_ORDER_SELLER_ID', 'DEFAULT_ORDER_CITY_ID'),
    'OpenAI': ('OPENAI_KEY', 'OPENAI_URL'),
}

CONSTANCE_PUBLIC_KEYS = (
    'CONTACT_PHONE',
    'CONTACT_VK',
    'CONTACT_MAX',
    'CONTACT_TELEGRAM',
    'CONTACT_WHATSAPP',
    'VAPID_PUBLIC_KEY',
    'VAPID_ADMIN_EMAIL',
    'SHOPPING_CART_ITEMS_LIMIT',
    'SHOPPING_FAVORITE_ITEMS_LIMIT',
    'SHOPPING_RECENTLY_VIEWED_LIMIT',
    'CART_SHARE_TTL_DAYS',
    'CHAT_PINNED_ROOMS_LIMIT',
    'CHAT_DAILY_CREATED_ROOMS_LIMIT',
    'CHAT_MESSAGES_PAGE_SIZE',
    'CHAT_MESSAGES_MAX_PAGE_SIZE',
    'CHAT_ATTACHMENT_FILE_MAX_MB',
    'CHAT_ATTACHMENT_MEDIA_MAX_MB',
    'CHAT_ATTACHMENT_IMAGE_EXTENSIONS',
    'CHAT_ATTACHMENT_FILE_EXTENSIONS',
    'CHAT_ATTACHMENT_AUDIO_EXTENSIONS',
    'CHAT_ATTACHMENT_VIDEO_EXTENSIONS',
    'CATALOG_PART_TYPE_SEARCH_LIMIT',
    'CATALOG_SUGGEST_LIMIT',
    'CATALOG_PRODUCT_COLLECTION_LIMIT',
)
