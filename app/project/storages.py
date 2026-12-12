from logging import getLogger

from django.conf import settings
from django.utils.functional import cached_property
from django.utils.deconstruct import deconstructible
from django.core.files.storage import Storage
from django.contrib.staticfiles.storage import ManifestFilesMixin

import boto3

from storages.utils import clean_name
from botocore.config import Config
from storages.backends.s3boto3 import S3Boto3Storage


class PublicStorageMixin:
    access_key = settings.AWS_ACCESS_KEY_ID
    secret_key = settings.AWS_SECRET_ACCESS_KEY
    bucket_name = settings.AWS_STORAGE_BUCKET_NAME
    default_acl = 'public-read'
    querystring_auth = False

    url_protocol, custom_domain = settings.S3_PUBLIC_BASE_URL.split('//', 1)


@deconstructible
class StaticStorage(PublicStorageMixin, S3Boto3Storage):
    location = 'static'


@deconstructible
class PublicMediaStorage(PublicStorageMixin, S3Boto3Storage):
    location = 'media'
    file_overwrite = False


# Backward-compatible name for existing imports.
MediaStorage = PublicMediaStorage


@deconstructible
class StaticManifestS3Storage(ManifestFilesMixin, PublicStorageMixin, S3Boto3Storage):
    """Хранилище статики с манифестом и S3 backend"""

    location = 'static'
    manifest_name = f'staticfiles-{settings.ENVIRONMENT}.json'
    file_overwrite = True
    manifest_strict = True

    object_parameters = settings.AWS_S3_OBJECT_PARAMETERS or {'CacheControl': 'no-cache, no-store, must-revalidate'}

    def __init__(self, *args, **kwargs):
        self._logger = getLogger('project.storages')
        super().__init__(*args, **kwargs)

        if not self.hashed_files:
            self._logger.warning(
                'Manifest %s is empty or could not be loaded. Run collectstatic to regenerate the manifest.',
                self.manifest_name,
            )

    def read_manifest(self):
        try:
            return super().read_manifest()
        except Exception as exc:
            self._logger.error('Failed to read manifest %s: %s', self.manifest_name, exc, exc_info=True)
            raise

    def get_object_parameters(self, name: str) -> dict:
        params = super().get_object_parameters(name)

        # Манифест не должен агрессивно кешироваться, а хешированные файлы можно кешировать надолго
        if name.endswith(self.manifest_name):
            params['CacheControl'] = 'no-cache, no-store, must-revalidate'

        return params


@deconstructible
class PrivateMediaStorage(S3Boto3Storage):
    access_key = settings.AWS_PRIVATE_ACCESS_KEY_ID
    secret_key = settings.AWS_PRIVATE_SECRET_ACCESS_KEY
    bucket_name = settings.AWS_PRIVATE_STORAGE_BUCKET_NAME
    endpoint_url = settings.AWS_PRIVATE_S3_ENDPOINT_URL
    region_name = settings.AWS_PRIVATE_S3_REGION_NAME
    signature_version = settings.AWS_PRIVATE_S3_SIGNATURE_VERSION
    addressing_style = settings.AWS_PRIVATE_S3_ADDRESSING_STYLE
    location = settings.AWS_PRIVATE_STORAGE_PREFIX
    custom_domain = False
    default_acl = 'private'
    file_overwrite = False
    querystring_auth = True

    @cached_property
    def public_url_client(self):
        return boto3.client(
            service_name='s3',
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            endpoint_url=settings.AWS_PRIVATE_S3_PUBLIC_ENDPOINT_URL,
            region_name=self.region_name,
            config=Config(
                signature_version=self.signature_version,
                s3={'addressing_style': self.addressing_style},
            ),
        )

    def url(self, name: str | None, parameters=None, expire=None, http_method=None) -> str:
        if not settings.AWS_PRIVATE_S3_PUBLIC_ENDPOINT_URL:
            return super().url(name=name, parameters=parameters, expire=expire, http_method=http_method)

        params: dict = parameters.copy() if parameters else {}
        params['Bucket'] = self.bucket_name
        params['Key'] = self._normalize_name(clean_name(name))

        return self.public_url_client.generate_presigned_url(
            'get_object', Params=params, ExpiresIn=expire or self.querystring_expire, HttpMethod=http_method
        )


public_media_storage = PublicMediaStorage()
public_media_direct_storage = PublicMediaStorage(custom_domain=None, endpoint_url=settings.AWS_S3_PUBLIC_ENDPOINT_URL)
private_media_storage = PrivateMediaStorage()


class MailboxAttachmentStorage(Storage):
    """Пишет новые почтовые вложения приватно и читает старые из public storage"""

    def _open(self, name, mode='rb'):
        storage = private_media_storage if private_media_storage.exists(name) else public_media_storage
        return storage.open(name, mode)

    def _save(self, name, content):
        return private_media_storage.save(name, content)

    def exists(self, name):
        return private_media_storage.exists(name) or public_media_storage.exists(name)

    def delete(self, name):
        if private_media_storage.exists(name):
            private_media_storage.delete(name)
        if public_media_storage.exists(name):
            public_media_storage.delete(name)

    def size(self, name):
        storage = private_media_storage if private_media_storage.exists(name) else public_media_storage
        return storage.size(name)

    def url(self, name):
        storage = private_media_storage if private_media_storage.exists(name) else public_media_storage
        return storage.url(name)

    def get_modified_time(self, name):
        storage = private_media_storage if private_media_storage.exists(name) else public_media_storage
        return storage.get_modified_time(name)


mailbox_attachment_storage = MailboxAttachmentStorage()


def get_private_file_url(file, expire: int = 60 * 60) -> str | None:
    """Вернуть кратковременный подписанный URL для файла, хранящегося в приватном хранилище"""

    file_name = getattr(file, 'name', file)
    if not file_name:
        return None

    return private_media_storage.url(name=str(file_name), expire=expire)
