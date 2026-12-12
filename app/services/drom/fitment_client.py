import json

from urllib.parse import urlparse

import httpx


BASE_URL = 'https://baza.drom.ru'
BRAND = 'manufacturer'
ARTICLE = 'autoPartsOemNumber'
DETAILS = ('generation', 'body', 'engine')
FORM_CONTENT_TYPE = 'application/x-www-form-urlencoded; charset=UTF-8'


class DromFitmentError(Exception):
    """Ответ Дрома не позволяет продолжить расчёт."""


def parse_variations(payload: object) -> list[dict[str, str]]:
    if not isinstance(payload, dict) or not isinstance(payload.get('variations'), list):
        raise DromFitmentError('В ответе Дрома отсутствует список variations')

    variations = []
    for row in payload['variations']:
        if not isinstance(row, dict):
            raise DromFitmentError('Некорректная запись применимости Дрома')
        fields = ('firm', 'model', *(key for key in DETAILS if row.get(key) is not None))
        variation = {key: row.get(key) for key in fields}
        if any(not isinstance(value, str) or not value.strip() for value in variation.values()):
            raise DromFitmentError('Некорректная запись применимости Дрома')
        variations.append({key: value.strip() for key, value in variation.items()})
    return variations


def _request(client: httpx.Client, method: str, path: str, **kwargs) -> httpx.Response:
    try:
        response = client.request(method, path, **kwargs)
    except httpx.RequestError as exc:
        raise DromFitmentError(f'Сбой запроса к Дрому ({type(exc).__name__})') from exc

    if response.status_code == 429:
        retry_after = response.headers.get('Retry-After')
        detail = f', Retry-After: {retry_after}' if retry_after else ''
        raise DromFitmentError(f'Дром ограничил частоту запросов (HTTP 429{detail})')
    if not response.is_success:
        raise DromFitmentError(f'Дром вернул HTTP {response.status_code}')
    return response


def open_adding_form(client: httpx.Client, form_url: str) -> None:
    response = _request(client, 'GET', form_url)
    if 'bulletin-adding-controller-data' not in response.text:
        raise DromFitmentError('Дром не открыл форму добавления запчасти')


def _post_form(client: httpx.Client, path: str, data: dict[str, str | int], **headers: str) -> dict:
    response = _request(client, 'POST', path, data=data, headers={'Content-Type': FORM_CONTENT_TYPE, **headers})
    try:
        result = response.json()
    except ValueError as exc:
        raise DromFitmentError('Дром вернул ответ другого формата, возможно страницу проверки') from exc
    if not isinstance(result, dict):
        raise DromFitmentError('Дром вернул JSON неожиданного формата')
    return result


def fetch_variations(
    client: httpx.Client, *, draft_id: int | None, adding_uid: str, brand: str, article: str
) -> tuple[int, list[dict[str, str]]]:
    payload = {
        'addingType': 'bulletin',
        'fields': {BRAND: brand, ARTICLE: article},
        'directoryId': 14,
        'addingUid': adding_uid,
    }
    if draft_id is not None:
        payload['id'] = draft_id
    response = _post_form(
        client,
        '/api/1.0/save/bulletin',
        {
            'changeDescription': json.dumps(payload, ensure_ascii=False),
            'APIOptions': '{"canUsePersistentSettings":true}',
            'client_type': 'v2:adding',
        },
        **{'X-Utf-Fields': 'changeDescription,APIOptions,client_type'},
    )
    saved_id = response.get('id')
    if (
        type(saved_id) is not int
        or saved_id < 1
        or (draft_id is not None and draft_id != saved_id)
        or response.get('isDraft') is not True
        or response.get('isPublished') is not False
    ):
        raise DromFitmentError('Дром не подтвердил сохранение указанного черновика')

    fields = response.get('fields')
    if not isinstance(fields, list):
        raise DromFitmentError('Дром не вернул поля черновика')
    values = {field.get('name'): field.get('controlValue') for field in fields if isinstance(field, dict)}
    if values.get(BRAND) != brand or values.get(ARTICLE) != article:
        raise DromFitmentError('Дром не подтвердил производителя и артикул')
    compatibility = values.get('autoPartsCompatibility')
    if not isinstance(compatibility, dict) or any(compatibility.values()):
        raise DromFitmentError('В черновике есть вручную заданная применимость или её состояние неизвестно')
    if values.get('text') or values.get('autoPartsSubstituteNumbers') or values.get('subject') not in ('', 'Запчасть'):
        raise DromFitmentError('Для расчёта нужен отдельный черновик без названия, описания и номеров замен')

    result = _post_form(client, '/auto-compatibility/calculate-for-bulletin', {'bulletinId': saved_id})
    return saved_id, parse_variations(result)


def validate_draft_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.netloc != 'baza.drom.ru' or parsed.path != '/adding':
        raise DromFitmentError('Ожидается адрес формы https://baza.drom.ru/adding')
    return url
