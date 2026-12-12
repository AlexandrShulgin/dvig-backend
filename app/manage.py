#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""

import os
import sys
import platform

from pathlib import Path
from contextlib import suppress


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# Фикс для Windows: задаём корректную директорию для метрик prometheus_client
if platform.system() == 'Windows':
    metrics_dir = Path(__file__).resolve().parent / '.prometheus_metrics'
    os.environ['PROMETHEUS_MULTIPROC_DIR'] = str(metrics_dir)

    metrics_dir.mkdir(parents=True, exist_ok=True)
    for file_path in metrics_dir.iterdir():
        if file_path.suffix == '.db':
            with suppress(PermissionError):
                file_path.unlink()


def main():
    """Run administrative tasks."""
    os.environ.setdefault(key='DJANGO_SETTINGS_MODULE', value='project.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            'available on your PYTHONPATH environment variable? Did you '
            'forget to activate a virtual environment?'
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
