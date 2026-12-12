from unittest.mock import patch

from django.test import RequestFactory
from django.contrib import admin
from django.core.exceptions import ValidationError

from order.models import Order, DeliveryTypeChoices
from seller.models import Seller, SellerTypeChoices
from catalog.models import ProductStock
from order.services import OrderLine, place_order
from payment.models import OrderPayment, PaymentProviderChoices
from seller.schemas import SellerSchema
from seller.services import annotate_seller_storefront_stats
from payment.services import (
    create_local_payment,
    create_payment_for_order,
    charge_cod_with_saved_card,
    create_partial_payment_for_order,
)
from tests.order.test_app import OrderTestBase


class IndividualSellerTests(OrderTestBase):
    def setUp(self):
        self.owner = self.create_user(1)
        self.customer = self.create_user(2)
        self.city = self.create_city()

    def individual(self, index=1):
        return Seller(
            owner=self.owner,
            name=f'Разборка {index}',
            slug=f'individual-{index}',
            phone=self.owner.phone,
            inn='500100732259',
            type=SellerTypeChoices.INDIVIDUAL,
        )

    def test_admin_accepts_individual_and_normalizes_default_tax_fields(self):
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        request = RequestFactory().post('/admin/')
        request.user = self.owner
        form = admin.site._registry[Seller].get_form(request)(
            data={
                'owner': self.owner.pk,
                'name': 'Разборка',
                'slug': 'individual',
                'phone': str(self.owner.phone),
                'inn': '500100732259',
                'type': SellerTypeChoices.INDIVIDUAL,
                'taxation_system': 'osno',
                'vat': 22,
                'cdek_packaging_price': 0,
                'cdek_terminal_delivery_price': 0,
                'dellin_packaging_price': 0,
                'dellin_terminal_delivery_price': 0,
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        seller = form.save()
        self.assertIsNone(seller.ogrn)
        self.assertIsNone(seller.taxation_system)
        self.assertIsNone(seller.vat)
        self.assertFalse(seller.yookassa_available)

    def test_multiple_individuals_can_have_no_ogrn(self):
        for index in (1, 2):
            seller = self.individual(index)
            seller.full_clean()
            seller.save()
        self.assertEqual(Seller.objects.filter(ogrn__isnull=True).count(), 2)

    def test_inn_is_required_valid_and_twelve_digits(self):
        for inn in ('', '7707083893', '500100732258'):
            with self.subTest(inn=inn):
                seller = self.individual()
                seller.inn = inn
                with self.assertRaises(ValidationError) as error:
                    seller.full_clean()
                self.assertIn('inn', error.exception.message_dict)

    def test_company_requisites_remain_required(self):
        seller = self.individual()
        seller.type = SellerTypeChoices.LEGAL_ENTITY
        with self.assertRaises(ValidationError) as error:
            seller.full_clean()
        self.assertTrue({'inn', 'ogrn', 'kpp', 'legal_address'} <= set(error.exception.message_dict))

    def test_api_serializes_missing_requisites_and_disables_yookassa(self):
        seller = self.individual()
        seller.full_clean()
        seller.save()
        loaded = annotate_seller_storefront_stats(Seller.objects.all()).get(pk=seller.pk)
        result = SellerSchema.from_orm(loaded)
        self.assertIsNone(result.ogrn)
        self.assertIsNone(result.taxation_system)
        self.assertEqual(result.taxation_system_display, 'Не применяется')
        self.assertFalse(result.yookassa_available)

    def test_individual_warehouse_and_order_do_not_require_organization_or_online_payment(self):
        seller, warehouse, store = self.create_seller_stack(self.owner, self.city, 1)
        seller.type = SellerTypeChoices.INDIVIDUAL
        seller.save(update_fields=['type'])
        warehouse.full_clean()
        product = self.create_product(seller)
        stock = ProductStock.objects.create(
            product=product, warehouse=warehouse, qty=1, price=1000, wholesale_price=800
        )
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            lines=[OrderLine(stock_item_id=stock.pk, quantity=1)],
            store=store,
            requires_online_payment=True,
        )
        self.assertFalse(order.requires_online_payment)
        self.assertIsNone(order.reservation_expires_at)

    @patch('payment.services.get_payment_provider')
    @patch('payment.providers.YooKassaProvider')
    def test_all_yookassa_charge_paths_are_blocked(self, card_provider, provider):
        seller = self.individual()
        seller.full_clean()
        seller.save()
        order = Order.objects.create(
            customer=self.customer,
            seller=seller,
            city=self.city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        for operation in (
            lambda: create_payment_for_order(order=order),
            lambda: create_partial_payment_for_order(order=order, amount=100),
            lambda: create_local_payment(order=order, amount=100),
            lambda: charge_cod_with_saved_card(OrderPayment(order=order), None, []),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValidationError):
                operation()
        provider.return_value.create_payment.assert_not_called()
        provider.return_value.fetch_payment.assert_not_called()
        card_provider.assert_not_called()
        self.assertFalse(OrderPayment.objects.exists())
        manual = create_local_payment(order=order, amount=100, provider=PaymentProviderChoices.MANUAL)
        self.assertEqual(manual.amount, 100)
