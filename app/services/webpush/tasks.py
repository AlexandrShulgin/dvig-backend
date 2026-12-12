from celery import shared_task


@shared_task(ignore_result=True)
def send_user_push_task(user_id: int, payload: dict) -> None:
    from services.webpush.services import send_user_push

    send_user_push(user_id, payload)


@shared_task(ignore_result=True)
def send_webpush_mailing_task(mailing_id: int) -> None:
    from services.webpush.services import send_webpush_mailing

    send_webpush_mailing(mailing_id)
