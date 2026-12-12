from django.test import TestCase

from pickup import issue_services
from pickup.models import (
    PickupIssueSession,
    PickupIssueSessionStatusChoices as Status,
)
from pickup.issue_services import IssueSessionError


class IssueSessionGuardTests(TestCase):
    @staticmethod
    def _session(status):
        return PickupIssueSession(status=status)

    def test_charge_requires_awaiting_payment(self):
        with self.assertRaises(IssueSessionError):
            issue_services.charge_session_with_card(self._session(Status.PAID), card=None)

    def test_payment_link_requires_active_session(self):
        with self.assertRaises(IssueSessionError):
            issue_services.create_session_payment_link(self._session(Status.DRAFT))

    def test_complete_requires_paid(self):
        with self.assertRaises(IssueSessionError):
            issue_services.complete_issue(self._session(Status.AWAITING_PAYMENT), manager=None)

    def test_cancel_is_noop_for_closed_session(self):
        session = self._session(Status.COMPLETED)
        result = issue_services.cancel_session(session)
        self.assertEqual(result.status, Status.COMPLETED)
