import json

from django.apps import apps
from django.http import Http404, HttpResponse
from django.urls import path, reverse
from django.utils import timezone
from django.contrib import admin, messages
from django.db.models import Prefetch
from django.shortcuts import redirect
from django.utils.html import format_html
from django.core.exceptions import PermissionDenied
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe
from django.contrib.admin.utils import unquote

from celery.result import AsyncResult

from common.admin import ReadOnlyModelAdmin, ReadOnlyTabularInlineModelAdmin
from common.locks import delete_redis_locks

from .forms import build_etl_run_form, WRAPPER_FIELD_NAMES
from .models import ETL, ETLStep, ETLStatus, TERMINAL_STATUSES
from .wrapper import ETL_DEFAULT_LOG_LEVEL
from .registry import get_registered_etl, get_registered_etls
from .services import enqueue_registered_etl

from unfold.enums import ActionVariant
from unfold.utils import display_for_label
from unfold.sections import TableSection
from unfold.decorators import action, display
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


def format_duration(delta) -> str:
    seconds: int = int(delta.total_seconds())
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}'


def format_average_time_per_item(seconds: float | None) -> str | None:
    if seconds is None:
        return None

    if seconds < 1:
        return f'{round(seconds * 1000, 2)} мс/строку'

    return f'{round(seconds, 3)} с/строку'


def get_step_spent(step: ETLStep):
    if step.status == ETLStatus.IN_PROGRESS:
        return timezone.now() - (step.started_at or step.created_at)

    return (step.finished_at or step.updated_at or timezone.now()) - (step.started_at or step.created_at)


def get_progress_value(progress: float | None) -> float:
    return round(min(max(float(progress or 0), 0), 100), 2)


def render_progress_bar(
    *,
    value: float | None,
    title: str = '',
    description: str = '',
    css_class: str = '',
    progress_class: str = '',
):
    progress = get_progress_value(value)
    return mark_safe(
        render_to_string(
            template_name='unfold/components/progress.html',
            context={
                'value': f'{progress:g}',
                'title': title,
                'description': description,
                'class': css_class,
                'progress_class': progress_class,
            },
        )
    )


STATUS_LABELS = {
    ETLStatus.SUCCESS: 'success',
    ETLStatus.PARTIAL: 'warning',
    ETLStatus.IN_PROGRESS: 'warning',
    ETLStatus.ERROR: 'danger',
    ETLStatus.CANCELLED: 'info',
    ETLStatus.NEW: 'info',
    ETLStatus.WAITING: 'warning',
}


def get_status_label_value(status: str, label: str):
    return status, label


def render_status_label(*, status: str, label: str):
    return display_for_label(get_status_label_value(status, label), '-', STATUS_LABELS)


def get_etl_progress(etl: ETL) -> float:
    steps = list(etl.steps.all())
    if not etl.steps_count:
        return 0

    if not steps:
        return 100 if etl.status in {ETLStatus.SUCCESS, ETLStatus.PARTIAL} else 0

    completed = sum(1 for step in steps if step.status in {ETLStatus.SUCCESS, ETLStatus.PARTIAL})
    in_progress = next((step for step in steps if step.status == ETLStatus.IN_PROGRESS), None)
    partial = get_progress_value(in_progress.progress) / 100 if in_progress else 0
    return round((completed + partial) / etl.steps_count * 100, 2)


class ETLStepsSection(TableSection):
    related_name = 'steps'
    fields = [
        'step',
        'name',
        'status_display',
        'progress_display',
        'processed_count_display',
        'average_time_per_item_display',
        'data_size_display',
        'spent_display',
    ]
    height = 420

    @display(description='Статус')
    def status_display(self, step: ETLStep):
        return render_status_label(status=step.status, label=step.get_status_display())

    @display(description='Прогресс')
    def progress_display(self, step: ETLStep):
        progress = get_progress_value(step.progress)
        return render_progress_bar(value=progress, description=f'{progress:g}%', css_class='min-w-32')

    @display(description='Строк')
    def processed_count_display(self, step: ETLStep):
        return step.processed_count or ''

    @display(description='На строку')
    def average_time_per_item_display(self, step: ETLStep):
        return format_average_time_per_item(step.average_time_per_item) or ''

    @display(description='Размер')
    def data_size_display(self, step: ETLStep):
        return step.data_size_humanize or ''

    @display(description='Время')
    def spent_display(self, step: ETLStep):
        return format_duration(get_step_spent(step))


