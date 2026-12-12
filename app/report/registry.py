from utils.registry import Registry

from .wrapper import ReportWrapper, ReportConfigError


_report_registry: Registry[ReportWrapper] = Registry(
    base_cls=ReportWrapper,
    config_error=ReportConfigError,
    module_suffix='reports',
    slug_label='Report',
)


def register_report(report_cls: type[ReportWrapper] | None = None, *, slug: str | None = None):
    """Регистрирует отчет для запуска из админки."""

    return _report_registry.register(report_cls, slug=slug)


def autodiscover_report_modules():
    """Импортирует reports.py из установленных Django-приложений."""

    _report_registry.autodiscover()


def get_registered_reports() -> dict[str, type[ReportWrapper]]:
    return _report_registry.get_all()


def get_registered_report(slug: str) -> type[ReportWrapper]:
    return _report_registry.get(slug)
