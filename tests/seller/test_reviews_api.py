import json

from datetime import timedelta

from django.utils import timezone

from order.models import Order, OrderItem, OrderStatusChoices, DeliveryTypeChoices
from seller.models import SellerReview
from catalog.models import Picture
from seller.schemas import SellerReviewSchema
from seller.controllers import SellerController
from tests.order.test_app import OrderTestBase


class SellerReviewAPITests(OrderTestBase):
    def setUp(self):
        self.buyer = self.create_user(1)
        self.stranger = self.create_user(2)
        city = self.create_city()
        self.seller, warehouse, store = self.create_seller_stack(self.stranger, city, 1)
        self.other_seller, _, _ = self.create_seller_stack(self.stranger, city, 2)
        self.order = Order.objects.create(
            customer=self.buyer,
            seller=self.seller,
            city=city,
            store=store,
            status=OrderStatusChoices.COMPLETED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            recipient_name='Секретное имя',
            recipient_phone='+79990000000',
            comment='Секретный комментарий',
        )
        self.products = [self.create_product(self.seller, index) for index in (1, 2)]
        for product in self.products:
            OrderItem.objects.create(
                order=self.order,
                seller=self.seller,
                warehouse=warehouse,
                product=product,
                quantity=2,
                retail_price_snapshot=1000,
                wholesale_price_snapshot=600,
            )
        self.review = SellerReview.objects.create(
            order=self.order,
            rating=5,
            text='Отлично',
            source='drom',
            created_at=timezone.now() - timedelta(days=100),
            updated_at=timezone.now() - timedelta(days=99),
        )
        self.path = f'/api/seller/sellers/{self.seller.pk}/reviews'
        self.edit_path = f'{self.path}/{self.review.pk}'

    def put_review(self, path=None, **data):
        return self.client.put(
            path or self.edit_path,
            json.dumps(data),
            content_type='application/json',
            secure=True,
        )

    def test_public_order_contains_all_products_and_only_public_fields(self):
        Picture.objects.create(product=self.products[0], image='catalog/review-public.png')
        Picture.objects.create(product=self.products[0], image='catalog/review-hidden.png', is_active=False)
        response = self.client.get(self.path, {'page': 1}, secure=True)
        self.assertEqual(response.status_code, 200)
        review = response.json()['items'][0]
        self.assertNotIn('source', review)
        self.assertNotIn('is_active', review)
        self.assertEqual(set(review['order']), {'id', 'status', 'created_at', 'items'})
        self.assertEqual([item['product']['id'] for item in review['order']['items']], [p.pk for p in self.products])
        for item in review['order']['items']:
            self.assertEqual(set(item), {'product', 'quantity'})
            self.assertEqual(item['quantity'], 2)
            self.assertEqual(set(item['product']), {'id', 'name', 'slug', 'sku', 'brand_name', 'images'})
        self.assertEqual(len(review['order']['items'][0]['product']['images']), 1)
        self.assertIn('review-public', review['order']['items'][0]['product']['images'][0])
        reviews = list(SellerController._reviews_queryset())
        with self.assertNumQueries(0):
            for obj in reviews:
                SellerReviewSchema.from_orm(obj)

    def test_only_author_can_edit_and_list_own_reviews(self):
        self.assertEqual(self.put_review(rating=3).status_code, 401)
        self.assertEqual(self.client.get(f'{self.path}/mine', secure=True).status_code, 401)
        self.client.force_login(self.stranger)
        self.assertEqual(self.put_review(rating=3).status_code, 404)
        self.assertEqual(self.client.get(f'{self.path}/mine', secure=True).json()['count'], 0)
        self.client.force_login(self.buyer)
        wrong_path = f'/api/seller/sellers/{self.other_seller.pk}/reviews/{self.review.pk}'
        self.assertEqual(self.put_review(wrong_path, rating=3).status_code, 404)
        self.assertEqual(self.put_review(f'{self.path}/999999', rating=3).status_code, 404)

    def test_editing_hidden_review_preserves_moderation_source_order_and_created_at(self):
        self.review.is_active = False
        self.review.save(update_fields=['is_active'])
        created_at, updated_at = self.review.created_at, self.review.updated_at
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(self.path, secure=True).json()['count'], 0)
        own = self.client.get(f'{self.path}/mine', secure=True).json()['items']
        self.assertFalse(own[0]['is_active'])
        self.assertNotIn('source', own[0])
        duplicate = self.client.post(
            self.path,
            json.dumps({'order_id': self.order.pk, 'rating': 5}),
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(duplicate.status_code, 409)
        response = self.put_review(
            rating=2,
            text=' Исправлено ',
            is_active=True,
            source='',
            order_id=999,
            created_at=timezone.now().isoformat(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_active'])
        self.review.refresh_from_db()
        self.assertEqual(self.review.rating, 2)
        self.assertEqual(self.review.text, 'Исправлено')
        self.assertFalse(self.review.is_active)
        self.assertEqual(self.review.source, 'drom')
        self.assertEqual(self.review.order_id, self.order.pk)
        self.assertEqual(self.review.created_at, created_at)
        self.assertGreater(self.review.updated_at, updated_at)
        self.assertEqual(self.client.get(self.path, secure=True).json()['count'], 0)
        detail = self.client.get(f'/api/seller/sellers/{self.seller.pk}', secure=True).json()
        self.assertEqual(detail['reviews_count'], 0)
        self.assertIsNone(detail['rating'])

    def test_edit_validation_and_public_rating_refresh(self):
        self.client.force_login(self.buyer)
        for data in (
            {'rating': 0},
            {'rating': 6},
            {'rating': None},
            {'text': 'text'},
            {'rating': 4, 'text': 'x' * 2049},
        ):
            with self.subTest(data=str(data)[:80]):
                self.assertEqual(self.put_review(**data).status_code, 422)
        self.assertEqual(self.put_review(rating=4, text='').status_code, 200)
        detail = self.client.get(f'/api/seller/sellers/{self.seller.pk}', secure=True).json()
        self.assertEqual(detail['rating'], 4)
        self.assertEqual(detail['reviews_count'], 1)
        self.assertTrue(self.client.get(f'{self.path}/mine', secure=True).json()['items'][0]['is_active'])

    def test_disabled_seller_is_unavailable(self):
        self.seller.is_active = False
        self.seller.save(update_fields=['is_active'])
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(self.path, secure=True).status_code, 404)
        self.assertEqual(self.client.get(f'{self.path}/mine', secure=True).status_code, 404)
        self.assertEqual(self.put_review(rating=3).status_code, 404)

    def test_create_review_only_for_active_completed_or_canceled_orders(self):
        self.client.force_login(self.buyer)
        for status in OrderStatusChoices.values:
            with self.subTest(status=status):
                order = Order.objects.create(
                    customer=self.buyer,
                    seller=self.seller,
                    city=self.order.city,
                    delivery_method=DeliveryTypeChoices.PICKUP_POINT,
                    status=status,
                )
                response = self.client.post(
                    self.path,
                    json.dumps({'order_id': order.pk, 'rating': 4}),
                    content_type='application/json',
                    secure=True,
                )
                expected = 201 if status in (OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED) else 404
                self.assertEqual(response.status_code, expected)
        self.order.is_active = False
        self.order.save(update_fields=['is_active'])
        self.review.delete()
        response = self.client.post(
            self.path,
            json.dumps({'order_id': self.order.pk, 'rating': 4}),
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 404)

    def test_edit_review_checks_order_status_and_preserves_future_creation_date(self):
        self.client.force_login(self.buyer)
        future = timezone.now() + timedelta(days=5)
        self.review.created_at = self.review.updated_at = future
        self.review.save(update_fields=['created_at', 'updated_at'])
        for status in OrderStatusChoices.values:
            with self.subTest(status=status):
                self.order.status = status
                self.order.save(update_fields=['status'])
                response = self.put_review(rating=4)
                expected = 200 if status in (OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED) else 404
                self.assertEqual(response.status_code, expected)
        self.review.refresh_from_db()
        self.assertEqual(self.review.updated_at, future)
        self.order.is_active = False
        self.order.save(update_fields=['is_active'])
        self.assertEqual(self.put_review(rating=4).status_code, 404)
