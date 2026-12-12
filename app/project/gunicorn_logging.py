from gunicorn.glogging import Logger

from project.log_formatters import StructuredLogFormatter


class StructuredGunicornLogger(Logger):
    def setup(self, cfg):
        super().setup(cfg)
        formatter = StructuredLogFormatter()
        for logger in (self.error_log, self.access_log):
            for handler in logger.handlers:
                handler.setFormatter(formatter)

    def access(self, resp, req, environ, request_time):
        if not self.access_log_enabled:
            return

        request_id = next((value for name, value in resp.headers if name.lower() == 'x-request-id'), None)
        self.access_log.info(
            'HTTP request',
            extra={
                'event': 'http_access',
                'method': req.method,
                'path': environ.get('PATH_INFO'),
                'status_code': resp.status_code,
                'duration_ms': round(request_time.total_seconds() * 1000, 3),
                'response_bytes': resp.sent,
                'request_id': request_id,
                'peer_addr': environ.get('REMOTE_ADDR'),
            },
        )
