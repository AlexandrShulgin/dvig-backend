import logging

import os

from daphne.cli import CommandLineInterface
from daphne.server import Server

from project.log_formatters import StructuredLogFormatter


access_log = logging.getLogger('daphne.access')


class StructuredAccessServer(Server):
    def log_action(self, protocol, action, details):
        if not self.action_logger:
            return

        duration_seconds = details.get('time_taken')
        access_log.info(
            '%s %s',
            protocol,
            action,
            extra={
                'event': 'http_access' if protocol == 'http' else 'websocket',
                'action': action,
                'path': details['path'].partition('?')[0],
                'method': details.get('method'),
                'status_code': details.get('status'),
                'duration_ms': round(duration_seconds * 1000, 3) if duration_seconds is not None else None,
                'response_bytes': details.get('size'),
                'peer_addr': details.get('client'),
            },
        )


class StructuredDaphneCLI(CommandLineInterface):
    server_class = StructuredAccessServer

    def load_asgi_app(self, asgi_app_path):
        formatter = StructuredLogFormatter()
        for handler in logging.getLogger().handlers:
            handler.setFormatter(formatter)
        return super().load_asgi_app(asgi_app_path)


if __name__ == '__main__':
    cli = StructuredDaphneCLI if os.environ.get('LOG_FORMAT') == 'json' else CommandLineInterface
    cli.entrypoint()
