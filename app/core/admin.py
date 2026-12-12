from django.db import models, transaction
from django.conf import settings
from django.http import HttpResponse, JsonResponse, HttpResponseRedirect, HttpResponseNotAllowed
from django.urls import path, reverse
from django.utils import timezone
from django.contrib import admin, messages
from django.db.models import F, Q, Sum, Count, Value, BigIntegerField
from django.shortcuts import resolve_url
from django.utils.html import format_html, format_html_join
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.contrib.auth.admin import (
    Group,
    UserAdmin as BaseUserAdmin,
    GroupAdmin as BaseGroupAdmin,
)
from django.contrib.sites.admin import Site, SiteAdmin
from django.db.models.functions import Coalesce, Greatest
from django.views.decorators.debug import sensitive_post_parameters
from django.contrib.sessions.models import Session
from django.contrib.contenttypes.models import ContentType

from hijack.contrib.admin import HijackUserAdminMixin

from common.admin import BaseModelAdmin, ReadOnlyModelAdmin, ReadOnlyTabularInlineModelAdmin
from order.models import Order, OrderItem, OrderStatusChoices, OrderItemStatusChoices
from payment.models import SavedCard
from utils.passwords import generate_password
from pickup.permissions import PickupPointMembershipStatusChoices
from seller.admin_inlines import UserSellerReviewInline

from .forms import UnfoldSocialAppForm, UserAdminCreationForm, MailImportRouteAdminForm
from .models import (
    CartItem,
    Passport,
    StaffNews,
    FavoriteItem,
    MailImportRun,
    StaffNewsRead,
    FavoriteSeller,
    StaffNewsImage,
    MailImportRoute,
    RecentlyViewedItem,
    StaffNewsStatusChoices,
)
from .mail_imports import get_mail_import_processors

from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.enums import ActionVariant
from unfold.forms import UserChangeForm, AdminPasswordChangeForm
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextInputWidget
from unfold.decorators import action, display
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter
from unfold.contrib.forms.widgets import WysiwygWidget

from allauth.mfa.admin import Authenticator, AuthenticatorAdmin
from allauth.usersessions.admin import UserSession, UserSessionAdmin
from allauth.socialaccount.admin import SocialAppAdmin, SocialTokenAdmin, SocialAccountAdmin
from allauth.socialaccount.models import SocialApp, SocialToken, SocialAccount

from django_mailbox.admin import get_new_mail, convert_header_to_unicode, resend_message_received_signal
from django_mailbox.models import Mailbox, Message, MessageAttachment

from simple_history.admin import SimpleHistoryAdmin

from django_celery_beat.admin import (
    PeriodicTaskForm,
    TaskSelectWidget,
    PeriodicTaskAdmin as BasePeriodicTaskAdmin,
    ClockedScheduleAdmin as BaseClockedScheduleAdmin,
    CrontabScheduleAdmin as BaseCrontabScheduleAdmin,
)
from django_celery_beat.models import PeriodicTask, SolarSchedule, ClockedSchedule, CrontabSchedule, IntervalSchedule


User = get_user_model()

# Отключаем "стандартные" модели
for unregister_model in (
    Group,
    Site,
    SocialApp,
    SocialToken,
    SocialAccount,
    UserSession,
    Authenticator,
    PeriodicTask,
    IntervalSchedule,
    CrontabSchedule,
    SolarSchedule,
    ClockedSchedule,
):
    admin.site.unregister(unregister_model)

if settings.USE_SQL_EXPLORER:
    from explorer.models import Query, ExplorerValue, DatabaseConnection

    admin.site.unregister([DatabaseConnection, ExplorerValue, Query])


@admin.register(Session)
class SessionAdmin(ReadOnlyModelAdmin):
    list_display = ('session_key', 'decoded_session_data', 'expire_date')
    list_display_links = ('session_key',)

    search_fields = ('session_key',)

    @display(description=_('session data'))
    def decoded_session_data(self, obj):
        return obj.get_decoded()

    def has_view_or_change_permission(self, request, obj=...):
        return request.user.is_superuser


@admin.register(ContentType)
class ContentTypeAdmin(ReadOnlyModelAdmin):
    list_display = ('id', '__str__', 'app_label', 'model')
    list_display_links = ('__str__',)

    list_filter = ('app_label',)

    search_fields = ('app_label', 'model')


