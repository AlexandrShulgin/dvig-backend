from django.db import transaction
from django.http import HttpResponseRedirect
from django.urls import path, reverse
from django.utils import timezone
from django.contrib import admin, messages
from django.db.models import Q, Count
from django.shortcuts import render
from django.contrib.admin import display
from django.core.exceptions import PermissionDenied

from constance import config
from pywebpush import WebPushException

from common.admin import SYSTEM_FIELDSET, ReadOnlyModelAdmin

from .forms import WebPushMailingForm
from .models import OSFamily, DeviceBrand, BrowserFamily, WebPushMailing, UserSubscription
from .services import send_push_notification

from unfold.enums import ActionVariant
from unfold.decorators import action
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


class BaseDirectoryModelAdmin(ReadOnlyModelAdmin):
    """Базовая админка для справочников"""

    list_display = ('id', 'name', 'active_subscriptions', 'inactive_subscriptions', 'created_at')
    list_display_links = ('name',)

    date_hierarchy = 'created_at'

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                active_subscriptions=Count('usersubscription', filter=Q(usersubscription__is_active=True)),
                inactive_subscriptions=Count('usersubscription', filter=Q(usersubscription__is_active=False)),
            )
        )

    @display(description='Активных подписок')
    def active_subscriptions(self, obj):
        return getattr(obj, 'active_subscriptions', 0)

    @display(description='Неактивных подписок')
    def inactive_subscriptions(self, obj):
        return getattr(obj, 'inactive_subscriptions', 0)


@admin.register(OSFamily)
class OSFamilyAdmin(BaseDirectoryModelAdmin):
    pass


@admin.register(BrowserFamily)
class BrowserFamilyAdmin(BaseDirectoryModelAdmin):
    pass


@admin.register(DeviceBrand)
class DeviceBrandAdmin(BaseDirectoryModelAdmin):
    pass


@admin.action(description='Отправить тестовое уведомление')
def send_test_notification(_, request, queryset):
    """Отправка тестового уведомления пользователю"""

    payload: dict = {
        'title': 'ДВИГ.РУ',
        'body': 'Это тестовое уведомление',
        'url': '/',
        'tag': f'test-notification-{timezone.now().timestamp()}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
    }

    for subscription in queryset:
        try:
            result = send_push_notification(subscription, payload, config.VAPID_PRIVATE_KEY, config.VAPID_ADMIN_EMAIL)
        except WebPushException as error:
            if error.response.status_code == 410:
                subscription.is_active = False
                subscription.save(update_fields=['is_active', 'updated_at'])
            messages.error(request, message=f'WebPushException: {error}')
        except Exception as error:
            messages.error(request, message=f'Ошибка отправки №{subscription.id}: {error}')
        else:
            messages.success(request, message=f'Успешно №{subscription.id}: {result}')


@admin.register(UserSubscription)
class UserSubscriptionAdmin(ReadOnlyModelAdmin):
    actions_list = ('create_mailing',)
    list_display = (
        'id',
        'user',
        'device_type',
        'os_family',
        'browser_family',
        'device_brand',
        'is_active',
        'created_at',
    )
    list_display_links = ('id',)

    list_filter = (
        'is_active',
        'device_type',
        ('user', AutocompleteSelectMultipleFilter),
        ('os_family', AutocompleteSelectMultipleFilter),
        ('browser_family', AutocompleteSelectMultipleFilter),
        ('device_brand', AutocompleteSelectMultipleFilter),
    )

    date_hierarchy = 'created_at'

    list_select_related = ('os_family', 'browser_family', 'device_brand')

    search_fields = ('user__username', 'endpoint', 'user_agent')

    readonly_fields = (
        'user',
        'endpoint',
        'auth',
        'p256dh',
        'extra_data',
        'device_type',
        'os_family',
        'browser_family',
        'device_brand',
        'user_agent',
        'created_at',
        'updated_at',
    )

    fieldsets = (
        (None, {'fields': ('user', 'endpoint', 'auth', 'p256dh', 'extra_data')}),
        (
            'Устройство',
            {
                'fields': (('device_type', 'os_family', 'browser_family', 'device_brand'), 'user_agent'),
            },
        ),
        SYSTEM_FIELDSET,
    )

    actions = [send_test_notification]

    @action(
        description='Массовая рассылка',
        icon='campaign',
        variant=ActionVariant.PRIMARY,
        permissions=['create_mailing'],
    )
    def create_mailing(self, request):
        return HttpResponseRedirect(reverse('admin:webpush_usersubscription_mailing'))

    def has_create_mailing_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    def get_urls(self):
        custom_urls = [
            path(
                'mailing/',
                self.admin_site.admin_view(self.mailing_view),
                name='webpush_usersubscription_mailing',
            )
        ]
        return custom_urls + super().get_urls()

    def mailing_view(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied

        if request.method == 'POST':
            form = WebPushMailingForm(request.POST)
            if form.is_valid():
                mailing = form.save(commit=False)
                mailing.created_by = request.user
                mailing.save()

                from .tasks import send_webpush_mailing_task

                transaction.on_commit(lambda: send_webpush_mailing_task.delay(mailing.pk))
                messages.success(request, 'Рассылка поставлена в очередь.')
                return HttpResponseRedirect(reverse('admin:webpush_webpushmailing_change', args=(mailing.pk,)))
        else:
            form = WebPushMailingForm()

        active = UserSubscription.objects.filter(is_active=True)
        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'title': 'Массовая WebPush-рассылка',
            'form': form,
            'audience_counts': {
                'all': active.count(),
                'staff': active.filter(user__is_staff=True, user__is_active=True).count(),
                'authenticated': active.filter(user__isnull=False, user__is_active=True).count(),
            },
        }
        return render(request, 'admin/webpush/mailing_form.html', context)


@admin.register(WebPushMailing)
class WebPushMailingAdmin(ReadOnlyModelAdmin):
    list_display = (
        'id',
        'title',
        'audience',
        'status',
        'target_count',
        'sent_count',
        'failed_count',
        'deactivated_count',
        'created_by',
        'created_at',
    )
    list_display_links = ('id', 'title')
    list_filter = ('status', 'audience')
    search_fields = ('title', 'body', 'created_by__username')
    date_hierarchy = 'created_at'
    list_select_related = ('created_by',)
    readonly_fields = (
        'title',
        'body',
        'url',
        'audience',
        'status',
        'created_by',
        'target_count',
        'sent_count',
        'failed_count',
        'deactivated_count',
        'started_at',
        'finished_at',
        'error',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (None, {'fields': ('title', 'body', 'url', 'audience')}),
        (
            'Результат',
            {
                'fields': (
                    'status',
                    ('target_count', 'sent_count'),
                    ('failed_count', 'deactivated_count'),
                    ('started_at', 'finished_at'),
                    'error',
                )
            },
        ),
        ('Служебная информация', {'fields': ('created_by', 'created_at', 'updated_at')}),
    )

    def has_module_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
