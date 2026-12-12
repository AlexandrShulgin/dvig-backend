import logging

import httpx


logger = logging.getLogger(__name__)


def test_proxy_request(
    proxy_url: str,
    test_url: str = 'https://httpbin.org/ip',
    timeout: float = 5.0,
) -> tuple[bool, dict | None]:
    """
    Проверяет работоспособность прокси через реальный запрос.

    :param proxy_url: URL прокси в формате 'http://user:pass@ip:port' или 'socks5://ip:port'
    :param test_url: URL для теста (по умолчанию показывает ваш IP)
    :param timeout: Таймаут в секундах
    :return: True/False и дополнительная информация
    """

    try:
        response = httpx.get(test_url, proxy=proxy_url, timeout=timeout)

        if response.status_code == httpx.codes.OK:
            data = response.json()
            returned_ip = data.get('origin', '')

            logger.info(f'Прокси работает. Через него виден IP: {returned_ip}')
            return True, data

        logger.error(f'Прокси ответил, но с ошибкой HTTP {response.status_code}')
        return False, None

    except httpx.ProxyError as e:
        logger.error(f'Ошибка прокси: {e}')

    except httpx.ConnectTimeout:
        logger.error(f'Таймаут подключения к прокси ({timeout} сек)')

    except httpx.ConnectError:
        logger.error('Не удалось установить соединение с прокси-сервером')

    except httpx.TimeoutException:
        logger.error(f'Таймаут запроса ({timeout} сек)')

    except httpx.HTTPError as e:
        logger.error(f'Ошибка HTTPX: {e}')

    except ValueError as e:
        logger.error(f'Не удалось разобрать JSON-ответ: {e}')

    return False, None