@admin.register(Site)
class SiteAdmin(ReadOnlyModelAdmin, SiteAdmin):
    pass


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(SocialApp)
class SocialAppAdmin(SocialAppAdmin, ModelAdmin):
    form = UnfoldSocialAppForm


@admin.register(SocialAccount)
class SocialAccountAdmin(ReadOnlyModelAdmin, SocialAccountAdmin):
    list_display = ('id', 'user', 'uid', 'provider', 'last_login', 'date_joined')
    list_display_links = ('user',)

    list_filter = ('provider',)
    list_select_related = ('user',)

    readonly_fields = ('id', 'user', 'uid', 'provider', 'extra_data', 'last_login', 'date_joined')

    def has_delete_permission(self, request, obj=...):
        return request.user.is_superuser


@admin.register(SocialToken)
class SocialTokenAdmin(ReadOnlyModelAdmin, SocialTokenAdmin):
    list_display = ('id', 'app', 'account', 'expires_at')
    list_display_links = ('account',)

    list_filter = (
        'app',
        ('account', AutocompleteSelectMultipleFilter),
    )
    list_select_related = ('app', 'account')

    readonly_fields = ('id', 'app', 'account', 'token', 'token_secret', 'expires_at')


@admin.register(UserSession)
class UserSessionAdmin(ReadOnlyModelAdmin, UserSessionAdmin):
    list_display = ('id', 'user', 'ip', 'user_agent', 'created_at', 'last_seen_at')
    list_display_links = ('user',)

    list_filter = (('user', AutocompleteSelectMultipleFilter),)
    list_select_related = ('user',)

    date_hierarchy = 'created_at'
    search_fields = ('user_agent', 'ip', 'session_key')

    def has_delete_permission(self, request, obj=...):
        return request.user.is_superuser


@admin.register(Authenticator)
class AuthenticatorAdmin(ReadOnlyModelAdmin, AuthenticatorAdmin):
    list_display = ('id', 'user', 'type', 'created_at', 'last_used_at')
    list_display_links = ('user',)

    list_filter = (
        'type',
        ('user', AutocompleteSelectMultipleFilter),
    )
    list_select_related = ('user',)

    date_hierarchy = 'created_at'


class UnfoldTaskSelectWidget(UnfoldAdminSelectWidget, TaskSelectWidget):
    pass


