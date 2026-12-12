import os

from pythonjsonlogger.json import JsonFormatter


class StructuredLogFormatter(JsonFormatter):
    fields = (
        'timestamp',
        'level',
        'logger',
        'message',
        'exc_info',
        'stack_info',
        'request_id',
        'client_ip',
        'user_id',
        'event',
        'action',
        'method',
        'path',
        'status_code',
        'duration_ms',
        'response_bytes',
        'peer_addr',
    )

    def __init__(self):
        super().__init__(
            '%(levelname)s %(name)s %(message)s',
            rename_fields={'levelname': 'level', 'name': 'logger'},
            timestamp=True,
            json_ensure_ascii=False,
        )
        self.service_name = os.environ.get('LOG_SERVICE_NAME', 'django')

    def process_log_record(self, log_data):
        result = {field: log_data[field] for field in self.fields if field in log_data}
        result['service_name'] = log_data.get('service_name', self.service_name)
        return result
