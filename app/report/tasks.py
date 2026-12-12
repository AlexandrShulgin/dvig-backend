import traceback

from datetime import timedelta

from django.utils import timezone

from celery import shared_task

from .models import Report, ReportStatus
from .wrapper import ReportCancelledError
from .registry import get_registered_report


def _save_error_log(report: Report, error: Exception) -> None:
    """Сохраняет traceback ошибки в лог отчета"""
    report.error_log = f'{type(error).__name__}: {error}\n\n{traceback.format_exc()}'
    report.save(update_fields=['error_log', 'updated_at'])


@shared_task(ignore_result=True)
def run_registered_report(
    *,
    report_id: int,
    slug: str,
    parameters: dict,
):
    report = Report.objects.select_related('requested_by').get(pk=report_id)
    if report.status == ReportStatus.CANCELLED:
        return

    report_cls = get_registered_report(slug)

    try:
        wrapper = report_cls(requested_by=report.requested_by)
        wrapper.bind_report_run(report)
        restored_parameters = report_cls.deserialize_run_parameters(parameters)
        wrapper.start_with_parameters(**restored_parameters)
    except ReportCancelledError:
        report.refresh_from_db(fields=['status'])
        if report.status != ReportStatus.CANCELLED:
            report.update_status(ReportStatus.CANCELLED)
    except Exception as error:
        report.refresh_from_db(fields=['status'])
        if report.status not in {ReportStatus.ERROR, ReportStatus.CANCELLED}:
            report.update_status(ReportStatus.ERROR)
        _save_error_log(report, error)
        raise


@shared_task(ignore_result=True)
def delete_old_reports():
    Report.objects.filter(status=ReportStatus.ERROR, started_at__lte=timezone.now() - timedelta(days=180)).delete()
    Report.objects.filter(
        status=ReportStatus.CANCELLED,
        finished_at__lte=timezone.now() - timedelta(days=60),
    ).delete()