class BaseETLAdmin(ReadOnlyModelAdmin):
    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


class ETLStepInline(ReadOnlyTabularInlineModelAdmin):
    model = ETLStep
    extra = 0
    show_change_link = True
    fields = (
        'step',
        'name',
        'func',
        'status_label',
        'progress',
        'processed_count',
        'average_time_per_item_display',
        'data_size_humanize',
        'started_at',
        'finished_at',
    )
    readonly_fields = fields

    @admin.display(description='Размер', ordering='data_size', empty_value='')
    def data_size_humanize(self, step: ETLStep):
        return step.data_size_humanize

    @admin.display(description='На строку', empty_value='')
    def average_time_per_item_display(self, step: ETLStep):
        return format_average_time_per_item(step.average_time_per_item)

    @admin.display(description='Статус')
    def status_label(self, step: ETLStep):
        return render_status_label(status=step.status, label=step.get_status_display())


@admin.register(ETL)
class ETLAdmin(BaseETLAdmin):
    actions_list = ['open_run_list', 'reset_locks']
    actions_detail = ['open_repeat_run', 'open_cancel_run']
    list_display = ('id', 'name', 'status_badge', 'queued_by', 'steps_log', 'created_at', 'spent')
    list_display_links = ('name',)
    list_filter = ('status', ('queued_by', AutocompleteSelectMultipleFilter), 'name')
    search_fields = ('uuid', 'name', 'celery_task_id')
    list_sections = [ETLStepsSection]
    list_sections_classes = 'grid-cols-1'
    readonly_fields = (
        'uuid',
        'name',
        'description',
        'steps_count',
        'status_label',
        'queued_by',
        'queued_at',
        'celery_task_id',
        'run_parameters',
        'started_at',
        'finished_at',
        'spent',
    )
    fieldsets = (
        (
            'ETL',
            {
                'fields': (
                    ('uuid', 'name'),
                    ('description', 'steps_count'),
                    ('status_label', 'spent'),
                )
            },
        ),
        (
            'Очередь',
            {
                'fields': (
                    ('queued_by', 'queued_at'),
                    'celery_task_id',
                    'run_parameters',
                )
            },
        ),
        (
            'Время выполнения',
            {'fields': (('started_at', 'finished_at'),)},
        ),
    )

    date_hierarchy = 'created_at'

    inlines = [ETLStepInline]

    class Media:
        js = ('etl/js/etl.js',)

    def has_module_permission(self, request):
        return self._has_history_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._has_history_permission(request)

    def _has_history_permission(self, request) -> bool:
        return request.user.is_superuser or request.user.has_perm('etl.view_etl') or self.has_run_permission(request)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('run/', self.admin_site.admin_view(self.run_list_view), name='etl_etl_run_list'),
            path('run/<str:slug>/', self.admin_site.admin_view(self.run_form_view), name='etl_etl_run'),
            path(
                '<path:object_id>/repeat/',
                self.admin_site.admin_view(self.repeat_run_view),
                name='etl_etl_repeat',
            ),
            path(
                '<path:object_id>/cancel/',
                self.admin_site.admin_view(self.cancel_run_view),
                name='etl_etl_cancel',
            ),
        ]
        return custom_urls + urls

    def has_run_permission(self, request, etl_cls=None) -> bool:
        if etl_cls is not None:
            return etl_cls.has_run_permission(request.user)

        if request.user.is_superuser:
            return True

        return any(
            registered_etl_cls.has_run_permission(request.user) for registered_etl_cls in get_registered_etls().values()
        )

    @action(
        description='Запустить ETL',
        url_path='open-run-list',
        icon='play_arrow',
        variant=ActionVariant.PRIMARY,
        permissions=['run'],
    )
    def open_run_list(self, request):
        return redirect(reverse(viewname='admin:etl_etl_run_list', current_app=self.admin_site.name))

    @action(
        description='Сбросить блокировки ETL',
        url_path='reset-locks',
        icon='lock_reset',
        variant=ActionVariant.DANGER,
        permissions=['reset_locks'],
        dialog={
            'title': 'Сбросить блокировки ETL?',
            'description': 'Делайте это только если нет запущенных ETL: параллельный запус может повредить данные.',
            'form_submit_text': 'Сбросить',
        },
    )
    def reset_locks(self, request, form):
        if not self.has_reset_locks_permission(request):
            raise PermissionDenied

        lock_keys = {etl_cls.concurrency_key for etl_cls in get_registered_etls().values() if etl_cls.concurrency_key}
        deleted = delete_redis_locks(lock_keys)
        messages.success(request, f'Сброшено блокировок ETL: {deleted}.')
        return HttpResponse(
            headers={'HX-Redirect': reverse('admin:etl_etl_changelist', current_app=self.admin_site.name)}
        )

    def has_reset_locks_permission(self, request) -> bool:
        return request.user.is_superuser

    @action(
        description='Повторить',
        url_path='open-repeat-run',
        icon='replay',
        permissions=['repeat_run'],
    )
    def open_repeat_run(self, request, object_id: str):
        return redirect(reverse('admin:etl_etl_repeat', args=(object_id,), current_app=self.admin_site.name))

    @action(
        description='Отменить',
        url_path='open-cancel-run',
        icon='cancel',
        permissions=['cancel_run'],
    )
    def open_cancel_run(self, request, object_id: str):
        return redirect(reverse('admin:etl_etl_cancel', args=(object_id,), current_app=self.admin_site.name))

    def has_repeat_run_permission(self, request, object_id: str) -> bool:
        etl = self.get_object(request, unquote(object_id))
        if not etl or etl.status not in TERMINAL_STATUSES:
            return False

        registered_etl_cls = get_registered_etls().get(etl.name)
        return bool(registered_etl_cls and self.has_run_permission(request, registered_etl_cls))

    def has_cancel_run_permission(self, request, object_id: str) -> bool:
        etl = self.get_object(request, unquote(object_id))
        if (
            not etl
            or not etl.celery_task_id
            or etl.status not in {ETLStatus.NEW, ETLStatus.WAITING, ETLStatus.IN_PROGRESS}
        ):
            return False

        registered_etl_cls = get_registered_etls().get(etl.name)
        return self.has_run_permission(request, registered_etl_cls) if registered_etl_cls else request.user.is_superuser

    def _ensure_run_permission(self, request, etl_cls=None):
        if not self.has_run_permission(request, etl_cls):
            raise PermissionDenied

    def _get_etl_flow_count(self, etl_cls) -> int:
        return len(
            [
                getattr(etl_cls, attr_name)
                for attr_name in dir(etl_cls)
                if hasattr(getattr(etl_cls, attr_name), '_flow_step')
            ]
        )

    def _get_etl_group(self, etl_cls) -> dict[str, str]:
        app_config = apps.get_containing_app_config(etl_cls.__module__)
        if not app_config:
            return {'key': 'other', 'title': 'Другое'}

        return {'key': app_config.label, 'title': str(app_config.verbose_name)}

    def _get_etl_from_object_id(self, request, object_id: str) -> ETL:
        etl = self.get_object(request, unquote(object_id))
        if not etl:
            raise Http404('ETL запуск не найден')

        return etl

    def _queue_etl_run(self, *, request, slug: str, etl_cls, wrapper_kwargs: dict, parameters: dict) -> tuple[ETL, str]:
        etl_run = enqueue_registered_etl(
            slug=slug,
            wrapper_kwargs=wrapper_kwargs,
            parameters=parameters,
            queued_by=request.user,
        )
        return etl_run, etl_run.celery_task_id

    def run_list_view(self, request):
        self._ensure_run_permission(request)

        groups_map = {}
        for slug, etl_cls in get_registered_etls().items():
            if not self.has_run_permission(request, etl_cls):
                continue

            group = self._get_etl_group(etl_cls)
            parameter_labels = [parameter.label or parameter.name for parameter in etl_cls.input_parameters]
            groups_map.setdefault(
                group['key'],
                {
                    'title': group['title'],
                    'etls': [],
                },
            )['etls'].append(
                {
                    'slug': slug,
                    'name': etl_cls.__name__,
                    'description': etl_cls.__doc__.strip() if etl_cls.__doc__ else '',
                    'flow_count': self._get_etl_flow_count(etl_cls),
                    'parameter_labels': parameter_labels,
                    'url': reverse(viewname='admin:etl_etl_run', args=(slug,), current_app=self.admin_site.name),
                }
            )

        etl_groups = sorted(groups_map.values(), key=lambda group: group['title'])
        context = {
            'title': 'Запуск ETL',
            'etl_groups': etl_groups,
            'history_url': reverse(viewname='admin:etl_etl_changelist', current_app=self.admin_site.name),
        }
        return self.render_admin_page(request, 'admin/etl/etl/run_list.html', context)

    def run_form_view(self, request, slug: str):
        self._ensure_run_permission(request)

        try:
            etl_cls = get_registered_etl(slug)
        except KeyError as error:
            raise Http404('ETL не найдена') from error

        self._ensure_run_permission(request, etl_cls)

        form_cls = build_etl_run_form(etl_cls)
        if request.method == 'POST':
            form = form_cls(request.POST, request.FILES)
            if form.is_valid():
                cleaned_data = dict(form.cleaned_data)
                wrapper_kwargs = {
                    'logging_extra': cleaned_data.pop('etl_logging_extra'),
                    'log_level': cleaned_data.pop('etl_log_level') or ETL_DEFAULT_LOG_LEVEL,
                }
                parameters = {key: value for key, value in cleaned_data.items() if key not in WRAPPER_FIELD_NAMES}
                serialized_parameters = {}
                etl_run = None

                try:
                    serialized_parameters = etl_cls.serialize_run_parameters(parameters)
                    etl_run, task_id = self._queue_etl_run(
                        request=request,
                        slug=slug,
                        etl_cls=etl_cls,
                        wrapper_kwargs=wrapper_kwargs,
                        parameters=serialized_parameters,
                    )
                except Exception as error:
                    etl_cls.cleanup_serialized_run_parameters(serialized_parameters)
                    if etl_run and etl_run.status != ETLStatus.ERROR:
                        etl_run.update_status(ETLStatus.ERROR)

                    messages.error(request, f'Не удалось поставить ETL в очередь: {error}')
                    if etl_run:
                        return self._redirect_to_etl_run(etl_run)
                else:
                    messages.success(request, f'ETL поставлена в очередь. Celery task: {task_id}')
                    return self._redirect_to_etl_run(etl_run)
        else:
            form = form_cls()

        context = {
            'title': f'Запуск {etl_cls.__name__}',
            'form': form,
            'etl_cls': etl_cls,
            'etl_name': etl_cls.__name__,
            'etl_description': etl_cls.__doc__.strip() if etl_cls.__doc__ else etl_cls.__name__,
            'run_list_url': reverse(viewname='admin:etl_etl_run_list', current_app=self.admin_site.name),
            'history_url': reverse(viewname='admin:etl_etl_changelist', current_app=self.admin_site.name),
        }
        return self.render_admin_page(request, 'admin/etl/etl/run_form.html', context)

    def _get_repeat_run_config(self, etl: ETL) -> tuple[dict, dict]:
        run_parameters = etl.run_parameters or {}
        if 'wrapper_kwargs' in run_parameters or 'parameters' in run_parameters:
            return run_parameters.get('wrapper_kwargs') or {}, run_parameters.get('parameters') or {}

        return {}, run_parameters

    def _serialize_run_config_for_display(self, value: dict) -> str:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)

    def _get_step_rows_for_display(self, etl: ETL) -> list[dict]:
        return [
            {
                'number': step.step,
                'name': step.name,
                'status': step.get_status_display(),
                'progress': f'{step.progress}%' if step.progress is not None else '',
                'processed_count': step.processed_count if step.processed_count is not None else '',
                'average_time_per_item': format_average_time_per_item(step.average_time_per_item),
                'data_size': step.data_size_humanize,
                'spent': format_duration(get_step_spent(step)),
            }
            for step in etl.steps.all().order_by('step')
        ]

    def _render_run_action_confirmation(
        self,
        request,
        *,
        etl: ETL,
        title: str,
        description: str,
        submit_label: str,
        submit_variant: str = 'primary',
        submit_icon: str = 'play_arrow',
        extra_context: dict | None = None,
    ):
        context = {
            'title': title,
            'etl': etl,
            'description': description,
            'submit_label': submit_label,
            'submit_variant': submit_variant,
            'submit_icon': submit_icon,
            'etl_url': reverse(viewname='admin:etl_etl_change', args=(etl.pk,), current_app=self.admin_site.name),
        }
        if extra_context:
            context.update(extra_context)

        return self.render_admin_page(request, 'admin/etl/etl/run_action_confirm.html', context)

    def repeat_run_view(self, request, object_id: str):
        etl = self._get_etl_from_object_id(request, object_id)

        if etl.status not in TERMINAL_STATUSES:
            messages.error(request, 'Повторить можно только завершённый ETL.')
            return self._redirect_to_etl_run(etl)

        try:
            etl_cls = get_registered_etl(etl.name)
        except KeyError:
            messages.error(request, f'ETL {etl.name} больше не зарегистрирована.')
            return self._redirect_to_etl_run(etl)

        self._ensure_run_permission(request, etl_cls)

        if request.method == 'POST':
            wrapper_kwargs, parameters = self._get_repeat_run_config(etl)
            try:
                repeated_etl, task_id = self._queue_etl_run(
                    request=request,
                    slug=etl.name,
                    etl_cls=etl_cls,
                    wrapper_kwargs=wrapper_kwargs,
                    parameters=parameters,
                )
            except Exception as error:
                messages.error(request, f'Не удалось повторить ETL: {error}')
                return self._redirect_to_etl_run(etl)

            messages.success(request, f'Повторный запуск поставлен в очередь. Celery task: {task_id}')
            return self._redirect_to_etl_run(repeated_etl)

        wrapper_kwargs, parameters = self._get_repeat_run_config(etl)

        return self._render_run_action_confirmation(
            request,
            etl=etl,
            title=f'Повторить {etl.name}',
            description='Будет создан новый запуск с теми же параметрами.',
            submit_label='Повторить',
            submit_icon='replay',
            extra_context={
                'run_action': 'repeat',
                'wrapper_kwargs_display': self._serialize_run_config_for_display(wrapper_kwargs),
                'parameters_display': self._serialize_run_config_for_display(parameters),
                'step_rows': self._get_step_rows_for_display(etl),
                'spent_display': self.spent(etl),
            },
        )

    def cancel_run_view(self, request, object_id: str):
        etl = self._get_etl_from_object_id(request, object_id)
        try:
            etl_cls = get_registered_etl(etl.name)
        except KeyError:
            if not request.user.is_superuser:
                raise PermissionDenied from None
        else:
            self._ensure_run_permission(request, etl_cls)

        if not etl.celery_task_id or etl.status not in {ETLStatus.NEW, ETLStatus.WAITING, ETLStatus.IN_PROGRESS}:
            messages.error(request, 'Отменить можно только ETL в очереди или в процессе выполнения.')
            return self._redirect_to_etl_run(etl)

        if request.method == 'POST':
            terminate = etl.status == ETLStatus.IN_PROGRESS
            try:
                AsyncResult(etl.celery_task_id).revoke(terminate=terminate, signal='SIGTERM' if terminate else None)
            except Exception as error:
                messages.error(request, f'Не удалось отправить отмену Celery: {error}')
                return self._redirect_to_etl_run(etl)

            for step in etl.steps.filter(status=ETLStatus.IN_PROGRESS):
                step.update_status(ETLStatus.CANCELLED)

            if etl.status != ETLStatus.CANCELLED:
                etl.update_status(ETLStatus.CANCELLED)

            messages.success(request, 'Отмена ETL отправлена в Celery.')
            return self._redirect_to_etl_run(etl)

        return self._render_run_action_confirmation(
            request,
            etl=etl,
            title=f'Отменить {etl.name}',
            description='Для задачи в очереди будет отправлен revoke. '
            'Для выполняющейся задачи будет отправлен revoke с terminate.',
            submit_label='Отменить',
            submit_variant='danger',
            submit_icon='cancel',
        )

    def _redirect_to_etl_run(self, etl: ETL):
        return redirect(reverse(viewname='admin:etl_etl_change', args=(etl.pk,), current_app=self.admin_site.name))

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if not request.user.is_superuser and not request.user.has_perm('etl.view_etl'):
            queryset = queryset.filter(queued_by=request.user)

        return queryset.select_related('queued_by').prefetch_related(
            Prefetch(lookup='steps', queryset=ETLStep.objects.defer('log').order_by('step'))
        )

    @admin.display(description='Шаги', empty_value='')
    def steps_log(self, etl: ETL):
        def estimate_remaining_time(step: ETLStep, current_percentage):
            start_time = step.started_at or step.created_at
            elapsed_time = timezone.now() - start_time
            percentage_complete = current_percentage / 100
            total_time = elapsed_time / percentage_complete
            return total_time - elapsed_time

        steps = sorted(etl.steps.all(), key=lambda step: step.step)
        if not steps:
            return format_html(
                '<div class="min-w-64">{}</div>', render_progress_bar(value=0, description='0%', css_class='min-w-64')
            )

        progress = get_etl_progress(etl)
        current_step = next((step for step in steps if step.status == ETLStatus.IN_PROGRESS), None)
        latest_step = current_step or steps[-1]
        eta = None
        if current_step and current_step.progress:
            eta = estimate_remaining_time(current_step, float(current_step.progress))

        completed_count = sum(1 for step in steps if step.status in {ETLStatus.SUCCESS, ETLStatus.PARTIAL})
        summary = [
            f'{completed_count}/{etl.steps_count} шагов',
            latest_step.name,
        ]
        if latest_step.processed_count is not None:
            summary.append(f'{latest_step.processed_count} строк')

        avg_time = format_average_time_per_item(latest_step.average_time_per_item)
        if avg_time:
            summary.append(avg_time)

        if eta:
            summary.append(f'ETA {format_duration(eta)}')

        return format_html(
            '<div class="flex flex-col gap-1 min-w-64">{}<div class="text-xs text-base-500">{}</div></div>',
            render_progress_bar(value=progress, description=f'{progress:g}%', css_class='min-w-64'),
            ' · '.join(summary),
        )

    @admin.display(description='Затрачено')
    def spent(self, etl: ETL):
        if etl.status == ETLStatus.NEW:
            return 'В очереди'

        if etl.status == ETLStatus.WAITING:
            return 'Ожидает блокировку'

        if etl.status == ETLStatus.IN_PROGRESS:
            return format_duration(timezone.now() - (etl.started_at or etl.created_at))

        return format_duration((etl.finished_at or etl.updated_at) - (etl.started_at or etl.created_at))

    @display(description='Статус', ordering='status', label=STATUS_LABELS)
    def status_badge(self, etl: ETL):
        return get_status_label_value(etl.status, etl.get_status_display())

    @admin.display(description='Статус')
    def status_label(self, etl: ETL):
        return render_status_label(status=etl.status, label=etl.get_status_display())


