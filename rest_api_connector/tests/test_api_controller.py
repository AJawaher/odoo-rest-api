import json
from unittest.mock import patch

from odoo import Command
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.rest_api_connector.models.rest_api_endpoint import RestApiEndpoint

from .common import RestApiHttpCommon

EDGE_DOMAIN = json.dumps([["name", "=like", "EdgeTest %"]])


@tagged("post_install", "-at_install")
class TestApiController(RestApiHttpCommon):

    def _names(self, payload):
        return [row["name"] for row in payload["results"]]

    # search: pagination, ordering, filters ------------------------------

    def test_pagination_walks_through_the_results_with_a_stable_total(self):
        pages = []
        for offset in (0, 2, 4):
            status, payload = self._call("GET", "partners", domain=EDGE_DOMAIN, order="name asc",
                                         limit="2", offset=str(offset))
            self.assertEqual(status, 200)
            self.assertEqual(payload["count"], 3, "count is the total, not the page size")
            self.assertEqual((payload["limit"], payload["offset"]), (2, offset))
            pages.append(self._names(payload))
        self.assertEqual(pages, [["EdgeTest Acme", "EdgeTest Globex"], ["EdgeTest Initech"], []])

    def test_negative_offset_starts_at_the_first_record(self):
        status, payload = self._call("GET", "partners", domain=EDGE_DOMAIN, order="name", offset="-5")
        self.assertEqual(status, 200)
        self.assertEqual(payload["offset"], 0)
        self.assertEqual(self._names(payload)[0], "EdgeTest Acme")

    def test_default_page_size_is_the_endpoint_maximum(self):
        self.endpoint.max_limit = 2
        status, payload = self._call("GET", "partners", domain=EDGE_DOMAIN)
        self.assertEqual(status, 200)
        self.assertEqual(payload["limit"], 2)
        self.assertEqual(len(payload["results"]), 2)
        self.assertEqual(payload["count"], 3)

    def test_invalid_limit_or_offset_is_refused(self):
        for params in ({"limit": "0"}, {"limit": "-1"}, {"limit": "ten"}, {"limit": "1.5"}, {"offset": "x"}):
            with self.subTest(params=params):
                status, payload = self._call("GET", "partners", **params)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "invalid_parameters")

    def test_order_accepts_several_keys_and_any_case_direction(self):
        self.person.is_company = True  # four companies: two of them start with "EdgeTest G"/"EdgeTest P"
        status, payload = self._call("GET", "partners", domain=EDGE_DOMAIN, order="name DESC")
        self.assertEqual(status, 200)
        self.assertEqual(self._names(payload),
                         ["EdgeTest Person", "EdgeTest Initech", "EdgeTest Globex", "EdgeTest Acme"])
        self.globex.email = "info@acme.test"
        status, payload = self._call("GET", "partners", domain=EDGE_DOMAIN, order="email asc, name desc")
        self.assertEqual(status, 200)
        # same email: the second key decides; then partners without email (NULLS LAST in asc)
        self.assertEqual(self._names(payload)[:2], ["EdgeTest Globex", "EdgeTest Acme"])

    def test_invalid_order_expressions_are_refused(self):
        for order in ("name sideways", "name asc nulls", "name,", ",name", "phone", "name; drop table"):
            with self.subTest(order=order):
                status, payload = self._call("GET", "partners", order=order)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "invalid_order")

    def test_domain_operators_and_logic(self):
        either = json.dumps(["|", ["name", "=", "EdgeTest Acme"], ["name", "=", "EdgeTest Initech"]])
        status, payload = self._call("GET", "partners", domain=either, order="name")
        self.assertEqual(status, 200)
        self.assertEqual(self._names(payload), ["EdgeTest Acme", "EdgeTest Initech"])
        negated = json.dumps(["!", ["name", "=", "EdgeTest Acme"], ["name", "=like", "EdgeTest %"]])
        status, payload = self._call("GET", "partners", domain=negated, order="name")
        self.assertEqual(self._names(payload), ["EdgeTest Globex", "EdgeTest Initech"])
        by_id = json.dumps([["id", "in", [self.globex.id, self.person.id]]])
        status, payload = self._call("GET", "partners", domain=by_id)
        self.assertEqual(self._names(payload), ["EdgeTest Globex"], "the base filter still applies")

    def test_malformed_domains_are_refused(self):
        cases = {
            "not a list": json.dumps({"name": "x"}),
            "string": json.dumps("name"),
            "unknown logic operator": json.dumps(["xor", ["name", "=", "x"], ["name", "=", "y"]]),
            "two items": json.dumps([["name", "="]]),
            "not a condition": json.dumps([42]),
            "field is not a string": json.dumps([[1, "=", 1]]),
            "sub-domain operator": json.dumps([["category_id", "any", [["name", "=", "x"]]]]),
            "unknown operator": json.dumps([["name", "~", "x"]]),
            "related path": json.dumps([["category_id.name", "=", "x"]]),
            "invalid JSON": "[[",
        }
        for label, domain in cases.items():
            with self.subTest(label):
                status, payload = self._call("GET", "partners", domain=domain)
                self.assertEqual(status, 400)
                self.assertIn(payload["error"]["code"], ("invalid_domain", "invalid_parameters"))

    def test_fields_parameter_always_includes_the_id(self):
        status, payload = self._call("GET", "partners", domain=EDGE_DOMAIN, fields=" name , email ,")
        self.assertEqual(status, 200)
        self.assertEqual(set(payload["results"][0]), {"id", "name", "email"})
        status, payload = self._call("GET", f"partners/{self.acme.id}", fields="name")
        self.assertEqual(payload, {"id": self.acme.id, "name": "EdgeTest Acme"})
        status, payload = self._call("GET", f"partners/{self.acme.id}", fields="phone")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_fields")

    # routing ---------------------------------------------------------

    def test_endpoints_are_scoped_to_the_client_and_must_be_active(self):
        other = self.env["rest.api.endpoint"].create({
            "name": "tags",
            "model_id": self.env["ir.model"]._get_id("res.partner.category"),
            "field_ids": [Command.set(self._fields_of("res.partner.category", "name"))],
        })
        status, payload = self._call("GET", "tags")
        self.assertEqual(status, 404, "an endpoint not granted to the client doesn't exist for it")
        self.assertEqual(payload["error"]["code"], "unknown_endpoint")
        self.client.endpoint_ids = [Command.link(other.id)]
        self.assertEqual(self._call("GET", "tags")[0], 200)
        other.active = False
        self.assertEqual(self._call("GET", "tags")[0], 404)
        self.assertEqual(self._call("POST", "tags", body={"name": "x"})[0], 404)
        self.assertEqual(self._call("GET", "ping")[1]["endpoints"], ["partners"])

    # updates ---------------------------------------------------------

    def test_put_is_a_partial_update_like_patch(self):
        status, payload = self._call("PUT", f"partners/{self.acme.id}", body={"email": "put@acme.test"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["email"], "put@acme.test")
        self.assertEqual(payload["name"], "EdgeTest Acme", "fields missing from the body are kept")
        self.assertEqual(self.acme.email, "put@acme.test")
        self.assertTrue(self.acme.is_company)

    def test_update_refuses_bad_bodies_and_unknown_records(self):
        path = f"partners/{self.acme.id}"
        cases = [
            ({"raw": "{oops"}, 400, "invalid_json"),
            ({"raw": ""}, 400, "invalid_body"),
            ({"body": []}, 400, "invalid_body"),
            ({"body": {}}, 400, "invalid_body"),
            ({"body": "a string"}, 400, "invalid_body"),
            ({"body": {"phone": "1"}}, 422, "read_only_fields"),
            ({"body": {"id": 5}}, 422, "read_only_fields"),
        ]
        for method in ("PATCH", "PUT"):
            for kwargs, status, code in cases:
                with self.subTest(method=method, **kwargs):
                    result = self._call(method, path, **kwargs)
                    self.assertEqual(result[0], status)
                    self.assertEqual(result[1]["error"]["code"], code)
        self.assertEqual(self.acme.email, "info@acme.test")
        outside = self._call("PATCH", f"partners/{self.person.id}", body={"email": "x@y.test"})
        self.assertEqual(outside[0], 404, "records outside the base filter can't be updated")
        self.assertFalse(self.person.email)
        self.assertEqual(self._call("PATCH", "partners/999999999", body={"email": "x@y.test"})[0], 404)
        self.assertEqual(self._call("PATCH", f"nowhere/{self.acme.id}", body={"email": "x@y.test"})[0], 404)

    def test_relations_can_be_set_and_cleared(self):
        self.endpoint.writable_field_ids = [Command.link(fid) for fid in
                                            self._fields_of("res.partner", "country_id", "category_id")]
        belgium = self.env.ref("base.be")
        tag = self.env["res.partner.category"].create({"name": "EdgeTest tag"})
        path = f"partners/{self.acme.id}"
        status, payload = self._call("PATCH", path, body={"country_id": belgium.id, "category_id": [tag.id]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["country_id"]["id"], belgium.id)
        self.assertEqual(payload["category_id"], [tag.id])
        self.assertEqual(self.acme.category_id, tag)
        status, payload = self._call("PATCH", path, body={"country_id": None, "category_id": []})
        self.assertEqual(status, 200)
        self.assertIsNone(payload["country_id"])
        self.assertFalse(self.acme.country_id or self.acme.category_id)
        for body in ({"category_id": [tag.id, True]}, {"category_id": tag.id}, {"category_id": [str(tag.id)]},
                     {"country_id": str(belgium.id)}, {"country_id": [belgium.id]}):
            with self.subTest(body=body):
                status, payload = self._call("PATCH", path, body=body)
                self.assertEqual(status, 422)
                self.assertEqual(payload["error"]["code"], "invalid_value")

    def test_unknown_related_ids_are_invalid_values(self):
        self.endpoint.writable_field_ids = [Command.link(self._fields_of("res.partner", "category_id")[0])]
        status, payload = self._call("PATCH", f"partners/{self.acme.id}", body={"category_id": [999999999]})
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "invalid_value")
        self.assertIn("999999999", payload["error"]["message"], "the caller's own id, to fix the request")
        self.acme.invalidate_recordset()
        self.assertFalse(self.acme.category_id)
        self.assertEqual(self._logs()[0].error_code, "invalid_value")

    def test_odoo_validation_errors_are_returned_as_422(self):
        """Odoo constraints (here: no recursive partner hierarchy) are reported, not crashed on."""
        parent = self._fields_of("res.partner", "parent_id")[0]
        self.endpoint.write({"field_ids": [Command.link(parent)], "writable_field_ids": [Command.link(parent)]})
        status, payload = self._call("PATCH", f"partners/{self.acme.id}", body={"parent_id": self.acme.id})
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "invalid")
        self.assertFalse(self.acme.parent_id)

    # create / delete -------------------------------------------------

    def test_create_without_a_required_value_is_rolled_back(self):
        with mute_logger("odoo.sql_db"):
            status, payload = self._call("POST", "partners", body={"email": "noname@edge.test", "is_company": True})
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "constraint_violation")
        self.assertFalse(self.env["res.partner"].search([("email", "=", "noname@edge.test")]))

    def test_create_refuses_empty_bodies_and_unknown_routes(self):
        for kwargs in ({"raw": ""}, {"body": {}}, {"raw": "null"}):
            with self.subTest(**kwargs):
                status, payload = self._call("POST", "partners", **kwargs)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "invalid_body")
        self.assertEqual(self._call("POST", "nowhere", body={"name": "x"})[0], 404)
        self.endpoint.allow_create = False
        status, payload = self._call("POST", "partners", body={"name": "EdgeTest New", "is_company": True})
        self.assertEqual(status, 405)
        self.assertFalse(self.env["res.partner"].search([("name", "=", "EdgeTest New")]))

    def test_delete_only_reaches_records_of_the_endpoint(self):
        self.endpoint.allow_unlink = True
        self.assertEqual(self._call("DELETE", f"partners/{self.person.id}")[0], 404)
        self.assertTrue(self.person.exists())
        self.assertEqual(self._call("DELETE", "partners/999999999")[0], 404)
        self.endpoint.allow_read = False
        status, payload = self._call("DELETE", f"partners/{self.initech.id}")
        self.assertEqual(status, 200, "deleting doesn't require the read permission of the endpoint")
        self.assertFalse(self.initech.exists())
        status, payload = self._call("GET", f"partners/{self.acme.id}")
        self.assertEqual((status, payload["error"]["code"]), (405, "method_not_allowed"))

    # errors and logging ----------------------------------------------

    def test_unexpected_errors_are_hidden_and_logged(self):
        with patch.object(RestApiEndpoint, "_serialize", side_effect=RuntimeError("secret detail")), \
                mute_logger("odoo.addons.rest_api_connector.controllers.main"):
            status, payload = self._call("GET", f"partners/{self.acme.id}")
        self.assertEqual(status, 500)
        self.assertEqual(payload["error"], {"code": "internal_error", "message": "Internal server error."})
        log = self._logs()[0]
        self.assertEqual((log.status, log.error_code), (500, "internal_error"))

    def test_failed_writes_are_rolled_back(self):
        """The handler runs in a savepoint: an error after the write undoes it."""
        with patch.object(RestApiEndpoint, "_serialize", side_effect=RuntimeError("boom")), \
                mute_logger("odoo.addons.rest_api_connector.controllers.main"):
            status, _payload = self._call("PATCH", f"partners/{self.acme.id}", body={"email": "lost@acme.test"})
        self.assertEqual(status, 500)
        self.acme.invalidate_recordset()
        self.assertEqual(self.acme.email, "info@acme.test")

    def test_every_call_is_logged_with_its_outcome(self):
        self._call("GET", "partners", domain=EDGE_DOMAIN, limit="1")
        self._call("GET", "partners/999999999")
        not_found, ok = self._logs()
        self.assertEqual((ok.method, ok.status, ok.error_code), ("GET", 200, False))
        self.assertTrue(ok.path.startswith("/api/v1/partners?"), "the query string is kept")
        self.assertIn("limit=1", ok.path)
        self.assertEqual(ok.ip_address, "127.0.0.1")
        self.assertGreaterEqual(ok.duration_ms, 0)
        self.assertEqual((not_found.path, not_found.status, not_found.error_code),
                         ("/api/v1/partners/999999999", 404, "not_found"))

    def test_api_key_can_be_sent_in_either_header(self):
        status, _payload = self._call("GET", "ping", key=False, headers={"X-API-Key": f"{self.key}  "})
        self.assertEqual(status, 200)
        status, _payload = self._call("GET", "ping", key=False, headers={"Authorization": f"bearer {self.key}"})
        self.assertEqual(status, 200)
        status, _payload = self._call("GET", "ping", key=False, headers={"Authorization": f"Basic {self.key}"})
        self.assertEqual(status, 401, "only the Bearer scheme carries the key")
