"""Единое представление сообщения для REST и WebSocket"""

from .models import ChatMessageEventChoices


def serialize_message(message, *, room) -> dict:
    """Сериализует загруженное сообщение без пересчёта роли отправителя"""

    def name(item):
        user = item.sender
        if user is None:
            return None
        if item.sender_role == 'seller' and room.seller_id:
            return room.seller.name
        return user.get_full_name() or user.username or str(user.pk)

    return {
        'id': message.pk,
        'room_id': message.room_id,
        'position': message.position,
        'kind': message.kind,
        'message_type': message.message_type,
        'event_type': message.event_type,
        'order_id': room.order_id if message.event_type == ChatMessageEventChoices.ORDER_CREATED else None,
        'sender_id': message.sender_id,
        'sender_name': name(message),
        'sender_role': message.sender_role,
        'text': message.text,
        'created_at': message.created_at.isoformat(),
        'reply_to': {
            'id': message.reply_to_id,
            'sender_id': message.reply_to.sender_id,
            'sender_name': name(message.reply_to),
            'text': message.reply_to.text,
        }
        if message.reply_to_id
        else None,
        'attachments': [
            {
                'id': a.pk,
                'attachment_type': a.attachment_type,
                'original_name': a.original_name,
                'file_size': a.file_size,
                'mime_type': a.mime_type,
                'url': a.file.url,
                'created_at': a.created_at.isoformat(),
            }
            for a in message.attachments.all()
        ],
    }
