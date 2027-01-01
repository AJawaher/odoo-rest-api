from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

MODELS = ("rest.api.endpoint", "rest.api.client", "rest.api.log", "rest.api.webhook",
          "rest.api.webhook.event", "rest.api.key.wizard")


@tagged("post_install", "-at_install")
class TestAccessRights(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.employee = new_test_user(cls.env, login="acl_employee", groups="base.group_user")
        cls.manager = new_test_user(cls.env, login="acl_api_manager",
                                    groups="base.group_user,rest_api_connector.group_rest_api_manager")
        cls.other_manager = new_test_user(cls.env, login="acl_api_manager2",
                                          groups="base.group_user,rest_api_connector.group_rest_api_manager")
        cls.client = cls.env["rest.api.client"].create({"name": "ACL client", "user_id": cls.employee.id})
        cls.client.action_generate_key()
        cls.log = cls.env["rest.api.log"].create({"client_id": cls.client.id, "method": "GET",
                                                  "path": "/api/v1/ping", "status": 200})
        cls.webhook = cls.env["rest.api.webhook"].create({
            "name": "ACL hook", "model_id": cls.env["ir.model"]._get_id("res.partner.category"),
            "url": "https://hooks.example.com/acl", "user_id": cls.employee.id, "on_create": False,
            "on_write": False,
        })
        cls.event = cls.env["rest.api.webhook.event"].create({
            "webhook_id": cls.webhook.id, "event": "create", "res_id": 1, "payload": {"id": 1}})

    def _can(self, user, model, mode):
        return self.env["ir.model.access"].with_user(user).check(model, mode, raise_exception=False)

    def test_employees_have_no_access_at_all(self):
        for model in MODELS:
            for mode in ("read", "write", "create", "unlink"):
                with self.subTest(model=model, mode=mode):
                    self.assertFalse(self._can(self.employee, model, mode))
            with self.subTest(model=model), self.assertRaises(AccessError):
                self.env[model].with_user(self.employee).search([])

    def test_api_manager_rights(self):
        expected = {
            "rest.api.endpoint": {"read", "write", "create", "unlink"},
            "rest.api.client": {"read", "write", "create", "unlink"},
            "rest.api.webhook": {"read", "write", "create", "unlink"},
            "rest.api.log": {"read", "unlink"},  # the request log can't be forged
            "rest.api.webhook.event": {"read", "write", "unlink"},  # deliveries only come from the rules
        }
        for model, modes in expected.items():
            for mode in ("read", "write", "create", "unlink"):
                with self.subTest(model=model, mode=mode):
                    self.assertEqual(self._can(self.manager, model, mode), mode in modes)

    def test_api_manager_cannot_forge_logs_or_deliveries(self):
        Log = self.env["rest.api.log"].with_user(self.manager)
        with self.assertRaises(AccessError):
            Log.create({"method": "GET", "path": "/x", "status": 200})
        with self.assertRaises(AccessError):
            self.log.with_user(self.manager).status = 500
        with self.assertRaises(AccessError):
            self.env["rest.api.webhook.event"].with_user(self.manager).create({
                "webhook_id": self.webhook.id, "event": "create", "res_id": 2})
        self.event.with_user(self.manager).action_retry()
        self.log.with_user(self.manager).unlink()
        self.assertFalse(self.log.exists())

    def test_api_manager_manages_clients_endpoints_and_webhooks(self):
        Endpoint = self.env["rest.api.endpoint"].with_user(self.manager)
        endpoint = Endpoint.create({
            "name": "acl-tags", "model_id": self.env["ir.model"]._get_id("res.partner.category"),
            "field_ids": [Command.set([self.env["ir.model.fields"]._get("res.partner.category", "name").id])],
        })
        client = self.env["rest.api.client"].with_user(self.manager).create({
            "name": "Managed", "user_id": self.employee.id, "endpoint_ids": [Command.set(endpoint.ids)]})
        self.assertEqual(client.create_uid, self.manager)
        webhook = self.webhook.with_user(self.manager)
        self.assertTrue(webhook.secret, "managers see the signing secret, to configure the receiver")
        webhook.url = "https://hooks.example.com/other"
        client.unlink()
        endpoint.unlink()

    def test_key_hash_is_reserved_to_settings_administrators(self):
        client = self.client.with_user(self.manager)
        self.assertTrue(client.key_prefix)
        with self.assertRaises(AccessError):
            client.read(["key_hash"])
        admin_client = self.client.with_user(self.env.ref("base.user_admin"))
        self.assertTrue(admin_client.key_hash)

    def test_new_keys_are_only_visible_to_their_creator(self):
        action = self.client.with_user(self.manager).action_generate_key()
        Wizard = self.env["rest.api.key.wizard"]
        self.assertTrue(Wizard.with_user(self.manager).browse(action["res_id"]).key)
        self.assertFalse(Wizard.with_user(self.other_manager).search([("id", "=", action["res_id"])]))
        with self.assertRaises(AccessError):
            Wizard.with_user(self.other_manager).browse(action["res_id"]).read(["key"])

    def test_delegation_is_limited_to_the_configurer_rights(self):
        sales = new_test_user(self.env, login="acl_partner_manager",
                              groups="base.group_user,base.group_partner_manager")
        Client = self.env["rest.api.client"].with_user(self.manager)
        with self.assertRaises(ValidationError):
            Client.create({"name": "More rights", "user_id": sales.id})
        with self.assertRaises(ValidationError):
            self.webhook.with_user(self.manager).user_id = sales
        settings_admin = self.env.ref("base.user_admin")
        self.assertTrue(self.env["rest.api.client"].with_user(settings_admin).create(
            {"name": "Admin may", "user_id": sales.id}))
