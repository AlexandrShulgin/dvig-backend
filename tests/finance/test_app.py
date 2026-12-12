from django.conf import settings
from django.test import TestCase
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point

from geo.models import City, Region, Country, District
from order.models import Order, DeliveryTypeChoices
from seller.models import Seller
from finance.models import (
    CashFlow,
    FinanceAccount,
    FinanceOperation,
    SupplierLedgerEntry,
    CashFlowDirectionChoices,
    FinanceAccountTypeChoices,
    SupplierLedgerKindChoices,
    FinanceOperationTypeChoices,
)
from payment.models import OrderPayment, PaymentProviderChoices
from finance.services import (
    pay_supplier,
    get_supplier_balance,
    record_supplier_purchase,
    record_order_payment_income,
)
from payment.services import mark_payment_paid
from suppliers.common.models import SupplierOrder, SupplierOrderItem


User = get_user_model()


class FinanceServiceTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='finance-user',
            email='finance-user@example.com',
            phone='+79990005001',
        )
        country, _ = Country.objects.get_or_create(name='Россия', iso_code='RU')
        district, _ = District.objects.get_or_create(name='Уральский')
        region, _ = Region.objects.get_or_create(
            country=country, district=district, name='Свердловская область', iso_code='RU-SVE'
        )
        self.city = City.objects.create(
            region=region, name='Екатеринбург', location=Point(x=60.6057, y=56.8389, srid=settings.SRID)
        )
        self.seller = Seller.objects.create(
            owner=self.user,
            name='Finance Seller',
            slug='finance-seller',
            inn='7707083911',
            ogrn='1027700142911',
        )
        self.order = Order.objects.create(
            customer=self.user,
            seller=self.seller,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )


class OrderPaymentIncomeTests(FinanceServiceTestBase):
    def test_income_recorded_to_provider_account(self):
        """Приход по оплате ЮKassa зачисляется на счёт эквайринга."""

        account = FinanceAccount.objects.create(name='ЮKassa', type=FinanceAccountTypeChoices.ACQUIRING)
        payment = OrderPayment.objects.create(
            order=self.order,
            provider=PaymentProviderChoices.YOOKASSA,
            amount=5000,
            paid_amount=5000,
        )

        operation = record_order_payment_income(payment)

        self.assertIsNotNone(operation)
        self.assertEqual(operation.type, FinanceOperationTypeChoices.ORDER_INCOME)
        self.assertEqual(operation.amount, 5000)
        self.assertEqual(operation.order_id, self.order.pk)
        self.assertEqual(operation.payment_id, payment.pk)

        cash_flow = CashFlow.objects.get(operation=operation)
        self.assertEqual(cash_flow.direction, CashFlowDirectionChoices.INCOME)
        self.assertEqual(cash_flow.account_to_id, account.pk)

    def test_income_is_idempotent(self):
        """Повторный вызов не создаёт вторую операцию."""

        FinanceAccount.objects.create(name='ЮKassa', type=FinanceAccountTypeChoices.ACQUIRING)
        payment = OrderPayment.objects.create(
            order=self.order,
            provider=PaymentProviderChoices.YOOKASSA,
            amount=5000,
            paid_amount=5000,
        )

        first = record_order_payment_income(payment)
        second = record_order_payment_income(payment)

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(FinanceOperation.objects.filter(payment=payment).count(), 1)

    def test_income_skipped_without_account(self):
        """Без подходящего счёта операция не создаётся и оплата не ломается."""

        payment = OrderPayment.objects.create(
            order=self.order,
            provider=PaymentProviderChoices.YOOKASSA,
            amount=5000,
            paid_amount=5000,
        )

        operation = record_order_payment_income(payment)

        self.assertIsNone(operation)
        self.assertFalse(FinanceOperation.objects.exists())

    def test_mark_payment_paid_records_income(self):
        """mark_payment_paid создаёт финансовую проводку прихода."""

        FinanceAccount.objects.create(name='ЮKassa', type=FinanceAccountTypeChoices.ACQUIRING)
        payment = OrderPayment.objects.create(
            order=self.order,
            provider=PaymentProviderChoices.YOOKASSA,
            amount=3000,
        )

        mark_payment_paid(payment)

        operation = FinanceOperation.objects.get(payment=payment)
        self.assertEqual(operation.type, FinanceOperationTypeChoices.ORDER_INCOME)
        self.assertEqual(operation.amount, 3000)


