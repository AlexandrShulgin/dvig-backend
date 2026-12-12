from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone
from django.core.management.color import no_style
from django.db.migrations.executor import MigrationExecutor

from core.models import User


class UnifiedMessagesMigrationTests(TransactionTestCase):
    previous = [('chat', '0009_chatroom_is_active')]
    current = [('chat', '0010_unified_messages_and_read_positions')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_merge_preserves_user_ids_replies_attachments_and_chronology(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.previous)
        apps = executor.loader.project_state(self.previous).apps
        user = User.objects.create_user(username='migration-user', phone='+79990000301')
        room = apps.get_model('chat', 'ChatRoom').objects.create(customer_id=user.pk, room_type='support')
        message_model = apps.get_model('chat', 'ChatMessage')
        system_model = apps.get_model('chat', 'ChatSystemMessage')
        first = message_model.objects.create(
            id=1000, room_id=room.pk, sender_id=user.pk, text='Вопрос', read_at=timezone.now()
        )
        system_model.objects.create(id=1000, room_id=room.pk, message_type='warn', text='Система')
        reply = message_model.objects.create(
            id=1001, room_id=room.pk, sender_id=user.pk, text='Цитата', reply_to_id=first.pk
        )
        attachment = apps.get_model('chat', 'ChatAttachment').objects.create(
            message_id=first.pk,
            file='chat/kept.txt',
            original_name='kept.txt',
            file_size=3,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(self.current)
        apps = executor.loader.project_state(self.current).apps
        messages = apps.get_model('chat', 'ChatMessage')
        history = list(messages.objects.filter(room_id=room.pk).order_by('position'))
        self.assertEqual([m.text for m in history], ['Вопрос', 'Система', 'Цитата'])
        self.assertEqual([m.position for m in history], [1, 2, 3])
        self.assertEqual(messages.objects.get(pk=reply.pk).reply_to_id, first.pk)
        self.assertEqual(apps.get_model('chat', 'ChatAttachment').objects.get(pk=attachment.pk).message_id, first.pk)
        self.assertEqual(history[0].sender_role, 'customer')
        state = apps.get_model('chat', 'ChatRoom').objects.get(pk=room.pk)
        self.assertEqual(
            (state.last_message_position, state.customer_read_position, state.seller_read_position), (3, 0, 0)
        )
        self.assertEqual(state.last_message_at, history[-1].created_at)
        # Django must still own and discover the sequence after imports with explicit IDs.
        messages.objects.create(id=10000, room_id=room.pk, position=4, kind='user', sender_id=user.pk, text='Импорт')
        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(no_style(), [messages]):
                cursor.execute(sql)
        newer = messages.objects.create(
            room_id=room.pk, position=5, kind='user', sender_id=user.pk, text='После импорта'
        )
        self.assertGreater(newer.pk, 10000)
        MigrationExecutor(connection).migrate(self.previous)
        self.assertEqual(message_model.objects.get(pk=reply.pk).reply_to_id, first.pk)
        self.assertEqual(list(system_model.objects.values_list('text', flat=True)), ['Система'])
        MigrationExecutor(connection).migrate(self.current)
        self.assertEqual(messages.objects.filter(room_id=room.pk).count(), 5)
