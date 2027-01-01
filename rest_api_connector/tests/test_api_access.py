from datetime import timedelta

from odoo import Command, fields
from odoo.tests import new_test_user, tagged

from odoo.addons.rest_api_connector.controllers.main import ANONYMOUS_LOG_LIMIT

from .common import RestApiHttpCommon


@tagged("post_install", "-at_install")
class TestApiAccess(RestApiHttpCommon):
    """Keys, IP allow list and rate limiting, seen from the HTTP side."""

    def _add_logs(self, count, client=None, ip="127.0.0.1", minutes_ago=0, status=200):
        logs = self.env["rest.api.log"].create([{
            "client_id": client.id if client else False, "method": "GET", "path": "/api/v1/ping",
            "status": status, "ip_address": ip,
        } for _index in range(count)])
        if minutes_ago:
            self.env.flush_all()
            self.env.cr.execute("UPDATE rest_api_log SET create_date = %s WHERE id IN %s",
                                [fields.Datetime.now() - timedelta(minutes=minutes_ago), tuple(logs.ids)])
            logs.invalidate_recordset(["create_date"])
        return logs

    # rate limit --------------------------------------------------------

    def test_rate_limit_only_counts_the_last_minute(self):
        self.client.rate_limit = 2
        self._add_logs(10, client=self.client, minutes_ago=2)
        self.assertEqual(self._call("GET", "ping")[0], 200, "calls older than a minute don't count")
        self.assertEqual(self._call("GET", "ping")[0], 200)
        self.assertEqual(self._call("GET", "ping")[0], 429)

    def test_rate_limit_is_per_client(self):
        other_key_client = self.env["rest.api.client"].create({
            "name": "Other shop", "user_id": self.api_user.id, "rate_limit": 1,
            "endpoint_ids": [Command.set(self.endpoint.ids)],
        })
        other_key = self._new_key(other_key_client)
        self.client.rate_limit = 1
        self._add_logs(5)  # anonymous calls from the same address don't count either
        self.assertEqual(self._call("GET", "ping")[0], 200)
        self.assertEqual(self._call("GET", "ping")[0], 429)
        self.assertEqual(self._call("GET", "ping", key=other_key)[0], 200)

    def test_refused_calls_are_logged_and_keep_counting(self):
        self.client.rate_limit = 1
        self._call("GET", "ping")
        status, payload = self._call("GET", "ping")
        self.assertEqual(status, 429)
        self.assertIn("1 requests per minute", payload["error"]["message"])
        self.assertEqual(self._logs()[0].error_code, "rate_limited")
        self.assertEqual(self._call("GET", "partners")[0], 429, "the limit covers every route")

    def test_rate_limited_calls_do_not_count(self):
        """A client retrying right after a 429 is not kept blocked by its own retries."""
        self.client.rate_limit = 2
        self._add_logs(5, client=self.client, status=429)
        self.assertEqual(self._call("GET", "ping")[0], 200)
        self.assertEqual(self._call("GET", "ping")[0], 200)
        self.assertEqual(self._call("GET", "ping")[0], 429)

    def test_failed_calls_still_count(self):
        """Errors other than 429 count, so a flood of bad requests is limited too."""
        self.client.rate_limit = 2
        self.assertEqual(self._call("GET", "no-such-route")[0], 404)
        self.assertEqual(self._call("GET", "ping")[0], 200)
        self.assertEqual(self._call("GET", "ping")[0], 429)

    def test_zero_rate_limit_means_unlimited(self):
        self._add_logs(200, client=self.client)
        self.assertEqual(self._call("GET", "ping")[0], 200)

    # anonymous traffic -------------------------------------------------

    def test_anonymous_refusals_are_logged_up_to_a_limit_per_address(self):
        Log = self.env["rest.api.log"]
        anonymous = [("client_id", "=", False)]
        self._add_logs(ANONYMOUS_LOG_LIMIT - 1)
        self.assertEqual(self._call("GET", "ping", key="wrong-key-123")[0], 401)
        self.assertEqual(Log.search_count(anonymous), ANONYMOUS_LOG_LIMIT)
        self.assertEqual(self._call("GET", "ping", key="wrong-key-123")[0], 401, "still refused")
        self.assertEqual(Log.search_count(anonymous), ANONYMOUS_LOG_LIMIT, "but no longer logged")
        # identified clients are always logged
        self.assertEqual(self._call("GET", "ping")[0], 200)
        self.assertEqual(len(self._logs()), 1)

    def test_anonymous_log_limit_ignores_other_addresses_and_old_calls(self):
        Log = self.env["rest.api.log"]
        self._add_logs(ANONYMOUS_LOG_LIMIT, ip="203.0.113.9")
        self._add_logs(ANONYMOUS_LOG_LIMIT, minutes_ago=5)
        before = Log.search_count([("client_id", "=", False)])
        self.assertEqual(self._call("GET", "ping", key=False)[0], 401)
        self.assertEqual(Log.search_count([("client_id", "=", False)]), before + 1)

    # IP allow list -----------------------------------------------------

    def test_ip_refusals_are_logged_on_the_client(self):
        self.client.allowed_ips = "203.0.113.0/24"
        status, payload = self._call("GET", "partners")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "ip_not_allowed")
        log = self._logs()
        self.assertEqual((log.status, log.error_code, log.ip_address), (403, "ip_not_allowed", "127.0.0.1"))
        self.client.allowed_ips = "127.0.0.0/8"
        self.assertEqual(self._call("GET", "partners")[0], 200)

    # keys --------------------------------------------------------------

    def test_key_must_match_entirely(self):
        tampered = self.key[:8] + ("A" if self.key[8] != "A" else "B") + self.key[9:]
        for key in (tampered, self.key[:8], self.key[:7], self.key + "x", self.key.upper()):
            with self.subTest(key=key):
                status, payload = self._call("GET", "ping", key=key)
                self.assertEqual(status, 401)
                self.assertEqual(payload["error"]["code"], "unauthorized")

    def test_each_client_only_reaches_its_own_endpoints(self):
        tags = self.env["rest.api.endpoint"].create({
            "name": "tags", "model_id": self.env["ir.model"]._get_id("res.partner.category"),
            "field_ids": [Command.set(self._fields_of("res.partner.category", "name"))],
        })
        other = self.env["rest.api.client"].create({
            "name": "Tags only", "user_id": self.api_user.id, "rate_limit": 0,
            "endpoint_ids": [Command.set(tags.ids)],
        })
        other_key = self._new_key(other)
        self.assertEqual(self._call("GET", "partners", key=other_key)[0], 404)
        self.assertEqual(self._call("GET", "tags", key=other_key)[0], 200)
        self.assertEqual(self._call("GET", "tags")[0], 404)
        self.assertEqual(self._call("GET", "ping", key=other_key)[1]["client"], "Tags only")

    def test_archived_client_is_refused(self):
        self.client.active = False
        self.assertEqual(self._call("GET", "ping")[0], 401)
        self.client.active = True
        self.assertEqual(self._call("GET", "ping")[0], 200)

    def test_revocation_clears_the_key(self):
        self.client.action_revoke_key()
        self.assertFalse(self.client.key_prefix or self.client.sudo().key_hash or self.client.key_created)
        self.assertEqual(self._call("GET", "ping")[0], 401)
        new_key = self._new_key(self.client)
        self.assertNotEqual(new_key, self.key)
        self.assertEqual(self._call("GET", "ping", key=new_key)[0], 200)

    def test_rotation_by_an_api_manager_without_settings_rights(self):
        manager = new_test_user(self.env, login="edge_api_manager",
                                groups="base.group_user,base.group_partner_manager,"
                                       "rest_api_connector.group_rest_api_manager")
        client = self.client.with_user(manager)
        action = client.action_generate_key()
        wizard = self.env["rest.api.key.wizard"].with_user(manager).browse(action["res_id"])
        new_key = wizard.key
        self.assertTrue(new_key.startswith(self.client.key_prefix))
        self.assertEqual(self._call("GET", "ping", key=new_key)[0], 200)
        self.assertEqual(self._call("GET", "ping")[0], 401, "the previous key stopped working")
        self.assertEqual(self.client.request_count_24h, 1, "the refused call isn't attributed to the client")
