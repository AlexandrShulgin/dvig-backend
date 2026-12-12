"""Рабочее место выдачи/отгрузки заказа на ПВЗ.

Вынесено из OrderAdmin в отдельный mixin: кастомные admin-вью рабочего места
(`issue_view`), поэтапная оплата сеанса на ПВЗ (`pvz_*`), их URL-маршруты и
вспомогательные шаги выдачи. Submit-line экшены заказа (создание платежа,
выдача/отгрузка/отмена) и стандартные хуки остаются в OrderAdmin.
"""

import logging

from django.urls import reverse
from django.shortcuts import redirect

from order.models import Order, OrderStatusChoices, DeliveryTypeChoices, CARRIER_DELIVERY_METHODS


logger = logging.getLogger(__name__)


class OrderIssueAdminMixin:
    """Кастомные вью и хелперы рабочего места выдачи заказа на ПВЗ.

    Подмешивается в OrderAdmin перед BaseModelAdmin, поэтому super()-вызовы
    (`get_urls`, `change_view`) корректно доходят до ModelAdmin.
    """

    def _get_issue_blocked_reason(self, order) -> dict | None:
        """Возвращает причину недоступности выдачи/отгрузки или None если всё ок"""
        from payment.models import PaymentStatusChoices
        from fulfillment.services import issue_resolved_statuses

        payment = order.latest_payment
        if not payment:
            return {'title': 'Оплата не найдена', 'message': 'Заказ ещё не оплачен.'}
        if payment.status != PaymentStatusChoices.PAID:
            return {
                'title': 'Заказ не оплачен',
                'message': f'Статус: {dict(PaymentStatusChoices.choices).get(payment.status, payment.status)}.',
            }

        units = list(order.fulfillment_units.all())
        if not units:
            return {'title': 'Нет единиц выполнения', 'message': 'Добавьте позиции заказа.'}

        is_tc = order.delivery_method in CARRIER_DELIVERY_METHODS
        required_label = 'Передана в доставку' if is_tc else 'Выдана клиенту'

        not_ready = [
            (unit.unit_number, unit.get_status_display())
            for unit in units
            if unit.status not in issue_resolved_statuses(is_transport_company=is_tc)
        ]
        if not_ready:
            details = ', '.join(f'ед. {num} — {st}' for num, st in not_ready[:5])
            if len(not_ready) > 5:
                details += f' и ещё {len(not_ready) - 5}'
            return {
                'title': 'Не все единицы готовы',
                'message': f'Статусы: {details}. Переведите в «{required_label}» или «Ожидает возврата».',
            }

        return None

    def get_urls(self):
        from django.urls import path

        urls = super().get_urls()
        custom = [
            path(
                '<int:order_id>/issue/',
                self.admin_site.admin_view(self.issue_view),
                name='order_order_issue',
            ),
            path(
                '<int:order_id>/packing/',
                self.admin_site.admin_view(self.packing_view),
                name='order_order_packing',
            ),
            path(
                '<int:order_id>/issue/start_session/',
                self.admin_site.admin_view(self.pvz_start_session_view),
                name='order_order_pvz_start_session',
            ),
            path(
                '<int:order_id>/issue/charge_card/',
                self.admin_site.admin_view(self.pvz_charge_card_view),
                name='order_order_pvz_charge_card',
            ),
            path(
                '<int:order_id>/issue/sync_payment/',
                self.admin_site.admin_view(self.pvz_sync_payment_view),
                name='order_order_pvz_sync_payment',
            ),
            path(
                '<int:order_id>/issue/complete/',
                self.admin_site.admin_view(self.pvz_complete_view),
                name='order_order_pvz_complete',
            ),
            path(
                '<int:order_id>/issue/cancel_session/',
                self.admin_site.admin_view(self.pvz_cancel_session_view),
                name='order_order_pvz_cancel_session',
            ),
            path(
                '<int:order_id>/request-return/<int:unit_id>/',
                self.admin_site.admin_view(self.request_return_view),
                name='order_order_request_return',
            ),
        ]
        return custom + urls

    @staticmethod
    def _has_issue_view_permission(request, obj: Order) -> bool:
        if request.user.is_superuser:
            return True
        if not obj.network_pickup_point_id:
            return False

        from pickup.permissions import PickupPointPermission, has_pickup_point_permission

        return has_pickup_point_permission(request.user, obj.network_pickup_point, PickupPointPermission.ORDERS_ISSUE)

    # ── Сеанс выдачи на ПВЗ (поэтапная оплата) ───────────────────────────────

    def _issue_url(self, obj):
        return reverse('admin:order_order_issue', args=(obj.pk,))

    def _get_issue_obj(self, request, order_id):
        from django.http import Http404

        obj = self.get_object(request, order_id)
        if obj is None or not self._has_issue_view_permission(request, obj):
            raise Http404
        return obj

    def packing_view(self, request, order_id: int):
        """Показывает упаковку заказа и завершает сборку после валидации мест"""

        from django.contrib import messages as dj_messages
        from django.core.exceptions import ValidationError
        from django.template.response import TemplateResponse

        from order.forms import CargoPlaceFormSet
        from order.services import complete_order_packing

        obj = self._get_issue_obj(request, order_id)
        order_url = reverse('admin:order_order_change', args=(obj.pk,))
        if not self.has_mark_ready_to_ship_permission(request, obj):
            dj_messages.error(request, 'Упаковка недоступна для текущего состояния заказа.')
            return redirect(order_url)

        initial = [
            {
                'length_cm': place.length_cm,
                'width_cm': place.width_cm,
                'height_cm': place.height_cm,
                'weight_kg': place.weight_kg,
            }
            for place in obj.cargo_places.all()
        ] or [{}]
        formset = CargoPlaceFormSet(request.POST or None, initial=initial, prefix='places')
        if request.method == 'POST' and formset.is_valid():
            cargo_places = [
                {
                    'length_cm': form.cleaned_data['length_cm'],
                    'width_cm': form.cleaned_data['width_cm'],
                    'height_cm': form.cleaned_data['height_cm'],
                    'weight_kg': form.cleaned_data['weight_kg'],
                }
                for form in formset.forms
                if form.cleaned_data and not form.cleaned_data.get('DELETE')
            ]
            try:
                complete_order_packing(obj, cargo_places, user=request.user)
            except ValidationError as exc:
                dj_messages.error(request, '; '.join(exc.messages))
            else:
                dj_messages.success(request, f'Сохранено грузовых мест: {len(cargo_places)}. Заказ ожидает отправки.')
                return redirect(order_url)

        context = {
            **self.admin_site.each_context(request),
            'title': f'Упаковка заказа #{obj.number}',
            'order': obj,
            'order_url': order_url,
            'formset': formset,
        }
        return TemplateResponse(request, 'admin/order/packing.html', context)

    def request_return_view(self, request, order_id: int, unit_id: int):
        """Создает запрос возврата по конкретной выданной единице заказа."""
        from django.http import Http404
        from django.contrib import messages as dj_messages
        from django.core.exceptions import ValidationError, PermissionDenied
        from django.template.response import TemplateResponse

        from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        if not request.user.is_superuser:
            raise PermissionDenied('Возврат после выдачи может создать только суперпользователь')

        obj = self.get_object(request, order_id)
        if obj is None:
            raise Http404

        unit = (
            obj.fulfillment_units.select_related('product', 'product__brand', 'order_item')
            .filter(pk=unit_id, status=FulfillmentUnitStatusChoices.ISSUED)
            .first()
        )
        if unit is None:
            dj_messages.error(request, 'Возврат можно оформить только по выданному товару.')
            return redirect(reverse('admin:order_order_change', args=(obj.pk,)))

        order_url = reverse('admin:order_order_change', args=(obj.pk,))
        reason_choices = FulfillmentUnit._meta.get_field('return_reason_type').choices

        if request.method == 'POST':
            reason_type = request.POST.get('return_reason_type', '').strip()
            comment = request.POST.get('comment', '').strip()
            valid_reason_types = {value for value, _label in reason_choices}
            if reason_type not in valid_reason_types:
                dj_messages.error(request, 'Выберите тип возврата.')
            elif not comment:
                dj_messages.error(request, 'Укажите причину возврата.')
            else:
                unit.return_reason_type = reason_type
                try:
                    set_unit_status(
                        unit=unit,
                        status=FulfillmentUnitStatusChoices.RETURN_REQUESTED,
                        user=request.user,
                        comment=comment,
                    )
                except ValidationError as exc:
                    dj_messages.error(request, '; '.join(exc.messages))
                else:
                    unit.return_reason_type = reason_type
                    unit.save(update_fields=['return_reason_type', 'updated_at'])
                    dj_messages.success(request, 'Возврат создан. Товар появится в приёме возвратов от клиентов.')
                    return redirect(order_url)

        context = {
            **self.admin_site.each_context(request),
            'title': f'Оформить возврат по заказу #{obj.number}',
            'order': obj,
            'unit': unit,
            'order_url': order_url,
            'reason_choices': reason_choices,
            'opts': self.model._meta,
        }
        return TemplateResponse(request, 'admin/order/request_return.html', context)

    def pvz_start_session_view(self, request, order_id: int):
        """«Далее»: фиксирует выбор клиента и открывает сеанс оплаты на ПВЗ."""
        from django.contrib import messages as dj_messages
        from django.core.exceptions import ValidationError

        from pickup import issue_services
        from payment.base import PaymentProviderError
        from fulfillment.models import FulfillmentUnitStatusChoices

        obj = self._get_issue_obj(request, order_id)
        issue_url = self._issue_url(obj)
        if request.method != 'POST':
            return redirect(issue_url)

        if obj.delivery_method in CARRIER_DELIVERY_METHODS:
            dj_messages.error(request, 'Для ТК используйте публичную ссылку оплаты заказа.')
            return redirect(issue_url)

        if not obj.network_pickup_point_id:
            dj_messages.error(request, 'Заказ не привязан к сетевому ПВЗ.')
            return redirect(issue_url)

        issuable_statuses = {
            FulfillmentUnitStatusChoices.DELIVERED,
            FulfillmentUnitStatusChoices.IN_TRANSIT,
            FulfillmentUnitStatusChoices.CREATED,
        }
        selected_ids = {int(x) for x in request.POST.getlist('unit_ids') if x.isdigit()}
        taken_units = list(
            obj.fulfillment_units.filter(pk__in=selected_ids, status__in=issuable_statuses).select_related('order_item')
        )

        if not taken_units:
            refused_units = list(
                obj.fulfillment_units.filter(status__in=issuable_statuses).select_related('order_item')
            )
            try:
                self._refuse_all_issuable_units(request, obj, refused_units)
                dj_messages.success(request, f'Клиент отказался от {len(refused_units)} ед. Заказ отменён.')
            except ValidationError as exc:
                dj_messages.error(request, '; '.join(exc.messages))
                return redirect(issue_url)
            return redirect(reverse('admin:index'))

        try:
            issue_services.reconcile_previous_order_payments(obj)
            issue_services.start_issue_session(
                order=obj,
                pickup_point=obj.network_pickup_point,
                manager=request.user,
                taken_units=taken_units,
            )
            dj_messages.success(request, 'Сеанс оплаты создан. Клиент может оплатить заказ.')
        except ValidationError as exc:
            dj_messages.error(request, '; '.join(exc.messages))
        except PaymentProviderError:
            dj_messages.error(request, 'Не удалось проверить предыдущую оплату. Повторите позже.')

        return redirect(issue_url)

    def _refuse_all_issuable_units(self, request, obj: Order, refused_units):
        """Полный отказ клиента на ПВЗ: без оплаты, единицы уходят в возврат"""

        from django.db import transaction as db_tx
        from django.core.exceptions import ValidationError

        from order.services import can_transition, change_order_status
        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        if not refused_units:
            raise ValidationError('Нет единиц, доступных для отказа.')

        with db_tx.atomic():
            for unit in refused_units:
                set_unit_status(
                    unit=unit,
                    status=FulfillmentUnitStatusChoices.RETURN_PENDING,
                    user=request.user,
                    comment='Клиент отказался от заказа при выдаче',
                )

            obj.refresh_from_db(fields=['status'])
            if can_transition(obj.status, OrderStatusChoices.CANCELED):
                change_order_status(
                    obj,
                    OrderStatusChoices.CANCELED,
                    user=request.user,
                    comment='Клиент отказался от всех товаров при выдаче',
                )

        return refused_units

    def pvz_charge_card_view(self, request, order_id: int):
        """Списывает подсумму сеанса с выбранной карты клиента."""
        from django.contrib import messages as dj_messages

        from pickup import issue_services
        from payment.base import PaymentProviderError
        from payment.models import SavedCard

        obj = self._get_issue_obj(request, order_id)
        issue_url = self._issue_url(obj)
        if request.method != 'POST':
            return redirect(issue_url)

        session = issue_services.get_session_for_order(obj)
        if session is None:
            dj_messages.error(request, 'Активный сеанс выдачи не найден.')
            return redirect(issue_url)

        card_id = request.POST.get('card_id', '')
        card = (
            SavedCard.objects.filter(pk=card_id, user=obj.customer, is_active=True).first()
            if card_id.isdigit()
            else None
        )
        if card is None:
            dj_messages.error(request, 'Карта не найдена.')
            return redirect(issue_url)

        try:
            session = issue_services.charge_session_with_card(session, card)
            if session.status == issue_services.PickupIssueSessionStatusChoices.PAID:
                dj_messages.success(request, 'Оплата прошла. Можно завершить выдачу.')
            else:
                dj_messages.warning(
                    request,
                    'ЮKassa приняла списание, но оплата ещё не подтверждена. Нажмите «Проверить оплату» позже.',
                )
        except PaymentProviderError as exc:
            dj_messages.error(request, f'Списание не прошло: {exc}')
        except issue_services.IssueSessionError as exc:
            dj_messages.error(request, '; '.join(exc.messages))
        except Exception:
            logger.exception('Card charge failed for order #%s', obj.number)
            dj_messages.error(request, 'Ошибка списания. Попробуйте снова.')

        return redirect(issue_url)

    def pvz_sync_payment_view(self, request, order_id: int):
        """Проверяет оплату сеанса в ЮKassa."""
        from django.contrib import messages as dj_messages

        from pickup import issue_services
        from payment.base import PaymentProviderError
        from pickup.models import PickupIssueSessionStatusChoices

        obj = self._get_issue_obj(request, order_id)
        issue_url = self._issue_url(obj)
        if request.method != 'POST':
            return redirect(issue_url)

        session = issue_services.get_session_for_order(obj)
        if session is None:
            dj_messages.error(request, 'Активный сеанс выдачи не найден.')
            return redirect(issue_url)

        try:
            issue_services.sync_session_payment(session)
            session.refresh_from_db(fields=['status'])
            if session.status == PickupIssueSessionStatusChoices.PAID:
                dj_messages.success(request, 'Оплата получена. Можно завершить выдачу.')
            else:
                dj_messages.warning(request, 'Оплата ещё не поступила.')
        except PaymentProviderError as exc:
            dj_messages.error(request, f'Не удалось проверить оплату: {exc}')
        except issue_services.IssueSessionError as exc:
            dj_messages.error(request, '; '.join(exc.messages))

        return redirect(issue_url)

    def pvz_complete_view(self, request, order_id: int):
        """Завершает выдачу после оплаты сеанса."""
        from django.contrib import messages as dj_messages
        from django.core.exceptions import ValidationError

        from pickup import issue_services

        obj = self._get_issue_obj(request, order_id)
        issue_url = self._issue_url(obj)
        workplace_url = reverse('admin:index')
        if request.method != 'POST':
            return redirect(issue_url)

        session = issue_services.get_session_for_order(obj)
        if session is None:
            dj_messages.error(request, 'Активный сеанс выдачи не найден.')
            return redirect(issue_url)

        try:
            issue_services.complete_issue(session, manager=request.user)
            dj_messages.success(request, f'Выдача по заказу #{obj.number} завершена.')
            return redirect(workplace_url)
        except ValidationError as exc:
            dj_messages.error(request, '; '.join(exc.messages))
        except Exception:
            logger.exception('Complete issue failed for order #%s', obj.number)
            dj_messages.error(request, 'Ошибка завершения выдачи.')

        return redirect(issue_url)

    def pvz_cancel_session_view(self, request, order_id: int):
        """Отменяет сеанс выдачи (освобождает ПВЗ)."""
        from django.contrib import messages as dj_messages
        from django.core.exceptions import ValidationError

        from pickup import issue_services
        from payment.base import PaymentProviderError

        obj = self._get_issue_obj(request, order_id)
        issue_url = self._issue_url(obj)
        if request.method != 'POST':
            return redirect(issue_url)

        session = issue_services.get_session_for_order(obj)
        if session is not None:
            try:
                issue_services.sync_session_payment(session)
                issue_services.cancel_session(session)
                dj_messages.success(request, 'Сеанс выдачи отменён.')
            except ValidationError as exc:
                dj_messages.error(request, '; '.join(exc.messages))
            except PaymentProviderError:
                dj_messages.error(request, 'Не удалось проверить оплату. Повторите позже.')

        return redirect(issue_url)

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj:
            extra_context['issue_blocked_reason'] = self._get_issue_blocked_reason(obj)
        return super().change_view(request, object_id, form_url, extra_context)

    def _issue_atomic_step(
        self,
        request,
        obj,
        selected_units,
        refused_units,
        payment,  # noqa: ARG002
        final_statuses,
        refusal_comment='',
    ):
        """Шаг 2 выдачи: выдача/отказ + начисление комиссии + завершение заказа (одна транзакция).

        Возвращает список id выданных FulfillmentUnit.
        """

        from django.db import transaction as db_tx

        from order.services import can_transition, change_order_status
        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        issued_ids: list[int] = []
        is_tc = obj.delivery_method in CARRIER_DELIVERY_METHODS
        success_status = FulfillmentUnitStatusChoices.IN_DELIVERY if is_tc else FulfillmentUnitStatusChoices.ISSUED
        success_comment = 'Передано в транспортную компанию' if is_tc else 'Выдано сотрудником ПВЗ'
        target_order_status = OrderStatusChoices.TRANSFERRED_TO_DELIVERY if is_tc else OrderStatusChoices.COMPLETED

        refused_comment = refusal_comment or 'Отказ клиента при выдаче'
        with db_tx.atomic():
            for unit in refused_units:
                set_unit_status(
                    unit=unit,
                    status=FulfillmentUnitStatusChoices.RETURN_PENDING,
                    user=request.user,
                    comment=refused_comment,
                )

            for unit in selected_units:
                set_unit_status(
                    unit=unit,
                    status=success_status,
                    user=request.user,
                    comment=success_comment,
                )
                issued_ids.append(unit.pk)

            if obj.network_pickup_point_id:
                from pickup import services as pickup_services

                pickup_services.accrue_pickup_service_charges(
                    order=obj, pickup_point=obj.network_pickup_point, created_by=request.user
                )

            has_remaining = obj.fulfillment_units.exclude(status__in=final_statuses).exists()
            if not has_remaining and can_transition(obj.status, target_order_status):
                change_order_status(obj, target_order_status, user=request.user)

        return issued_ids

    def _refund_refused_units_step(self, payment, refused_units, order_number):
        """Шаг 3 выдачи: возврат ЮKassa для отказанных единиц. Возвращает строку ошибки или None."""
        from payment.base import PaymentProviderError
        from payment.models import PaymentStatusChoices

        if not refused_units or payment.is_cod or payment.status != PaymentStatusChoices.PAID:
            return None

        from payment.services import refund_refused_units

        try:
            refund_refused_units(payment, refused_units)
            return None
        except PaymentProviderError as exc:
            logger.exception('Refund failed for order #%s payment #%s', order_number, payment.pk)
            return str(exc)

    def _issue_post_handler(self, request, obj, payment, saved_card, issuable_units, final_statuses, order_url):
        """Обрабатывает POST-запрос выдачи. Возвращает redirect или None (= показать форму)."""
        from django.db import transaction as db_tx
        from django.contrib import messages as dj_messages

        from payment.base import PaymentProviderError
        from payment.models import PaymentStatusChoices

        unit_id_strs = request.POST.getlist('unit_ids')
        selected_ids = {int(x) for x in unit_id_strs if x.isdigit()}
        selected_units = [u for u in issuable_units if u.pk in selected_ids]
        refused_units = [u for u in issuable_units if u.pk not in selected_ids]
        refusal_reason = request.POST.get('refusal_reason', '').strip()

        is_tc = obj.delivery_method in CARRIER_DELIVERY_METHODS
        action_name = 'отгрузки' if is_tc else 'выдачи'
        action_done = 'Передано в доставку' if is_tc else 'Выдано'

        if not selected_units:
            dj_messages.error(request, f'Выберите хотя бы одну единицу для {action_name}')
            return None

        try:
            # Шаг 1: COD — списываем с карты (вне основной транзакции)
            if payment.is_cod and payment.status != PaymentStatusChoices.PAID:
                from payment.services import charge_cod_with_saved_card, build_order_service_receipt_items

                service_items = obj.service_fee_items
                payment = charge_cod_with_saved_card(
                    payment,
                    saved_card,
                    selected_units,
                    extra_amount=sum(item['amount'] for item in service_items),
                    extra_receipt_items=build_order_service_receipt_items(obj),
                )

            # Шаг 2: Выдача, возвраты, комиссия, завершение заказа
            issued_ids = self._issue_atomic_step(
                request, obj, selected_units, refused_units, payment, final_statuses, refusal_reason
            )

            # Шаг 3: Возврат ЮKassa (после коммита, вне транзакции)
            refund_error = self._refund_refused_units_step(payment, refused_units, obj.number)

            # WebPush продавцу
            from order.notifications import notify_seller_order_issued

            order_id_val, issued_copy = obj.pk, list(issued_ids)
            db_tx.on_commit(lambda: notify_seller_order_issued(order_id_val, issued_copy))

            msg = f'{action_done} {len(issued_ids)} ед. по заказу #{obj.number}'
            if refused_units:
                msg += f', отказ от {len(refused_units)} ед.'
                msg += ' — возврат не прошёл, обратитесь к менеджеру' if refund_error else ' — возврат инициирован'
            dj_messages.success(request, msg)

            if refund_error:
                dj_messages.warning(request, f'Ошибка возврата: {refund_error}')

            return redirect(order_url)

        except PaymentProviderError as exc:
            dj_messages.error(request, f'Не удалось провести оплату: {exc}')
        except Exception:
            logger.exception('Ошибка при выдаче заказа #%s', obj.number)
            dj_messages.error(request, 'Внутренняя ошибка при выдаче. Попробуйте снова.')

        return None

    def issue_view(self, request, order_id: int):
        """Кастомное рабочее место выдачи заказа на ПВЗ."""
        from django.http import Http404
        from django.template.response import TemplateResponse

        from payment.models import SavedCard, PaymentStatusChoices
        from fulfillment.models import FulfillmentUnitStatusChoices

        obj = self.get_object(request, order_id)
        if obj is None:
            raise Http404

        # Только сотрудники ПВЗ с правом выдачи или суперпользователи
        if not self._has_issue_view_permission(request, obj):
            raise Http404

        order_url = reverse('admin:order_order_change', args=(obj.pk,))
        is_tc = obj.delivery_method in CARRIER_DELIVERY_METHODS

        from fulfillment.models import FULFILLMENT_UNIT_ISSUABLE_STATUSES
        from fulfillment.services import issue_resolved_statuses

        issuable_statuses = FULFILLMENT_UNIT_ISSUABLE_STATUSES
        final_statuses = issue_resolved_statuses(is_transport_company=is_tc)

        from django.db.models import Prefetch

        from catalog.models import Picture

        all_units = list(
            obj.fulfillment_units.select_related('product', 'product__brand', 'order_item', 'issued_by')
            .prefetch_related(Prefetch('product__pictures', queryset=Picture.objects.order_by('sort_order')))
            .order_by('order_item', 'unit_number')
        )
        issuable_units = [u for u in all_units if u.status in issuable_statuses]
        done_status = FulfillmentUnitStatusChoices.IN_DELIVERY if is_tc else FulfillmentUnitStatusChoices.ISSUED
        already_issued = [u for u in all_units if u.status == done_status]

        payment = obj.latest_payment
        saved_card = None
        if payment and payment.is_cod:
            saved_card = SavedCard.objects.filter(user=obj.customer, is_active=True, is_default=True).first()

        from pickup import issue_services
        from pickup.models import PickupIssueSessionStatusChoices

        active_session = issue_services.get_session_for_order(obj)
        if active_session:
            active_session = issue_services.refresh_session_amount(active_session)
        service_items = obj.service_fee_items

        # Одношаговая выдача доступна, только если заказ уже полностью оплачен:
        # тогда сразу выдаём, а при отказе от части — оформляем возврат. Если не
        # оплачено — оплата идёт через сеанс выдачи ПВЗ (кнопка «Далее»).
        order_fully_paid = bool(payment and payment.status == PaymentStatusChoices.PAID)
        can_issue = order_fully_paid and (not is_tc or obj.status == OrderStatusChoices.READY_TO_SHIP)
        cannot_issue_reason = None
        if is_tc and not payment and not active_session:
            cannot_issue_reason = 'Заказ не оплачен. Отгрузка в транспортную компанию невозможна.'
        elif is_tc and payment and not order_fully_paid and not active_session:
            cannot_issue_reason = f'Заказ не оплачен. Текущий статус платежа: {payment.get_status_display()}.'
        elif is_tc and obj.status != OrderStatusChoices.READY_TO_SHIP and not active_session:
            cannot_issue_reason = 'Сначала соберите и упакуйте заказ, затем переведите его в статус «Ожидает отправки».'

        # Пока активен сеанс выдачи ПВЗ, одношаговая выдача недоступна (выбор заморожен)
        if request.method == 'POST' and can_issue and not active_session:
            result = self._issue_post_handler(
                request, obj, payment, saved_card, issuable_units, final_statuses, order_url
            )
            if result is not None:
                return result

        # Сеанс выдачи на ПВЗ (поэтапная оплата подсуммы) — active_session получен выше
        session_paid = bool(active_session and active_session.status == PickupIssueSessionStatusChoices.PAID)
        session_taken_ids = set(active_session.taken_units.values_list('pk', flat=True)) if active_session else set()
        # Все карты клиента: основная первой, затем активные от новых к старым,
        # неактивные — в конце (в шаблоне они disabled).
        customer_cards = list(
            SavedCard.objects.filter(user=obj.customer)
            .select_related('brand')
            .order_by('-is_default', '-is_active', '-created_at')
        )
        can_start_session = bool(
            obj.network_pickup_point_id
            and obj.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT
            and not active_session
            and not order_fully_paid
        )

        context = {
            **self.admin_site.each_context(request),
            'title': f'{"Отгрузка" if is_tc else "Выдача"} заказа #{obj.number}',
            'order': obj,
            'order_url': order_url,
            'issuable_units': issuable_units,
            'already_issued_units': already_issued,
            'service_items': service_items,
            'service_total': sum(item['amount'] for item in service_items),
            'payment': payment,
            'saved_card': saved_card,
            'can_issue': can_issue,
            'is_transport_company': is_tc,
            'issue_action_label': 'Передать в доставку' if is_tc else 'Выдать выбранное',
            'done_units_label': 'Переданы в доставку' if is_tc else 'Уже выданы',
            'cannot_issue_reason': cannot_issue_reason,
            # Сеанс выдачи ПВЗ
            'active_session': active_session,
            'session_paid': session_paid,
            'session_taken_ids': session_taken_ids,
            'customer_cards': customer_cards,
            'can_start_session': can_start_session,
            'pvz_start_session_url': reverse('admin:order_order_pvz_start_session', args=(obj.pk,)),
            'pvz_charge_card_url': reverse('admin:order_order_pvz_charge_card', args=(obj.pk,)),
            'pvz_sync_payment_url': reverse('admin:order_order_pvz_sync_payment', args=(obj.pk,)),
            'pvz_complete_url': reverse('admin:order_order_pvz_complete', args=(obj.pk,)),
            'pvz_cancel_session_url': reverse('admin:order_order_pvz_cancel_session', args=(obj.pk,)),
            'opts': self.model._meta,
        }
        return TemplateResponse(request, 'admin/order/issue.html', context)