class UnfoldPeriodicTaskForm(PeriodicTaskForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['task'].widget = UnfoldAdminTextInputWidget()
        self.fields['regtask'].widget = UnfoldTaskSelectWidget()


@admin.register(PeriodicTask)
class PeriodicTaskAdmin(BasePeriodicTaskAdmin, ModelAdmin):
    form = UnfoldPeriodicTaskForm
    ordering = ('name', 'task')


@admin.register(IntervalSchedule)
class IntervalScheduleAdmin(ModelAdmin):
    pass


@admin.register(CrontabSchedule)
class CrontabScheduleAdmin(BaseCrontabScheduleAdmin, ModelAdmin):
    pass


@admin.register(SolarSchedule)
class SolarScheduleAdmin(ModelAdmin):
    pass


@admin.register(ClockedSchedule)
class ClockedScheduleAdmin(BaseClockedScheduleAdmin, ModelAdmin):
    pass


class SavedCardInline(ReadOnlyTabularInlineModelAdmin):
    tab = True
    model = SavedCard
    fields = ('provider', 'brand', 'last4', 'expires_display', 'is_default', 'is_active', 'created_at')
    readonly_fields = fields
    show_change_link = True
    extra = 0

    def get_queryset(self, request):
        return super().get_queryset(request).order_by('-is_default', '-created_at')

    @admin.display(description='Срок действия')
    def expires_display(self, obj):
        return f'{obj.expires_month:02d}/{obj.expires_year}'


class CartItemInline(ReadOnlyTabularInlineModelAdmin):
    tab = True
    model = CartItem
    fields = ('stock_item', 'product_display', 'warehouse_display', 'quantity', 'created_at', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('stock_item', 'stock_item__product', 'stock_item__product__brand', 'stock_item__warehouse')
            .order_by('-updated_at', '-id')
        )

    @admin.display(description='Товар')
    def product_display(self, obj):
        return obj.stock_item.product if obj and obj.stock_item_id else None

    @admin.display(description='Склад')
    def warehouse_display(self, obj):
        return obj.stock_item.warehouse if obj and obj.stock_item_id else None


class FavoriteItemInline(ReadOnlyTabularInlineModelAdmin):
    tab = True
    model = FavoriteItem
    fields = ('product', 'created_at', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('product', 'product__brand').order_by('-updated_at', '-id')


class FavoriteSellerInline(ReadOnlyTabularInlineModelAdmin):
    tab = True
    model = FavoriteSeller
    fields = ('seller', 'created_at', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('seller').order_by('-updated_at', '-id')


class RecentlyViewedItemInline(ReadOnlyTabularInlineModelAdmin):
    tab = True
    model = RecentlyViewedItem
    fields = ('product', 'created_at', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('product', 'product__brand').order_by('-updated_at', '-id')


class UserOrderInline(ReadOnlyTabularInlineModelAdmin):
    tab = True
    model = Order
    fk_name = 'customer'
    fields = ('number', 'status', 'seller', 'delivery_method', 'total_snapshot', 'created_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('seller').order_by('-created_at', '-id')


class PassportInline(StackedInline):
    model = Passport
    extra = 0
    fieldsets = (
        (
            None,
            {
                'fields': (
                    'issuing_country',
                    ('last_name', 'first_name'),
                    ('middle_name', 'birth_date'),
                    ('series', 'number'),
                    ('issued_on', 'expires_on'),
                    ('issued_by', 'department_code'),
                )
            },
        ),
    )


@admin.register(User)
@method_decorator(sensitive_post_parameters(), name='changeform_view')
class UserAdmin(SimpleHistoryAdmin, HijackUserAdminMixin, BaseUserAdmin, BaseModelAdmin):
    list_fullwidth = True
    form = UserChangeForm
    add_form = UserAdminCreationForm
    change_password_form = AdminPasswordChangeForm
    actions = ('reset_passwords_for_selected_users',)
    actions_detail = ('terminate_all_sessions', 'dismiss_manager')

    list_display = ('id', 'user_header', 'email', 'phone', 'is_staff', 'is_superuser', 'is_active')
    list_display_links = ('id', 'user_header')

    list_filter = (('city', AutocompleteSelectMultipleFilter), 'gender', 'is_staff', 'is_superuser', 'is_active')

    list_select_related = ('city',)
    autocomplete_fields = ('city',)
    prepopulated_fields = {'username': ('phone',)}

    date_hierarchy = 'date_joined'
    ordering = ('-date_joined',)
    search_fields = ('id', 'username', 'first_name', 'last_name', 'middle_name', 'phone', 'email')

    readonly_fields = (
        'date_joined',
        'last_login',
        'last_activity',
        'phone_verified_at',
        'buyout_closed_orders',
        'buyout_closed_units',
        'buyout_closed_amount',
        'buyout_all_orders',
        'buyout_all_units',
        'buyout_all_amount',
    )
    inlines = (
        PassportInline,
        UserOrderInline,
        UserSellerReviewInline,
        SavedCardInline,
        CartItemInline,
        FavoriteItemInline,
        FavoriteSellerInline,
        RecentlyViewedItemInline,
    )

    fieldsets = (
        (
            'Персональная информация',
            {
                'fields': (
                    ('last_name', 'first_name', 'middle_name'),
                    ('email', 'phone', 'phone_verified_at'),
                    'city',
                    ('gender', 'birthday'),
                    'avatar',
                )
            },
        ),
        ('Учётная запись', {'classes': ('tab',), 'fields': ('username', 'password')}),
        (
            _('Permissions'),
            {'classes': ('tab',), 'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions')},
        ),
        (_('Important dates'), {'classes': ('tab',), 'fields': (('date_joined', 'last_login', 'last_activity'),)}),
        (
            'Статистика выкупа',
            {
                'classes': ('tab',),
                'fields': (
                    ('buyout_closed_orders', 'buyout_closed_units', 'buyout_closed_amount'),
                    ('buyout_all_orders', 'buyout_all_units', 'buyout_all_amount'),
                ),
            },
        ),
    )

    add_fieldsets = (
        (
            None,
            {
                'classes': ('wide',),
                'fields': (
                    'last_name',
                    'first_name',
                    'middle_name',
                    'username',
                    'phone',
                    'email',
                    'city',
                    'gender',
                    'usable_password',
                    'password1',
                    'password2',
                ),
            },
        ),
    )

    def _buyout_statistics(self, obj):
        """Считает выкуп по статусам заказов и сохранённой стоимости позиций без доставки"""

        if not obj or obj._state.adding:
            return {}

        if hasattr(obj, '_admin_buyout_statistics'):
            return obj._admin_buyout_statistics

        closed = Q(status__in=(OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED))
        completed = Q(status=OrderStatusChoices.COMPLETED)
        stats = Order.objects.filter(customer=obj).aggregate(
            all_orders=Count('pk'),
            closed_orders=Count('pk', filter=closed),
            bought_orders=Count('pk', filter=completed),
        )
        closed_items = Q(order__status__in=(OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED))
        bought = Q(order__status=OrderStatusChoices.COMPLETED) & ~Q(
            status__in=(OrderItemStatusChoices.REJECTED, OrderItemStatusChoices.CANCELED)
        )
        amount = F('quantity') * Greatest(
            Coalesce(F('retail_price_snapshot'), Value(0)) - F('discount_snapshot'), Value(0)
        )

        stats.update(
            OrderItem.objects.filter(order__customer=obj).aggregate(
                all_units=Sum('quantity'),
                closed_units=Sum('quantity', filter=closed_items),
                bought_units=Sum('quantity', filter=bought),
                all_amount=Sum(amount, output_field=BigIntegerField()),
                closed_amount=Sum(amount, filter=closed_items, output_field=BigIntegerField()),
                bought_amount=Sum(amount, filter=bought, output_field=BigIntegerField()),
            )
        )
        obj._admin_buyout_statistics = stats
        return stats

    def _buyout_percent(self, obj, metric: str, scope: str):
        stats = self._buyout_statistics(obj)
        denominator = stats.get(f'{scope}_{metric}')
        if not denominator:
            return '-'
        return f'{(stats.get(f"bought_{metric}") or 0) * 100 / denominator:.2f}%'

    @admin.display(description='По заказам: завершённые / (завершённые + отменённые)')
    def buyout_closed_orders(self, obj):
        return self._buyout_percent(obj, metric='orders', scope='closed')

    @admin.display(description='По штукам: выкупленные / заказанные в завершённых и отменённых заказах')
    def buyout_closed_units(self, obj):
        return self._buyout_percent(obj, metric='units', scope='closed')

    @admin.display(description='По сумме товаров: выкупленная / в завершённых и отменённых')
    def buyout_closed_amount(self, obj):
        return self._buyout_percent(obj, metric='amount', scope='closed')

    @admin.display(description='По заказам: завершённые / все оформленные')
    def buyout_all_orders(self, obj):
        return self._buyout_percent(obj, metric='orders', scope='all')

    @admin.display(description='По штукам: выкупленные / все заказанные')
    def buyout_all_units(self, obj):
        return self._buyout_percent(obj, metric='units', scope='all')

    @admin.display(description='По сумме товаров: выкупленная / вся заказанная')
    def buyout_all_amount(self, obj):
        return self._buyout_percent(obj, metric='amount', scope='all')

    @admin.action(description='Сменить пароль выбранным пользователям')
    def reset_passwords_for_selected_users(self, request, queryset):
        rows = []
        for user in queryset.order_by('id'):
            password = generate_password()
            user.set_password(password)
            user.save(update_fields=['password'])
            rows.append((str(user), password))

        self.message_user(
            request,
            format_html(
                'Пароли изменены:<br>{}',
                format_html_join('', '<div><strong>{}</strong>: <code>{}</code></div>', rows),
            ),
            level=messages.SUCCESS,
        )

    @action(
        description='Завершить все сессии',
        icon='logout',
        variant=ActionVariant.WARNING,
        permissions=['change'],
    )
    def terminate_all_sessions(self, request, object_id: int):
        user = User.objects.get(pk=object_id)
        count = self._terminate_user_sessions(user, request)
        self.message_user(request, f'Завершено сессий: {count}', level=messages.SUCCESS)
        return HttpResponseRedirect(reverse('admin:core_user_change', args=(object_id,)))

    @action(
        description='Уволить менеджера',
        icon='person_remove',
        variant=ActionVariant.DANGER,
        permissions=['dismiss_manager'],
        dialog={
            'title': 'Уволить менеджера?',
            'description': 'Доступ ко всем ПВЗ и в админку будет отключён. Аккаунт пользователя сохранится.',
            'form_submit_text': 'Уволить',
        },
    )
    def dismiss_manager(self, request, form, object_id):
        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])

        with transaction.atomic():
            if not self.has_dismiss_manager_permission(request, object_id):
                raise PermissionDenied
            user = self.get_object(request, object_id)
            user.pickup_memberships.update(
                status=PickupPointMembershipStatusChoices.SUSPENDED,
                is_active=False,
                updated_at=timezone.now(),
            )
            user.is_staff = False
            user.save(update_fields=['is_staff'])
            self.log_change(request, user, 'Менеджер уволен: отключён доступ ко всем ПВЗ и в админку')

        self.message_user(request, 'Менеджер уволен. Аккаунт пользователя сохранён.', level=messages.SUCCESS)
        return HttpResponse(headers={'HX-Redirect': reverse('admin:core_user_change', args=(object_id,))})

    def has_dismiss_manager_permission(self, request, object_id):
        if not request.user.is_superuser:
            return False
        user = self.get_object(request, object_id)
        return bool(
            user
            and not user.is_superuser
            and not user.owned_pickup_points.exists()
            and (
                user.is_staff
                or user.pickup_memberships.exclude(status=PickupPointMembershipStatusChoices.SUSPENDED).exists()
            )
        )

    @staticmethod
    def _terminate_user_sessions(user, request=None) -> int:
        session_keys = list(UserSession.objects.filter(user=user).values_list('session_key', flat=True))
        if session_keys:
            Session.objects.filter(session_key__in=session_keys).delete()
            UserSession.objects.filter(user=user).delete()

        if request and request.user.pk == user.pk:
            request.session.flush()

        return len(session_keys)

    @display(description='Пользователь', header=True)
    def user_header(self, obj):
        """Двухстрочная ячейка с аватаром (или инициалами), ФИО и email/телефоном."""

        full_name = obj.get_full_name() or obj.username
        subtitle = obj.username
        if obj.avatar_url:
            return full_name, subtitle, None, {'path': obj.avatar_url, 'squared': False, 'borderless': False}
        return full_name, subtitle, self._user_initials(obj)

    @staticmethod
    def _user_initials(obj) -> str:
        initials = f'{(obj.last_name or "")[:1]}{(obj.first_name or "")[:1]}'.strip().upper()
        return initials or (obj.username or '?')[:2].upper()

    def get_hijack_success_url(self, request, obj):
        return resolve_url('admin:index') if request.user.is_staff else resolve_url('/')

    def has_delete_permission(self, request, obj=...):
        return False


@admin.register(CartItem)
class CartItemAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'user',
        'guest_key',
        'product_display',
        'stock_item',
        'warehouse_display',
        'quantity',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('user', AutocompleteSelectMultipleFilter),
        'guest_key',
        ('stock_item__product', AutocompleteSelectMultipleFilter),
        'created_at',
        'updated_at',
    )
    list_select_related = (
        'user',
        'stock_item',
        'stock_item__product',
        'stock_item__product__brand',
        'stock_item__warehouse',
    )
    autocomplete_fields = ('user', 'stock_item')
    search_fields = (
        '=id',
        'guest_key',
        'user__username',
        'user__phone',
        'user__email',
        'stock_item__product__name',
        'stock_item__product__sku',
        'stock_item__product__oem',
        'stock_item__product__oem_codes__element_icontains',
    )
    readonly_fields = ('id', 'created_at', 'updated_at')
    date_hierarchy = 'created_at'

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Товар', ordering='stock_item__product__name')
    def product_display(self, obj):
        return obj.stock_item.product if obj and obj.stock_item_id else None

    @admin.display(description='Склад', ordering='stock_item__warehouse__name')
    def warehouse_display(self, obj):
        return obj.stock_item.warehouse if obj and obj.stock_item_id else None


@admin.register(FavoriteItem)
class FavoriteItemAdmin(BaseModelAdmin):
    list_display = ('id', 'user', 'guest_key', 'product', 'created_at', 'updated_at')
    list_display_links = ('id',)
    list_filter = (
        ('user', AutocompleteSelectMultipleFilter),
        'guest_key',
        ('product', AutocompleteSelectMultipleFilter),
        'created_at',
        'updated_at',
    )
    list_select_related = ('user', 'product', 'product__brand')
    autocomplete_fields = ('user', 'product')
    search_fields = (
        '=id',
        'guest_key',
        'user__username',
        'user__phone',
        'user__email',
        'product__name',
        'product__sku',
        'product__oem',
        'product__oem_codes__element_icontains',
    )
    readonly_fields = ('id', 'created_at', 'updated_at')
    date_hierarchy = 'created_at'

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)


