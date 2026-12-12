import json

from django.apps import apps
from django.http import Http404
from django.urls import path, reverse
from django.utils import timezone
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.utils.html import format_html
from django.core.exceptions import PermissionDenied
from django.contrib.admin.utils import unquote

from celery.result import AsyncResult

from common.admin import ReadOnlyModelAdmin
from project.storages import get_private_file_url

from .forms import build_report_run_form
from .tasks import run_registered_report
from .models import Report, ReportStatus, TERMINAL_STATUSES
from .registry import get_registered_report, get_registered_reports

from unfold.enums import ActionVariant
from unfold.utils import display_for_label
from unfold.decorators import action, display
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


def format_duration(delta) -> str:
    seconds: int = int(delta.total_seconds())
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}'


STATUS_LABELS = {
    ReportStatus.SUCCESS: 'success',
    ReportStatus.IN_PROGRESS: 'warning',
    ReportStatus.ERROR: 'danger',
    ReportStatus.CANCELLED: 'info',
    ReportStatus.NEW: 'info',
}


def get_status_label_value(status: str, label: str):
    return status, label


def render_status_label(*, status: str, label: str):
    return display_for_label(get_status_label_value(status, label), '-', STATUS_LABELS)


class BaseReportAdmin(ReadOnlyModelAdmin):
    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(Report)
