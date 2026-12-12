import logging

import re
import hashlib

from uuid import uuid4
from pathlib import Path
from datetime import timedelta
from email.utils import getaddresses

from django.utils import timezone
from django.db.models import Q
from django.core.files.storage import storages
from django.db.models.functions import Now

from etl.models import ETL, ETLStatus, TERMINAL_STATUSES
from core.models import MailImportRun, MailImportRoute, MailImportStatusChoices
from etl.services import enqueue_registered_etl
from utils.telegram import send_to_log
from core.mail_imports import get_mail_import_processor

from django_mailbox.models import Message, MessageAttachment


logger = logging.getLogger(__name__)
ACTIVE_ETL_STATUSES = (ETLStatus.NEW, ETLStatus.WAITING, ETLStatus.IN_PROGRESS)


def _message_senders(message: Message) -> set[str]:
    """Извлекает и нормализует все адреса From, чтобы allowlist корректно работал с именами и регистрами"""

    return {address.lower() for _, address in getaddresses([message.from_header or '']) if address}


def _matching_attachments(route: MailImportRoute, message: Message) -> list[MessageAttachment]:
    """Отбирает вложения по маске маршрута, чтобы поставщику передавался только ожидаемый файл"""

    pattern = re.compile(route.attachment_pattern)
    return [attachment for attachment in message.attachments.all() if pattern.search(attachment.get_filename() or '')]


def _reject(run: MailImportRun, error: str) -> None:
    """Фиксирует контролируемый отказ и уведомляет команду, чтобы плохое письмо не потерялось молча"""

    run.status = MailImportStatusChoices.REJECTED
    run.error = error
    run.save(update_fields=['status', 'error', 'updated_at'])
    logger.warning('Почтовый импорт отклонён: %s', error)
    send_to_log(f'Почтовый импорт «{run.route}» отклонён: {error}')


def _prepare_private_file(route: MailImportRoute, attachment: MessageAttachment) -> tuple[str, str]:
    """Проверяет размер, считает SHA-256 и копирует вложение приватно для безопасной передачи Celery worker"""

    if attachment.document.size > route.max_attachment_size_mb * 1024 * 1024:
        raise ValueError(f'размер вложения превышает {route.max_attachment_size_mb} МБ')

    digest = hashlib.sha256()
    attachment.document.open('rb')
    try:
        for chunk in attachment.document.chunks():
            digest.update(chunk)
        attachment.document.seek(0)
        suffix = Path(attachment.get_filename() or attachment.document.name).suffix.lower() or '.bin'
        storage_name = storages['private'].save(
            f'etl/mail-imports/{route.pk}/{uuid4().hex}{suffix}',
            attachment.document,
        )
    finally:
        attachment.document.close()

    return storage_name, digest.hexdigest()


def _supersede_queued_runs(route: MailImportRoute, current_run: MailImportRun) -> None:
    """Отменяет только более старые незапущенные ETL, чтобы полный прайс не откатил склад к прошлому состоянию"""

    if not route.latest_only:
        return

    queued_runs = (
        MailImportRun.objects.filter(
            route=route,
            status=MailImportStatusChoices.QUEUED,
            etl__status__in=(ETLStatus.NEW, ETLStatus.WAITING),
        )
        .filter(
            Q(message__processed__lt=current_run.message.processed)
            | Q(message__processed=current_run.message.processed, message_id__lt=current_run.message_id)
        )
        .exclude(pk=current_run.pk)
        .select_related('etl')
    )
    for run in queued_runs:
        updated = ETL.objects.filter(pk=run.etl_id, status__in=(ETLStatus.NEW, ETLStatus.WAITING)).update(
            status=ETLStatus.CANCELLED,
            finished_at=timezone.now(),
            updated_at=Now(),
        )
        if updated:
            run.status = MailImportStatusChoices.SUPERSEDED
            run.error = f'Заменён более новым письмом #{current_run.message_id}'
            run.save(update_fields=['status', 'error', 'updated_at'])


