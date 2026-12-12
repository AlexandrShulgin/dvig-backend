from django.contrib import admin
from django.utils.html import format_html

from common.admin import ReadOnlyTabularInlineModelAdmin
from seller.models import SellerImage, SellerReview, SellerMembership, SellerReviewImage
from seller.widgets import rating_stars

from unfold.admin import TabularInline
from unfold.contrib.inlines.admin import NonrelatedInlineMixin


class SellerMembershipInline(TabularInline):
    model = SellerMembership
    extra = 0
    fields = ('user', 'role', 'status', 'is_active')
    autocomplete_fields = ('user',)
    show_change_link = True


class SellerImageInline(TabularInline):
    model = SellerImage
    extra = 0
    max_num = 5
    fields = ('image', 'preview', 'sort_order', 'is_active')
    readonly_fields = ('preview',)

    def get_formset(self, request, obj=None, **kwargs):
        return super().get_formset(request, obj, **{**kwargs, 'validate_max': True})

    @admin.display(description='Просмотр')
    def preview(self, obj):
        if obj.image:
            return format_html(
                '<a href="{0}" target="_blank"><img src="{0}" width="160" loading="lazy"></a>', obj.image.url
            )
        return '—'


class SellerReviewImageInline(SellerImageInline):
    model = SellerReviewImage
    max_num = 5


class SellerReviewInline(NonrelatedInlineMixin, ReadOnlyTabularInlineModelAdmin):
    model = SellerReview
    tab = True
    per_page = 25
    show_change_link = True
    verbose_name_plural = 'Отзывы'
    fields = ('order', 'show_rating', 'text', 'is_active', 'created_at')
    readonly_fields = fields
    parent_lookup = 'order__seller'

    @admin.display(description='Оценка')
    def show_rating(self, obj):
        return rating_stars(obj.rating)

    def get_form_queryset(self, obj):
        return (
            self.model.objects.filter(**{self.parent_lookup: obj.pk})
            .select_related('order__customer', 'order__seller', 'order__city')
            .order_by('-created_at', '-pk')
        )


class UserSellerReviewInline(SellerReviewInline):
    parent_lookup = 'order__customer'
