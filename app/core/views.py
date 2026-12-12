from logging import getLogger

import os
import asyncio

from time import perf_counter
from platform import python_version

import django

from django.db import connection, DatabaseError
from django.conf import settings
from django.http import Http404, HttpResponseForbidden, HttpResponseNotAllowed
from django.urls import reverse
from django.contrib import messages
from django.shortcuts import redirect
from django.core.cache import caches
from django.contrib.auth import update_session_auth_hash
from django.views.generic import DetailView, TemplateView
from django.template.response import TemplateResponse

import redis

from psycopg import sql
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from redis.exceptions import RedisError

from .forms import ProfileForm, DevPhoneAuthResetForm, UnfoldChangePasswordForm
from .dev_phone_auth import reset_phone_auth

from unfold.views import UnfoldSiteViewMixin

from allauth.socialaccount.forms import DisconnectForm
from allauth.socialaccount.models import SocialAccount


VACUUM_FULL_CONFIRMATION = 'VACUUM FULL FREEZE ANALYZE'
STATS_RESET_CONFIRMATION = 'RESET DB STATS'
logger = getLogger(__name__)


def _can_use_debug_api_console(request) -> bool:
    # API Debug и DB Audit доступны только суперпользователям (в т.ч. при DEBUG=True)
    user = getattr(request, 'user', None)
    return bool(user and user.is_authenticated and user.is_active and user.is_superuser)


def debug_api_console(request):
    if not settings.DEV_PAGES:
        raise Http404

    if not _can_use_debug_api_console(request):
        return HttpResponseForbidden('Forbidden')

    return TemplateResponse(request, 'dev/api_console.html')


def _run_dev_check(label, callback) -> dict:
    started_at = perf_counter()
    try:
        details = callback()
    except Exception as exc:
        return {
            'label': label,
            'status': 'error',
            'duration_ms': round((perf_counter() - started_at) * 1000, 1),
            'details': type(exc).__name__,
        }

    return {
        'label': label,
        'status': 'ok',
        'duration_ms': round((perf_counter() - started_at) * 1000, 1),
        'details': details,
    }


def _check_database() -> str:
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        if cursor.fetchone() != (1,):
            raise DatabaseError('Unexpected database response')

    return connection.vendor


def _check_redis() -> str:
    client = redis.Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        password=settings.REDIS_PASSWORD,
        db=0,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    try:
        client.ping()
        server_version = client.info(section='server').get('redis_version', 'unknown')
    finally:
        client.close()

    return f'server {server_version}, redis-py {redis.__version__}'


def _check_cache() -> str:
    cache = caches['default']
    cache.get('dev-health-check-missing-key')
    return cache.__class__.__name__


def _check_channel_layer() -> str:
    async def send_and_receive():
        layer = get_channel_layer()
        if layer is None:
            raise RuntimeError('Channel layer is not configured')

        channel = await layer.new_channel('dev.health')
        message = {'type': 'dev.health', 'value': 'ok'}
        await layer.send(channel, message)
        if await asyncio.wait_for(layer.receive(channel), timeout=3) != message:
            raise RuntimeError('Unexpected channel layer response')
        return layer.__class__.__name__

    return async_to_sync(send_and_receive)()


def get_dev_health_context() -> dict:
    """Собирает безопасный диагностический снимок без секретов и адресов инфраструктуры"""

    return {
        'system': {
            'environment': settings.ENVIRONMENT,
            'debug': settings.DEBUG,
            'release': os.getenv('RELEASE', 'dvig@sha'),
            'python': python_version(),
            'django': django.get_version(),
        },
        'checks': [
            _run_dev_check('PostgreSQL', _check_database),
            _run_dev_check('Redis / Valkey', _check_redis),
            _run_dev_check('Django cache', _check_cache),
            _run_dev_check('Channels', _check_channel_layer),
        ],
    }


