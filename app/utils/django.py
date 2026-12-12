from pathlib import Path


def discover_apps(base_dir: Path, parent: str, *, exclude: set[str] | None = None) -> list[str]:
    """Возвращает список приложений из модуля parent

    exclude — множество имён директорий, которые нужно пропустить.
    """

    exclude: set = exclude or set()

    app_dir: Path = base_dir / parent
    if not app_dir.exists():
        return []

    apps: list[str] = []
    for item in sorted(app_dir.iterdir()):
        if not item.is_dir() or item.name.startswith(('_', '.')) or item.name in exclude:
            continue

        # Считаем django app только пакет с __init__.py и apps.py/models.py
        has_init: bool = (item / '__init__.py').exists()
        has_django_markers: bool = (item / 'apps.py').exists() or (item / 'models.py').exists()
        if has_init and has_django_markers:
            apps.append(f'{parent}.{item.name}')

    return apps


def insert_middleware_after(middlewares: list[str], target: str, new: str) -> list[str]:
    """Вставляет middleware после target. Если new уже есть в списке - сначала удаляет его, чтобы не было дублей"""

    middlewares: list[str] = [item for item in middlewares if item != new]

    try:
        index: int = middlewares.index(target)
    except ValueError as exc:
        raise RuntimeError(f'Middleware {target!r} not found') from exc

    middlewares.insert(index + 1, new)
    return middlewares