@admin.register(FavoriteSeller)
class FavoriteSellerAdmin(BaseModelAdmin):
    list_display = ('id', 'user', 'guest_key', 'seller', 'created_at', 'updated_at')
    list_display_links = ('id',)
    list_filter = (
        ('user', AutocompleteSelectMultipleFilter),
        'guest_key',
        ('seller', AutocompleteSelectMultipleFilter),
        'created_at',
        'updated_at',
    )
    list_select_related = ('user', 'seller')
    autocomplete_fields = ('user', 'seller')
    search_fields = ('=id', 'guest_key', 'user__username', 'user__phone', 'user__email', 'seller__name')
    readonly_fields = ('id', 'created_at', 'updated_at')
    date_hierarchy = 'created_at'


@admin.register(Mailbox)
class MailboxAdmin(BaseModelAdmin):
    list_display = ('id', 'name', 'uri', 'from_email', 'active', 'has_mail_import', 'last_polling')
    list_display_links = ('id', 'name')
    list_filter = ('active',)
    search_fields = (
        '=id',
        'name',
        'uri',
        'from_email',
    )
    readonly_fields = ('last_polling',)
    actions = (get_new_mail,)
    ordering = ('name',)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(_has_mail_import=models.Exists(MailImportRoute.objects.filter(mailbox_id=models.OuterRef('pk'))))
        )

    @admin.display(boolean=True, description='Почтовый импорт', ordering='_has_mail_import')
    def has_mail_import(self, mailbox):
        return mailbox._has_mail_import

    fieldsets = (
        (
            None,
            {
                'fields': ('name', 'uri', 'from_email', 'active'),
            },
        ),
        (
            'Служебная информация',
            {
                'fields': ('last_polling',),
            },
        ),
    )