class ReportAdmin(BaseReportAdmin):
    actions_list = ['open_run_list']
    actions_detail = ['download_result_file', 'open_repeat_run', 'open_cancel_run']
    list_display = ('id', 'name', 'status_badge', 'requested_by', 'result_file_link', 'created_at', 'spent')
    list_display_links = ('name',)
    list_filter = ('status', ('requested_by', AutocompleteSelectMultipleFilter), 'name')
    search_fields = ('uuid', 'name', 'celery_task_id', 'requested_by__username', 'requested_by__email')
    readonly_fields = (
        'uuid',
        'name',
        'description',
        'status_label',
        'requested_by',
        'queued_at',
        'celery_task_id',
        'run_parameters',
        'result_file_link',
        'started_at',
        'finished_at',
        'spent',
        'error_log',
    )
    fieldsets = (
        (
            'Отчет',
            {
                'fields': (
                    ('uuid', 'name'),
                    'description',
                    ('status_label', 'spent'),
                    'result_file_link',
                )
            },
        ),
        (
            'Очередь',
            {
                'fields': (
                    ('requested_by', 'queued_at'),
                    'celery_task_id',
                    'run_parameters',
                )
            },
        ),
        (
            'Время выполнения',
            {'fields': (('started_at', 'finished_at'),)},
        ),
        (
            'Ошибки',
            {'fields': ('error_log',)},
        ),
    )
    date_hierarchy = 'created_at'

    def has_module_permission(self, request):
        return self._has_history_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._has_history_permission(request)

    def _has_history_permission(self, request) -> bool:
        return (
            request.user.is_superuser or request.user.has_perm('report.view_report') or self.has_run_permission(request)
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('run/', self.admin_site.admin_view(self.run_list_view), name='report_report_run_list'),
            path('run/<str:slug>/', self.admin_site.admin_view(self.run_form_view), name='report_report_run'),
            path(
                '<path:object_id>/repeat/',
                self.admin_site.admin_view(self.repeat_run_view),
                name='report_report_repeat',
            ),
            path(
                '<path:object_id>/cancel/',
                self.admin_site.admin_view(self.cancel_run_view),
                name='report_report_cancel',
            ),
        ]
        return custom_urls + urls

    def has_run_permission(self, request, report_cls=None) -> bool:
        if report_cls is not None:
            return report_cls.has_run_permission(request.user)

        if request.user.is_superuser:
            return True

        return any(
            registered_report_cls.has_run_permission(request.user)
            for registered_report_cls in get_registered_reports().values()
        )

    @action(
        description='Сформировать отчет',
        url_path='open-run-list',
        icon='description',
        variant=ActionVariant.PRIMARY,
        permissions=['run'],
    )
    def open_run_list(self, request):
        return redirect(reverse(viewname='admin:report_report_run_list', current_app=self.admin_site.name))

    @action(description='Скачать', url_path='download-result-file', icon='download', permissions=['download_result'])
    def download_result_file(self, request, object_id: str):
        report = self._get_report_from_object_id(request, object_id)
        if report.result_file:
            return redirect(get_private_file_url(report.result_file))

        messages.error(request, 'Файл отчета не найден.')
        return self._redirect_to_report_run(report)

    @action(description='Повторить', url_path='open-repeat-run', icon='replay', permissions=['repeat_run'])
    def open_repeat_run(self, request, object_id: str):
        return redirect(reverse('admin:report_report_repeat', args=(object_id,), current_app=self.admin_site.name))

    @action(description='Отменить', url_path='open-cancel-run', icon='cancel', permissions=['cancel_run'])
    def open_cancel_run(self, request, object_id: str):
        return redirect(reverse('admin:report_report_cancel', args=(object_id,), current_app=self.admin_site.name))

    def has_download_result_permission(self, request, object_id: str) -> bool:
        report = self.get_object(request, unquote(object_id))
        return bool(report and report.result_file and self.has_view_permission(request, report))

    def has_repeat_run_permission(self, request, object_id: str) -> bool:
        report = self.get_object(request, unquote(object_id))
        if not report or report.status not in TERMINAL_STATUSES:
            return False

        registered_report_cls = get_registered_reports().get(report.name)
        return bool(registered_report_cls and self.has_run_permission(request, registered_report_cls))

    def has_cancel_run_permission(self, request, object_id: str) -> bool:
        report = self.get_object(request, unquote(object_id))
        if not report or not report.celery_task_id or report.status not in {ReportStatus.NEW, ReportStatus.IN_PROGRESS}:
            return False

        registered_report_cls = get_registered_reports().get(report.name)
        return (
            self.has_run_permission(request, registered_report_cls)
            if registered_report_cls
            else request.user.is_superuser
        )

    def _ensure_run_permission(self, request, report_cls=None):
        if not self.has_run_permission(request, report_cls):
            raise PermissionDenied

    def _get_report_group(self, report_cls) -> dict[str, str]:
        app_config = apps.get_containing_app_config(report_cls.__module__)
        if not app_config:
            return {'key': 'other', 'title': 'Другое'}

        return {'key': app_config.label, 'title': str(app_config.verbose_name)}

    def _get_report_from_object_id(self, request, object_id: str) -> Report:
        report = self.get_object(request, unquote(object_id))
        if not report:
            raise Http404('Отчет не найден')

        return report

    def _queue_report_run(self, *, request, slug: str, report_cls, parameters: dict) -> tuple[Report, str]:
        run_parameters: dict = {
            'parameters': parameters,
        }
        wrapper = report_cls(requested_by=request.user)
        report_run = wrapper.create_report_run(requested_by=request.user, run_parameters=run_parameters)
        async_result = run_registered_report.delay(
            report_id=report_run.pk,
            slug=slug,
            parameters=parameters,
        )
        report_run.celery_task_id = async_result.id
        report_run.save(update_fields=['celery_task_id', 'updated_at'])

        return report_run, async_result.id

    def run_list_view(self, request):
        self._ensure_run_permission(request)

        groups_map = {}
        for slug, report_cls in get_registered_reports().items():
            if not self.has_run_permission(request, report_cls):
                continue

            group = self._get_report_group(report_cls)
            parameter_labels = [parameter.label or parameter.name for parameter in report_cls.get_parameters()]
            groups_map.setdefault(
                group['key'],
                {
                    'title': group['title'],
                    'reports': [],
                },
            )['reports'].append(
                {
                    'slug': slug,
                    'name': report_cls.__name__,
                    'description': report_cls.__doc__.strip() if report_cls.__doc__ else '',
                    'parameter_labels': parameter_labels,
                    'url': reverse(viewname='admin:report_report_run', args=(slug,), current_app=self.admin_site.name),
                }
            )

        report_groups = sorted(groups_map.values(), key=lambda group: group['title'])
        context = {
            'title': 'Формирование отчетов',
            'report_groups': report_groups,
            'history_url': reverse(viewname='admin:report_report_changelist', current_app=self.admin_site.name),
        }
        return self.render_admin_page(request, 'admin/report/report/run_list.html', context)

    def run_form_view(self, request, slug: str):
        try:
            report_cls = get_registered_report(slug)
        except KeyError as error:
            raise Http404('Отчет не найден') from error

        self._ensure_run_permission(request, report_cls)

        form_cls = build_report_run_form(report_cls, requested_by=request.user)
        if request.method == 'POST':
            form = form_cls(request.POST, request.FILES)
            if form.is_valid():
                parameters = dict(form.cleaned_data)
                serialized_parameters = {}
                report_run = None

                try:
                    serialized_parameters = report_cls.serialize_run_parameters(parameters)
                    report_run, task_id = self._queue_report_run(
                        request=request,
                        slug=slug,
                        report_cls=report_cls,
                        parameters=serialized_parameters,
                    )
                except Exception as error:
                    report_cls.cleanup_serialized_run_parameters(serialized_parameters)
                    if report_run and report_run.status != ReportStatus.ERROR:
                        report_run.update_status(ReportStatus.ERROR)
                        report_run.error_log = f'{type(error).__name__}: {error}'
                        report_run.save(update_fields=['error_log', 'updated_at'])

                    messages.error(request, f'Не удалось поставить отчет в очередь: {error}')
                    if report_run:
                        return self._redirect_to_report_run(report_run)
                else:
                    messages.success(request, f'Отчет поставлен в очередь. Celery task: {task_id}')
                    return self._redirect_to_report_run(report_run)
        else:
            form = form_cls()

        context = {
            'title': f'Формирование {report_cls.__name__}',
            'form': form,
            'report_cls': report_cls,
            'report_name': report_cls.__name__,
            'report_description': report_cls.__doc__.strip() if report_cls.__doc__ else report_cls.__name__,
            'run_list_url': reverse(viewname='admin:report_report_run_list', current_app=self.admin_site.name),
            'history_url': reverse(viewname='admin:report_report_changelist', current_app=self.admin_site.name),
        }
        return self.render_admin_page(request, 'admin/report/report/run_form.html', context)

    def _get_repeat_run_config(self, report: Report) -> dict:
        run_parameters = report.run_parameters or {}
        if 'parameters' in run_parameters:
            return run_parameters.get('parameters') or {}

        return run_parameters

    def _serialize_run_config_for_display(self, value: dict) -> str:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)

    def _render_run_action_confirmation(
        self,
        request,
        *,
        report: Report,
        title: str,
        description: str,
        submit_label: str,
        submit_variant: str = 'primary',
        submit_icon: str = 'play_arrow',
        extra_context: dict | None = None,
    ):
        context = {
            'title': title,
            'report': report,
            'description': description,
            'submit_label': submit_label,
            'submit_variant': submit_variant,
            'submit_icon': submit_icon,
            'report_url': reverse(
                viewname='admin:report_report_change', args=(report.pk,), current_app=self.admin_site.name
            ),
        }
        if extra_context:
            context.update(extra_context)

        return self.render_admin_page(request, 'admin/report/report/run_action_confirm.html', context)

    def repeat_run_view(self, request, object_id: str):
        report = self._get_report_from_object_id(request, object_id)

        if report.status not in TERMINAL_STATUSES:
            messages.error(request, 'Повторить можно только завершённый отчет.')
            return self._redirect_to_report_run(report)

        try:
            report_cls = get_registered_report(report.name)
        except KeyError:
            messages.error(request, f'Отчет {report.name} больше не зарегистрирован.')
            return self._redirect_to_report_run(report)

        self._ensure_run_permission(request, report_cls)

        if request.method == 'POST':
            parameters = self._get_repeat_run_config(report)
            try:
                repeated_report, task_id = self._queue_report_run(
                    request=request,
                    slug=report.name,
                    report_cls=report_cls,
                    parameters=parameters,
                )
            except Exception as error:
                messages.error(request, f'Не удалось повторить отчет: {error}')
                return self._redirect_to_report_run(report)

            messages.success(request, f'Повторное формирование поставлено в очередь. Celery task: {task_id}')
            return self._redirect_to_report_run(repeated_report)

        parameters = self._get_repeat_run_config(report)

        return self._render_run_action_confirmation(
            request,
            report=report,
            title=f'Повторить {report.name}',
            description='Будет создан новый отчет с теми же фильтрами. Пользователь запроса будет текущим.',
            submit_label='Повторить',
            submit_icon='replay',
            extra_context={
                'run_action': 'repeat',
                'parameters_display': self._serialize_run_config_for_display(parameters),
                'spent_display': self.spent(report),
            },
        )

    def cancel_run_view(self, request, object_id: str):
        report = self._get_report_from_object_id(request, object_id)
        try:
            report_cls = get_registered_report(report.name)
        except KeyError:
            if not request.user.is_superuser:
                raise PermissionDenied from None
        else:
            self._ensure_run_permission(request, report_cls)

        if not report.celery_task_id or report.status not in {ReportStatus.NEW, ReportStatus.IN_PROGRESS}:
            messages.error(request, 'Отменить можно только отчет в очереди или в процессе формирования.')
            return self._redirect_to_report_run(report)

        if request.method == 'POST':
            terminate = report.status == ReportStatus.IN_PROGRESS
            try:
                AsyncResult(report.celery_task_id).revoke(terminate=terminate, signal='SIGTERM' if terminate else None)
            except Exception as error:
                messages.error(request, f'Не удалось отправить отмену Celery: {error}')
                return self._redirect_to_report_run(report)

            if report.status != ReportStatus.CANCELLED:
                report.update_status(ReportStatus.CANCELLED)

            messages.success(request, 'Отмена формирования отчета отправлена в Celery.')
            return self._redirect_to_report_run(report)

        return self._render_run_action_confirmation(
            request,
            report=report,
            title=f'Отменить {report.name}',
            description='Для задачи в очереди будет отправлен revoke. '
            'Для выполняющейся задачи будет отправлен revoke с terminate.',
            submit_label='Отменить',
            submit_variant='danger',
            submit_icon='cancel',
        )

    def _redirect_to_report_run(self, report: Report):
        return redirect(
            reverse(viewname='admin:report_report_change', args=(report.pk,), current_app=self.admin_site.name)
        )

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related('requested_by')
        if request.user.is_superuser:
            return queryset

        return queryset.filter(requested_by=request.user)

    @admin.display(description='Файл', empty_value='')
    def result_file_link(self, report: Report):
        if not report.result_file:
            return ''

        url = get_private_file_url(report.result_file)
        if not url:
            return report.result_file_name

        return format_html('<a href="{}" target="_blank" rel="noopener">Скачать {}</a>', url, report.result_file_name)

    @admin.display(description='Затрачено')
    def spent(self, report: Report):
        if report.status == ReportStatus.NEW:
            return 'В очереди'

        if report.status == ReportStatus.IN_PROGRESS:
            return format_duration(timezone.now() - (report.started_at or report.created_at))

        return format_duration((report.finished_at or report.updated_at) - (report.started_at or report.created_at))

    @display(description='Статус', ordering='status', label=STATUS_LABELS)
    def status_badge(self, report: Report):
        return get_status_label_value(report.status, report.get_status_display())

    @admin.display(description='Статус')
    def status_label(self, report: Report):
        return render_status_label(status=report.status, label=report.get_status_display())
