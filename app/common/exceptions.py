class APIError(Exception):
    """Ошибка API с публичным кодом, сообщением и дополнительными данными"""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        *,
        code: str | None = None,
        details=None,
        extra: dict | None = None,
    ):
        self.message: str = message
        self.status_code: int = status_code
        self.code: str = code or {
            400: 'bad_request',
            401: 'authentication_required',
            403: 'permission_denied',
            404: 'not_found',
            409: 'conflict',
            422: 'validation_error',
            429: 'rate_limit_exceeded',
        }.get(status_code, 'api_error')
        self.details = details
        self.extra: dict | None = extra or {}
        super().__init__(message)
