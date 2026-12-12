def is_ajax(request):
    """Проверка на ajax/api запрос"""

    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or request.content_type == 'application/json'
        or request.headers.get('Accept') == 'application/json'
    )
