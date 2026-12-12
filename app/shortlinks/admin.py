from django.contrib import admin
from django.utils.html import format_html

from common.admin import BaseModelAdmin

from .models import ShortLink


@admin.register(ShortLink)
class ShortLinkAdmin(BaseModelAdmin):
    list_display = ('key', 'short_url_display', 'hits', 'is_expired', 'expires_at', 'created_at')
    list_display_links = ('key',)
    search_fields = ('key', 'url')
    date_hierarchy = 'created_at'

    def get_readonly_fields(self, request, obj=None):
        readonly = ['hits', 'created_at', 'short_url_display']
        # Ключ можно задать только при создании. После создания он становится
        # постоянным идентификатором ссылки (по нему работают /cc/<key>), поэтому
        # на редактировании делаем его readonly.
        # Проверяем obj.pk, а не obj: unfold на add-форме передаёт пустой
        # экземпляр модели (pk=None), а не None.
        if obj is not None and obj.pk is not None:
            readonly.append('key')
        return readonly

    def get_fieldsets(self, request, obj=None):
        if obj is None or obj.pk is None:
            # На добавлении ключ редактируемый и необязательный: можно ввести свой
            # или оставить пустым — тогда он сгенерируется автоматически при сохранении.
            return ((None, {'fields': ('key', 'url', 'expires_at')}),)

        return (
            (None, {'fields': ('key', 'url', 'short_url_display', 'expires_at')}),
            ('Статистика', {'fields': (('hits', 'created_at'),)}),
        )

    @admin.display(description='Короткая ссылка')
    def short_url_display(self, obj):
        from django.conf import settings

        if not obj or not obj.key:
            return '—'

        short_url = f'https://{settings.DOMAIN}/cc/{obj.key}'
        return format_html('<a href="{url}" target="_blank">{url}</a>', url=short_url)

    @admin.display(description='Истекла?', boolean=True)
    def is_expired(self, obj):
        return obj.is_expired
