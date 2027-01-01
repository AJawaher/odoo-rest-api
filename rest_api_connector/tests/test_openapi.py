from odoo import Command
from odoo.tests import tagged

from .common import RestApiHttpCommon

ERROR_STATUSES = {"400", "401", "403", "404", "422", "429"}


@tagged("post_install", "-at_install")
class TestOpenApi(RestApiHttpCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.endpoint.write({
            "description": "Companies of the test shop",
            "field_ids": [Command.link(fid) for fid in
                          cls._fields_of("res.partner", "type", "create_date", "color", "partner_latitude")],
        })
        cls.tags = cls.env["rest.api.endpoint"].create({
            "name": "partner-tags",
            "model_id": cls.env["ir.model"]._get_id("res.partner.category"),
            "field_ids": [Command.set(cls._fields_of("res.partner.category", "name", "color"))],
            "writable_field_ids": [Command.set(cls._fields_of("res.partner.category", "name", "color"))],
            "allow_read": False, "allow_create": False, "allow_write": False, "allow_unlink": True,
            "max_limit": 10,
        })
        cls.client.endpoint_ids = [Command.link(cls.tags.id)]

    def _spec(self):
        status, spec = self._call("GET", "openapi.json")
        self.assertEqual(status, 200)
        return spec

    def test_spec_requires_a_valid_key(self):
        self.assertEqual(self._call("GET", "openapi.json", key=False)[0], 401)
        self.assertEqual(self._call("GET", "openapi.json", key="nope-nope-nope")[0], 401)

    def test_paths_follow_the_permissions_of_each_endpoint(self):
        paths = self._spec()["paths"]
        self.assertNotIn("/api/v1/partner-tags", paths, "no collection operation is allowed")
        self.assertEqual(set(paths["/api/v1/partner-tags/{id}"]), {"delete"})
        delete = paths["/api/v1/partner-tags/{id}"]["delete"]
        self.assertEqual(delete["tags"], ["partner-tags"])
        self.assertEqual(delete["parameters"][0]["name"], "id")
        self.tags.allow_unlink = False
        paths = self._spec()["paths"]
        self.assertFalse([path for path in paths if "partner-tags" in path])
        self.tags.write({"allow_read": True, "allow_create": True, "allow_write": True, "allow_unlink": True})
        paths = self._spec()["paths"]
        self.assertEqual(set(paths["/api/v1/partner-tags"]), {"get", "post"})
        self.assertEqual(set(paths["/api/v1/partner-tags/{id}"]), {"get", "patch", "put", "delete"})
        put = paths["/api/v1/partner-tags/{id}"]["put"]
        self.assertEqual(put["requestBody"], paths["/api/v1/partner-tags/{id}"]["patch"]["requestBody"])

    def test_read_only_endpoints_have_no_input_schema(self):
        self.tags.write({"allow_read": True, "allow_create": False, "allow_write": False, "allow_unlink": False})
        schemas = self._spec()["components"]["schemas"]
        self.assertIn("PartnerTags", schemas)
        self.assertNotIn("PartnerTagsInput", schemas)

    def test_inactive_and_foreign_endpoints_are_not_documented(self):
        foreign = self.env["rest.api.endpoint"].create({
            "name": "countries", "model_id": self.env["ir.model"]._get_id("res.country"),
            "field_ids": [Command.set(self._fields_of("res.country", "name"))],
        })
        self.tags.active = False
        spec = self._spec()
        self.assertEqual(set(spec["paths"]), {"/api/v1/partners", "/api/v1/partners/{id}"})
        self.assertEqual(set(spec["components"]["schemas"]), {"Error", "Partners", "PartnersInput"})
        self.assertTrue(foreign.exists())

    def test_schemas_describe_the_exposed_fields_only(self):
        schemas = self._spec()["components"]["schemas"]
        read = schemas["Partners"]["properties"]
        self.assertEqual(set(read), {"id", "name", "email", "is_company", "country_id", "category_id",
                                     "type", "create_date", "color", "partner_latitude"})
        self.assertNotIn("phone", read)
        self.assertEqual(read["id"], {"type": "integer", "readOnly": True})
        self.assertEqual(read["name"]["type"], "string")
        self.assertEqual(read["is_company"]["type"], "boolean")
        self.assertEqual(read["color"]["type"], "integer")
        self.assertEqual(read["partner_latitude"]["type"], "number")
        self.assertEqual((read["create_date"]["type"], read["create_date"]["format"]), ("string", "date-time"))
        self.assertEqual((read["category_id"]["type"], read["category_id"]["items"]), ("array", {"type": "integer"}))
        self.assertEqual(read["country_id"]["properties"], {"id": {"type": "integer"}, "name": {"type": "string"}})
        self.assertEqual(read["type"]["type"], ["string", "null"])
        self.assertIn("contact", read["type"]["enum"])
        self.assertIsNone(read["type"]["enum"][-1], "an empty selection is null")
        self.assertEqual(read["name"]["title"], self.env["ir.model.fields"]._get("res.partner", "name")
                         .field_description)

    def test_input_schemas_list_writable_and_required_fields(self):
        self.tags.allow_create = True  # an input schema exists only when the endpoint accepts writes
        schemas = self._spec()["components"]["schemas"]
        self.assertEqual(set(schemas["PartnersInput"]["properties"]), {"name", "email", "is_company"})
        self.assertNotIn("required", schemas["PartnersInput"], "no ORM-required writable field on partners")
        tags_input = schemas["PartnerTagsInput"]
        self.assertEqual(set(tags_input["properties"]), {"name", "color"})
        self.assertEqual(tags_input["required"], ["name"])
        self.endpoint.writable_field_ids = [Command.link(self._fields_of("res.partner", "country_id")[0])]
        country = self._spec()["components"]["schemas"]["PartnersInput"]["properties"]["country_id"]
        self.assertEqual(country["type"], ["integer", "null"])
        self.assertIn("res.country", country["description"])

    def test_operations_document_parameters_and_errors(self):
        spec = self._spec()
        search = spec["paths"]["/api/v1/partners"]["get"]
        self.assertEqual(search["description"], "Companies of the test shop")
        params = {param["name"]: param for param in search["parameters"]}
        self.assertEqual(set(params), {"domain", "fields", "order", "limit", "offset"})
        self.assertEqual(params["limit"]["schema"]["maximum"], 50)
        self.assertEqual(params["offset"]["schema"]["minimum"], 0)
        responses = search["responses"]
        self.assertEqual(set(responses), {"200"} | ERROR_STATUSES)
        for status in ERROR_STATUSES:
            self.assertEqual(responses[status]["content"]["application/json"]["schema"],
                             {"$ref": "#/components/schemas/Error"})
        results = responses["200"]["content"]["application/json"]["schema"]["properties"]["results"]
        self.assertEqual(results["items"], {"$ref": "#/components/schemas/Partners"})
        create = spec["paths"]["/api/v1/partners"]["post"]
        self.assertIn("201", create["responses"])
        self.assertEqual(create["requestBody"]["content"]["application/json"]["schema"],
                         {"$ref": "#/components/schemas/PartnersInput"})

    def test_spec_metadata(self):
        spec = self._spec()
        self.assertIn("Common shop", spec["info"]["title"])
        self.assertEqual(spec["servers"], [{"url": self.base_url()}])
        self.assertEqual(spec["security"], [{"bearerAuth": []}])
        self.assertEqual(spec["components"]["securitySchemes"]["bearerAuth"]["scheme"], "bearer")
        self.assertIn("Error", spec["components"]["schemas"])

    def test_every_documented_path_answers(self):
        """The spec is usable as is: each documented collection and item path is served."""
        self.tags.allow_read = True
        tag = self.env["res.partner.category"].create({"name": "EdgeTest tag"})
        for path in self._spec()["paths"]:
            url = path.removeprefix("/api/v1/").replace("{id}", str(self.acme.id if "partners" in path else tag.id))
            with self.subTest(path=path):
                self.assertEqual(self._call("GET", url)[0], 200)