class MessageAttachmentInline(ReadOnlyTabularInlineModelAdmin):
    model = MessageAttachment
    extra = 0
    show_change_link = True

    fields = ('id', 'document')

    verbose_name = 'Вложение'
    verbose_name_plural = 'Вложения'


@admin.register(Message)
class MessageAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'subject_display', 'mailbox', 'processed', 'read', 'outgoing', 'attachment_count')
    list_display_links = ('id', 'subject_display')
    list_filter = (
        ('mailbox', AutocompleteSelectMultipleFilter),
        'outgoing',
        'processed',
        'read',
    )
    search_fields = ('=id', 'subject', 'from_header', 'to_header', 'message_id')
    ordering = ('-processed', '-id')
    date_hierarchy = 'processed'
    list_select_related = ('mailbox', 'in_reply_to')
    autocomplete_fields = list_select_related
    readonly_fields = ('processed', 'body')
    actions = (resend_message_received_signal,)
    inlines = (MessageAttachmentInline,)

    fieldsets = (
        (
            'Письмо',
            {
                'fields': (
                    'mailbox',
                    'subject',
                    'message_id',
                    'from_header',
                    'to_header',
                    'in_reply_to',
                    'processed',
                    'read',
                    'outgoing',
                )
            },
        ),
        ('Содержимое', {'fields': ('encoded', 'body')}),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                attachment_count_value=Count('attachments', distinct=True),
            )
        )

    @display(description='Кол-во вложений', ordering='attachment_count_value')
    def attachment_count(self, message: Message) -> int:
        return message.attachment_count_value

    @display(description='Тема письма', ordering='subject')
    def subject_display(self, message: Message) -> str:
        return convert_header_to_unicode(message.subject or '')


