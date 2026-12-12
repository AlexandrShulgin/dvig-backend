from datetime import timedelta

from django.db import transaction, IntegrityError
from django.conf import settings
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib import admin
from django.contrib.auth.models import Permission

from core.models import User
from order.models import Order, OrderStatusChoices, DeliveryTypeChoices
from seller.models import Seller, SellerReview
from seller.admin_inlines import SellerReviewInline, UserSellerReviewInline
from tests.order.test_app import OrderTestBase


class SellerReviewAdminTests(OrderTestBase):
    def setUp(self):
        self.staff = self.create_user(1)
        self.staff.is_staff = self.staff.is_superuser = True
        self.staff.save()
        self.customer = self.create_user(2)
        city = self.create_city()
        self.seller, _, self.store = self.create_seller_stack(self.staff, city, 1)
        self.other_seller, _, other_store = self.create_seller_stack(self.staff, city, 2)
        self.reviews = []
        for customer, seller, store in (
            (self.customer, self.seller, self.store),
            (self.staff, self.seller, self.store),
            (self.customer, self.other_seller, other_store),
        ):
            order = Order.objects.create(
                customer=customer,
                seller=seller,
                city=city,
                store=store,
                delivery_method=DeliveryTypeChoices.PICKUP_POINT,
                status=OrderStatusChoices.COMPLETED,
            )
            self.reviews.append(SellerReview.objects.create(order=order, rating=5, text=f'Отзыв {len(self.reviews)}'))
        self.client.force_login(self.staff)

    @override_settings(
        STORAGES={
            **settings.STORAGES,
            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
        },
    )
    def test_review_form_has_stars_and_editable_historical_dates(self):
        review = self.reviews[0]
        url = reverse('admin:seller_sellerreview_change', args=[review.pk])
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'review-star-rating')
        self.assertContains(response, 'type="radio"', count=5)
        form_class = type(response.context['adminform'].form)
        data = {
            'images-TOTAL_FORMS': '0',
            'images-INITIAL_FORMS': '0',
            'order': review.order_id,
            'rating': 3,
            'text': 'Импортирован',
            'source': 'drom',
            'created_at_0': '2020-01-02',
            'created_at_1': '12:00:00',
            'updated_at_0': '2020-01-03',
            'updated_at_1': '13:00:00',
        }
        response = self.client.post(url, data, secure=True)
        self.assertEqual(response.status_code, 302)
        review.refresh_from_db()
        self.assertEqual(review.source, 'drom')
        self.assertFalse(review.is_active)
        self.assertEqual(timezone.localtime(review.created_at).strftime('%Y-%m-%d %H:%M'), '2020-01-02 12:00')
        self.assertEqual(timezone.localtime(review.updated_at).strftime('%Y-%m-%d %H:%M'), '2020-01-03 13:00')
        data['created_at_0'] = '2021-01-02'
        response = self.client.post(url, data, secure=True)
        self.assertEqual(response.status_code, 302)
        review.refresh_from_db()
        self.assertEqual(review.updated_at, review.created_at)
        self.assertEqual(timezone.localtime(review.created_at).strftime('%Y-%m-%d %H:%M'), '2021-01-02 12:00')
        data['source'] = 'unknown'
        self.assertFalse(form_class(data=data, instance=review).is_valid())
        data.update(source='', rating=6)
        self.assertFalse(form_class(data=data, instance=review).is_valid())

    def test_external_review_requires_finished_order(self):
        from django.core.exceptions import ValidationError

        review = self.reviews[0]
        review.source = 'drom'
        review.order.status = OrderStatusChoices.CONFIRMED
        review.order.save(update_fields=['status'])
        with self.assertRaises(ValidationError):
            review.full_clean()

    def test_admin_order_autocomplete_and_form_only_allow_active_finished_orders(self):
        from django.core.exceptions import ValidationError

        order = self.reviews[0].order
        expected = {review.order_id for review in self.reviews}
        disallowed = []
        for status in OrderStatusChoices.values:
            candidate = Order.objects.create(
                customer=self.customer,
                seller=self.seller,
                city=order.city,
                delivery_method=DeliveryTypeChoices.PICKUP_POINT,
                status=status,
            )
            if status in (OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED):
                expected.add(candidate.pk)
            else:
                disallowed.append(candidate)
        hidden = Order.objects.create(
            customer=self.customer,
            seller=self.seller,
            city=order.city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            status=OrderStatusChoices.COMPLETED,
            is_active=False,
        )
        disallowed.append(hidden)
        response = self.client.get(
            reverse('admin:autocomplete'),
            {'app_label': 'seller', 'model_name': 'sellerreview', 'field_name': 'order'},
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual({int(result['id']) for result in response.json()['results']}, expected)
        request = RequestFactory().get('/admin/')
        request.user = self.staff
        form = admin.site._registry[SellerReview].get_form(request)()
        self.assertEqual(set(form.fields['order'].queryset.values_list('pk', flat=True)), expected)
        for candidate in disallowed:
            with self.subTest(status=candidate.status, is_active=candidate.is_active):
                with self.assertRaises(ValidationError):
                    form.fields['order'].clean(candidate.pk)
                with self.assertRaises(ValidationError):
                    SellerReview(order=candidate, rating=5).full_clean()

    def test_review_dates_are_normalized_on_create_and_partial_save(self):
        review = self.reviews[0]
        review.delete()
        future = timezone.now() + timedelta(days=10)
        review = SellerReview.objects.create(order=review.order, rating=5, created_at=future)
        review.refresh_from_db()
        self.assertEqual(review.updated_at, future)
        review.created_at += timedelta(days=1)
        review.save(update_fields=['created_at'])
        review.refresh_from_db()
        self.assertEqual(review.updated_at, review.created_at)
        later = review.created_at + timedelta(days=5)
        review.updated_at = later
        review.save(update_fields=['updated_at'])
        review.refresh_from_db()
        self.assertEqual(review.updated_at, later)
        review.created_at -= timedelta(days=1)
        review.save(update_fields=['created_at'])
        review.refresh_from_db()
        self.assertEqual(review.updated_at, later)

    def test_full_clean_normalizes_dates_before_checking_constraint(self):
        review = self.reviews[0]
        review.created_at = review.updated_at + timedelta(days=1)
        review.full_clean()
        self.assertEqual(review.updated_at, review.created_at)

    def test_database_rejects_invalid_review_dates_written_without_save(self):
        review = self.reviews[0]
        with self.assertRaises(IntegrityError), transaction.atomic():
            SellerReview.objects.filter(pk=review.pk).update(updated_at=review.created_at - timedelta(seconds=1))

    def test_filters_by_customer_seller_and_their_combination(self):
        cases = (
            ({'order__customer__id__in': self.customer.pk}, [0, 2]),
            ({'order__seller__id__in': self.seller.pk}, [0, 1]),
            ({'order__customer__id__in': self.customer.pk, 'order__seller__id__in': self.seller.pk}, [0]),
            ({'order__seller__id__in': f'{self.seller.pk},{self.other_seller.pk}'}, [0, 1, 2]),
        )
        for filters, indices in cases:
            with self.subTest(filters=filters):
                response = self.client.get(reverse('admin:seller_sellerreview_changelist'), filters, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertCountEqual(response.context['cl'].queryset, [self.reviews[i] for i in indices])

    def test_change_pages_render_scoped_readonly_review_tabs(self):
        cases = (
            (User, self.customer, UserSellerReviewInline, [0, 2]),
            (Seller, self.seller, SellerReviewInline, [0, 1]),
        )
        for model, parent, inline_class, indices in cases:
            with self.subTest(model=model):
                response = self.client.get(
                    reverse(f'admin:{model._meta.app_label}_{model._meta.model_name}_change', args=[parent.pk]),
                    secure=True,
                )
                self.assertEqual(response.status_code, 200)
                inline = next(i for i in response.context['inline_admin_formsets'] if isinstance(i.opts, inline_class))
                self.assertTrue(inline.opts.tab)
                self.assertCountEqual(inline.formset.queryset, [self.reviews[i] for i in indices])
                self.assertFalse(inline.has_add_permission)
                self.assertFalse(inline.has_change_permission)
                self.assertFalse(inline.has_delete_permission)
                self.assertContains(response, 'Отзывы')
                self.assertContains(response, reverse('admin:seller_sellerreview_change', args=[self.reviews[0].pk]))

    def test_reviews_require_their_own_view_permission(self):
        self.customer.is_staff = True
        self.customer.save()
        self.customer.user_permissions.add(
            *Permission.objects.filter(content_type__app_label='seller', codename='view_seller'),
            *Permission.objects.filter(content_type__app_label='core', codename='view_user'),
        )
        request = RequestFactory().get('/admin/')
        request.user = self.customer
        for model, obj in ((Seller, self.seller), (User, self.customer)):
            self.assertFalse(
                any(
                    isinstance(i, SellerReviewInline)
                    for i in admin.site._registry[model].get_inline_instances(request, obj)
                )
            )
        self.customer.user_permissions.add(
            Permission.objects.get(content_type__app_label='seller', codename='view_sellerreview')
        )
        request.user = User.objects.get(pk=self.customer.pk)
        for model, obj in ((Seller, self.seller), (User, self.customer)):
            self.assertTrue(
                any(
                    isinstance(i, SellerReviewInline)
                    for i in admin.site._registry[model].get_inline_instances(request, obj)
                )
            )

    def test_inline_order_labels_are_eager_loaded(self):
        inline = SellerReviewInline(Seller, admin.site)
        reviews = list(inline.get_form_queryset(self.seller))
        with self.assertNumQueries(0):
            for review in reviews:
                self.assertIn('Заказ №', str(review.order))

    def test_add_pages_have_no_reviews(self):
        for url in ('admin:core_user_add', 'admin:seller_seller_add'):
            with self.subTest(url=url):
                response = self.client.get(reverse(url), secure=True)
                self.assertEqual(response.status_code, 200)
                for inline in response.context['inline_admin_formsets']:
                    if isinstance(inline.opts, SellerReviewInline):
                        self.assertEqual(inline.formset.total_form_count(), 0)

    def test_readonly_inline_ignores_forged_review_edits(self):
        request = RequestFactory().post('/admin/')
        request.user = self.staff
        inline = SellerReviewInline(Seller, admin.site)
        formset_class = inline.get_formset(request, self.seller)
        prefix = formset_class.get_default_prefix()
        formset = formset_class(
            instance=self.seller,
            data={
                f'{prefix}-TOTAL_FORMS': '1',
                f'{prefix}-INITIAL_FORMS': '1',
                f'{prefix}-0-id': str(self.reviews[0].pk),
                f'{prefix}-0-rating': '1',
                f'{prefix}-0-text': 'Подмена',
                f'{prefix}-0-DELETE': 'on',
            },
            prefix=prefix,
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        self.assertEqual(formset.save(), [])
        self.reviews[0].refresh_from_db()
        self.assertEqual(self.reviews[0].rating, 5)
        self.assertEqual(self.reviews[0].text, 'Отзыв 0')
