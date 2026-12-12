from time import perf_counter


class ResponseTimeMiddleware:
    """Middleware для замера времени выполнения каждого запроса"""

    header_name = 'X-Response-Time'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        start_time: float | int = perf_counter()

        response = self.get_response(request)

        duration: float | int = (perf_counter() - start_time) * 1000
        response[self.header_name] = f'{duration:.2f}ms'

        return response
