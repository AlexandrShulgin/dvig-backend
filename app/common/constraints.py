from json import dumps
from hashlib import sha256

from django.db import models


def build_schema_object_name(*, prefix: str, payload: dict, digest_length: int = 6) -> str:
    signature: str = dumps(payload, sort_keys=True, ensure_ascii=True, separators=(',', ':'))
    digest: str = sha256(signature.encode()).hexdigest()[:digest_length]

    return f'{prefix}_%(app_label)s_%(class)s_{digest}'


class SmartUniqueConstraint(models.UniqueConstraint):
    """UniqueConstraint с коротким детерминированным именем по умолчанию"""

    def __init__(
        self,
        *expressions,
        fields=(),
        name=None,
        condition=None,
        deferrable=None,
        include=None,
        opclasses=(),
        nulls_distinct=None,
        violation_error_code=None,
        violation_error_message=None,
    ):
        if not name:
            name = self._build_auto_name(
                fields=fields,
                expressions=expressions,
                condition=condition,
                include=include,
                opclasses=opclasses,
                nulls_distinct=nulls_distinct,
            )

        super().__init__(
            *expressions,
            fields=fields,
            name=name,
            condition=condition,
            deferrable=deferrable,
            include=include,
            opclasses=opclasses,
            nulls_distinct=nulls_distinct,
            violation_error_code=violation_error_code,
            violation_error_message=violation_error_message,
        )

    @classmethod
    def _build_auto_name(cls, *, fields, expressions, condition, include, opclasses, nulls_distinct) -> str:
        """Автоматическое формирование имени"""

        return build_schema_object_name(
            prefix='uq',
            payload={
                'fields': tuple(fields),
                'expressions': tuple(str(expression) for expression in expressions),
                'condition': str(condition) if condition is not None else None,
                'include': tuple(include or ()),
                'opclasses': tuple(opclasses or ()),
                'nulls_distinct': nulls_distinct,
            },
        )