def debug_index(request):
    if not settings.DEV_PAGES:
        raise Http404

    if not _can_use_debug_api_console(request):
        return HttpResponseForbidden('Forbidden')

    context = {**get_dev_health_context(), 'phone_auth_reset_form': DevPhoneAuthResetForm()}
    return TemplateResponse(request, 'dev/index.html', context)


def debug_phone_auth_reset(request):
    if not settings.DEV_PAGES:
        raise Http404
    if not _can_use_debug_api_console(request):
        return HttpResponseForbidden('Forbidden')
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    form = DevPhoneAuthResetForm(request.POST)
    if form.is_valid():
        phone = form.cleaned_data['phone']
        ip = form.cleaned_data['ip']
        try:
            count = reset_phone_auth(phone=phone, ip=ip)
        except RedisError:
            logger.exception('Phone auth reset failed: actor=%s phone=%s ip=%s', request.user.pk, phone, ip or '-')
            form.add_error(None, 'Не удалось завершить сброс. Повторите попытку')
        else:
            logger.info(
                'Phone auth reset: actor=%s phone=%s ip=%s revoked=%s', request.user.pk, phone, ip or '-', count
            )
            messages.success(request, f'Ограничения для {phone} сброшены. Начните вход заново и запросите новый код')
            return redirect('debug-index')

    context = {**get_dev_health_context(), 'phone_auth_reset_form': form}
    return TemplateResponse(request, 'dev/index.html', context, status=400)


def debug_websocket_console(request):
    if not settings.DEV_PAGES:
        raise Http404

    if not _can_use_debug_api_console(request):
        return HttpResponseForbidden('Forbidden')

    return TemplateResponse(request, 'dev/websocket_console.html')


class InstructionsForPvzManagersView(UnfoldSiteViewMixin, TemplateView):
    """База знаний для менеджеров ПВЗ как кастомная страница Unfold.

    Наследование от UnfoldSiteViewMixin добавляет в контекст admin_site.each_context(),
    благодаря чему подгружаются тема, палитра (CSS-переменные --color-*), STYLES/SCRIPTS
    и боковая навигация — без этого шаблон рендерится без стилей Unfold.
    """

    title = 'Инструкция для менеджеров ПВЗ'
    permission_required = ()  # доступ ограничивается staff-гейтом admin_view в urls.py
    template_name = 'admin/instructions_for_pvz_managers.html'


def _staff_news_queryset(user):
    from django.db.models import Q, Exists, OuterRef

    from core.models import StaffNews, StaffNewsRead, StaffNewsStatusChoices

    return (
        StaffNews.objects.filter(status=StaffNewsStatusChoices.SENT, is_active=True)
        .filter(Q(send_to_all=True) | Q(recipients=user))
        .annotate(is_read=Exists(StaffNewsRead.objects.filter(news=OuterRef('pk'), user=user)))
        .select_related('created_by')
        .prefetch_related('images')
        .order_by('-sent_at')
        .distinct()
    )


class StaffNewsListView(UnfoldSiteViewMixin, TemplateView):
    """Мини-блог: архив опубликованных новостей для сотрудников (/admin/staff-news/).

    Показывает все адресованные пользователю новости, включая прочитанные, —
    в отличие от плашки, здесь нет отсечки по дате регистрации: архив можно перечитать.
    """

    title = 'Новости'
    permission_required = ()  # доступ ограничивается staff-гейтом admin_view в urls.py
    template_name = 'admin/staff_news_list.html'
    paginate_by = 10

    def get_news_queryset(self):
        return _staff_news_queryset(self.request.user)

    def get_context_data(self, **kwargs):
        from django.contrib import admin
        from django.core.paginator import Paginator

        from core.models import StaffNews

        context = super().get_context_data(**kwargs)
        paginator = Paginator(self.get_news_queryset(), self.paginate_by)
        page_obj = paginator.get_page(self.request.GET.get('page'))
        context['page_obj'] = page_obj
        context['news_list'] = page_obj.object_list
        context['staff_news_add_url'] = reverse('admin:core_staffnews_add')
        model_admin = admin.site.get_model_admin(StaffNews)
        context['can_add_staff_news'] = model_admin.has_add_permission(self.request)
        context['can_change_staff_news'] = model_admin.has_change_permission(self.request)
        return context


