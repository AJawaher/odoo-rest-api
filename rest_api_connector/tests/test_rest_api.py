import json

from odoo import Command
from odoo.exceptions import ValidationError
from odoo.tests import HttpCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestRestApi(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.api_user = new_test_user(cls.env, login="api_integration",
                                     groups="base.group_user,base.group_partner_manager")
        Fields = cls.env["ir.model.fields"]

        def field(model, name):
            return Fields._get(model, name)

        cls.endpoint = cls.env["rest.api.endpoint"].create({
            "name": "partners",
            "model_id": cls.env["ir.model"]._get_id("res.partner"),
            "field_ids": [Command.set([field("res.partner", n).id for n in
                                       ("name", "email", "is_company", "country_id", "category_id")])],
            "writable_field_ids": [Command.set([field("res.partner", n).id for n in
                                                ("name", "email", "is_company")])],
            "domain": "[('is_company', '=', True)]",
            "allow_read": True, "allow_create": True, "allow_write": True, "allow_unlink": False,
            "max_limit": 50,
        })
        cls.client = cls.env["rest.api.client"].create({
            "name": "Test shop",
            "user_id": cls.api_user.id,
            "endpoint_ids": [Command.set(cls.endpoint.ids)],
            "rate_limit": 0,
        })
        cls.key = cls._new_key(cls.client)
        Partner = cls.env["res.partner"]
        cls.acme = Partner.create({"name": "ApiTest Acme", "email": "info@acme.test", "is_company": True,
                                   "phone": "+1 555 0100"})
        cls.globex = Partner.create({"name": "ApiTest Globex", "is_company": True})
        cls.person = Partner.create({"name": "ApiTest Person"})

    @classmethod
    def _new_key(cls, client):
        action = client.action_generate_key()
        return cls.env["rest.api.key.wizard"].browse(action["res_id"]).key

    # helpers ---------------------------------------------------------

    def _call(self, method, path, key=None, body=None, raw=None, **params):
        headers = {"Authorization": f"Bearer {key or self.key}"} if key is not False else {}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        response = self.url_open(f"/api/v1/{path}", method=method, headers=headers,
                                 json=body, data=raw, params=params or None)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload

    # authentication --------------------------------------------------

    def test_missing_or_wrong_key_is_refused_and_logged(self):
        status, payload = self._call("GET", "partners", key=False)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")
        status, _payload = self._call("GET", "partners", key="not-a-real-key-at-all")
        self.assertEqual(status, 401)
        logs = self.env["rest.api.log"].search([("status", "=", 401)])
        self.assertEqual(len(logs), 2)
        self.assertFalse(logs.client_id)

    def test_keys_are_stored_hashed_and_can_be_rotated(self):
        self.assertTrue(self.client.key_prefix and self.key.startswith(self.client.key_prefix))
        self.assertNotEqual(self.client.sudo().key_hash, self.key)
        self.assertNotIn(self.key, self.client.sudo().key_hash)
        old_key = self.key
        new_key = self._new_key(self.client)
        self.assertEqual(self._call("GET", "ping", key=old_key)[0], 401)
        self.assertEqual(self._call("GET", "ping", key=new_key)[0], 200)
        self.client.action_revoke_key()
        self.assertEqual(self._call("GET", "ping", key=new_key)[0], 401)

    def test_key_dialog_works_for_a_normal_manager(self):
        """Regression: the dialog deletes its wizard (Done, and on regeneration),
        which failed for every user but the superuser."""
        manager = new_test_user(self.env, login="api_manager_ui",
                                groups="base.group_system,rest_api_connector.group_rest_api_manager")
        client = self.client.with_user(manager)
        Wizard = self.env["rest.api.key.wizard"].with_user(manager)
        first = Wizard.browse(client.action_generate_key()["res_id"])
        second = Wizard.browse(client.action_generate_key()["res_id"])  # rotation removes the first dialog
        self.assertFalse(first.exists())
        self.assertEqual(self._call("GET", "ping", key=second.key)[0], 200)
        second.action_done()
        self.assertFalse(second.exists())

    def test_ping(self):
        status, payload = self._call("GET", "ping")
        self.assertEqual(status, 200)
        self.assertEqual(payload["client"], "Test shop")
        self.assertEqual(payload["user"], self.api_user.name)
        self.assertEqual(payload["endpoints"], ["partners"])

    # read ------------------------------------------------------------

    def test_search_applies_base_filter_and_field_selection(self):
        status, payload = self._call("GET", "partners", fields="name,email",
                                     domain=json.dumps([["name", "ilike", "ApiTest"]]), order="name desc")
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 2, "The person is outside the base filter.")
        self.assertEqual([r["name"] for r in payload["results"]], ["ApiTest Globex", "ApiTest Acme"])
        self.assertEqual(set(payload["results"][1]), {"id", "name", "email"})
        self.assertIsNone(payload["results"][0]["email"])

    def test_pagination_is_capped(self):
        status, payload = self._call("GET", "partners", limit="500", offset="0")
        self.assertEqual(status, 200)
        self.assertEqual(payload["limit"], 50)

    def test_hidden_fields_cannot_be_read_filtered_or_sorted(self):
        cases = [
            {"fields": "name,phone"},
            {"domain": json.dumps([["phone", "=", "+1 555 0100"]])},
            {"domain": json.dumps([["country_id.code", "=", "US"]])},
            {"order": "phone asc"},
            {"domain": "not json"},
        ]
        for params in cases:
            with self.subTest(params=params):
                status, payload = self._call("GET", "partners", **params)
                self.assertEqual(status, 400)
                self.assertIn("error", payload)

    def test_read_one_and_not_found(self):
        status, payload = self._call("GET", f"partners/{self.acme.id}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["email"], "info@acme.test")
        self.assertEqual(payload["category_id"], [])
        self.assertEqual(self._call("GET", f"partners/{self.person.id}")[0], 404)
        self.assertEqual(self._call("GET", "partners/999999999")[0], 404)
        self.assertEqual(self._call("GET", "unknown-route")[0], 404)

    def test_many2one_is_serialized_with_its_name(self):
        belgium = self.env.ref("base.be")
        self.acme.country_id = belgium
        payload = self._call("GET", f"partners/{self.acme.id}", fields="country_id")[1]
        self.assertEqual(payload["country_id"], {"id": belgium.id, "name": belgium.display_name})

    # write -----------------------------------------------------------

    def test_create(self):
        status, payload = self._call("POST", "partners",
                                     body={"name": "ApiTest Initech", "email": "hi@initech.test", "is_company": True})
        self.assertEqual(status, 201)
        record = self.env["res.partner"].browse(payload["id"])
        self.assertEqual(record.name, "ApiTest Initech")
        self.assertEqual(record.create_uid, self.api_user)

    def test_create_refuses_read_only_fields_and_bad_bodies(self):
        status, payload = self._call("POST", "partners", body={"name": "X", "is_company": True, "phone": "1"})
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "read_only_fields")
        self.assertEqual(self._call("POST", "partners", raw="{not json")[0], 400)
        self.assertEqual(self._call("POST", "partners", body=[1, 2])[0], 400)

    def test_create_outside_base_filter_is_rolled_back(self):
        status, payload = self._call("POST", "partners", body={"name": "ApiTest Lonely person"})
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "outside_base_filter")
        self.assertFalse(self.env["res.partner"].search([("name", "=", "ApiTest Lonely person")]))

    def test_update_and_forbidden_delete(self):
        status, payload = self._call("PATCH", f"partners/{self.acme.id}", body={"email": "sales@acme.test"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["email"], "sales@acme.test")
        self.assertEqual(self.acme.email, "sales@acme.test")
        status, payload = self._call("DELETE", f"partners/{self.acme.id}")
        self.assertEqual(status, 405)
        self.assertTrue(self.acme.exists())

    def test_delete_when_allowed(self):
        self.endpoint.allow_unlink = True
        self.env["res.partner"].search([("name", "=", "ApiTest Globex")])
        status, payload = self._call("DELETE", f"partners/{self.globex.id}")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"deleted": self.globex.id})
        self.assertFalse(self.globex.exists())

    # security --------------------------------------------------------

    def test_odoo_access_rights_still_apply(self):
        """The client's user can't read system parameters: the API answers 403."""
        Fields = self.env["ir.model.fields"]
        params = self.env["rest.api.endpoint"].create({
            "name": "params",
            "model_id": self.env["ir.model"]._get_id("ir.config_parameter"),
            "field_ids": [Command.set([Fields._get("ir.config_parameter", "key").id,
                                       Fields._get("ir.config_parameter", "value").id])],
        })
        self.client.endpoint_ids = [Command.link(params.id)]
        status, payload = self._call("GET", "params")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "forbidden")

    def test_api_managers_cannot_run_calls_as_a_more_powerful_user(self):
        """Regression: a REST API administrator without Settings rights could make a
        client run as the Odoo administrator, then read anything through the API."""
        manager = new_test_user(self.env, login="api_manager",
                                groups="base.group_user,rest_api_connector.group_rest_api_manager")
        Client = self.env["rest.api.client"].with_user(manager)
        with self.assertRaises(ValidationError):
            Client.create({"name": "Escalation", "user_id": self.env.ref("base.user_admin").id})
        with self.assertRaises(ValidationError):
            Client.create({"name": "Superuser", "user_id": self.env.ref("base.user_root").id})
        limited = new_test_user(self.env, login="api_limited", groups="base.group_user")
        self.assertTrue(Client.create({"name": "Fine", "user_id": limited.id}))

    def test_archived_run_as_user_is_refused(self):
        self.api_user.active = False
        self.assertEqual(self._call("GET", "ping")[0], 401)

    def test_update_cannot_leave_the_base_filter(self):
        Fields = self.env["ir.model.fields"]
        self.endpoint.writable_field_ids = [Command.link(Fields._get("res.partner", "is_company").id)]
        status, payload = self._call("PATCH", f"partners/{self.acme.id}", body={"is_company": False})
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "outside_base_filter")
        self.assertTrue(self.acme.is_company)

    def test_booleans_are_not_ids(self):
        Fields = self.env["ir.model.fields"]
        self.endpoint.writable_field_ids = [Command.link(Fields._get("res.partner", "country_id").id)]
        status, _payload = self._call("PATCH", f"partners/{self.acme.id}", body={"country_id": True})
        self.assertEqual(status, 422)

    def test_errors_use_the_client_user_language(self):
        self.env["res.lang"]._activate_lang("fr_FR")
        self.api_user.lang = "fr_FR"
        self.endpoint.allow_write = False
        status, payload = self._call("PATCH", f"partners/{self.acme.id}", body={"email": "x@y.test"})
        self.assertEqual(status, 405)
        self.assertEqual(payload["error"]["code"], "method_not_allowed")
        self.env["ir.module.module"]._load_module_terms(["rest_api_connector"], ["fr_FR"], overwrite=True)
        status, payload = self._call("PATCH", f"partners/{self.acme.id}", body={"email": "x@y.test"})
        self.assertNotIn("not allowed", payload["error"]["message"])

    def test_rate_limit(self):
        self.client.rate_limit = 2
        self.assertEqual(self._call("GET", "ping")[0], 200)
        self.assertEqual(self._call("GET", "ping")[0], 200)
        status, payload = self._call("GET", "ping")
        self.assertEqual(status, 429)
        self.assertEqual(payload["error"]["code"], "rate_limited")

    def test_ip_allow_list(self):
        self.client.allowed_ips = "10.0.0.0/8"
        self.assertEqual(self._call("GET", "ping")[0], 403)
        self.client.allowed_ips = "127.0.0.1, 10.0.0.0/8"
        self.assertEqual(self._call("GET", "ping")[0], 200)
        with self.assertRaises(ValidationError):
            self.client.allowed_ips = "not-an-ip"

    # documentation ---------------------------------------------------

    def test_openapi_reflects_the_configuration(self):
        status, spec = self._call("GET", "openapi.json")
        self.assertEqual(status, 200)
        self.assertEqual(spec["openapi"], "3.1.0")
        self.assertEqual(set(spec["paths"]["/api/v1/partners"]), {"get", "post"})
        self.assertEqual(set(spec["paths"]["/api/v1/partners/{id}"]), {"get", "patch", "put"})
        schemas = spec["components"]["schemas"]
        self.assertIn("email", schemas["Partners"]["properties"])
        self.assertEqual(schemas["Partners"]["properties"]["country_id"]["type"], ["object", "null"])
        self.assertEqual(set(schemas["PartnersInput"]["properties"]), {"name", "email", "is_company"})

    def test_docs_page_is_public_html(self):
        response = self.url_open("/api/v1/docs")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        self.assertIn("swagger-ui", response.text)
        csp = response.headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", csp)
        # Swagger UI is bundled: nothing is loaded from a third-party server
        self.assertNotIn("https://", response.text)
        self.assertNotIn("https://", csp)
        for asset in ("swagger-ui.css", "swagger-ui-bundle.js"):
            path = f"/rest_api_connector/static/lib/swagger-ui/{asset}"
            self.assertIn(path, response.text)
            self.assertEqual(self.url_open(path).status_code, 200, f"{asset} is served by Odoo")

    # configuration ---------------------------------------------------

    def test_endpoint_configuration_is_validated(self):
        Fields = self.env["ir.model.fields"]
        name_field = Fields._get("res.partner", "name")
        email_field = Fields._get("res.partner", "email")
        base = {"model_id": self.env["ir.model"]._get_id("res.partner"),
                "field_ids": [Command.set(name_field.ids)]}
        for name in ("docs", "Partners", "a", "with space"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                self.env["rest.api.endpoint"].create(dict(base, name=name))
        with self.assertRaises(ValidationError):
            self.env["rest.api.endpoint"].create(dict(base, name="contacts",
                                                      writable_field_ids=[Command.set(email_field.ids)]))
        with self.assertRaises(ValidationError):
            self.env["rest.api.endpoint"].create(dict(base, name="contacts2", domain="[('nope', '=', 1)]"))