class PickupChargeFinanceTests(FinanceServiceTestBase):
    def create_charge(self, amount: int = 200):
        from decimal import Decimal

        from pickup.models import (
            PickupPoint,
            PickupServiceCharge,
            PickupPointSellerContract,
            PickupContractStatusChoices,
            PickupFeeCalculationChoices,
        )

        pickup_point = PickupPoint.objects.create(
            owner=self.user,
            city=self.city,
            name='Финансовый ПВЗ',
            slug='finance-pvz',
            address='Адрес ПВЗ',
            location=Point(x=60.6, y=56.8, srid=settings.SRID),
        )
        contract = PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=self.seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_calculation=PickupFeeCalculationChoices.FIXED,
            issue_fee_value=Decimal(amount),
        )
        return PickupServiceCharge.objects.create(
            order=self.order,
            contract=contract,
            pickup_point=pickup_point,
            seller=self.seller,
            calculation=contract.issue_fee_calculation,
            fee_value_snapshot=contract.issue_fee_value,
            basis_amount_snapshot=1000,
            amount=amount,
        )

    def test_pickup_charge_creates_obligation(self):
        """Начисление ПВЗ создаёт финансовое обязательство."""

        from finance.services import record_pickup_service_charge

        charge = self.create_charge(amount=200)

        operation = record_pickup_service_charge(charge)

        self.assertIsNotNone(operation)
        self.assertEqual(operation.type, FinanceOperationTypeChoices.PICKUP_REWARD)
        self.assertEqual(operation.amount, 200)
        self.assertEqual(operation.pickup_charge_id, charge.pk)
        self.assertEqual(operation.order_id, self.order.pk)

    def test_pickup_charge_operation_syncs_amount(self):
        """Пересчёт начисления синхронизирует сумму существующей операции."""

        from finance.services import record_pickup_service_charge

        charge = self.create_charge(amount=200)
        first = record_pickup_service_charge(charge)

        charge.amount = 350
        charge.save(update_fields=['amount'])
        second = record_pickup_service_charge(charge)

        self.assertEqual(first.pk, second.pk)
        second.refresh_from_db()
        self.assertEqual(second.amount, 350)
        self.assertEqual(FinanceOperation.objects.filter(pickup_charge=charge).count(), 1)

    def test_canceled_charge_skipped(self):
        """Отменённое начисление не создаёт операцию."""

        from pickup.models import PickupServiceChargeStatusChoices
        from finance.services import record_pickup_service_charge

        charge = self.create_charge(amount=200)
        charge.status = PickupServiceChargeStatusChoices.CANCELED
        charge.save(update_fields=['status'])

        operation = record_pickup_service_charge(charge)

        self.assertIsNone(operation)


class FinanceReportTests(FinanceServiceTestBase):
    def test_finance_report_builds_workbook(self):
        """Финансовый отчёт собирает все листы и считает сводку по ДДС."""

        from datetime import timedelta

        from django.utils import timezone

        from report.reports import FinanceOperationsReport

        account = FinanceAccount.objects.create(name='ЮKassa', type=FinanceAccountTypeChoices.ACQUIRING)
        payment = OrderPayment.objects.create(
            order=self.order,
            provider=PaymentProviderChoices.YOOKASSA,
            amount=5000,
            paid_amount=5000,
        )
        record_order_payment_income(payment)
        self.assertTrue(CashFlow.objects.filter(account_to=account).exists())

        today = timezone.localdate()
        report = FinanceOperationsReport(requested_by=self.user)
        workbook = report.build_workbook(
            requested_by=self.user,
            start_date=today - timedelta(days=1),
            end_date=today + timedelta(days=1),
        )

        self.assertEqual(
            workbook.sheetnames,
            ['Сводка', 'Операции', 'ДДС', 'Счета', 'По статьям', 'Взаиморасчёты'],
        )
        # Приход в сводке (строка 9, колонка B) равен сумме платежа
        self.assertEqual(workbook['Сводка'].cell(row=9, column=2).value, 5000)
        # Журнал операций содержит строку с заголовком + одну операцию
        self.assertEqual(workbook['Операции'].max_row, 2)


class SupplierLedgerTests(FinanceServiceTestBase):
    def create_supplier_order(self, *, purchase_price: int | None = 600, quantity: int = 2) -> SupplierOrder:
        supplier_order = SupplierOrder.objects.create(supplier_code='japancar', order=self.order)
        SupplierOrderItem.objects.create(
            supplier_order=supplier_order,
            article='FIN-1',
            brand_name='Brand',
            quantity=quantity,
            purchase_price=purchase_price,
        )
        return supplier_order

    def test_supplier_purchase_creates_obligation(self):
        """Оформленная закупка создаёт обязательство перед поставщиком."""

        supplier_order = self.create_supplier_order(purchase_price=600, quantity=2)

        operation = record_supplier_purchase(supplier_order)

        self.assertIsNotNone(operation)
        self.assertEqual(operation.type, FinanceOperationTypeChoices.SUPPLIER_PURCHASE)
        self.assertEqual(operation.amount, 1200)

        entry = SupplierLedgerEntry.objects.get(operation=operation)
        self.assertEqual(entry.kind, SupplierLedgerKindChoices.ACCRUAL)
        self.assertEqual(entry.supplier_code, 'japancar')
        self.assertEqual(entry.supplier_order_id, supplier_order.pk)

    def test_supplier_purchase_is_idempotent(self):
        """Повторный вызов не создаёт вторую операцию по тому же заказу."""

        supplier_order = self.create_supplier_order()

        first = record_supplier_purchase(supplier_order)
        second = record_supplier_purchase(supplier_order)

        self.assertEqual(first.pk, second.pk)

    def test_supplier_purchase_skipped_without_prices(self):
        """Закупка без закупочных цен не создаёт операцию."""

        supplier_order = self.create_supplier_order(purchase_price=None)

        operation = record_supplier_purchase(supplier_order)

        self.assertIsNone(operation)

    def test_supplier_balance_and_payout(self):
        """Баланс поставщика: начислено минус оплачено."""

        supplier_order = self.create_supplier_order(purchase_price=600, quantity=2)
        record_supplier_purchase(supplier_order)

        balance = get_supplier_balance('japancar')
        self.assertEqual(balance, {'accrued': 1200, 'paid': 0, 'balance': 1200})

        bank = FinanceAccount.objects.create(name='Банк', type=FinanceAccountTypeChoices.BANK)
        pay_supplier(amount=700, supplier_code='japancar', account_from=bank, supplier_order=supplier_order)

        balance = get_supplier_balance('japancar')
        self.assertEqual(balance, {'accrued': 1200, 'paid': 700, 'balance': 500})

        cash_flow = CashFlow.objects.get(operation__type=FinanceOperationTypeChoices.SUPPLIER_PAYOUT)
        self.assertEqual(cash_flow.direction, CashFlowDirectionChoices.OUTCOME)
        self.assertEqual(cash_flow.account_from_id, bank.pk)