class StaffNewsDetailView(UnfoldSiteViewMixin, DetailView):
    title = 'Новость'
    permission_required = ()
    template_name = 'admin/staff_news_detail.html'
    context_object_name = 'news'

    def get_queryset(self):
        return _staff_news_queryset(self.request.user)

    def get_context_data(self, **kwargs):
        from django.contrib import admin

        from core.models import StaffNews

        context = super().get_context_data(**kwargs)
        context['can_change_staff_news'] = admin.site.get_model_admin(StaffNews).has_change_permission(
            self.request, self.object
        )
        return context


class ProfileView(UnfoldSiteViewMixin, TemplateView):
    """Личный кабинет сотрудника внутри админки Unfold (/admin/profile/).

    Одна страница с тремя независимыми формами (различаются скрытым полем `form`):
      * profile     — ФИО, дата рождения, пол, аватар (ProfileForm по request.user);
      * password    — смена пароля через allauth ChangePasswordForm (старый + новый×2);
      * disconnect  — отвязка соц. аккаунта через allauth DisconnectForm.

    Привязка соц. сетей выполняется штатным flow allauth (provider_login_url
    process='connect') прямо из шаблона, поэтому отдельной обработки не требует.
    """

    title = 'Профиль'
    permission_required = ()  # доступ ограничивается staff-гейтом admin_view в urls.py
    template_name = 'admin/profile.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context.setdefault('profile_form', ProfileForm(instance=user))
        context.setdefault('password_form', UnfoldChangePasswordForm(user=user))
        context['social_accounts'] = SocialAccount.objects.filter(user=user).order_by('provider')
        context['profile_url'] = reverse('admin_profile')
        return context

    def post(self, request, *args, **kwargs):  # noqa: ARG002
        action = request.POST.get('form')

        if action == 'profile':
            form = ProfileForm(request.POST, request.FILES, instance=request.user)
            if form.is_valid():
                form.save()
                messages.success(request, 'Профиль обновлён.')
                return redirect('admin_profile')
            return self.render_to_response(self.get_context_data(profile_form=form))

        if action == 'password':
            form = UnfoldChangePasswordForm(user=request.user, data=request.POST)
            if form.is_valid():
                form.save()
                # Обновляем session hash, чтобы текущая сессия не разлогинилась после смены
                # пароля (по договорённости оставляем вход активным); прочие сессии
                # инвалидируются автоматически, т.к. хэш пароля изменился.
                update_session_auth_hash(request, request.user)
                messages.success(request, 'Пароль изменён.')
                return redirect('admin_profile')
            return self.render_to_response(self.get_context_data(password_form=form))

        if action == 'disconnect':
            form = DisconnectForm(request.POST, request=request)
            if form.is_valid():
                form.save()
                messages.success(request, 'Аккаунт отвязан.')
            else:
                messages.error(request, 'Не удалось отвязать аккаунт: нужен другой способ входа.')
            return redirect('admin_profile')

        return redirect('admin_profile')


def _fetch_dicts(query: str | sql.Composable, params: list | tuple | None = None) -> list[dict]:
    with connection.cursor() as cursor:
        cursor.execute(query, params or [])
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _fetch_one(query: str | sql.Composable, params: list | tuple | None = None) -> dict:
    rows = _fetch_dicts(query, params)
    return rows[0] if rows else {}


def run_vacuum_full_freeze_analyze():
    with connection.cursor() as cursor:
        cursor.execute('VACUUM FULL FREEZE ANALYZE;')


