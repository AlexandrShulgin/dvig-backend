from types import SimpleNamespace
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, RequestFactory, SimpleTestCase, override_settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.contrib.gis.geos import Point
from django.contrib.auth.models import Permission

from geo.models import City, Region, Country, District
from order.models import Order, OrderStatusChoices, DeliveryTypeChoices
from payment.base import PaymentProviderError, ProviderPaymentState, ProviderPaymentMethod, ProviderPaymentResult
from payment.admin import SavedCardAdmin, OrderPaymentAdmin, OrderPaymentAdminForm
from seller.models import Seller
from payment.models import (
    CardBrand,
    SavedCard,
    OrderPayment,
    PaymentTypeChoices,
    PaymentStatusChoices,
    PaymentProviderChoices,
)
from payment.services import (
    mark_payment_paid,
    build_receipt_item,
    mark_payment_canceled,
    create_payment_for_order,
    charge_cod_with_saved_card,
    validate_payment_return_url,
    apply_provider_payment_state,
)
from payment.providers import YooKassaProvider


User = get_user_model()


class PaymentReferenceAdminTests(SimpleTestCase):
    def test_legacy_checkout_url_is_linked_and_editable_as_plain_text(self):
        url = 'https://yoomoney.ru/checkout?orderId=123&source=payment'
        payment = OrderPayment(external_reference=f'<div>{url.replace("&", "&amp;")}</div>')
        request = RequestFactory().get('/')
        request.user = User(is_superuser=True, is_staff=True)
        payment_admin = OrderPaymentAdmin(OrderPayment, admin.site)
        form = payment_admin.get_form(request)(instance=payment)

        self.assertEqual(form['external_reference'].value(), url)
        self.assertIn('<textarea', str(form['external_reference']))
        self.assertHTMLEqual(
            payment_admin.external_reference_display(payment),
            f'<a href="{url}" target="_blank" rel="noopener noreferrer">{url}</a>',
        )


