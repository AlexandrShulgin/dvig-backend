class RetryableHttpError(Exception):
    """Временный сбой HTTP/сети, можно повторить запрос"""


class NonRetryableHttpError(Exception):
    """Постоянный сбой HTTP, повтор невозможен"""