def process_mail_import_route(*, route: MailImportRoute, message: Message) -> MailImportRun:
    """Ставит прайс в очередь, сохраняя идемпотентность письма и разрешая повтор после сбоя ETL

    Checksum блокирует только эквивалентную обработку в работе, а не новый
    снимок с историческим содержимым: последовательность A → B → A допустима
    """

    run, created = MailImportRun.objects.get_or_create(route=route, message=message)
    retry_failed_etl = (
        run.status == MailImportStatusChoices.QUEUED
        and run.etl_id
        and run.etl.status in (ETLStatus.ERROR, ETLStatus.CANCELLED)
    )
    if not created and run.status != MailImportStatusChoices.ERROR and not retry_failed_etl:
        return run

    if not created:
        run.status = MailImportStatusChoices.RECEIVED
        run.error = ''
        run.save(update_fields=['status', 'error', 'updated_at'])

    if route.latest_only:
        newer_run_exists = (
            MailImportRun.objects.filter(
                route=route,
                status=MailImportStatusChoices.QUEUED,
                etl__status__in=(*ACTIVE_ETL_STATUSES, ETLStatus.SUCCESS),
            )
            .filter(
                Q(message__processed__gt=message.processed)
                | Q(message__processed=message.processed, message_id__gt=message.pk)
            )
            .exists()
        )
        if newer_run_exists:
            run.status = MailImportStatusChoices.SUPERSEDED
            run.error = 'Пропущен, потому что более новое письмо уже поставлено в очередь'
            run.save(update_fields=['status', 'error', 'updated_at'])
            return run

    allowed_senders = {sender.lower() for sender in route.allowed_senders}
    if allowed_senders and not (_message_senders(message) & allowed_senders):
        _reject(run, f'отправитель {message.from_header!r} не входит в разрешённый список')
        return run

    attachments = _matching_attachments(route, message)
    if len(attachments) != 1:
        _reject(run, f'ожидалось одно подходящее вложение, найдено: {len(attachments)}')
        return run

    attachment = attachments[0]
    run.attachment = attachment
    run.save(update_fields=['attachment', 'updated_at'])

    storage_name = ''
    try:
        processor_cls = get_mail_import_processor(route.processor)
        processor_cls.validate_config(route.config)
        storage_name, checksum = _prepare_private_file(route, attachment)

        duplicate = (
            MailImportRun.objects.filter(
                route=route,
                checksum=checksum,
                status=MailImportStatusChoices.QUEUED,
                etl__status__in=ACTIVE_ETL_STATUSES,
            )
            .exclude(pk=run.pk)
            .exists()
        )
        if duplicate:
            storages['private'].delete(storage_name)
            run.status = MailImportStatusChoices.SUPERSEDED
            run.checksum = checksum
            run.error = 'Такой файл уже обрабатывается'
            run.save(update_fields=['status', 'checksum', 'error', 'updated_at'])
            return run

        run.private_storage_name = storage_name
        run.checksum = checksum
        run.save(update_fields=['private_storage_name', 'checksum', 'updated_at'])

        etl_config = processor_cls.build_etl_config(config=route.config, file_storage_name=storage_name)
        etl = enqueue_registered_etl(
            slug=etl_config.slug,
            parameters=etl_config.parameters,
            wrapper_kwargs=etl_config.wrapper_kwargs,
        )
        run.etl = etl
        run.status = MailImportStatusChoices.QUEUED
        run.save(update_fields=['etl', 'status', 'updated_at'])
        _supersede_queued_runs(route, run)
        return run
    except Exception as error:
        if storage_name:
            storages['private'].delete(storage_name)
        run.private_storage_name = ''
        run.status = MailImportStatusChoices.ERROR
        run.error = str(error)
        run.save(update_fields=['private_storage_name', 'status', 'error', 'updated_at'])
        logger.exception('Не удалось обработать почтовый импорт %s', run)
        send_to_log(f'Ошибка почтового импорта «{route}»: {error}')
        raise


def process_incoming_message(message_id: int) -> list[MailImportRun]:
    """Применяет активные маршруты ящика к письму, чтобы один intake поддерживал разных поставщиков"""

    message = Message.objects.prefetch_related('attachments').get(pk=message_id)
    routes = MailImportRoute.objects.filter(mailbox=message.mailbox, is_active=True)
    result = []
    for route in routes:
        if route.subject_pattern and not re.search(route.subject_pattern, message.subject or ''):
            continue
        result.append(process_mail_import_route(route=route, message=message))
    return result


def cleanup_mail_import_files() -> int:
    """Удаляет просроченные файлы завершённых импортов, чтобы private storage не рос бесконечно"""

    now = timezone.now()
    cleaned = 0
    runs = MailImportRun.objects.exclude(private_storage_name='').select_related('route', 'etl')
    for run in runs:
        if run.created_at > now - timedelta(days=run.route.retention_days):
            continue
        if run.etl_id and run.etl.status not in TERMINAL_STATUSES:
            continue
        storages['private'].delete(run.private_storage_name)
        run.private_storage_name = ''
        run.save(update_fields=['private_storage_name', 'updated_at'])
        cleaned += 1
    return cleaned
