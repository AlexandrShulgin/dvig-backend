from io import BytesIO

from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile

from PIL import Image

from order.models import Order, OrderStatusChoices, DeliveryTypeChoices
from seller.models import Seller, SellerImage, SellerReview, SellerReviewImage
from seller.schemas import SellerSchema, SellerReviewSchema
from seller.controllers import SellerController
from seller.admin_inlines import SellerImageInline, SellerReviewImageInline
from tests.order.test_app import OrderTestBase


def photo():
    buffer = BytesIO()
    Image.new('RGB', (12, 12)).save(buffer, 'PNG')
    return SimpleUploadedFile('photo.png', buffer.getvalue(), content_type='image/png')


@override_settings(
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    },
)
class SellerMediaTests(OrderTestBase):
    def setUp(self):
        self.buyer = self.create_user(1)
        self.owner = self.create_user(2)
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        city = self.create_city()
        self.seller, _, store = self.create_seller_stack(self.owner, city, 1)
        self.order = Order.objects.create(
            customer=self.buyer,
            seller=self.seller,
            city=city,
            store=store,
            status=OrderStatusChoices.COMPLETED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        self.review = SellerReview.objects.create(order=self.order, rating=5)
        self.path = f'/api/seller/sellers/{self.seller.pk}/reviews/{self.review.pk}'
        self.client.force_login(self.buyer)

    def test_rating_is_float_and_average_has_one_decimal(self):
        path = f'/api/seller/sellers/{self.seller.pk}'
        self.assertRegex(self.client.get(path, secure=True).content, rb'"rating":\s*5\.0[,}]')
        self.seller.rating = 4.666666
        self.assertEqual(SellerSchema.from_orm(self.seller).rating, 4.7)
        self.seller.rating = None
        self.assertIsNone(SellerSchema.from_orm(self.seller).rating)
        result = SellerReviewSchema.from_orm(SellerController._reviews_queryset().get(pk=self.review.pk))
        self.assertIsInstance(result.rating, float)
        self.assertEqual(result.rating, 5.0)

    def test_seller_gallery_limit_order_visibility_and_prefetch(self):
        for index in range(5):
            SellerImage.objects.create(
                seller=self.seller,
                image=f'seller/{index}.webp',
                sort_order=4 - index,
                is_active=index != 4,
            )
        with self.assertRaises(ValidationError):
            SellerImage.objects.create(seller=self.seller, image=photo())
        existing = self.seller.images.first()
        existing.sort_order = 15
        existing.save()
        seller = SellerController._detail_queryset().get(pk=self.seller.pk)
        with self.assertNumQueries(0):
            urls = SellerSchema.from_orm(seller).images
        self.assertEqual(len(urls), 4)
        self.assertTrue(urls[0].endswith('/seller/3.webp'))
        response = self.client.get(f'/api/seller/sellers/{seller.pk}', secure=True)
        self.assertEqual(response.json()['images'], urls)

    def test_review_photo_limit_conversion_delete_and_refill(self):
        ids = []
        for _ in range(5):
            response = self.client.post(f'{self.path}/images', {'file': photo()}, secure=True)
            self.assertEqual(response.status_code, 201, response.content)
            images = response.json()['images']
            self.assertTrue(images[-1]['url'].endswith('.webp'))
            ids.append(images[-1]['id'])
        before = self.review.updated_at
        response = self.client.post(f'{self.path}/images', {'file': photo()}, secure=True)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.review.images.count(), 5)
        self.assertEqual(self.client.delete(f'{self.path}/images/{ids[0]}', secure=True).status_code, 200)
        self.assertEqual(self.client.post(f'{self.path}/images', {'file': photo()}, secure=True).status_code, 201)
        self.review.refresh_from_db()
        self.assertGreater(self.review.updated_at, before)

    def test_review_uploads_require_author_and_finished_order(self):
        self.client.logout()
        self.assertEqual(self.client.post(f'{self.path}/images', {'file': photo()}, secure=True).status_code, 401)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(f'{self.path}/images', {'file': photo()}, secure=True).status_code, 404)
        self.client.force_login(self.buyer)
        self.order.status = OrderStatusChoices.NEW
        self.order.save(update_fields=['status'])
        self.assertEqual(self.client.post(f'{self.path}/images', {'file': photo()}, secure=True).status_code, 404)

    def test_wrong_review_image_cannot_be_deleted(self):
        other_order = Order.objects.create(
            customer=self.buyer,
            seller=self.seller,
            city=self.order.city,
            status=OrderStatusChoices.COMPLETED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        other = SellerReview.objects.create(order=other_order, rating=4)
        image = SellerReviewImage.objects.create(review=other, image='other.webp')
        self.assertEqual(self.client.delete(f'{self.path}/images/{image.pk}', secure=True).status_code, 404)
        self.assertTrue(other.images.filter(pk=image.pk).exists())

    def test_invalid_images_leave_review_unchanged(self):
        response = self.client.post(
            f'{self.path}/images',
            {'file': SimpleUploadedFile('x.png', b'not an image')},
            secure=True,
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(self.review.images.count(), 0)

    def test_admin_shows_media_and_limits_forged_inline_count(self):
        image = SellerReviewImage.objects.create(review=self.review, image='review.webp')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('admin:seller_sellerreview_change', args=[self.review.pk]), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<video ')
        self.assertContains(response, image.image.url)
        request = RequestFactory().post('/admin/')
        request.user = self.owner
        for inline_type, parent, instance, limit in (
            (SellerImageInline, Seller, self.seller, 5),
            (SellerReviewImageInline, SellerReview, self.review, 5),
        ):
            inline = inline_type(parent, admin.site)
            formset_class = inline.get_formset(request, instance)
            prefix = formset_class.get_default_prefix()
            formset = formset_class(
                instance=instance,
                prefix=prefix,
                data={
                    f'{prefix}-TOTAL_FORMS': str(limit + 1),
                    f'{prefix}-INITIAL_FORMS': '0',
                    **{f'{prefix}-{index}-sort_order': str(index) for index in range(limit + 1)},
                },
                files={f'{prefix}-{index}-image': photo() for index in range(limit + 1)},
            )
            self.assertTrue(formset.validate_max)
            self.assertFalse(formset.is_valid())
            self.assertTrue(formset.non_form_errors())

    def test_admin_can_replace_photo_at_capacity(self):
        images = [SellerReviewImage.objects.create(review=self.review, image=f'{index}.webp') for index in range(5)]
        request = RequestFactory().post('/admin/')
        request.user = self.owner
        formset_class = SellerReviewImageInline(SellerReview, admin.site).get_formset(request, self.review)
        data = {'images-TOTAL_FORMS': '6', 'images-INITIAL_FORMS': '5', 'images-0-DELETE': 'on'}
        for index, image in enumerate(images):
            data[f'images-{index}-id'] = str(image.pk)
            data[f'images-{index}-sort_order'] = str(index)
            data[f'images-{index}-is_active'] = 'on'
        data['images-5-sort_order'] = '5'
        formset = formset_class(instance=self.review, prefix='images', data=data, files={'images-5-image': photo()})
        self.assertTrue(formset.is_valid(), (formset.errors, formset.non_form_errors()))
        formset.save()
        self.assertEqual(self.review.images.count(), 5)
        self.assertFalse(self.review.images.filter(pk=images[0].pk).exists())

    def test_review_images_are_prefetched_and_hidden_media_excluded(self):
        SellerReviewImage.objects.create(review=self.review, image='visible.webp', sort_order=2)
        SellerReviewImage.objects.create(review=self.review, image='hidden.webp', is_active=False)
        review = SellerController._reviews_queryset().get(pk=self.review.pk)
        with self.assertNumQueries(0):
            result = SellerReviewSchema.from_orm(review)
        self.assertEqual(len(result.images), 1)
        self.assertTrue(result.images[0].url.endswith('visible.webp'))
