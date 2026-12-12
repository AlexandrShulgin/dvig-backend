import re

from django.db.models import Q, Func, Lookup, TextField


OEM_SEPARATOR = re.compile(r'[,;\r\n]+')


def parse_oem_codes(value: str) -> list[str]:
    return normalize_oem_codes(OEM_SEPARATOR.split(value))


def normalize_oem_codes(values: list[str]) -> list[str]:
    return list(dict.fromkeys(code for value in values if (code := value.strip().upper())))


class OemCodesText(Func):
    function = 'catalog_oem_codes_text'
    output_field = TextField()


class OemElementIContains(Lookup):
    lookup_name = 'element_icontains'
    prepare_rhs = False

    def as_postgresql(self, compiler, connection):
        lhs, params = self.process_lhs(compiler, connection)
        pattern = f'%{connection.ops.prep_for_like_query(self.rhs)}%'
        # Триграммный индекс выбирает кандидатов, unnest исключает совпадения на границе кодов.
        sql = (
            f'(UPPER({OemCodesText.function}({lhs})) LIKE UPPER(%s) AND '
            f'EXISTS (SELECT 1 FROM unnest({lhs}) AS oem_element(code) WHERE UPPER(code) LIKE UPPER(%s)))'
        )
        return sql, (*params, pattern, *params, pattern)


def oem_exact_filter(query: str) -> Q:
    if not (code := query.strip().upper()):
        return Q(pk__in=[])
    return Q(oem_codes__contains=[code]) | Q(oem_codes=[], oem__iexact=code)


def oem_partial_filter(query: str, *, prefix: str = '') -> Q:
    return Q(**{f'{prefix}oem_codes__element_icontains': query}) | Q(
        **{f'{prefix}oem_codes': [], f'{prefix}oem__icontains': query}
    )
