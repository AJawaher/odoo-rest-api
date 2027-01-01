import json
import socket
from datetime import datetime, timedelta
from unittest.mock import patch

import requests

from odoo import Command, fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, freeze_time, tagged
from odoo.tools import SQL

from odoo.addons.rest_api_connector.models.rest_api_webhook import BATCH_SIZE

from .test_webhooks import POST, fake_response

GETADDRINFO = "odoo.addons.rest_api_connector.models.rest_api_webhook.socket.getaddrinfo"
PUBLIC_ADDRESS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
NOW = datetime(2026, 6, 1, 12, 0, 0)


@tagged("post_install", "-at_install")
class TestWebhookDelivery(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webhook = cls.env["rest.api.webhook"].create({
            "name": "Delivery tests",
            "model_id": cls.env["ir.model"]._get_id("res.partner"),
            "url": "https://hooks.example.com/odoo",
            "user_id": cls.env.ref("base.user_admin").id,
            "on_create": True, "on_write": True, "on_unlink": True,
            "field_ids": [Command.set([cls.env["ir.model.fields"]._get("res.partner", "name").id])],
        })
        cls.Event = cls.env["rest.api.webhook.event"]

    def setUp(self):
        super().setUp()
        # see TestWebhooks.setUp: re-install the base_automation patches of the rules in the database
        Automation = self.env["base.automation"]
        Automation._unregister_hook()
        Automation._register_hook()
        # the target host resolves to a public address unless a test says otherwise
        self.startPatcher(patch(GETADDRINFO, return_value=PUBLIC_ADDRESS))

    def _event(self, **values):
        return self.Event.create(dict({"webhook_id": self.webhook.id, "event": "create", "res_id": 1,
                                       "payload": {"event": "create", "id": 1}}, **values))

    def _events(self, webhook=None):
        return self.Event.search([("webhook_id", "=", (webhook or self.webhook).id)])

    # retries -----------------------------------------------------------

    def test_retry_delays_follow_the_backoff_schedule(self):
        expected_delays = [1, 5, 15, 60, 240]
        with freeze_time(NOW):
            event = self._event()
        with patch(POST, return_value=fake_response(500)):
            for attempt, delay in enumerate(expected_delays, start=1):
                attempt_time = NOW + timedelta(minutes=sum(expected_delays[:attempt - 1]))
                with freeze_time(attempt_time):
                    event._deliver()
                with self.subTest(attempt=attempt):
                    self.assertEqual(event.state, "pending")
                    self.assertEqual(event.attempts, attempt)
                    self.assertEqual(event.next_attempt, attempt_time + timedelta(minutes=delay))
            last_retry = event.next_attempt
            with freeze_time(last_retry):
                event._deliver()
        self.assertEqual(event.state, "failed")
        self.assertEqual(event.attempts, 6)
        self.assertEqual(event.last_error, "HTTP 500")
        self.assertEqual(event.next_attempt, last_retry, "a failed event isn't scheduled again")

    def test_cron_waits_for_the_next_attempt(self):
        with freeze_time(NOW):
            event = self._event()
            with patch(POST, return_value=fake_response(503)):
                self.Event._cron_deliver()
        self.assertEqual(event.attempts, 1)
        with patch(POST, return_value=fake_response(200)) as post:
            with freeze_time(NOW + timedelta(seconds=59)):
                self.Event._cron_deliver()
            post.assert_not_called()
            with freeze_time(NOW + timedelta(minutes=1)):
                self.Event._cron_deliver()
            post.assert_called_once()
        self.assertEqual((event.state, event.attempts, event.response_status), ("done", 2, 200))
        self.assertFalse(event.last_error, "a successful delivery clears the previous error")

    def test_any_2xx_is_a_success_and_redirects_are_not(self):
        for status, state in ((201, "done"), (204, "done"), (299, "done"), (301, "pending"), (302, "pending"),
                              (404, "pending"), (199, "pending")):
            with self.subTest(status=status):
                event = self._event()
                with patch(POST, return_value=fake_response(status)):
                    event._deliver()
                self.assertEqual(event.state, state)
                self.assertEqual(event.response_status, status)
                self.assertEqual(event.last_error or False, False if state == "done" else f"HTTP {status}")

    def test_timeouts_are_bounded_and_caught(self):
        event = self._event()
        with patch(POST, side_effect=requests.ReadTimeout("slow")) as post:
            event._deliver()
        self.assertEqual(post.call_args.kwargs["timeout"], 10)
        self.assertEqual(post.call_args.args[0], "https://hooks.example.com/odoo")
        self.assertEqual((event.state, event.attempts, event.last_error), ("pending", 1, "ReadTimeout"))

    def test_delivery_headers_and_body(self):
        event = self._event(event="unlink", payload={"event": "unlink", "id": 7, "data": {"name": "é"}})
        with patch(POST, return_value=fake_response(200)) as post:
            event._deliver()
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["X-Webhook-Event"], "unlink")
        self.assertTrue(headers["User-Agent"].startswith("Odoo-REST-API-Connector/"))
        body = post.call_args.kwargs["data"]
        self.assertIsInstance(body, bytes)
        self.assertEqual(json.loads(body), {"event": "unlink", "id": 7, "data": {"name": "é"}})
        self.assertNotIn(b" ", body, "compact JSON: the signature is computed on these exact bytes")

    # the cron ----------------------------------------------------------

    def test_cron_skips_failed_done_and_archived(self):
        failed = self._event(state="failed")
        done = self._event(state="done")
        other = self.webhook.copy({"name": "Archived hook", "secret": "s3cr3t"})
        archived_event = self._event(webhook_id=other.id)
        other.active = False
        with patch(POST, return_value=fake_response(200)) as post:
            self.Event._cron_deliver()
        post.assert_not_called()
        self.assertEqual((failed.state, done.state, archived_event.state), ("failed", "done", "pending"))
        failed.action_retry()
        with patch(POST, return_value=fake_response(200)) as post:
            self.Event._cron_deliver()
        post.assert_called_once()
        self.assertEqual(failed.state, "done")

    def test_cron_sends_the_oldest_events_first_in_batches(self):
        events = self.Event.create([{"webhook_id": self.webhook.id, "event": "create", "res_id": index,
                                     "payload": {"id": index}} for index in range(BATCH_SIZE + 1)])
        with patch(POST, return_value=fake_response(200)) as post:
            self.Event._cron_deliver()
        self.assertEqual(post.call_count, BATCH_SIZE)
        sent_ids = [call.kwargs["headers"]["X-Webhook-Id"] for call in post.call_args_list]
        self.assertEqual(sent_ids, events[:BATCH_SIZE].mapped("uuid"), "in creation order")
        self.assertEqual(events[-1].state, "pending", "the rest waits for the next run")

    # target address checks ---------------------------------------------

    def test_internal_ipv6_resolution_is_blocked(self):
        event = self._event()
        link_local = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%eth0", 443, 0, 2))]
        with patch(GETADDRINFO, return_value=link_local), patch(POST) as post:
            event._deliver()
        post.assert_not_called()
        self.assertEqual((event.state, event.attempts, event.response_status), ("failed", 1, 0))
        self.assertIn("internal address", event.last_error)

    def test_unresolvable_hosts_are_attempted_and_retried(self):
        event = self._event()
        with patch(GETADDRINFO, side_effect=socket.gaierror("no such host")), \
                patch(POST, side_effect=requests.ConnectionError("no such host")) as post:
            event._deliver()
        post.assert_called_once()
        self.assertEqual((event.state, event.last_error), ("pending", "ConnectionError"))

    def test_allowing_private_urls_skips_the_resolution(self):
        self.env["ir.config_parameter"].set_param("rest_api_connector.allow_private_urls", "1")
        self.webhook.url = "http://10.1.2.3:8080/hook"
        event = self._event()
        with patch(GETADDRINFO) as resolve, patch(POST, return_value=fake_response(200)) as post:
            event._deliver()
        resolve.assert_not_called()
        post.assert_called_once()
        self.assertEqual(event.state, "done")

    def test_url_validation(self):
        refused = ("https://printer.local/x", "https://db.internal/x", "https://app.localhost/x",
                   "http://224.0.0.1/x", "https://[fd00::1]/x", "http://0.0.0.0/x", "https:///nohost", "hooks.example.com")
        for url in refused:
            with self.subTest(url=url), self.assertRaises(ValidationError):
                self.webhook.url = url
        for url in ("https://93.184.216.34/x", "http://hooks.example.com:8443/x", "https://[2606:4700::1111]/x"):
            with self.subTest(url=url):
                self.webhook.url = url
                self.assertEqual(self.webhook.url, url)

    # queueing ----------------------------------------------------------

    def test_without_fields_only_the_id_is_sent(self):
        self.webhook.field_ids = False
        partner = self.env["res.partner"].create({"name": "Hook Test"})
        payload = self._events().payload
        self.assertEqual(payload["data"], {"id": partner.id})
        self.assertEqual((payload["event"], payload["model"], payload["id"]), ("create", "res.partner", partner.id))
        self.assertRegex(payload["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_delete_payload_holds_the_values_before_deletion(self):
        partner = self.env["res.partner"].create({"name": "Soon gone"})
        partner_id = partner.id
        partner.unlink()
        event = self._events().filtered(lambda e: e.event == "unlink")
        self.assertEqual(event.payload["data"], {"id": partner_id, "name": "Soon gone"})

    def test_updates_are_sent_even_when_creations_are_not(self):
        self.webhook.on_create = False
        partner = self.env["res.partner"].create({"name": "Hook Test"})
        self.assertFalse(self._events())
        partner.name = "Renamed"
        event = self._events()
        self.assertEqual((event.event, event.payload["data"]["name"]), ("write", "Renamed"))

    def test_an_attempted_event_is_not_rewritten(self):
        """Once a delivery was tried, the receiver may have seen it: a later update is a new event."""
        partner = self.env["res.partner"].create({"name": "Hook Test"})
        created = self._events()
        with patch(POST, return_value=fake_response(500)):
            created._deliver()
        partner.name = "Renamed"
        self.assertEqual(created.payload["data"]["name"], "Hook Test")
        written = self._events() - created
        self.assertEqual((written.event, written.payload["data"]["name"]), ("write", "Renamed"))

    def test_counters_and_display_name(self):
        self._event(state="failed")
        self._event(state="failed")
        self._event()
        self._event(state="done")
        self.assertEqual((self.webhook.failed_count, self.webhook.pending_count), (2, 1))
        event = self._event(event="write", res_id=42)
        self.assertEqual(event.display_name, "Delivery tests / Updated #42")
        action = self.webhook.action_view_events()
        self.assertEqual(action["res_model"], "rest.api.webhook.event")
        self.assertEqual(action["domain"], [("webhook_id", "=", self.webhook.id)])

    # automation rules --------------------------------------------------

    def test_rules_follow_the_configuration(self):
        def triggers():
            return sorted(self.webhook.automation_ids.mapped("trigger"))

        self.assertEqual(triggers(), ["on_create_or_write", "on_unlink"])
        self.webhook.name = "Renamed hook"
        self.assertTrue(all("Renamed hook" in name for name in self.webhook.automation_ids.mapped("name")))
        self.webhook.on_unlink = False
        self.assertEqual(triggers(), ["on_create_or_write"])
        self.webhook.write({"on_create": False, "on_write": False, "on_unlink": True})
        self.assertEqual(triggers(), ["on_unlink"])
        self.webhook.on_unlink = False
        self.assertEqual(triggers(), [])
        self.webhook.write({"on_create": True, "active": True})
        self.assertEqual(triggers(), ["on_create_or_write"])

    def test_rules_move_with_the_model(self):
        self.webhook.write({"model_id": self.env["ir.model"]._get_id("res.partner.category"), "field_ids": False})
        self.assertEqual(set(self.webhook.automation_ids.mapped("model_id.model")), {"res.partner.category"})
        self.env["res.partner"].create({"name": "Not watched any more"})
        tag = self.env["res.partner.category"].create({"name": "Watched"})
        self.assertEqual(self._events().mapped("res_id"), [tag.id])

    def test_deleting_a_webhook_removes_its_rules_and_deliveries(self):
        event = self._event()
        automations = self.webhook.automation_ids
        actions = automations.action_server_ids
        self.assertTrue(actions)
        self.webhook.unlink()
        self.assertFalse(automations.exists())
        self.assertFalse(actions.exists(), "no orphan server action calling a deleted webhook")
        self.assertFalse(event.exists())
        self.env["res.partner"].create({"name": "After deletion"})  # no rule left to break the save

    # autovacuum --------------------------------------------------------

    def _age(self, records, days):
        self.env.flush_all()
        self.env.cr.execute(SQL("UPDATE %s SET create_date = %s WHERE id IN %s", SQL.identifier(records._table),
                                fields.Datetime.now() - timedelta(days=days), tuple(records.ids)))
        records.invalidate_recordset(["create_date"])

    def test_autovacuum_removes_old_delivered_events_only(self):
        old_done, old_pending, old_failed, recent_done = (
            self._event(state="done"), self._event(), self._event(state="failed"), self._event(state="done"))
        self._age(old_done | old_pending | old_failed, 31)
        self._age(recent_done, 29)
        self.Event._gc_delivered_events()
        self.assertFalse(old_done.exists())
        self.assertEqual(len((old_pending | old_failed | recent_done).exists()), 3)

    def test_autovacuum_retention_is_configurable(self):
        event = self._event(state="done")
        log = self.env["rest.api.log"].create({"method": "GET", "path": "/api/v1/ping", "status": 200})
        recent_log = self.env["rest.api.log"].create({"method": "GET", "path": "/api/v1/ping", "status": 200})
        self._age(event, 40)
        self._age(log, 40)
        self.env["ir.config_parameter"].set_param("rest_api_connector.log_retention_days", "60")
        self.Event._gc_delivered_events()
        self.env["rest.api.log"]._gc_old_logs()
        self.assertTrue(event.exists() and log.exists())
        self.env["ir.config_parameter"].set_param("rest_api_connector.log_retention_days", "30")
        self.Event._gc_delivered_events()
        self.env["rest.api.log"]._gc_old_logs()
        self.assertFalse(event.exists() or log.exists())
        self.assertTrue(recent_log.exists())