@admin.register(MessageAttachment)
class MessageAttachmentAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'message', 'document')
    list_display_links = ('id', 'message')
    list_filter = (
        ('message__mailbox', AutocompleteSelectMultipleFilter),
        ('message', AutocompleteSelectMultipleFilter),
    )
    search_fields = ('=id', '=message__id', 'message__subject', 'document')
    list_select_related = ('message', 'message__mailbox')

    fieldsets = ((None, {'fields': ('message', 'document')}),)


@admin.register(MailImportRoute)
class MailImportRouteAdmin(BaseModelAdmin):
    form = MailImportRouteAdminForm
    list_display = ('id', 'name', 'mailbox', 'processor', 'is_active', 'latest_only', 'retention_days')
    list_display_links = ('id', 'name')
    list_filter = ('is_active', 'processor', 'latest_only', 'mailbox')
    search_fields = ('=id', 'name', 'mailbox__name', 'processor')
    autocomplete_fields = ('mailbox',)
    fieldsets = (
        (None, {'fields': ('name', 'mailbox', 'processor', 'is_active')}),
        ('Фильтрация письма', {'fields': ('allowed_senders', 'subject_pattern', 'attachment_pattern')}),
        (
            'Запуск',
            {'fields': ('supplier_warehouse', 'config', 'latest_only', 'max_attachment_size_mb', 'retention_days')},
        ),
    )

    def get_urls(self):
        return [
            path(
                'warehouse-choices/',
                self.admin_site.admin_view(self.warehouse_choices),
                name='core_mailimportroute_warehouse_choices',
            ),
            *super().get_urls(),
        ]

    def warehouse_choices(self, request):
        if not (self.has_add_permission(request) or self.has_change_permission(request)):
            raise PermissionDenied
        processor = get_mail_import_processors().get(request.GET.get('processor'))
        if not processor or not processor.warehouse_model:
            return JsonResponse({'choices': [], 'refresh_url': ''})
        choices = [{'id': key, 'text': label} for key, label in processor.warehouse_choices()]
        refresh_url = (
            reverse('admin:etl_etl_run', args=(processor.warehouse_refresh_etl,))
            if request.user.is_superuser and processor.warehouse_refresh_etl
            else ''
        )
        return JsonResponse({'choices': choices, 'refresh_url': refresh_url})