@admin.register(ETLStep)
class ETLStepAdmin(BaseETLAdmin):
    list_display = (
        'id',
        'etl_name',
        'etl_uuid',
        'step',
        'name',
        'status_badge',
        'progress',
        'processed_count',
        'average_time_per_item_display',
        'data_size_humanize',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = ('status', 'etl__name')
    list_select_related = ('etl',)
    search_fields = ('name', 'func', 'etl__uuid', 'etl__name')
    readonly_fields = (
        'etl',
        'name',
        'func',
        'step',
        'status_label',
        'progress',
        'processed_count',
        'average_time_per_item_display',
        'data_size',
        'data_size_humanize',
        'started_at',
        'finished_at',
        'formatted_log',
    )

    fieldsets = [
        ('Шаг ETL', {'fields': ('etl', ('name', 'func', 'step'))}),
        (
            'Прогресс',
            {
                'fields': (
                    ('status_label', 'progress'),
                    ('processed_count', 'average_time_per_item_display', 'data_size_humanize'),
                    ('started_at', 'finished_at'),
                )
            },
        ),
        ('Лог', {'fields': ('formatted_log',)}),
    ]

    actions = None

    @admin.display(description='ETL')
    def etl_name(self, step: ETLStep):
        return step.etl.name

    @admin.display(description='UUID')
    def etl_uuid(self, step: ETLStep):
        return step.etl.uuid

    @admin.display(description='Размер', ordering='data_size', empty_value='')
    def data_size_humanize(self, step: ETLStep):
        return step.data_size_humanize

    @admin.display(description='На строку', empty_value='')
    def average_time_per_item_display(self, step: ETLStep):
        return format_average_time_per_item(step.average_time_per_item)

    @display(description='Статус', ordering='status', label=STATUS_LABELS)
    def status_badge(self, step: ETLStep):
        return get_status_label_value(step.status, step.get_status_display())

    @admin.display(description='Статус')
    def status_label(self, step: ETLStep):
        return render_status_label(status=step.status, label=step.get_status_display())

    @admin.display(description='Лог')
    def formatted_log(self, step: ETLStep):
        if not step.log:
            return self.get_empty_value_display()

        return format_html('<pre style="white-space: pre-wrap; overflow-wrap: anywhere; margin: 0;">{}</pre>', step.log)
