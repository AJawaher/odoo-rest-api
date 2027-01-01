"""Regression tests for bugs found by the test-coverage pass, all fixed. Each
docstring gives the expected behaviour and, after "Actual", the former bug."""
import json

from odoo import Command
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from .common import RestApiHttpCommon


@tagged("post_install", "-at_install")
class TestRegressions(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(cls.env, login="bug_api_manager",
                                    groups="base.group_user,rest_api_connector.group_rest_api_manager")
        cls.client = cls.env["rest.api.client"].create({
            "name": "Bug client", "user_id": new_test_user(cls.env, login="bug_api_user").id})

    def test_api_manager_can_close_the_new_key_dialog(self):
        """Expected: a REST API administrator clicks "Done" in the new key dialog and the
        key is forgotten. Actual: AccessError, because the ACL of rest.api.key.wizard
        grants no unlink right (perm_unlink=0) and action_done() unlinks without sudo.
        Only the superuser can close the dialog; for everyone else the key stays in the
        database until the transient vacuum."""
        action = self.client.with_user(self.manager).action_generate_key()
        wizard = self.env["rest.api.key.wizard"].with_user(self.manager).browse(action["res_id"])
        self.assertEqual(wizard.action_done(), {"type": "ir.actions.act_window_close"})
        self.assertFalse(wizard.exists())

    def test_api_manager_can_generate_a_key_twice(self):
        """Expected: a REST API administrator can rotate a key again (lost key, typo).
        Actual: the second action_generate_key() raises AccessError while the first
        dialog still exists (6 minutes, or forever since "Done" fails too): it unlinks
        the previous wizards of the user without sudo, and the ACL has no unlink right."""
        client = self.client.with_user(self.manager)
        client.action_generate_key()
        action = client.action_generate_key()
        self.assertTrue(self.env["rest.api.key.wizard"].with_user(self.manager).browse(action["res_id"]).key)


@tagged("post_install", "-at_install")
class TestRegressionsHttp(RestApiHttpCommon):

    def _add_endpoint(self, name, model, field_names, **values):
        endpoint = self.env["rest.api.endpoint"].create(dict({
            "name": name, "model_id": self.env["ir.model"]._get_id(model),
            "field_ids": [Command.set(self._fields_of(model, *field_names))],
        }, **values))
        self.client.endpoint_ids = [Command.link(endpoint.id)]
        return endpoint

    def test_endpoint_named_error_keeps_the_error_schema(self):
        """Expected: every error response of the spec still refers to the error object.
        Actual: an endpoint whose route is "error" (a valid route) gets the schema key
        "Error", which overwrites the shared Error schema: all 401/403/404/422/429
        responses of every endpoint then describe res.partner.category records."""
        self._add_endpoint("error", "res.partner.category", ["name"])
        spec = self._call("GET", "openapi.json")[1]
        self.assertIn("error", spec["components"]["schemas"]["Error"]["properties"])

    def test_similar_routes_get_distinct_schemas(self):
        """Expected: each endpoint has its own schema. Actual: the schema key drops "-",
        "_" and empty parts, so "partners" and "partners_" (or "partner-tags" and
        "partner_tags") share one key: the last one wins and the spec of the other
        endpoint describes the wrong model and fields."""
        self._add_endpoint("partners_", "res.partner.category", ["name", "color"])
        spec = self._call("GET", "openapi.json")[1]
        refs = {spec["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
                for path in ("/api/v1/partners/{id}", "/api/v1/partners_/{id}")}
        self.assertEqual(len(refs), 2)
        self.assertIn("email", spec["components"]["schemas"]["Partners"]["properties"])

    def test_filters_cannot_reveal_hidden_fields_through_relations(self):
        """Contract (docstring of _parse_domain: "only exposed fields may be used, so that
        filters can't reveal hidden data"). Expected: with email hidden, no filter tells
        whether a partner has a given email. Actual: filtering an exposed many2one with
        ilike searches the related records by their _rec_names_search, which for
        res.partner includes email (and ref, vat): ["parent_id", "ilike", "<email>"]
        reveals that the parent has that hidden email."""
        self._add_endpoint("contacts", "res.partner", ["name", "parent_id"])
        domain = json.dumps([["parent_id", "ilike", "info@acme.test"]])
        status, payload = self._call("GET", "contacts", domain=domain)
        self.assertTrue(status == 400 or not payload["results"],
                        f"hidden email searchable through parent_id: {payload}")

    def test_out_of_range_parameters_are_client_errors(self):
        """Expected: a malformed parameter is a 400/422 answer, like the other invalid
        parameters. Actual: values that pass the Python checks but that PostgreSQL
        refuses (an offset beyond bigint, a value of the wrong type in a filter) raise
        a psycopg2 DataError/ProgrammingError, which is not mapped: the caller gets a
        500 "Internal server error" and an ERROR is logged on the server."""
        cases = {
            "offset beyond bigint": {"offset": "99999999999999999999"},
            "text compared to an id": {"domain": json.dumps([["id", "=", "abc"]])},
        }
        for label, params in cases.items():
            with self.subTest(label), \
                    mute_logger("odoo.sql_db", "odoo.addons.rest_api_connector.controllers.main"):
                status, _payload = self._call("GET", "partners", **params)
                self.assertIn(status, (400, 422))

    def test_unknown_many2one_id_is_not_reported_as_a_missing_record(self):
        """Suspected. Expected: PATCH /partners/<existing id> with {"country_id": <unknown id>}
        is refused as invalid data (422), like an unknown id in a many2many (which gives
        422 constraint_violation). Actual: 404 not_found, the answer for "this partner
        doesn't exist": the ORM raises MissingError while recomputing fields that depend
        on the country, and the controller maps every MissingError to 404. The message
        also exposes the internal user id ("User: <id>")."""
        self.endpoint.writable_field_ids = [Command.link(self._fields_of("res.partner", "country_id")[0])]
        with mute_logger("odoo.sql_db"):
            status, payload = self._call("PATCH", f"partners/{self.acme.id}", body={"country_id": 999999999})
        self.assertEqual(status, 422, payload)
        self.assertFalse(self.acme.country_id)

    def test_spec_documents_the_400_answers(self):
        """Contract: the spec lists 401/403/404/422/429 as the possible errors, but the API
        also answers 400 (invalid_json, invalid_body, invalid_parameters, invalid_domain,
        invalid_order, invalid_fields). A client generated from the spec doesn't expect them."""
        self.assertEqual(self._call("GET", "partners", limit="x")[0], 400)
        spec = self._call("GET", "openapi.json")[1]
        self.assertIn("400", spec["paths"]["/api/v1/partners"]["get"]["responses"])
