"""Tests for handling recipients with a CSPA charge enabled."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from esi.exceptions import HTTPClientError, HTTPServerError

from ..core import add_staff_message, create_staff_ticket
from ..models import (
    DiscordWebhook,
    PendingEveMail,
    Ticket,
    TicketMessage,
)
from ..tasks import collect_mails, is_cspa_charge_error, send_pending_mails
from .utils import (
    create_board_owner,
    create_character,
    create_ticket_direct,
    create_user,
)

TASKS_PATH = "mailboard.tasks"
VIEWS_PATH = "mailboard.views"


def cspa_error():
    data = SimpleNamespace(
        status=None,
        details=None,
        error=(
            'ContactCostNotApproved, details: {"totalCost": 1000000, '
            '"totalCostISK": [20, 1000000], "approvedCost": 0, "approvedCostISK": [20, 0]}'
        ),
    )
    return HTTPServerError(status_code=520, headers={}, data=data)


def mail_header(mail_id, from_id, subject):
    return SimpleNamespace(mail_id=mail_id, from_=from_id, subject=subject, timestamp=timezone.now())


class TestCspaDetection(TestCase):
    def test_detects_esi_cspa_error(self):
        self.assertTrue(is_cspa_charge_error(cspa_error()))

    def test_detects_dict_error_data(self):
        exc = HTTPServerError(
            status_code=520,
            headers={},
            data={"error": "ContactCostNotApproved, details: {}"},
        )
        self.assertTrue(is_cspa_charge_error(exc))

    def test_ignores_other_errors(self):
        self.assertFalse(is_cspa_charge_error(HTTPClientError(400, {}, None)))
        self.assertFalse(is_cspa_charge_error(RuntimeError("boom")))


@patch(f"{TASKS_PATH}.notify_throttled")
@patch(f"{TASKS_PATH}.notify_admins_throttled")
@patch(f"{TASKS_PATH}.requests.post")
@patch(f"{TASKS_PATH}._get_owner_token")
@patch(f"{TASKS_PATH}.esi")
class TestCspaScenarios(TestCase):
    def setUp(self):
        self.owner = create_board_owner(9001, "Board Owner")
        self.client_char = create_character(1101, "Client Char")
        self.staff = create_user(1002, "Staff Member", ["mailboard.board_staff"])
        self.webhook = DiscordWebhook.objects.create(
            name="hook", url="https://discord.example.com/hook", all_categories=True
        )

    def _fail_sending(self, mock_esi):
        mock_esi.client.Mail.PostCharactersCharacterIdMail.return_value.result.side_effect = cspa_error()

    def test_new_mail_confirmation_failure_suspends_ticket(
        self, mock_esi, mock_token, mock_post, mock_admins, mock_notify
    ):
        mock_esi.client.Mail.GetCharactersCharacterIdMail.return_value.result.return_value = [
            mail_header(101, 1101, "Help me")
        ]
        mock_esi.client.Mail.GetCharactersCharacterIdMailMailId.return_value = MagicMock(
            result=MagicMock(return_value=SimpleNamespace(body="Please help"))
        )
        collect_mails()
        ticket = Ticket.objects.get()
        self.assertTrue(PendingEveMail.objects.filter(ticket=ticket).exists())
        self._fail_sending(mock_esi)

        send_pending_mails()

        ticket.refresh_from_db()
        self.assertTrue(ticket.is_suspended)
        self.assertFalse(ticket.is_closed)
        self.assertFalse(PendingEveMail.objects.exists())
        mock_notify.assert_not_called()
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertIn("suspended", payload["embeds"][0]["title"].lower())
        self.assertIn("CSPA", payload["embeds"][0]["description"])

    def test_staff_reply_failure_suspends_ticket_and_notifies_owner(
        self, mock_esi, mock_token, mock_post, mock_admins, mock_notify
    ):
        ticket = create_ticket_direct(self.client_char, source=Ticket.SOURCE_MAIL)
        ticket.assign_to(self.staff)
        TicketMessage.objects.create(
            ticket=ticket, type=TicketMessage.TYPE_STAFF, staff=self.staff, content="Earlier reply"
        )
        add_staff_message(ticket, self.staff, "We are on it")
        self._fail_sending(mock_esi)

        send_pending_mails()

        ticket.refresh_from_db()
        self.assertTrue(ticket.is_suspended)
        self.assertFalse(ticket.is_closed)
        self.assertFalse(PendingEveMail.objects.exists())
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.args[1], self.staff)
        self.assertIn("suspended", mock_notify.call_args.args[3].lower())
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertIn("suspended", payload["embeds"][0]["title"].lower())

    def test_contact_outreach_failure_closes_ticket_and_notifies_initiator(
        self, mock_esi, mock_token, mock_post, mock_admins, mock_notify
    ):
        ticket = create_staff_ticket(
            title="Recruitment",
            target_character=self.client_char,
            user=self.staff,
            content="Hello there",
        )
        self._fail_sending(mock_esi)

        send_pending_mails()

        ticket.refresh_from_db()
        self.assertTrue(ticket.is_suspended)
        self.assertTrue(ticket.is_closed)
        self.assertFalse(PendingEveMail.objects.exists())
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.args[1], self.staff)
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertIn("CSPA", payload["embeds"][0]["description"])

    def _reply(self, ticket, action, content=""):
        self.client.force_login(self.staff)
        return self.client.post(
            reverse("mailboard:api_ticket_reply", args=[ticket.pk]),
            data=json.dumps({"action": action, "content": content}),
            content_type="application/json",
        )

    def test_send_and_close_failure_reopens_suspended_ticket(
        self, mock_esi, mock_token, mock_post, mock_admins, mock_notify
    ):
        ticket = create_ticket_direct(self.client_char, source=Ticket.SOURCE_MAIL)
        response = self._reply(ticket, "send_close", "We fixed it")
        self.assertEqual(response.status_code, 200)
        ticket.refresh_from_db()
        self.assertTrue(ticket.is_closed)
        self.assertEqual(PendingEveMail.objects.filter(ticket=ticket).count(), 2)
        self._fail_sending(mock_esi)

        send_pending_mails()

        ticket.refresh_from_db()
        self.assertTrue(ticket.is_suspended)
        self.assertFalse(ticket.is_closed)
        self.assertFalse(PendingEveMail.objects.exists())
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.args[1], self.staff)
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertIn("reopened", payload["embeds"][0]["description"].lower())

    def test_close_only_failure_stays_closed_and_alerts(
        self, mock_esi, mock_token, mock_post, mock_admins, mock_notify
    ):
        ticket = create_ticket_direct(self.client_char, source=Ticket.SOURCE_MAIL)
        response = self._reply(ticket, "close")
        self.assertEqual(response.status_code, 200)
        ticket.refresh_from_db()
        self.assertTrue(ticket.is_closed)
        self.assertEqual(PendingEveMail.objects.filter(ticket=ticket).count(), 1)
        self._fail_sending(mock_esi)

        send_pending_mails()

        ticket.refresh_from_db()
        self.assertTrue(ticket.is_suspended)
        self.assertTrue(ticket.is_closed)
        self.assertFalse(PendingEveMail.objects.exists())
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.args[1], self.staff)
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertIn("remains closed", payload["embeds"][0]["description"].lower())

    def test_standalone_pending_mail_cspa_is_cancelled_without_retry(
        self, mock_esi, mock_token, mock_post, mock_admins, mock_notify
    ):
        # AccessGuard's mailboard adapter queues mails without a ticket.
        PendingEveMail.objects.create(
            recipient=self.client_char,
            subject="Discord account disabled",
            content="Your Discord account was disabled",
        )
        self._fail_sending(mock_esi)

        send_pending_mails()

        self.assertFalse(PendingEveMail.objects.exists())
        self.assertEqual(mock_esi.client.Mail.PostCharactersCharacterIdMail.call_count, 1)
        mock_admins.assert_called_once()
        message = mock_admins.call_args.kwargs["message"]
        self.assertIn("CSPA", message)
        self.assertNotIn("not linked to a ticket", message)
        mock_notify.assert_not_called()
        mock_post.assert_not_called()


class TestSuspendedTicketBehaviour(TestCase):
    def setUp(self):
        self.staff = create_user(1002, "Staff Member", ["mailboard.board_staff"])
        self.creator = create_character(1101, "Client Char")
        self.ticket = create_ticket_direct(self.creator)
        Ticket.objects.filter(pk=self.ticket.pk).update(is_suspended=True)
        self.ticket.refresh_from_db()

    def _reply(self, action, content=""):
        return self.client.post(
            reverse("mailboard:api_ticket_reply", args=[self.ticket.pk]),
            data=json.dumps({"action": action, "content": content}),
            content_type="application/json",
        )

    def test_send_and_send_close_are_disabled(self):
        self.client.force_login(self.staff)
        for action in ("send", "send_close"):
            response = self._reply(action, "Hello")
            self.assertEqual(response.status_code, 400)
            self.assertFalse(self.ticket.messages.filter(type=TicketMessage.TYPE_STAFF).exists())
            self.assertFalse(PendingEveMail.objects.exists())

    def test_internal_note_still_allowed(self):
        self.client.force_login(self.staff)
        response = self._reply("note", "Internal only")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.ticket.messages.filter(type=TicketMessage.TYPE_NOTE).exists())
        self.assertFalse(PendingEveMail.objects.exists())

    def test_closing_does_not_send_closing_mail(self):
        self.client.force_login(self.staff)
        response = self._reply("close")
        self.assertEqual(response.status_code, 200)
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.is_closed)
        self.assertTrue(self.ticket.is_suspended)
        self.assertFalse(PendingEveMail.objects.exists())

    @patch(f"{TASKS_PATH}.notify_admins_throttled")
    @patch(f"{TASKS_PATH}._get_owner_token")
    @patch(f"{TASKS_PATH}.esi")
    def test_incoming_reply_to_suspended_ticket_is_ignored_and_logged(self, mock_esi, mock_token, mock_notify):
        create_board_owner(9001, "Board Owner")
        mock_esi.client.Mail.GetCharactersCharacterIdMail.return_value.result.return_value = [
            mail_header(102, 1101, f"Re: {self.ticket.mail_tag} Test ticket")
        ]
        with self.assertLogs(level="WARNING") as logs:
            collect_mails()
        self.assertEqual(self.ticket.messages.count(), 1)
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.is_suspended)
        self.assertFalse(self.ticket.is_closed)
        self.assertTrue(any("suspended" in line.lower() for line in logs.output))
        mock_esi.client.Mail.GetCharactersCharacterIdMailMailId.assert_not_called()

    @patch(f"{TASKS_PATH}.notify_admins_throttled")
    @patch(f"{TASKS_PATH}._get_owner_token")
    @patch(f"{TASKS_PATH}.esi")
    def test_incoming_reply_to_closed_suspended_ticket_does_not_reopen(self, mock_esi, mock_token, mock_notify):
        Ticket.objects.filter(pk=self.ticket.pk).update(is_closed=True)
        create_board_owner(9001, "Board Owner")
        mock_esi.client.Mail.GetCharactersCharacterIdMail.return_value.result.return_value = [
            mail_header(103, 1101, f"Re: {self.ticket.mail_tag} Test ticket")
        ]
        collect_mails()
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.is_closed)
        self.assertTrue(self.ticket.is_suspended)
        self.assertEqual(self.ticket.messages.count(), 1)
