from datetime import date, datetime, timedelta

from psycopg2 import IntegrityError

from odoo import Command, fields
from odoo.exceptions import ValidationError
from odoo.tests import Form, TransactionCase, new_test_user, tagged
from odoo.tools import SQL, mute_logger

from odoo.addons.rest_api_connector.models.rest_api_endpoint import ApiError


@tagged("post_install", "-at_install")
class TestConfiguration(TransactionCase):
    """Endpoint and client configuration, and the helpers the controller relies on."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, login="config_api_user", groups="base.group_user")
        cls.partner_model = cls.env["ir.model"]._get_id("res.partner")
        cls.endpoint = cls.env["rest.api.endpoint"].create({
            "name": "contacts",
            "model_id": cls.partner_model,
            "field_ids": [Command.set(cls._fields_of("res.partner", "name", "email", "country_id",
                                                     "category_id", "create_date", "color", "is_company"))],
            "writable_field_ids": [Command.set(cls._fields_of("res.partner", "name", "country_id", "category_id"))],
        })
        cls.client = cls.env["rest.api.client"].create({"name": "Config client", "user_id": cls.user.id})

    @classmethod
    def _fields_of(cls, model, *names):
        return [cls.env["ir.model.fields"]._get(model, name).id for name in names]

    def _endpoint_values(self, **values):
        return dict({"name": "other", "model_id": self.partner_model,
                     "field_ids": [Command.set(self._fields_of("res.partner", "name"))]}, **values)

    # endpoint constraints ----------------------------------------------

    def test_route_names(self):
        Endpoint = self.env["rest.api.endpoint"]
        for name in ("sale-orders", "a1", "x_y-z", "a" * 64):
            with self.subTest(name=name):
                self.assertTrue(Endpoint.create(self._endpoint_values(name=name)))
        for name in ("ping", "openapi.json", "1abc", "-abc", "a" * 65, "émile", "a/b", ""):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                Endpoint.create(self._endpoint_values(name=name))

    def test_route_names_are_unique(self):
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            self.env["rest.api.endpoint"].create(self._endpoint_values(name="contacts"))
            self.env.flush_all()

    def test_page_size_and_rate_limit_must_be_positive(self):
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            self.endpoint.max_limit = 0
            self.env.flush_all()
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            self.client.rate_limit = -1
            self.env.flush_all()

    def test_exposed_fields_must_be_simple_fields_of_the_model(self):
        Endpoint = self.env["rest.api.endpoint"]
        cases = {
            "no field": [],
            "other model": self._fields_of("res.partner", "name") + self._fields_of("res.users", "login"),
            "binary": self._fields_of("res.partner", "name", "image_1920"),
        }
        for label, field_ids in cases.items():
            with self.subTest(label), self.assertRaises(ValidationError):
                Endpoint.create(self._endpoint_values(field_ids=[Command.set(field_ids)]))
        with self.assertRaises(ValidationError):
            self.endpoint.field_ids = [Command.unlink(self._fields_of("res.partner", "country_id")[0])]

    def test_base_filter_must_be_a_valid_domain(self):
        for domain in ("[('nope', '=', 1)]", "not python", "[('name', 'like')]"):
            with self.subTest(domain=domain), self.assertRaises(ValidationError):
                self.endpoint.domain = domain
        self.endpoint.domain = "[('is_company', '=', True), ('name', '!=', False)]"
        self.assertEqual(self.endpoint._get_base_domain(), [("is_company", "=", True), ("name", "!=", False)])

    def test_choosing_a_model_proposes_a_route_and_resets_the_fields(self):
        form = Form(self.env["rest.api.endpoint"])
        form.model_id = self.env["ir.model"]._get("res.partner.category")
        self.assertEqual(form.name, "res-partner-category")
        form.field_ids.add(self.env["ir.model.fields"]._get("res.partner.category", "name"))
        form.model_id = self.env["ir.model"]._get("res.country")
        self.assertEqual(form.name, "res-partner-category", "a route already typed is kept")
        self.assertFalse(form.field_ids)
        form.name = "countries"
        form.field_ids.add(self.env["ir.model.fields"]._get("res.country", "name"))
        endpoint = form.save()
        self.assertEqual((endpoint.model_name, endpoint.field_ids.name), ("res.country", "name"))

    # parsers -----------------------------------------------------------

    def assertApiError(self, code, function, *args):
        with self.assertRaises(ApiError) as caught:
            function(*args)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_operations_are_checked_one_by_one(self):
        self.endpoint.write({"allow_read": False, "allow_create": True, "allow_write": False, "allow_unlink": True})
        for operation in ("create", "unlink"):
            self.endpoint._check_operation(operation)
        for operation in ("read", "write"):
            with self.subTest(operation=operation):
                error = self.assertApiError("method_not_allowed", self.endpoint._check_operation, operation)
                self.assertEqual(error.status, 405)
                self.assertIn("/contacts", error.message)

    def test_domain_parser(self):
        parse = self.endpoint._parse_domain
        self.assertEqual(parse(None), [])
        self.assertEqual(parse([["name", "ilike", "a"], "|", ["email", "=", False], ["id", ">", 3]]),
                         [("name", "ilike", "a"), "|", ("email", "=", False), ("id", ">", 3)])
        for operator in ("child_of", "parent_of", "in", "not in"):
            self.assertEqual(parse([["category_id", operator, [1]]]), [("category_id", operator, [1])])
        self.assertEqual(parse([["category_id", "=", False]]), [("category_id", "=", False)])
        # relational fields are filtered by id only: a text search would run the
        # related model's name search, which covers its hidden fields
        for raw in ({"name": 1}, "name", [["phone", "=", "1"]], [["name", "any", []]], [["name", "=", 1, 2]],
                    ["and"], [None], [["category_id.name", "=", "x"]], [["category_id", "=ilike", "x"]],
                    [["category_id", "in", ["x"]]], [["category_id", "=", True]]):
            with self.subTest(raw=raw):
                self.assertApiError("invalid_domain", parse, raw)

    def test_order_and_fields_parsers(self):
        self.assertIsNone(self.endpoint._parse_order(""))
        self.assertEqual(self.endpoint._parse_order(" name  desc ,id"), "name desc, id")
        for raw in ("name up", "phone", "name asc x", "name,,id"):
            with self.subTest(raw=raw):
                self.assertApiError("invalid_order", self.endpoint._parse_order, raw)
        self.assertEqual(self.endpoint._parse_fields(None), sorted(self.endpoint._exposed()))
        self.assertEqual(self.endpoint._parse_fields("email"), ["email", "id"])
        error = self.assertApiError("invalid_fields", self.endpoint._parse_fields, "email,phone,vat")
        self.assertIn("phone, vat", error.message)

    # (de)serialization -------------------------------------------------

    def test_values_are_serialized_as_json_types(self):
        belgium = self.env.ref("base.be")
        partner = self.env["res.partner"].create({"name": "Serialized", "country_id": belgium.id, "color": 0})
        self.env.flush_all()
        self.env.cr.execute(SQL("UPDATE res_partner SET create_date = %s WHERE id = %s",
                                datetime(2026, 3, 4, 5, 6, 7), partner.id))
        partner.invalidate_recordset()
        row = self.endpoint._serialize(partner, self.endpoint._parse_fields(None))[0]
        self.assertEqual(row, {
            "id": partner.id, "name": "Serialized", "email": None, "is_company": False, "color": 0,
            "country_id": {"id": belgium.id, "name": belgium.display_name}, "category_id": [],
            "create_date": "2026-03-04T05:06:07Z",
        })

    def test_dates_and_floats_are_serialized(self):
        rates = self.env["rest.api.endpoint"].create({
            "name": "rates", "model_id": self.env["ir.model"]._get_id("res.currency.rate"),
            "field_ids": [Command.set(self._fields_of("res.currency.rate", "name", "rate", "currency_id"))],
        })
        rate = self.env["res.currency.rate"].create({
            "name": date(2026, 1, 31), "rate": 1.25, "currency_id": self.env.ref("base.EUR").id,
        })
        row = rates._serialize(rate, ["id", "name", "rate"])[0]
        self.assertEqual(row, {"id": rate.id, "name": "2026-01-31", "rate": 1.25})

    def test_deserialize_maps_relations_to_orm_values(self):
        Partner = self.env["res.partner"]
        tag = self.env["res.partner.category"].create({"name": "Config tag"})
        values = self.endpoint._deserialize({"name": "N", "country_id": None, "category_id": [tag.id]}, Partner)
        self.assertEqual(values, {"name": "N", "country_id": False, "category_id": [Command.set([tag.id])]})
        self.assertEqual(self.endpoint._deserialize({"name": None}, Partner), {"name": False})
        self.assertEqual(self.endpoint._deserialize({"country_id": 5}, Partner), {"country_id": 5})
        for payload, code in (([], "invalid_body"), ({}, "invalid_body"), (None, "invalid_body"),
                              ({"email": "x"}, "read_only_fields"), ({"category_id": [False]}, "invalid_value"),
                              ({"category_id": "1"}, "invalid_value"), ({"country_id": 1.0}, "invalid_value")):
            with self.subTest(payload=payload):
                self.assertApiError(code, self.endpoint._deserialize, payload, Partner)

    # clients -----------------------------------------------------------

    def test_run_as_user_must_be_an_active_internal_user(self):
        Client = self.env["rest.api.client"]
        portal = new_test_user(self.env, login="config_portal", groups="base.group_portal")
        archived = new_test_user(self.env, login="config_archived", groups="base.group_user")
        archived.active = False
        for user in (portal, archived, self.env.ref("base.user_root")):
            with self.subTest(user=user.login), self.assertRaises(ValidationError):
                Client.create({"name": "Wrong user", "user_id": user.id})
        with self.assertRaises(ValidationError):
            self.client.user_id = portal

    def test_allowed_ips(self):
        client = self.client
        cases = {
            "": {"8.8.8.8": True, "::1": True},
            " 203.0.113.7 , ": {"203.0.113.7": True, "203.0.113.8": False},
            "10.0.0.0/8,2001:db8::/32": {"10.20.30.40": True, "2001:db8::5": True, "2001:db9::5": False,
                                         "11.0.0.1": False, "not-an-ip": False, "": False},
            "10.1.2.3/8": {"10.200.0.1": True},  # host bits are tolerated
        }
        for allowed, addresses in cases.items():
            client.allowed_ips = allowed
            for address, expected in addresses.items():
                with self.subTest(allowed=allowed, address=address):
                    self.assertEqual(client._ip_allowed(address), expected)
        for wrong in ("10.0.0.0/8, nope", "10.0.0.300", "10.0.0.0/33", "2001:db8::/129"):
            with self.subTest(wrong=wrong), self.assertRaises(ValidationError):
                client.allowed_ips = wrong

    def test_key_generation_shows_the_key_once_and_stores_a_hash(self):
        self.assertFalse(self.client.key_prefix)
        action = self.client.action_generate_key()
        self.assertEqual((action["res_model"], action["target"]), ("rest.api.key.wizard", "new"))
        wizard = self.env["rest.api.key.wizard"].browse(action["res_id"])
        key = wizard.key
        self.assertGreaterEqual(len(key), 40)
        self.assertEqual(self.client.key_prefix, key[:8])
        self.assertTrue(self.client.key_created)
        self.assertEqual(self.client._authenticate(key), self.client)
        self.assertEqual(self.client.sudo().key_hash, self.client._hash_key(key))
        self.assertNotEqual(self.client._hash_key(key), self.client._hash_key(key + "x"))
        # a new key replaces the previous dialog of the same user
        second = self.env["rest.api.key.wizard"].browse(self.client.action_generate_key()["res_id"])
        self.assertFalse(wizard.exists())
        self.assertFalse(self.client._authenticate(key))
        self.assertEqual(second.action_done(), {"type": "ir.actions.act_window_close"})
        self.assertFalse(second.exists(), "closing the dialog forgets the key")
        for wrong in (None, "", "short", key):
            self.assertFalse(self.client._authenticate(wrong))

    def test_usage_counters(self):
        Log = self.env["rest.api.log"]
        other = self.client.copy({"name": "Other"})
        Log.create([{"client_id": self.client.id, "method": "GET", "path": "/api/v1/ping", "status": 200}] * 3
                   + [{"client_id": other.id, "method": "GET", "path": "/api/v1/ping", "status": 200}])
        old = Log.create({"client_id": self.client.id, "method": "GET", "path": "/api/v1/ping", "status": 200})
        self.env.flush_all()
        self.env.cr.execute(SQL("UPDATE rest_api_log SET create_date = %s WHERE id = %s",
                                fields.Datetime.now() - timedelta(days=2), old.id))
        (self.client | other).invalidate_recordset(["request_count_24h", "last_request"])
        self.assertEqual((self.client.request_count_24h, other.request_count_24h), (3, 1))
        self.assertTrue(self.client.last_request)
        self.assertGreater(self.client.last_request, fields.Datetime.now() - timedelta(days=1))
        unused = self.client.copy({"name": "Unused"})
        self.assertEqual((unused.request_count_24h, unused.last_request), (0, False))
        action = self.client.action_view_logs()
        self.assertEqual(action["res_model"], "rest.api.log")
        self.assertEqual(action["domain"], [("client_id", "=", self.client.id)])
