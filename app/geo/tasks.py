import tempfile
import subprocess

from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from celery import shared_task
from celery.utils.log import get_task_logger

from .services.geoip import get_geoip2


logger = get_task_logger(__name__)


def _build_geoipupdate_config() -> str:
    account_id = str(settings.GEOIPUPDATE_ACCOUNT_ID or '').strip()
    license_key = str(settings.GEOIPUPDATE_LICENSE_KEY or '').strip()
    edition_ids = settings.GEOIPUPDATE_EDITION_IDS
    database_directory = Path(settings.GEOIP_PATH)

    if not account_id:
        raise ImproperlyConfigured('GEOIPUPDATE_ACCOUNT_ID is required')
    if not license_key:
        raise ImproperlyConfigured('GEOIPUPDATE_LICENSE_KEY is required')
    if not edition_ids:
        raise ImproperlyConfigured('GEOIPUPDATE_EDITION_IDS must contain at least one edition')

    database_directory.mkdir(parents=True, exist_ok=True)

    return '\n'.join(
        [
            f'AccountID {account_id}',
            f'LicenseKey {license_key}',
            f'EditionIDs {" ".join(edition_ids)}',
            f'DatabaseDirectory {database_directory}',
            'PreserveFileTimes 1',
            '',
        ]
    )


@shared_task(ignore_result=True)
def update_geoip_databases(force: bool = False) -> None:
    """Обновление MaxMind GeoIP базы данных через geoipupdate"""

    if not force and not settings.GEOIPUPDATE_ENABLED:
        logger.info('GeoIP update skipped because GEOIPUPDATE_ENABLED is disabled')
        return

    config_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False) as config_file:
            config_file.write(_build_geoipupdate_config())
            config_path = Path(config_file.name)

        result = subprocess.run(
            [settings.GEOIPUPDATE_BIN, '-f', str(config_path)],
            capture_output=True,
            check=False,
            text=True,
            timeout=settings.GEOIPUPDATE_TIMEOUT,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f'geoipupdate binary not found: {settings.GEOIPUPDATE_BIN}') from error
    finally:
        if config_path:
            config_path.unlink(missing_ok=True)

    license_key = str(settings.GEOIPUPDATE_LICENSE_KEY or '').strip()
    stdout = result.stdout.strip()
    stderr = result.stderr.strip()
    if license_key:
        stdout = stdout.replace(license_key, '<redacted>')
        stderr = stderr.replace(license_key, '<redacted>')
    if stdout:
        logger.info('geoipupdate stdout: %s', stdout)
    if stderr:
        logger.warning('geoipupdate stderr: %s', stderr)

    if result.returncode != 0:
        detail = (stderr or stdout or 'no diagnostic output')[-1000:]
        raise RuntimeError(f'geoipupdate failed with exit code {result.returncode}: {detail}')

    get_geoip2()
    logger.info('GeoIP databases updated in %s', settings.GEOIP_PATH)
