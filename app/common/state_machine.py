"""Переиспользуемая статус-машина для доменных моделей.

Инкапсулирует общую механику статусных переходов: хранение таблицы переходов,
проверку допустимости перехода и формирование ошибки валидации с
человекочитаемыми подписями статусов.

Доменные side-effects перехода (проставление временных меток, освобождение
резервов, нотификации, проводки) остаются в сервисном слое конкретной модели —
статус-машина отвечает только за «можно ли перейти» и «как сообщить, что нельзя».

Пример::

    class OrderTransitionError(ValidationError): ...


    _machine = StateMachine(
        ORDER_STATUS_TRANSITIONS,
        choices=OrderStatusChoices.choices,
        error_class=OrderTransitionError,
    )


    def can_transition(from_status, to_status) -> bool:
        return _machine.can_transition(from_status, to_status)
"""

from collections.abc import Mapping, Iterable

from django.core.exceptions import ValidationError


class StateMachine:
    """Таблица переходов статусов + проверка и валидация перехода.

    :param transitions: отображение «статус → множество допустимых следующих
        статусов». Любой переход, которого нет в таблице, считается запрещённым.
    :param choices: пары ``(value, label)`` (например, ``SomeChoices.choices``)
        для человекочитаемых подписей в тексте ошибки. Необязательно.
    :param error_class: класс исключения, возбуждаемый ``validate`` при
        недопустимом переходе. По умолчанию ``ValidationError``.
    :param field: имя поля в словаре ошибки (по умолчанию ``'status'``).
    """

    def __init__(
        self,
        transitions: Mapping[str, Iterable[str]],
        *,
        choices: Iterable[tuple[str, str]] | None = None,
        error_class: type[ValidationError] = ValidationError,
        field: str = 'status',
    ) -> None:
        self._transitions: dict[str, frozenset[str]] = {
            state: frozenset(targets) for state, targets in transitions.items()
        }
        self._labels: dict[str, str] = dict(choices or ())
        self._error_class = error_class
        self._field = field

    def can_transition(self, from_status: str, to_status: str) -> bool:
        """Допустим ли переход ``from_status -> to_status``."""

        return to_status in self._transitions.get(from_status, frozenset())

    def final_statuses(self) -> frozenset[str]:
        """Терминальные статусы: те, из которых нет исходящих переходов."""

        return frozenset(state for state, targets in self._transitions.items() if not targets)

    def validate(self, from_status: str, to_status: str) -> None:
        """Возбуждает ``error_class`` с понятным текстом, если переход недопустим."""

        if not self.can_transition(from_status, to_status):
            from_label = self._labels.get(from_status, from_status)
            to_label = self._labels.get(to_status, to_status)
            raise self._error_class({self._field: f'Переход «{from_label}» → «{to_label}» недопустим'})
