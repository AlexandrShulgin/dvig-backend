import logging

from common.exceptions import APIError

from .models import UserSubscription
from .schemas import PushSubscribeSchema, PushUnsubscribeSchema, UserSubscriptionSchema
from .services import subscribe_user, unsubscribe_user

from ninja_extra import route, api_controller
from ninja.security import django_auth


logger = logging.getLogger(__name__)


@api_controller('/webpush', tags=['webpush'])
class WebPushController:
    @route.get(
        path='subscribes',
        response=list[UserSubscriptionSchema],
        summary='Список подписок WEB Push API',
        auth=django_auth,
    )
    def get_subscribes(self, request):
        if not request.user.is_authenticated:
            raise APIError(message='Authentication required', status_code=401)

        return UserSubscription.objects.filter(user=request.user).select_related(
            'os_family', 'browser_family', 'device_brand'
        )

    @route.post(
        path='subscribe',
        response={200: dict, 400: dict, 401: dict},
        summary='Подписаться на уведомления WEB Push API',
        auth=django_auth,
    )
    def post_subscribe(self, request, data: PushSubscribeSchema):
        if not request.user.is_authenticated:
            raise APIError(message='Authentication required', status_code=401)

        try:
            subscribe_user(
                user=request.user,
                endpoint=data.endpoint,
                auth=data.keys.auth,
                p256dh=data.keys.p256dh,
                user_agent_str=request.headers.get('User-Agent', ''),
                extra_data=data.extra_data,
            )
        except Exception as error:
            logger.exception('Failed to create subscription')
            raise APIError(message='Failed to create subscription', status_code=400) from error
        return 200, {'detail': 'Subscribed successfully'}

    @route.post(
        path='unsubscribe',
        response={200: dict, 401: dict, 404: dict},
        summary='Отписаться от уведомлений WEB Push API',
        auth=django_auth,
    )
    def post_unsubscribe(self, request, data: PushUnsubscribeSchema):
        if not request.user.is_authenticated:
            raise APIError(message='Authentication required', status_code=401)

        try:
            unsubscribe_user(user=request.user, endpoint=data.endpoint)
        except UserSubscription.DoesNotExist as error:
            raise APIError(message='Subscription not found', status_code=404) from error
        return 200, {'detail': 'Unsubscribed successfully'}