def reset_database_statistics():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_stat_reset();')
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_extension
                WHERE extname = 'pg_stat_statements'
            )
            """
        )
        if cursor.fetchone()[0]:
            cursor.execute('SELECT pg_stat_statements_reset();')


def _pg_stat_statements_context() -> tuple[list[dict], str | None]:
    extension_info = _fetch_one(
        """
        SELECT EXISTS (
            SELECT 1
            FROM pg_extension
            WHERE extname = 'pg_stat_statements'
        ) AS is_enabled
        """
    )
    if not extension_info.get('is_enabled'):
        return [], 'Расширение pg_stat_statements не включено. История медленных запросов недоступна.'

    columns = {
        row['column_name']
        for row in _fetch_dicts(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_name = 'pg_stat_statements'
            """
        )
    }
    total_time_column = 'total_exec_time' if 'total_exec_time' in columns else 'total_time'
    mean_time_column = 'mean_exec_time' if 'mean_exec_time' in columns else 'mean_time'
    if total_time_column not in columns or mean_time_column not in columns:
        return [], 'pg_stat_statements найден, но его схема не похожа на поддерживаемую версию.'

    try:
        return (
            _fetch_dicts(
                sql.SQL(
                    """
                SELECT
                    calls,
                    rows,
                    ROUND({total_time}::numeric, 2) AS total_time_ms,
                    ROUND({mean_time}::numeric, 2) AS mean_time_ms,
                    query
                FROM pg_stat_statements
                WHERE dbid = (
                    SELECT oid
                    FROM pg_database
                    WHERE datname = current_database()
                )
                ORDER BY {total_time} DESC
                LIMIT 30
                """
                ).format(
                    total_time=sql.Identifier(total_time_column),
                    mean_time=sql.Identifier(mean_time_column),
                )
            ),
            None,
        )
    except DatabaseError as exc:
        return [], f'pg_stat_statements недоступен: {exc}'


def get_db_audit_context() -> dict:
    overview = _fetch_one(
        """
        SELECT
            current_database() AS database_name,
            version() AS version,
            pg_size_pretty(pg_database_size(current_database())) AS database_size,
            pg_database_size(current_database()) AS database_bytes,
            COUNT(*) FILTER (WHERE state = 'active') AS active_connections,
            COUNT(*) AS total_connections
        FROM pg_stat_activity
        WHERE datname = current_database()
        """
    )
    table_stats = _fetch_dicts(
        """
        SELECT
            schemaname,
            relname,
            n_live_tup,
            n_dead_tup,
            seq_scan,
            idx_scan,
            last_vacuum,
            last_autovacuum,
            last_analyze,
            last_autoanalyze,
            pg_size_pretty(pg_relation_size(relid)) AS table_size,
            pg_size_pretty(pg_indexes_size(relid)) AS indexes_size,
            pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
            pg_total_relation_size(relid) AS total_bytes
        FROM pg_stat_user_tables
        ORDER BY pg_total_relation_size(relid) DESC
        LIMIT 50
        """
    )
    largest_indexes = _fetch_dicts(
        """
        SELECT
            schemaname,
            relname,
            indexrelname,
            idx_scan,
            idx_tup_read,
            idx_tup_fetch,
            pg_size_pretty(pg_relation_size(indexrelid)) AS index_size,
            pg_relation_size(indexrelid) AS index_bytes
        FROM pg_stat_user_indexes
        ORDER BY pg_relation_size(indexrelid) DESC
        LIMIT 50
        """
    )
    unused_indexes = _fetch_dicts(
        """
        SELECT
            index_stats.schemaname,
            index_stats.relname,
            index_stats.indexrelname,
            index_stats.idx_scan,
            pg_size_pretty(pg_relation_size(index_stats.indexrelid)) AS index_size,
            pg_relation_size(index_stats.indexrelid) AS index_bytes
        FROM pg_stat_user_indexes AS index_stats
        JOIN pg_index AS index_meta ON index_meta.indexrelid = index_stats.indexrelid
        WHERE index_stats.idx_scan = 0
          AND NOT index_meta.indisprimary
          AND NOT index_meta.indisunique
        ORDER BY pg_relation_size(index_stats.indexrelid) DESC
        LIMIT 30
        """
    )
    seq_scan_tables = _fetch_dicts(
        """
        SELECT
            schemaname,
            relname,
            n_live_tup,
            seq_scan,
            idx_scan,
            pg_size_pretty(pg_total_relation_size(relid)) AS total_size
        FROM pg_stat_user_tables
        WHERE n_live_tup > 1000
          AND seq_scan > idx_scan
        ORDER BY seq_scan DESC, n_live_tup DESC
        LIMIT 30
        """
    )
    long_running_queries = _fetch_dicts(
        """
        SELECT
            pid,
            usename,
            state,
            now() - query_start AS duration,
            wait_event_type,
            wait_event,
            query
        FROM pg_stat_activity
        WHERE datname = current_database()
          AND pid <> pg_backend_pid()
          AND state <> 'idle'
        ORDER BY now() - query_start DESC
        LIMIT 30
        """
    )
    blocked_queries = _fetch_dicts(
        """
        SELECT
            pid,
            pg_blocking_pids(pid) AS blocking_pids,
            usename,
            now() - query_start AS duration,
            wait_event_type,
            wait_event,
            query
        FROM pg_stat_activity
        WHERE datname = current_database()
          AND cardinality(pg_blocking_pids(pid)) > 0
        ORDER BY now() - query_start DESC
        LIMIT 30
        """
    )
    slow_queries, slow_queries_warning = _pg_stat_statements_context()

    return {
        'overview': overview,
        'table_stats': table_stats,
        'largest_indexes': largest_indexes,
        'unused_indexes': unused_indexes,
        'seq_scan_tables': seq_scan_tables,
        'long_running_queries': long_running_queries,
        'blocked_queries': blocked_queries,
        'slow_queries': slow_queries,
        'slow_queries_warning': slow_queries_warning,
    }


