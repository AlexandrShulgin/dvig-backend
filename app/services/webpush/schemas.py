from datetime import datetime

from common.schemas import BaseSchema


class PushSubscriptionKeys(BaseSchema):
    p256dh: str
    auth: str


class PushSubscribeSchema(BaseSchema):
    endpoint: str
    # expirationTime или str | None, в зависимости от формата, разобраться
    expirationTime: int | None = None  # noqa: N815
    keys: PushSubscriptionKeys
    extra_data: dict | None = None


class PushUnsubscribeSchema(BaseSchema):
    endpoint: str


class OSFamilySchema(BaseSchema):
    id: int
    name: str


class BrowserFamilySchema(BaseSchema):
    id: int
    name: str


class DeviceBrandSchema(BaseSchema):
    id: int
    name: str


class UserSubscriptionSchema(BaseSchema):
    id: int
    device_type: int
    os_family: OSFamilySchema | None
    browser_family: BrowserFamilySchema | None
    device_brand: DeviceBrandSchema | None
    endpoint: str
    created_at: datetime
    updated_at: datetime
    is_active: bool
