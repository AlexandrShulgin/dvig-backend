import logging

import traceback

from html import escape

from django.views.debug import ExceptionReporter


class TracebackExceptionReporter(ExceptionReporter):
    """Краткий email-отчёт с полным стеком без дампа настроек"""

    def get_traceback_text(self):
        request_line = f'{self.request.method} {self.request.get_full_path()}\n\n' if self.request else ''

        if self.exc_type:
            return request_line + ''.join(traceback.format_exception(self.exc_type, self.exc_value, self.tb))

        return request_line + str(self.exc_value)


class SkipRequestErrorsWithoutTraceback(logging.Filter):
    """Не отправляет повторное письмо о HTTP 500 без исходного исключения"""

    def filter(self, record):
        return record.name != 'django.request' or bool(record.exc_info and record.exc_info[0])


class TelegramErrorHandler(logging.Handler):
    """Отправляет ошибки со стеком в Telegram"""

    MAX_MESSAGE_LENGTH = 4096

    def emit(self, record):
        if record.name == 'utils.telegram':
            return

        try:
            title = f'{record.levelname} | {record.name}'[:250]
            summary = record.getMessage().strip()[:800]
            request = getattr(record, 'request', None)
            request_line = f'{request.method} {request.path}'[:400] if request else ''
            reason = ''
            stack = record.stack_info or ''
            if record.exc_info and record.exc_info[0]:
                exception = traceback.TracebackException(*record.exc_info)
                reason = ''.join(exception.format_exception_only()).strip()[:500]
                stack = ''.join(exception.format()).strip()

            lines = dict.fromkeys(line for line in (summary, reason, request_line) if line)
            text = '\n'.join([title, *lines])
            html = f'<h3>{escape(title)}</h3>' + ''.join(f'<p>{escape(line)}</p>' for line in lines)
            if stack:
                limit = self.MAX_MESSAGE_LENGTH - len(text) - 2
                if len(stack) > limit:
                    marker = '\n\n… стек сокращён …\n\n'
                    tail_length = limit - 600 - len(marker)
                    stack = stack[:600] + marker + stack[-tail_length:]
                text += f'\n\n{stack}'
                html += f'<details><summary>Стек вызовов</summary><pre>{escape(stack)}</pre></details>'

            from utils.telegram import send_to_error

            send_to_error(text, rich_html=html)
        except Exception:
            self.handleError(record)
