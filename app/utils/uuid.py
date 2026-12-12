from uuid import UUID
from hashlib import md5
from secrets import token_hex


def java_name_uuid_from_bytes(data: bytes) -> str:
    return str(UUID(bytes=md5(data).digest(), version=3))


def get_fake_android_id() -> bytes:
    return token_hex(8).encode('utf8')


def get_fake_android_uuid3() -> str:
    return java_name_uuid_from_bytes(data=get_fake_android_id())
