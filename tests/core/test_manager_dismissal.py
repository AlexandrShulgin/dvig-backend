from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.admin.models import CHANGE, LogEntry

from pickup.models import PickupPointMembership
from pickup.permissions import (
    PickupPointPermission,
    PickupPointRoleChoices,
    has_pickup_point_permission,
    PickupPointMembershipStatusChoices,
)
from tests.pickup.test_app import PickupTestMixin


User = get_user_model()


class ManagerDismissalTests(PickupTestMixin, TestCase):
    def setUp(self):
        self.admin = self.create_user(1, staff=True, superuser=True)
        self.owner = self.create_user(2, staff=True)
        self.manager = self.create_user(3, staff=True)
        self.city = self.create_city()
        self.point = self.create_pickup_point(self.owner, self.city)
        self.membership = PickupPointMembership.objects.create(
            user=self.manager,
            pickup_point=self.point,
            role=PickupPointRoleChoices.MANAGER,
            extra_permissions=[PickupPointPermission.STAFF_MANAGE],
        )
        self.url = reverse('admin:core_user_dismiss_manager', args=(self.manager.pk,))
        self.client.force_login(self.admin)

    def dismiss(self, url=None):
        return self.client.post(url or self.url, {'_form_submitted': 'on'}, secure=True)

    def test_dismissal_revokes_all_memberships_and_staff_access_but_preserves_account(self):
        other_point = self.create_pickup_point(self.owner, self.city, index=2)
        invitation = PickupPointMembership.objects.create(
            user=self.manager,
            pickup_point=other_point,
            role=PickupPointRoleChoices.ADMIN,
            status=PickupPointMembershipStatusChoices.INVITED,
        )
        password = self.manager.password
        response = self.dismiss()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['HX-Redirect'], reverse('admin:core_user_change', args=(self.manager.pk,)))
        self.manager.refresh_from_db()
        self.assertFalse(self.manager.is_staff)
        self.assertTrue(self.manager.is_active)
        self.assertEqual(self.manager.password, password)
        for membership in (self.membership, invitation):
            membership.refresh_from_db()
            self.assertFalse(membership.is_active)
            self.assertEqual(membership.status, PickupPointMembershipStatusChoices.SUSPENDED)
        self.assertFalse(has_pickup_point_permission(self.manager, self.point, PickupPointPermission.STAFF_MANAGE))
        self.assertTrue(
            LogEntry.objects.filter(user=self.admin, object_id=str(self.manager.pk), action_flag=CHANGE).exists()
        )

    def test_existing_manager_session_loses_admin_access(self):
        manager_client = Client()
        manager_client.force_login(self.manager)
        self.dismiss()

        response = manager_client.get(reverse('admin:index'), secure=True)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('admin:login'), response.url)
        self.assertEqual(int(manager_client.session['_auth_user_id']), self.manager.pk)

    def test_get_only_renders_confirmation(self):
        response = self.client.get(self.url, secure=True)

        self.assertContains(response, 'Уволить менеджера?')
        self.manager.refresh_from_db()
        self.membership.refresh_from_db()
        self.assertTrue(self.manager.is_staff)
        self.assertEqual(self.membership.status, PickupPointMembershipStatusChoices.ACTIVE)

    def test_button_is_visible_on_user_card_and_hidden_after_dismissal(self):
        url = reverse('admin:core_user_change', args=(self.manager.pk,))
        self.assertContains(self.client.get(url, secure=True), 'Уволить менеджера')

        self.dismiss()

        self.assertNotContains(self.client.get(url, secure=True), 'Уволить менеджера')

    def test_post_requires_confirmation_and_csrf(self):
        response = self.client.post(self.url, secure=True)
        self.assertContains(response, 'Уволить менеджера?')
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        response = csrf_client.post(self.url, {'_form_submitted': 'on'}, secure=True)
        self.assertEqual(response.status_code, 403)
        self.manager.refresh_from_db()
        self.assertTrue(self.manager.is_staff)

    def test_staff_with_change_user_permission_cannot_dismiss(self):
        self.owner.user_permissions.add(Permission.objects.get(codename='change_user', content_type__app_label='core'))
        self.client.force_login(self.owner)

        response = self.dismiss()

        self.assertEqual(response.status_code, 403)
        self.manager.refresh_from_db()
        self.assertTrue(self.manager.is_staff)

    def test_owner_superuser_and_self_are_protected(self):
        for user in (self.owner, self.admin):
            with self.subTest(user=user.pk):
                response = self.dismiss(reverse('admin:core_user_dismiss_manager', args=(user.pk,)))
                self.assertEqual(response.status_code, 403)
                user.refresh_from_db()
                self.assertTrue(user.is_staff)

    def test_staff_without_membership_can_be_dismissed(self):
        self.membership.delete()

        self.assertEqual(self.dismiss().status_code, 200)
        self.manager.refresh_from_db()
        self.assertFalse(self.manager.is_staff)

    def test_membership_is_revoked_even_when_staff_access_already_disabled(self):
        self.manager.is_staff = False
        self.manager.save(update_fields=['is_staff'])

        self.assertEqual(self.dismiss().status_code, 200)
        self.membership.refresh_from_db()
        self.assertEqual(self.membership.status, PickupPointMembershipStatusChoices.SUSPENDED)

    def test_repeated_dismissal_is_denied_without_changing_account(self):
        self.dismiss()

        self.assertEqual(self.dismiss().status_code, 403)
        self.manager.refresh_from_db()
        self.assertTrue(self.manager.is_active)

    def test_failure_rolls_back_membership_changes(self):
        with patch('core.admin.User.save', side_effect=RuntimeError('save failed')):
            with self.assertRaisesMessage(RuntimeError, 'save failed'):
                self.dismiss()

        self.manager.refresh_from_db()
        self.membership.refresh_from_db()
        self.assertTrue(self.manager.is_staff)
        self.assertTrue(self.membership.is_active)
        self.assertEqual(self.membership.status, PickupPointMembershipStatusChoices.ACTIVE)