def debug_db_audit(request):
    if not settings.DEV_PAGES:
        raise Http404

    if not _can_use_debug_api_console(request):
        return HttpResponseForbidden('Forbidden')

    context = get_db_audit_context()
    context['vacuum_confirmation'] = VACUUM_FULL_CONFIRMATION
    context['stats_reset_confirmation'] = STATS_RESET_CONFIRMATION
    return TemplateResponse(request, 'dev/db_audit.html', context)


def debug_db_vacuum_full(request):
    if not settings.DEV_PAGES:
        raise Http404

    if not _can_use_debug_api_console(request):
        return HttpResponseForbidden('Forbidden')

    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    if request.POST.get('confirmation') != VACUUM_FULL_CONFIRMATION:
        messages.error(request, f'Для запуска введите точное подтверждение: {VACUUM_FULL_CONFIRMATION}')
        return redirect('debug-db-audit')

    try:
        run_vacuum_full_freeze_analyze()
    except DatabaseError as exc:
        messages.error(request, f'VACUUM FULL FREEZE ANALYZE завершился ошибкой: {exc}')
    else:
        messages.success(request, 'VACUUM FULL FREEZE ANALYZE успешно выполнен.')

    return redirect('debug-db-audit')


def debug_db_reset_stats(request):
    if not settings.DEV_PAGES:
        raise Http404

    if not _can_use_debug_api_console(request):
        return HttpResponseForbidden('Forbidden')

    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    if request.POST.get('confirmation') != STATS_RESET_CONFIRMATION:
        messages.error(request, f'Для сброса статистики введите точное подтверждение: {STATS_RESET_CONFIRMATION}')
        return redirect('debug-db-audit')

    try:
        reset_database_statistics()
    except DatabaseError as exc:
        messages.error(request, f'Сброс статистики PostgreSQL завершился ошибкой: {exc}')
    else:
        messages.success(request, 'Статистика PostgreSQL сброшена. Новые значения будут копиться с этого момента.')

    return redirect('debug-db-audit')
