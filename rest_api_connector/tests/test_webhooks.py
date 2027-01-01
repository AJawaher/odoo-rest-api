import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests

from odoo import Command, fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

POST = "odoo.addons.rest_api_connector.models.rest_api_webhook.requests.post"


def fake_response(status):
    response = MagicMock()
    response.status_code = status
    response.ok = 200 <= status < 300
    response.text = "" if response.ok else "server error"
    return response


@tagged("post_install", "-at_install")
class TestWebhooks(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webhook = cls.env["rest.api.webhook"].create({
            "name": "Partners to CRM",
            "model_id": cls.env["ir.model"]._get_id("res.partner"),
            "url": "https://example.test/hook",
            "user_id": cls.env.ref("base.user_admin").id,
            "on_create": True, "on_write": True, "on_unlink": True,
            "field_ids": [Command.set([cls.env["ir.model.fields"]._get("res.partner", "name").id])],
        })
        cls.Event = cls.env["rest.api.webhook.event"]

    def setUp(self):
        super().setUp()
        # base_automation removes its model patches when a rule is deleted, and a
        # test rollback restores the rule but not the patch: re-install them so
        # every test starts from the state stored in the database.
        Automation = self.env["base.automation"]
        Automation._unregister_hook()
        Automation._register_hook()

    def _events(self, event=None):
        domain = [("webhook_id", "=", self.webhook.id)]
        if event:
            domain.append(("event", "=", event))
        return self.Event.search(domain)

    def test_automation_rules_are_created(self):
        self.assertEqual(set(self.webhook.automation_ids.mapped("trigger")), {"on_create_or_write", "on_unlink"})

    def test_create_update_delete_are_queued(self):
        partner = self.env["res.partner"].create({"name": "Hook Test"})
        created = self._events("create")
        self.assertEqual(len(created), 1)
        self.assertEqual(created.payload["data"], {"id": partner.id, "name": "Hook Test"})
        self.assertEqual(created.payload["model"], "res.partner")
        # an update before the creation is sent is merged into it
        partner.name = "Hook Test 2"
        self.assertFalse(self._events("write"))
        self.assertEqual(created.payload["data"]["name"], "Hook Test 2")
        # once delivered, an update is a separate event (and repeated updates coalesce)
        created.write({"state": "done", "attempts": 1})
        partner.name = "Hook Test 3"
        partner.name = "Hook Test 4"
        written = self._events("write")
        self.assertEqual(len(written), 1)
        self.assertEqual(written.payload["data"]["name"], "Hook Test 4")
        partner_id = partner.id
        partner.unlink()
        self.assertEqual(self._events("unlink").res_id, partner_id)

    def test_disabled_events_are_not_queued(self):
        self.webhook.on_write = False
        partner = self.env["res.partner"].create({"name": "Hook Test"})
        partner.name = "changed"
        self.assertEqual(len(self._events("create")), 1)
        self.assertFalse(self._events("write"))

    def test_archived_webhook_stops(self):
        self.webhook.active = False
        self.assertFalse(self.webhook.automation_ids)
        self.env["res.partner"].create({"name": "Hook Test"})
        self.assertFalse(self._events())

    def test_delivery_is_signed(self):
        self.env["res.partner"].create({"name": "Hook Test"})
        event = self._events("create")
        with patch(POST, return_value=fake_response(200)) as post:
            self.Event._cron_deliver()
        self.assertEqual(event.state, "done")
        self.assertEqual(event.response_status, 200)
        body, headers = post.call_args.kwargs["data"], post.call_args.kwargs["headers"]
        expected = hmac.new(self.webhook.sudo().secret.encode(), body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Webhook-Signature"], f"sha256={expected}")
        self.assertEqual(headers["X-Webhook-Event"], "create")
        self.assertEqual(headers["X-Webhook-Id"], event.uuid)
        self.assertEqual(json.loads(body)["data"]["name"], "Hook Test")

    def test_failures_are_retried_with_backoff_then_marked_failed(self):
        self.env["res.partner"].create({"name": "Hook Test"})
        event = self._events("create")
        with patch(POST, return_value=fake_response(500)):
            event._deliver()
            self.assertEqual(event.state, "pending")
            self.assertEqual(event.attempts, 1)
            self.assertGreater(event.next_attempt, fields.Datetime.now() + timedelta(seconds=30))
            for _attempt in range(5):
                event._deliver()
        self.assertEqual(event.state, "failed")
        self.assertEqual(event.attempts, 6)
        self.assertEqual(self.webhook.failed_count, 1)
        event.action_retry()
        self.assertEqual(event.state, "pending")

    def test_retry_now_starts_a_new_series_of_attempts(self):
        """Was (before the fix): the attempts stayed at 6, so the first new failure
        marked the delivery Failed again at once."""
        self.env["res.partner"].create({"name": "Hook Test"})
        event = self._events("create")
        uuid = event.uuid
        with patch(POST, return_value=fake_response(500)):
            for _attempt in range(6):
                event._deliver()
            self.assertEqual(event.state, "failed")
            event.action_retry()
            self.assertEqual(event.attempts, 0)
            event._deliver()
        self.assertEqual(event.state, "pending", "the backoff schedule starts again")
        self.assertEqual(event.attempts, 1)
        self.assertEqual(event.uuid, uuid, "same delivery ID, so the receiver can detect a duplicate")

    def test_update_fired_during_creation_becomes_the_creation(self):
        """base_automation runs the update rule for writes made inside create() before
        the create rule. Was (before the fix): an "Updated" delivery, then a separate
        "Created" one, for the same new record."""
        partner = self.env["res.partner"].create({"name": "Hook Test"})
        self._events().unlink()
        self.webhook.with_context(old_values={partner.id: {"name": "Hook Test"}})._enqueue(partner)
        self.webhook.with_context(old_values=None)._enqueue(partner)
        event = self._events()
        self.assertEqual(len(event), 1)
        self.assertEqual(event.event, "create")
        self.assertEqual(event.payload["event"], "create")

    def test_network_errors_are_caught(self):
        self.env["res.partner"].create({"name": "Hook Test"})
        event = self._events("create")
        with patch(POST, side_effect=requests.ConnectionError("connection refused")):
            event._deliver()
        self.assertEqual(event.state, "pending")
        self.assertEqual(event.response_status, 0)
        self.assertEqual(event.last_error, "ConnectionError")

    def test_error_bodies_are_not_stored_and_redirects_not_followed(self):
        """Regression: an error page from the target must not be readable in Odoo."""
        self.env["res.partner"].create({"name": "Hook Test"})
        event = self._events("create")
        response = fake_response(500)
        response.text = "internal secret page"
        with patch(POST, return_value=response) as post:
            event._deliver()
        self.assertEqual(event.last_error, "HTTP 500")
        self.assertIs(post.call_args.kwargs["allow_redirects"], False)

    def test_internal_urls_are_refused(self):
        """Regression: webhooks can't be used to reach internal services."""
        for url in ("http://127.0.0.1:8069/web", "http://10.0.0.5/", "http://169.254.169.254/latest",
                    "http://localhost/", "http://[::1]/", "ftp://example.test/"):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                self.webhook.url = url
        self.env["ir.config_parameter"].set_param("rest_api_connector.allow_private_urls", "1")
        self.webhook.url = "http://10.0.0.5/hook"
        self.env["ir.config_parameter"].set_param("rest_api_connector.allow_private_urls", "")
        # a public name resolving to an internal address is blocked at delivery
        self.env["res.partner"].create({"name": "Hook Test"})
        event = self._events("create")
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]), \
                patch(POST) as post:
            event._deliver()
        post.assert_not_called()
        self.assertEqual(event.state, "failed")

    def test_payload_is_read_with_the_read_as_user_rights(self):
        """Regression: a webhook must not reveal data its "Read As" user can't read."""
        reader = new_test_user(self.env, login="hook_reader", groups="base.group_user")
        webhook = self.env["rest.api.webhook"].create({
            "name": "Clients", "model_id": self.env["ir.model"]._get_id("rest.api.client"),
            "url": "https://example.test/clients", "user_id": reader.id,
            "field_ids": [Command.set([self.env["ir.model.fields"]._get("rest.api.client", "name").id])],
        })
        client = self.env["rest.api.client"].create({"name": "Secret client", "user_id": reader.id})
        event = self.Event.search([("webhook_id", "=", webhook.id)])
        self.assertEqual(event.payload["data"], {"id": client.id})

    def test_fields_must_belong_to_the_model(self):
        """Regression: a field of another model used to break every save on the model."""
        with self.assertRaises(ValidationError):
            self.webhook.field_ids = [Command.link(self.env["ir.model.fields"]._get("res.users", "login").id)]

    def test_configurers_cannot_delegate_more_rights_than_they_have(self):
        manager = new_test_user(self.env, login="hook_manager",
                                groups="base.group_user,rest_api_connector.group_rest_api_manager")
        with self.assertRaises(ValidationError):
            self.webhook.with_user(manager).user_id = self.env.ref("base.user_admin")

    def test_not_yet_due_events_wait(self):
        self.env["res.partner"].create({"name": "Hook Test"})
        event = self._events("create")
        event.next_attempt = fields.Datetime.now() + timedelta(hours=1)
        with patch(POST, return_value=fake_response(200)) as post:
            self.Event._cron_deliver()
        post.assert_not_called()
        self.assertEqual(event.state, "pending")