class OrderPaymentTests(TestCase):
    def create_user(self, index: int):
        return User.objects.create_user(
            username=f'payment-user-{index}',
            email=f'payment-user-{index}@example.com',
            phone=f'+79990200{index:03d}',
            first_name='Иван',
            last_name='Иванов',
        )

    def create_city(self):
        country = Country.objects.create(name='Россия', iso_code='RU')
        district = District.objects.create(name='Уральский')
        region = Region.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        return City.objects.create(
            region=region,
            name='Екатеринбург',
            location=Point(x=60.6057, y=56.8389, srid=settings.SRID),
        )

    def create_order(self):
        customer = self.create_user(1)
        seller = Seller.objects.create(
            owner=customer,
            name='Test seller',
            slug='test-seller',
            inn='1234567890',
            ogrn='1234567890123',
        )
        return Order.objects.create(
            customer=customer,
            seller=seller,
            city=self.create_city(),
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )

    def create_order_with_total(self, amount: int = 1000):
        order = self.create_order()
        Order.objects.filter(pk=order.pk).update(subtotal_snapshot=amount, total_snapshot=amount)
        order.refresh_from_db()
        return order

    @override_settings(YOOKASSA_RETURN_URL_ALLOWED_HOSTS=['dvig.ru', 'dvig.su'])
    def test_payment_return_url_allows_only_project_hosts(self):
        for return_url in (
            'https://dvig.ru/account/orders',
            'https://dvig.su/account/orders?payment=1',
        ):
            with self.subTest(return_url=return_url):
                validate_payment_return_url(return_url)

        for return_url in (
            'http://dvig.su/account/orders',
            'https://evil.example/account/orders',
            'https://dvig.su.evil.example/account/orders',
            'https://user@dvig.su/account/orders',
            'https://dvig.su:444/account/orders',
        ):
            with self.subTest(return_url=return_url):
                with self.assertRaises(ValidationError):
                    validate_payment_return_url(return_url)

    @override_settings(YOOKASSA_WEBHOOK_ALLOWED_CIDRS=['185.71.76.0/27'])
    def test_yookassa_webhook_rejects_untrusted_ip_before_provider_call(self):
        with patch('payment.controllers.get_payment_provider') as get_provider:
            response = self.client.post(
                '/api/payments/yookassa/webhook',
                data='{"event":"payment.succeeded","object":{"id":"yk-1"}}',
                content_type='application/json',
                secure=True,
                REMOTE_ADDR='203.0.113.10',
            )

        self.assertEqual(response.status_code, 403)
        get_provider.assert_not_called()

    @override_settings(YOOKASSA_WEBHOOK_ALLOWED_CIDRS=['185.71.76.0/27'])
    def test_yookassa_webhook_accepts_yookassa_ip_and_rechecks_payment(self):
        provider = SimpleNamespace(
            is_configured=True,
            fetch_payment=lambda payment_id: ProviderPaymentState(
                provider_payment_id=payment_id,
                status='succeeded',
                paid=True,
                amount=1000,
            ),
        )
        with (
            patch('payment.controllers.get_payment_provider', return_value=provider),
            patch('payment.controllers.services.apply_provider_payment_state', return_value=object()) as apply_state,
        ):
            response = self.client.post(
                '/api/payments/yookassa/webhook',
                data='{"event":"payment.succeeded","object":{"id":"yk-1"}}',
                content_type='application/json',
                secure=True,
                REMOTE_ADDR='185.71.76.1',
            )

        self.assertEqual(response.status_code, 200)
        apply_state.assert_called_once()

    def test_payment_rejects_refund_above_paid_amount(self):
        """Проверяет запрет возврата больше оплаченной суммы"""

        payment = OrderPayment(
            order=self.create_order(),
            amount=1000,
            paid_amount=500,
            refunded_amount=700,
        )

        with self.assertRaises(ValidationError) as error:
            payment.full_clean()

        self.assertIn('refunded_amount', error.exception.error_dict)

    def test_mark_paid_manually_sets_responsible_user(self):
        """Проверяет ручное подтверждение оплаты ответственным пользователем"""

        verifier = self.create_user(2)
        payment = OrderPayment.objects.create(order=self.create_order(), amount=1000)

        payment.mark_paid_manually(verified_by=verifier)

        self.assertEqual(payment.status, PaymentStatusChoices.PAID)
        self.assertEqual(payment.paid_amount, 1000)
        self.assertEqual(payment.verified_by, verifier)
        self.assertIsNotNone(payment.verified_at)

    def test_admin_form_autofills_paid_fields_before_validation(self):
        order = self.create_order()
        form = OrderPaymentAdminForm(
            data={
                'order': order.pk,
                'payment_type': 'prepaid',
                'provider': 'manual',
                'status': 'paid',
                'amount': 1000,
                'paid_amount': 0,
                'refunded_amount': 0,
                'provider_payment_id': '',
                'external_reference': '',
                'comment': '',
                'is_active': 'on',
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        payment = form.save()

        self.assertEqual(payment.paid_amount, 1000)
        self.assertIsNotNone(payment.paid_at)

    def test_yookassa_receipt_customer_strips_phone_formatting(self):
        customer = SimpleNamespace(email='', phone='+7 (999) 020-00-01')

        result = YooKassaProvider._build_receipt_customer(customer)

        self.assertEqual(result, {'phone': '79990200001'})

    def test_receipt_item_keeps_decimal_amount_valid(self):
        unit = SimpleNamespace(product='Товар', retail_amount=Decimal('1000.00'))

        item = build_receipt_item(unit)

        self.assertEqual(item['amount']['value'], '1000.00')

    def test_yookassa_receipt_is_skipped_when_total_does_not_match_payment_amount(self):
        item = SimpleNamespace(product='Товар', quantity=1, retail_price_snapshot=1000)
        order = SimpleNamespace(customer=self.create_user(3), delivery_price_snapshot=0)
        payment = SimpleNamespace(pk=1, order=order, order_id=1, amount=900)

        class FakeOrderItemQueryset(list):
            def select_related(self, *_fields):
                return self

        with patch('order.models.OrderItem.objects.filter', return_value=FakeOrderItemQueryset([item])):
            receipt = YooKassaProvider._build_receipt(payment)

        self.assertIsNone(receipt)

    def test_yookassa_receipt_includes_order_services(self):
        item = SimpleNamespace(product='Товар', quantity=1, retail_price_snapshot=1000, discount_snapshot=100)
        order = SimpleNamespace(
            customer=self.create_user(3),
            service_fee_items=(
                {'name': 'Сборка', 'amount': 200},
                {'name': 'Доставка', 'amount': 300},
            ),
        )
        payment = SimpleNamespace(pk=1, order=order, order_id=1, amount=1400)

        class FakeOrderItemQueryset(list):
            def select_related(self, *_fields):
                return self

        with patch('order.models.OrderItem.objects.filter', return_value=FakeOrderItemQueryset([item])):
            receipt = YooKassaProvider._build_receipt(payment)

        self.assertEqual([item['description'] for item in receipt['items']], ['Товар', 'Сборка', 'Доставка'])
        self.assertEqual([item['payment_subject'] for item in receipt['items']], ['commodity', 'service', 'service'])
        self.assertEqual(receipt['items'][0]['amount']['value'], '900.00')

    def test_saved_card_admin_is_readonly_except_active_flag(self):
        admin_obj = SavedCardAdmin(SavedCard, admin.site)
        request = SimpleNamespace(user=self.create_user(4))
        request_with_delete = SimpleNamespace(user=self.create_user(5))
        request_with_delete.user.user_permissions.add(
            Permission.objects.get(content_type__app_label='payment', codename='delete_savedcard')
        )

        self.assertFalse(admin_obj.has_add_permission(request))
        self.assertFalse(admin_obj.has_delete_permission(request))
        self.assertTrue(admin_obj.has_delete_permission(request_with_delete))
        self.assertNotIn('is_active', admin_obj.readonly_fields)
        self.assertIn('payment_method_id', admin_obj.readonly_fields)
        self.assertIn('user', admin_obj.readonly_fields)
        self.assertIn('is_default', admin_obj.readonly_fields)

    def test_order_payment_admin_refreshes_yookassa_payment(self):
        order = self.create_order()
        payment = OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider=PaymentProviderChoices.YOOKASSA,
            provider_payment_id='yk-refresh',
            status=PaymentStatusChoices.PENDING,
        )

        class Provider:
            def fetch_payment(self, provider_payment_id):
                return ProviderPaymentState(provider_payment_id, 'succeeded', True, 1000)

        admin_obj = OrderPaymentAdmin(OrderPayment, admin.site)
        admin_obj.message_user = lambda *args, **kwargs: None
        request = SimpleNamespace(path='/admin/payment/orderpayment/1/change/', user=self.create_user(4))

        with patch('payment.admin.get_payment_provider', return_value=Provider()):
            admin_obj.refresh_yookassa_payment(request, payment)

        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatusChoices.PAID)

    def test_charge_saved_card_pending_keeps_payment_pending(self):
        order = self.create_order()
        payment = OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider=PaymentProviderChoices.YOOKASSA,
            payment_type=PaymentTypeChoices.COD,
            status=PaymentStatusChoices.PENDING,
        )
        card = SavedCard.objects.create(
            user=order.customer,
            provider=PaymentProviderChoices.YOOKASSA,
            payment_method_id='pm-pending',
            last4='4477',
            expires_month=7,
            expires_year=2030,
        )
        unit = SimpleNamespace(product='Товар', retail_amount=1000)

        with patch(
            'payment.providers.YooKassaProvider.charge_saved_card',
            return_value=ProviderPaymentResult(provider_payment_id='yk-pending', status='pending', paid=False),
        ):
            result = charge_cod_with_saved_card(payment, card, [unit])

        result.refresh_from_db()
        self.assertEqual(result.provider_payment_id, 'yk-pending')
        self.assertEqual(result.status, PaymentStatusChoices.PENDING)
        self.assertEqual(result.paid_amount, 0)

    def test_mark_payment_paid_keeps_order_new_and_exposes_payment_status(self):

        order = self.create_order()
        payment = OrderPayment.objects.create(order=order, amount=1000)

        with (
            patch('order.notifications.notify_customer_payment_received') as notify,
            self.captureOnCommitCallbacks(execute=True),
        ):
            mark_payment_paid(payment)

        payment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatusChoices.PAID)
        self.assertEqual(payment.paid_amount, 1000)
        self.assertIsNotNone(payment.paid_at)
        self.assertEqual(order.status, OrderStatusChoices.NEW)
        self.assertIsNone(order.confirmed_at)
        notify.assert_called_once_with(payment.pk)

        self.client.force_login(order.customer)
        detail = self.client.get(f'/api/orders/{order.pk}', secure=True)
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()['status'], 'new')
        self.assertEqual(detail.json()['payment']['status'], 'paid')
        orders = self.client.get('/api/orders', secure=True)
        self.assertEqual(orders.status_code, 200, orders.content)
        self.assertEqual(orders.json()['results'][0]['payment_status'], 'paid')

    def test_mark_payment_paid_is_idempotent(self):
        """Повторная отметка оплаты не меняет данные платежа."""

        order = self.create_order()
        payment = OrderPayment.objects.create(order=order, amount=1000)

        first = mark_payment_paid(payment, paid_amount=1000)
        first_paid_at = first.paid_at

        second = mark_payment_paid(payment, paid_amount=500)

        self.assertEqual(second.paid_amount, 1000)
        self.assertEqual(second.paid_at, first_paid_at)

    def test_create_payment_cancels_stale_pending_payment_when_amount_changed(self):
        """Pending-платёж с другой суммой не переиспользуется для нового платежа."""

        class Provider:
            def create_payment(self, payment, *, return_url=None, save_payment_method=False):
                return ProviderPaymentResult(
                    provider_payment_id=f'yk-new-{payment.pk}',
                    confirmation_url='https://pay.example.test/new',
                )

        order = self.create_order_with_total(1000)
        stale_payment = OrderPayment.objects.create(
            order=order,
            provider=PaymentProviderChoices.YOOKASSA,
            status=PaymentStatusChoices.PENDING,
            amount=900,
            provider_payment_id='yk-old',
        )

        with patch('payment.services.get_payment_provider', return_value=Provider()):
            payment, confirmation_url = create_payment_for_order(order=order, provider=PaymentProviderChoices.YOOKASSA)

        stale_payment.refresh_from_db()
        self.assertEqual(stale_payment.status, PaymentStatusChoices.CANCELED)
        self.assertNotEqual(payment.pk, stale_payment.pk)
        self.assertEqual(payment.amount, 1000)
        self.assertEqual(payment.status, PaymentStatusChoices.PENDING)
        self.assertEqual(payment.provider_payment_id, f'yk-new-{payment.pk}')
        self.assertEqual(confirmation_url, 'https://pay.example.test/new')

    def test_create_payment_rejects_in_flight_payment_without_provider_id(self):
        """Повторный create не вызывает провайдера для платежа, который уже создаётся."""

        class Provider:
            def create_payment(self, payment, *, return_url=None, save_payment_method=False):
                raise AssertionError('Provider should not be called while payment creation is in flight')

        order = self.create_order_with_total(1000)
        payment = OrderPayment.objects.create(
            order=order,
            provider=PaymentProviderChoices.YOOKASSA,
            status=PaymentStatusChoices.PENDING,
            amount=1000,
        )

        with patch('payment.services.get_payment_provider', return_value=Provider()):
            with self.assertRaises(ValidationError):
                create_payment_for_order(order=order, provider=PaymentProviderChoices.YOOKASSA)

        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatusChoices.PENDING)
        self.assertEqual(payment.provider_payment_id, '')

    def test_apply_provider_state_succeeded(self):
        """Верифицированное состояние «succeeded» отмечает платёж оплаченным."""

        order = self.create_order()
        payment = OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider_payment_id='yk-123',
            status=PaymentStatusChoices.PENDING,
        )
        state = ProviderPaymentState(provider_payment_id='yk-123', status='succeeded', paid=True, amount=1000)

        result = apply_provider_payment_state(state)

        self.assertEqual(result.pk, payment.pk)
        result.refresh_from_db()
        self.assertEqual(result.status, PaymentStatusChoices.PAID)

    def test_apply_provider_state_does_not_pay_locally_canceled_payment(self):
        """Успешный webhook по локально отменённому платежу не оплачивает заказ."""

        order = self.create_order()
        payment = OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider_payment_id='yk-canceled',
            status=PaymentStatusChoices.CANCELED,
        )
        state = ProviderPaymentState(provider_payment_id='yk-canceled', status='succeeded', paid=True, amount=1000)

        result = apply_provider_payment_state(state)

        self.assertEqual(result.pk, payment.pk)
        result.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(result.status, PaymentStatusChoices.PAID)
        self.assertEqual(result.refunds.get().status, 'review')
        self.assertEqual(order.status, OrderStatusChoices.NEW)

    def test_apply_provider_state_amount_mismatch_keeps_payment_unpaid(self):
        """Несовпадение суммы у провайдера не помечает платёж оплаченным."""

        order = self.create_order()
        OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider_payment_id='yk-456',
            status=PaymentStatusChoices.PENDING,
        )
        state = ProviderPaymentState(provider_payment_id='yk-456', status='succeeded', paid=True, amount=900)

        result = apply_provider_payment_state(state)

        result.refresh_from_db()
        self.assertEqual(result.status, PaymentStatusChoices.PENDING)

    def test_apply_provider_state_canceled(self):
        """Состояние «canceled» отменяет платёж, но не оплаченный."""

        order = self.create_order()
        payment = OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider_payment_id='yk-789',
            status=PaymentStatusChoices.PENDING,
        )
        state = ProviderPaymentState(provider_payment_id='yk-789', status='canceled', paid=False, amount=1000)

        apply_provider_payment_state(state)

        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatusChoices.CANCELED)

        # Оплаченный платёж отменой провайдера не затирается
        paid_payment = OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider_payment_id='yk-790',
            status=PaymentStatusChoices.PENDING,
        )
        mark_payment_paid(paid_payment)
        canceled_state = ProviderPaymentState(provider_payment_id='yk-790', status='canceled', paid=False, amount=1000)
        result = mark_payment_canceled(apply_provider_payment_state(canceled_state))
        self.assertEqual(result.status, PaymentStatusChoices.PAID)

    # ------------------------------------------------------------------
    # Автопривязка карты при успешной оплате
    # ------------------------------------------------------------------

    @staticmethod
    def _saved_method(*, method_id='pm-1', last4='4444', brand_code='mir', brand_name='Мир'):
        return ProviderPaymentMethod(
            id=method_id,
            saved=True,
            last4=last4,
            brand_code=brand_code,
            brand_name=brand_name,
            expiry_month=7,
            expiry_year=2030,
            first6='555555',
            title='Bank card *4444',
            card_product_code='MCP',
            card_product_name='MIR Privilege',
            issuer_country='RU',
            issuer_name='Sberbank',
        )

    def _paid_payment(self, order, provider_payment_id):
        return OrderPayment.objects.create(
            order=order,
            amount=1000,
            provider=PaymentProviderChoices.YOOKASSA,
            provider_payment_id=provider_payment_id,
            status=PaymentStatusChoices.PENDING,
        )

    def test_card_is_saved_and_set_default_on_successful_payment(self):
        """Согласованная карта привязывается к покупателю и становится основной."""

        order = self.create_order()
        self._paid_payment(order, 'yk-card-1')
        state = ProviderPaymentState(
            provider_payment_id='yk-card-1',
            status='succeeded',
            paid=True,
            amount=1000,
            payment_method=self._saved_method(),
        )

        apply_provider_payment_state(state)

        card = SavedCard.objects.get(user=order.customer)
        self.assertEqual(card.payment_method_id, 'pm-1')
        self.assertEqual(card.last4, '4444')
        self.assertEqual(card.brand.code, 'mir')
        self.assertEqual(card.brand.name, 'Мир')
        self.assertEqual(card.card_type, 'mir')  # property обратной совместимости
        self.assertEqual(card.expires_month, 7)
        self.assertEqual(card.expires_year, 2030)
        self.assertEqual(card.first6, '555555')
        self.assertEqual(card.title, 'Bank card *4444')
        self.assertEqual(card.product.code, 'MCP')
        self.assertEqual(card.product.name, 'MIR Privilege')
        self.assertEqual(card.issuer.name, 'Sberbank')
        self.assertEqual(card.issuer.country, 'RU')
        self.assertTrue(card.is_default)

    def test_card_save_is_idempotent(self):
        """Повторный webhook не плодит дубликаты карт."""

        order = self.create_order()
        self._paid_payment(order, 'yk-card-2')
        state = ProviderPaymentState(
            provider_payment_id='yk-card-2',
            status='succeeded',
            paid=True,
            amount=1000,
            payment_method=self._saved_method(method_id='pm-2'),
        )

        apply_provider_payment_state(state)
        apply_provider_payment_state(state)

        self.assertEqual(SavedCard.objects.filter(user=order.customer).count(), 1)

    def test_card_not_saved_without_consent(self):
        """Без сохранённого способа оплаты (нет согласия) карта не привязывается."""

        order = self.create_order()
        self._paid_payment(order, 'yk-card-3')
        state = ProviderPaymentState(
            provider_payment_id='yk-card-3',
            status='succeeded',
            paid=True,
            amount=1000,
            payment_method=ProviderPaymentMethod(id='pm-3', saved=False, last4='0000'),
        )

        apply_provider_payment_state(state)

        self.assertFalse(SavedCard.objects.filter(user=order.customer).exists())

    def test_create_payment_payload_includes_merchant_customer_id(self):
        """В payload ЮKassa передаётся ID покупателя нашей системы."""

        order = self.create_order_with_total(1000)
        payment = OrderPayment.objects.create(
            order=order,
            provider=PaymentProviderChoices.YOOKASSA,
            status=PaymentStatusChoices.PENDING,
            amount=1000,
        )
        captured: dict = {}
        fake_payment = SimpleNamespace(
            id='yk-mc-1',
            confirmation=SimpleNamespace(confirmation_url='https://pay.example.test/mc'),
        )

        def fake_create(payload, idempotency_key):
            captured['payload'] = payload
            return fake_payment

        with override_settings(
            YOOKASSA_SHOP_ID='shop', YOOKASSA_SECRET_KEY='secret', YOOKASSA_RETURN_URL='https://return.example.test'
        ):
            with patch('yookassa.Configuration.configure'), patch('yookassa.Payment.create', side_effect=fake_create):
                result = YooKassaProvider().create_payment(payment, save_payment_method=True)

        self.assertEqual(captured['payload']['merchant_customer_id'], str(order.customer_id))
        self.assertTrue(captured['payload']['save_payment_method'])
        self.assertEqual(result.provider_payment_id, 'yk-mc-1')

    def test_create_payment_logs_yookassa_response_in_single_error(self):
        order = self.create_order_with_total()
        payment = OrderPayment.objects.create(
            order=order,
            provider=PaymentProviderChoices.YOOKASSA,
            status=PaymentStatusChoices.PENDING,
            amount=1000,
        )

        class YooKassaError(RuntimeError):
            response = SimpleNamespace(text='{"code":"invalid_request","parameter":"receipt.items"}')

        error = YooKassaError('YooKassa request failed')

        with override_settings(YOOKASSA_SHOP_ID='shop', YOOKASSA_SECRET_KEY='secret'):
            with (
                patch('yookassa.Configuration.configure'),
                patch('yookassa.Payment.create', side_effect=error),
                self.assertLogs('payment.providers', level='ERROR') as logs,
                self.assertRaises(PaymentProviderError),
            ):
                YooKassaProvider().create_payment(payment)

        self.assertEqual(len(logs.output), 1)
        self.assertIn(f'OrderPayment {payment.pk} (order {order.number})', logs.output[0])
        self.assertIn('"code":"invalid_request"', logs.output[0])
        self.assertIn('"parameter":"receipt.items"', logs.output[0])

    @override_settings(YOOKASSA_SHOP_ID='shop', YOOKASSA_SECRET_KEY='secret')
    def test_saved_card_retry_reuses_payload_and_idempotency_key(self):
        payment = OrderPayment.objects.create(
            order=self.create_order_with_total(1000),
            provider=PaymentProviderChoices.YOOKASSA,
            payment_type=PaymentTypeChoices.COD,
            status=PaymentStatusChoices.CREATED,
            amount=1000,
        )
        saved_card = SimpleNamespace(payment_method_id='pm-for-retry')
        provider = YooKassaProvider()
        recovered = SimpleNamespace(id='yk-retry', status='pending', paid=False)
        with (
            patch('yookassa.Configuration.configure'),
            patch('yookassa.Payment.create', side_effect=[TimeoutError(), recovered]) as create,
            self.assertLogs('payment.providers', level='ERROR'),
        ):
            with self.assertRaises(PaymentProviderError):
                provider.charge_saved_card(payment, saved_card=saved_card, amount=1000)
            payment.refresh_from_db()
            self.assertEqual(payment.creation_payload['payment_method_id'], 'pm-for-retry')
            self.assertEqual(provider.create_payment(payment).provider_payment_id, 'yk-retry')
        first, retry = create.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(retry.args[1], f'dvig-cod-charge-{payment.pk}')

    def test_refund_idempotency_key_includes_already_refunded_amount(self):
        customer = self.create_user(7)
        payment = SimpleNamespace(
            pk=1,
            provider_payment_id='yk-payment',
            refunded_amount=1000,
            order=SimpleNamespace(customer=customer),
        )
        receipt_items = [
            {
                'description': 'Товар',
                'quantity': '1.000',
                'amount': {'value': '1000.00', 'currency': 'RUB'},
                'vat_code': 1,
                'payment_mode': 'full_payment',
                'payment_subject': 'commodity',
            }
        ]
        captured = {}

        def fake_create(_payload, idempotency_key):
            captured['idempotency_key'] = idempotency_key
            return SimpleNamespace(
                id='refund-1', status='succeeded', payment_id='yk-payment', amount=SimpleNamespace(value='1000')
            )

        with override_settings(YOOKASSA_SHOP_ID='shop', YOOKASSA_SECRET_KEY='secret'):
            with patch('yookassa.Configuration.configure'), patch('yookassa.Refund.create', side_effect=fake_create):
                YooKassaProvider().create_refund(payment, refund_amount=1000, receipt_items=receipt_items)

        self.assertEqual(captured['idempotency_key'], 'dvig-refund-1-1000-1000')

    def test_second_card_does_not_override_default(self):
        """Вторая карта не становится основной, если основная уже есть."""

        order = self.create_order()
        visa = CardBrand.objects.create(code='visa', name='Visa')
        existing = SavedCard.objects.create(
            user=order.customer,
            provider=PaymentProviderChoices.YOOKASSA,
            payment_method_id='pm-old',
            brand=visa,
            last4='1111',
            expires_month=1,
            expires_year=2031,
            is_default=True,
        )
        self._paid_payment(order, 'yk-card-4')
        state = ProviderPaymentState(
            provider_payment_id='yk-card-4',
            status='succeeded',
            paid=True,
            amount=1000,
            payment_method=self._saved_method(method_id='pm-new'),
        )

        apply_provider_payment_state(state)

        new_card = SavedCard.objects.get(user=order.customer, payment_method_id='pm-new')
        existing.refresh_from_db()
        self.assertFalse(new_card.is_default)
        self.assertTrue(existing.is_default)
