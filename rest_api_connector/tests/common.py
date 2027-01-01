from odoo import Command
from odoo.tests import HttpCase, new_test_user


class RestApiHttpCommon(HttpCase):
    """Shared data of the HTTP tests: a "partners" endpoint on companies, a
    client running as a limited user, and a few partners."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.api_user = new_test_user(cls.env, login="api_common_user",
                                     groups="base.group_user,base.group_partner_manager")
        cls.endpoint = cls.env["rest.api.endpoint"].create({
            "name": "partners",
            "model_id": cls.env["ir.model"]._get_id("res.partner"),
            "field_ids": [Command.set(cls._fields_of("res.partner", "name", "email", "is_company",
                                                     "country_id", "category_id"))],
            "writable_field_ids": [Command.set(cls._fields_of("res.partner", "name", "email", "is_company"))],
            "domain": "[('is_company', '=', True)]",
            "allow_read": True, "allow_create": True, "allow_write": True, "allow_unlink": False,
            "max_limit": 50,
        })
        cls.client = cls.env["rest.api.client"].create({
            "name": "Common shop",
            "user_id": cls.api_user.id,
            "endpoint_ids": [Command.set(cls.endpoint.ids)],
            "rate_limit": 0,
        })
        cls.key = cls._new_key(cls.client)
        Partner = cls.env["res.partner"]
        cls.acme = Partner.create({"name": "EdgeTest Acme", "email": "info@acme.test", "is_company": True,
                                   "phone": "+1 555 0100"})
        cls.globex = Partner.create({"name": "EdgeTest Globex", "is_company": True})
        cls.initech = Partner.create({"name": "EdgeTest Initech", "is_company": True})
        cls.person = Partner.create({"name": "EdgeTest Person", "parent_id": cls.acme.id})

    @classmethod
    def _fields_of(cls, model, *names):
        return [cls.env["ir.model.fields"]._get(model, name).id for name in names]

    @classmethod
    def _new_key(cls, client):
        action = client.action_generate_key()
        return cls.env["rest.api.key.wizard"].browse(action["res_id"]).key

    def _call(self, method, path, key=None, body=None, raw=None, headers=None, **params):
        all_headers = {"Authorization": f"Bearer {key or self.key}"} if key is not False else {}
        if raw is not None:
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        response = self.url_open(f"/api/v1/{path}", method=method, headers=all_headers,
                                 json=body, data=raw, params=params or None)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload

    def _logs(self, client=None):
        return self.env["rest.api.log"].search([("client_id", "=", (client or self.client).id)])