@admin.register(MailImportRun)
class MailImportRunAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'route', 'message', 'status', 'etl', 'created_at')
    list_display_links = ('id', 'route')
    list_filter = ('status', 'route', 'route__processor')
    search_fields = ('=id', '=message__id', '=etl__id', 'route__name', 'checksum', 'error')
    list_select_related = ('route', 'message', 'etl')
    autocomplete_fields = ('route', 'message', 'attachment', 'etl')
    readonly_fields = (
        'route',
        'message',
        'attachment',
        'etl',
        'status',
        'private_storage_name',
        'checksum',
        'error',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (None, {'fields': ('route', 'message', 'attachment', 'etl', 'status')}),
        ('Файл', {'fields': ('private_storage_name', 'checksum')}),
        ('Ошибка', {'fields': ('error',)}),
        ('Служебная информация', {'fields': ('created_at', 'updated_at')}),
    )


class StaffNewsImageInline(TabularInline):
    model = StaffNewsImage
    fields = ('image', 'sort_order')
    extra = 0
    verbose_name = 'Изображение'
    verbose_name_plural = 'Изображения'


@admin.register(StaffNews)
class StaffNewsAdmin(BaseModelAdmin):
    """Новости для сотрудников: доступ только суперюзерам.

    Кастомные вьюхи unread/mark-read доступны любому staff (через admin_view) —
    они обслуживают плашку в админке.
    """

    list_display = (
        'id',
        'title',
        'status',
        'send_to_all',
        'push_sent_count',
        'push_skipped_count',
        'read_count',
        'sent_at',
        'created_by',
        'created_at',
    )
    list_display_links = ('title',)
    list_filter = ('status', 'send_to_all')
    search_fields = ('title', 'body')
    date_hierarchy = 'created_at'
    autocomplete_fields = ('recipients',)
    inlines = (StaffNewsImageInline,)
    actions_detail = ('publish_news',)
    formfield_overrides = {models.TextField: {'widget': WysiwygWidget}}
    readonly_fields = ('status', 'sent_at', 'created_by', 'push_sent_count', 'push_skipped_count', 'coverage')

    fieldsets = (
        (None, {'fields': ('title', 'body', 'url')}),
        ('Получатели', {'fields': ('send_to_all', 'recipients', 'coverage')}),
        (
            'Публикация',
            {'fields': ('status', 'sent_at', 'created_by', ('push_sent_count', 'push_skipped_count'))},
        ),
    )

    # ── Доступ: управление только суперюзерам ──

    def has_module_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_add_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    LOCKED_AFTER_SEND_FIELDS = ('send_to_all', 'recipients')

    def has_change_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # После публикации контент можно исправлять без повторной отправки push,
        # но состав получателей уже опубликованной новости не меняем.
        if obj is not None and obj.status != StaffNewsStatusChoices.DRAFT:
            fields = tuple(dict.fromkeys((*fields, *self.LOCKED_AFTER_SEND_FIELDS)))
        return fields

    def has_delete_permission(self, request, obj=None):
        if not (request.user.is_active and request.user.is_superuser):
            return False
        return obj is None or obj.status == StaffNewsStatusChoices.DRAFT

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(read_total=Count('reads', distinct=True))

    def save_model(self, request, obj, form, change):
        if not change and not obj.created_by_id:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    @display(description='Прочитали')
    def read_count(self, obj: StaffNews):
        return getattr(obj, 'read_total', 0)

    @display(description='Охват')
    def coverage(self, obj: StaffNews):
        """Сколько адресатов увидит новость и у скольких есть push-подписка"""

        if not obj or not obj.pk:
            return 'Сохраните черновик, чтобы увидеть охват'

        recipients = obj.get_recipients_queryset()
        total = recipients.count()
        with_push = recipients.filter(webpush_subscriptions__is_active=True).distinct().count()
        return f'адресатов: {total}, с push-подпиской: {with_push}'

    # ── Публикация ──

    @action(description='Опубликовать', icon='campaign', variant=ActionVariant.PRIMARY)
    def publish_news(self, request, object_id: str):
        from core.tasks import send_staff_news_task

        news = self.get_object(request, object_id)
        if news is None or news.status != StaffNewsStatusChoices.DRAFT:
            self.message_user(request, 'Публиковать можно только черновик.', level=messages.ERROR)
            return HttpResponseRedirect(reverse('admin:core_staffnews_change', args=(object_id,)))

        send_staff_news_task.delay(news.pk)
        self.message_user(
            request,
            'Новость поставлена в очередь на публикацию: push уйдёт подписанным, остальные увидят плашку.',
            level=messages.SUCCESS,
        )
        return HttpResponseRedirect(reverse('admin:core_staffnews_change', args=(object_id,)))

    def has_publish_news_permission(self, request, object_id: str) -> bool:
        if not request.user.is_superuser:
            return False
        news = self.get_object(request, object_id)
        return bool(news and news.status == StaffNewsStatusChoices.DRAFT)

    # ── Плашка в админке: unread + отметка «Прочитано» (доступно любому staff) ──

    def get_urls(self):
        custom_urls = [
            path('unread/', self.admin_site.admin_view(self.unread_view), name='core_staffnews_unread'),
            path(
                '<int:news_id>/mark-read/',
                self.admin_site.admin_view(self.mark_read_view),
                name='core_staffnews_mark_read',
            ),
        ]
        return custom_urls + super().get_urls()

    def unread_view(self, request):
        """Непрочитанные новости текущего сотрудника для плашки.

        Не показываем новости, опубликованные до регистрации пользователя.
        """
        user = request.user
        news_queryset = (
            StaffNews.objects.filter(
                status=StaffNewsStatusChoices.SENT,
                is_active=True,
                sent_at__gte=user.date_joined,
            )
            .filter(Q(send_to_all=True) | Q(recipients=user))
            .exclude(reads__user=user)
            .prefetch_related('images')
            .order_by('-sent_at')
            .distinct()[:3]
        )

        items = []
        for news in news_queryset:
            images = []
            for image_row in news.images.all():
                try:
                    images.append(image_row.image.url)
                except ValueError:
                    continue
            items.append(
                {
                    'id': news.pk,
                    'title': news.title,
                    'body': news.body,
                    'url': news.url,
                    'images': images,
                }
            )

        return JsonResponse({'items': items})

    def mark_read_view(self, request, news_id: int):
        """Кнопка «Прочитано» на плашке"""

        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])

        news = StaffNews.objects.filter(pk=news_id, status=StaffNewsStatusChoices.SENT).first()
        if news is None:
            return JsonResponse({'detail': 'Новость не найдена'}, status=404)

        StaffNewsRead.objects.get_or_create(news=news, user=request.user)
        return JsonResponse({'detail': 'ok'})
