import uuid

from django import forms
from django.utils import timezone
from django.db.models import Q

from finance.models import FinanceAccount, FinanceAccountTypeChoices
from payment.models import OrderPayment, PaymentStatusChoices
from fulfillment.models import FulfillmentUnit
from fulfillment.returns import RETURN_GOODS_CHOICES, CUSTOMER_RETURN_STATUSES

from unfold.widgets import (
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminCheckboxSelectMultipleWidget,
)


class ReturnUnitChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        remaining = obj.retail_amount - obj.customer_refunded_amount
        return f'{obj.product} · единица #{obj.unit_number} · {obj.get_status_display()} · остаток {remaining} руб.'


class CustomerReturnForm(forms.Form):
    units = ReturnUnitChoiceField(
        label='Возвратные товары',
        queryset=FulfillmentUnit.objects.none(),
        widget=UnfoldAdminCheckboxSelectMultipleWidget,
    )
    state = forms.ChoiceField(
        label='Что с товаром',
        initial='keep',
        choices=RETURN_GOODS_CHOICES,
        widget=UnfoldAdminSelectWidget,
    )
    reason_type = forms.ChoiceField(label='Тип возврата', widget=UnfoldAdminSelectWidget)
    comment = forms.CharField(label='Причина и комментарий', max_length=255, widget=UnfoldAdminTextareaWidget)
    tracking_number = forms.CharField(
        label='Обратный трек-номер', max_length=128, required=False, widget=UnfoldAdminTextInputWidget
    )
    shipped_at = forms.DateTimeField(
        label='Дата и время обратной отправки',
        required=False,
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
    )
    money_action = forms.ChoiceField(
        label='Возврат денег',
        initial='none',
        choices=(
            ('none', 'Сейчас только оформить товары'),
            ('external', 'Деньги уже возвращены вне системы — зафиксировать'),
            ('yookassa', 'Отправить запрос на возврат через ЮKassa'),
        ),
        widget=UnfoldAdminSelectWidget,
    )
    payment = forms.ModelChoiceField(
        label='Исходный платёж', queryset=OrderPayment.objects.none(), required=False, widget=UnfoldAdminSelectWidget
    )
    amount = forms.IntegerField(
        label='Сумма возврата, руб.',
        widget=UnfoldAdminIntegerFieldWidget,
        min_value=1,
        required=False,
        help_text='Можно вернуть часть стоимости. Сумма распределяется между товарами пропорционально остатку.',
    )
    occurred_at = forms.DateTimeField(
        label='Когда фактически вернули деньги',
        required=False,
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
    )
    reference = forms.CharField(
        label='Номер операции / подтверждение возврата',
        max_length=255,
        required=False,
        widget=UnfoldAdminTextInputWidget,
    )
    account = forms.ModelChoiceField(
        label='Счёт фактического списания',
        queryset=FinanceAccount.objects.none(),
        required=False,
        widget=UnfoldAdminSelectWidget,
    )
    request_key = forms.UUIDField(initial=uuid.uuid4, widget=forms.HiddenInput)

    def __init__(self, *args, order, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['units'].queryset = (
            order.fulfillment_units.filter(status__in=CUSTOMER_RETURN_STATUSES)
            .select_related(
                'product',
                'product__brand',
                'order_item',
            )
            .order_by('order_item_id', 'unit_number')
        )
        self.fields['reason_type'].choices = [
            ('', 'Выберите тип'),
            *FulfillmentUnit._meta.get_field('return_reason_type').choices,
        ]
        self.fields['payment'].queryset = order.payments.filter(
            status__in=(
                PaymentStatusChoices.PAID,
                PaymentStatusChoices.PARTIALLY_REFUNDED,
            )
        )
        self.fields['account'].queryset = FinanceAccount.objects.filter(
            Q(seller=order.seller) | Q(seller__isnull=True),
            is_active=True,
            type__in=(
                FinanceAccountTypeChoices.BANK,
                FinanceAccountTypeChoices.CASH,
                FinanceAccountTypeChoices.ACQUIRING,
            ),
        )
        self.unit_balances = {
            str(unit.pk): unit.retail_amount - unit.customer_refunded_amount for unit in self.fields['units'].queryset
        }
        for name in ('shipped_at', 'occurred_at'):
            self.fields[name].widget.attrs['class'] = self.fields['comment'].widget.attrs.get('class', '')

    def clean(self):
        """Проверяет обязательные данные отправки и выбранного способа возврата денег"""
        data = super().clean()
        if data.get('state') == 'shipped':
            for name in ('tracking_number', 'shipped_at'):
                if not data.get(name):
                    self.add_error(name, 'Заполните для отправленного возврата')
        for name in ('shipped_at', 'occurred_at'):
            if data.get(name) and data[name] > timezone.now():
                self.add_error(name, 'Дата не может быть в будущем')
        action = data.get('money_action')
        if action in {'external', 'yookassa'}:
            required = ['payment', 'amount']
            if action == 'external':
                required.extend(['occurred_at', 'reference', 'account'])
            for name in required:
                if not data.get(name):
                    self.add_error(name, 'Заполните для возврата денег')
            payment = data.get('payment')
            if payment and (payment.provider == 'yookassa') != (action == 'yookassa'):
                self.add_error('payment', 'Способ возврата не соответствует провайдеру платежа')
        return data
