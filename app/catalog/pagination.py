import math

from django.db.models import Q, FloatField
from django.db.models.functions import Cast

from ninja.errors import HttpError
from ninja.pagination import CursorPagination


class RelevanceCursorPagination(CursorPagination):
    """Различает товары с одинаковым рангом по ID"""

    def _order_queryset(self, queryset, cursor):
        # ts_rank и similarity возвращают real. Курсор должен сохранить точное значение для сравнения.
        return super()._order_queryset(queryset.annotate(rank=Cast('rank', FloatField())), cursor)

    def _get_position(self, item):
        return f'{item.rank}:{item.pk}'

    def _find_position(self, queryset, cursor):
        if cursor.p is None:
            return queryset
        rank_text, separator, pk_text = cursor.p.partition(':')
        try:
            rank = float(rank_text)
            pk = int(pk_text) if separator else None
            if not math.isfinite(rank) or (pk is not None and not 0 < pk < 2**63):
                raise ValueError
        except ValueError as exc:
            raise HttpError(422, 'Недопустимый курсор поиска') from exc

        strict, inclusive = ('gt', 'gte') if cursor.r else ('lt', 'lte')
        if pk is None:
            # Старые ссылки хранят только ранг и смещение внутри группы с этим рангом.
            return queryset.filter(**{f'rank__{inclusive}': rank})
        return queryset.filter(Q(**{f'rank__{strict}': rank}) | Q(rank=rank, **{f'pk__{inclusive}': pk}))
