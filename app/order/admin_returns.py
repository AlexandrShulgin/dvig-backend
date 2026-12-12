from django.urls import path, reverse
from django.contrib import messages
from django.shortcuts import redirect
from django.core.exceptions import ValidationError, PermissionDenied
from django.template.response import TemplateResponse

from payment.models import PaymentRefund
from fulfillment.returns import process_customer_return

from .return_forms import CustomerReturnForm

from unfold.decorators import action


class OrderReturnAdminMixin:
    def get_urls(self):
        return [
            path(
                '<int:order_id>/customer-return/',
                self.admin_site.admin_view(self.customer_return_view),
                name='order_order_customer_return',
            ),
            *super().get_urls(),
        ]

    @action(description='Оформить возврат', icon='assignment_return', permissions=['customer_return'])
    def open_customer_return(self, request, object_id):
        if not request.user.is_superuser:
            raise PermissionDenied
        return redirect(reverse('admin:order_order_customer_return', args=(object_id,)))

    def has_customer_return_permission(self, request, _object_id):
        return request.user.is_superuser

    def customer_return_view(self, request, order_id):
        """Показывает общую форму товаров и фиксирует возврат только после серверной проверки"""
        if not request.user.is_superuser:
            raise PermissionDenied
        order = self.get_object(request, order_id)
        if order is None:
            from django.http import Http404

            raise Http404
        order_url = reverse('admin:order_order_change', args=(order.pk,))
        initial = {
            'units': request.GET.getlist('unit'),
            'payment': request.GET.get('payment'),
            'money_action': request.GET.get('money_action', 'none'),
        }
        form = CustomerReturnForm(request.POST if request.method == 'POST' else None, order=order, initial=initial)
        if request.method == 'POST' and form.is_valid():
            data = form.cleaned_data.copy()
            data['unit_ids'] = [unit.pk for unit in data.pop('units')]
            data['request_key'] = str(data['request_key'])
            try:
                refund = process_customer_return(order=order, user=request.user, **data)
            except ValidationError as exc:
                form.add_error(None, '; '.join(exc.messages))
            else:
                text = 'Возврат товаров оформлен.'
                if refund:
                    text += (
                        f' Возврат {refund.amount} руб. зафиксирован.'
                        if refund.status == 'succeeded'
                        else f' Запрос на возврат {refund.amount} руб. сохранён; ожидается подтверждение ЮKassa.'
                    )
                self.message_user(request, text, level=messages.SUCCESS)
                return redirect(order_url)
        return TemplateResponse(
            request,
            'admin/order/customer_return.html',
            {
                **self.admin_site.each_context(request),
                'opts': self.model._meta,
                'title': f'Возврат по заказу #{order.number}',
                'order': order,
                'order_url': order_url,
                'form': form,
                'refunds': PaymentRefund.objects.filter(payment__order=order)
                .select_related('recorded_by')
                .order_by('-pk'),
            },
        )
