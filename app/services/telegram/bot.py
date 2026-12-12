from aiogram import Router, Dispatcher
from asgiref.sync import sync_to_async
from aiogram.types import Message
from aiogram.filters import Command, CommandObject
from aiogram.methods import SendMessage


def build_dispatcher() -> Dispatcher:
    """Создаём независимый router без локального FSM и фоновых задач"""

    router = Router(name='telegram_commands')

    @router.message(Command('start', 'help'))
    async def start(message: Message):
        return SendMessage(
            chat_id=message.chat.id,
            message_thread_id=message.message_thread_id,
            text='Я работаю, а ты?',
        )

    @router.message(Command('id'))
    async def show_id(message: Message):
        user_id = message.from_user.id if message.from_user else None
        return SendMessage(
            chat_id=message.chat.id,
            message_thread_id=message.message_thread_id,
            text=f'Твои ID: {user_id}\n\nID чата: {message.chat.id}\nID треда: {message.message_thread_id}\n',
        )

    @router.message(Command('health', 'order', 'queue'))
    async def admin_command(message: Message, command: CommandObject):
        from .commands import health, is_admin, queue_status, order_details

        user_id = message.from_user.id if message.from_user else None
        allowed = await sync_to_async(is_admin)(user_id, message.chat.id, message.chat.type)
        if not allowed:
            text = 'Доступ запрещён'
        else:
            try:
                if command.command == 'health':
                    text = await sync_to_async(health)()
                elif command.command == 'queue':
                    text = await sync_to_async(queue_status)()
                else:
                    text = await sync_to_async(order_details)((command.args or '').strip())
            except Exception:
                text = 'Не удалось выполнить команду'
        return SendMessage(chat_id=message.chat.id, message_thread_id=message.message_thread_id, text=text)

    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.include_router(router)
    return dispatcher
