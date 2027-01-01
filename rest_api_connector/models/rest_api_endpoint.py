import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.fields import Command
from odoo.tools.safe_eval import safe_eval

RESERVED_NAMES = {"ping", "docs", "openapi.json"}
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
# "any" / "not any" are left out on purpose: their sub-domain could filter on
# fields of the related model that the endpoint doesn't expose.
DOMAIN_OPERATORS = {"=", "!=", ">", ">=", "<", "<=", "like", "ilike", "not like", "not ilike",
                    "=like", "=ilike", "in", "not in", "child_of", "parent_of"}
EXCLUDED_TYPES = ("binary", "json", "properties", "properties_definition", "reference", "many2one_reference")

# Odoo field type -> OpenAPI schema
OPENAPI_TYPES = {
    "char": {"type": "string"},
    "text": {"type": "string"},
    "html": {"type": "string", "contentMediaType": "text/html"},
    "integer": {"type": "integer"},
    "float": {"type": "number"},
    "monetary": {"type": "number"},
    "boolean": {"type": "boolean"},
    "date": {"type": "string", "format": "date"},
    "datetime": {"type": "string", "format": "date-time"},
    "one2many": {"type": "array", "items": {"type": "integer"}},
    "many2many": {"type": "array", "items": {"type": "integer"}},
}


class ApiError(Exception):
    """An error returned to the API caller as JSON with an HTTP status."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class RestApiEndpoint(models.Model):
    _name = "rest.api.endpoint"
    _description = "REST API Endpoint"
    _order = "name"

    name = fields.Char(
        string="Route",
        required=True,
        help="URL segment of the endpoint: /api/v1/<route>. Lowercase letters, digits, - and _.",
    )
    active = fields.Boolean(default=True)
    description = fields.Text(help="Shown in the API documentation.")
    model_id = fields.Many2one(
        "ir.model", string="Model", required=True, ondelete="cascade",
        domain=[("transient", "=", False), ("abstract", "=", False)],
    )
    model_name = fields.Char(related="model_id.model", store=True, string="Model Name")
    field_ids = fields.Many2many(
        "ir.model.fields", "rest_api_endpoint_field_rel", "endpoint_id", "field_id",
        string="Exposed Fields",
        domain="[('model_id', '=', model_id), ('ttype', 'not in', %s)]" % (list(EXCLUDED_TYPES),),
        help="Fields returned by the API and usable in filters and sorting. The id is always returned.",
    )
    writable_field_ids = fields.Many2many(
        "ir.model.fields", "rest_api_endpoint_writable_field_rel", "endpoint_id", "field_id",
        string="Writable Fields",
        domain="[('id', 'in', field_ids), ('readonly', '=', False), ('store', '=', True)]",
        help="Fields the API may set on create and update. Must be exposed fields.",
    )
    allow_read = fields.Boolean(string="Read", default=True)
    allow_create = fields.Boolean(string="Create")
    allow_write = fields.Boolean(string="Update")
    allow_unlink = fields.Boolean(string="Delete")
    domain = fields.Char(string="Base Filter", default="[]",
                         help="Always applied: records outside this filter don't exist for the API.")
    max_limit = fields.Integer(string="Maximum Page Size", default=100)

    _unique_name = models.Constraint("UNIQUE(name)", "Another endpoint already uses this route.")
    _positive_limit = models.Constraint("CHECK(max_limit > 0)", "The maximum page size must be positive.")

    @api.constrains("name")
    def _check_name(self):
        for endpoint in self:
            if endpoint.name in RESERVED_NAMES or not NAME_PATTERN.match(endpoint.name or ""):
                raise ValidationError(_(
                    "'%s' is not a valid route: use 2 to 64 lowercase letters, digits, - or _, "
                    "starting with a letter (ping, docs and openapi.json are reserved).", endpoint.name))

    @api.constrains("field_ids", "writable_field_ids", "model_id")
    def _check_fields(self):
        for endpoint in self:
            if not endpoint.field_ids:
                raise ValidationError(_("Endpoint '%s': expose at least one field.", endpoint.name))
            if endpoint.field_ids.filtered(
                    lambda f, model=endpoint.model_id: f.model_id != model or f.ttype in EXCLUDED_TYPES):
                raise ValidationError(_("Endpoint '%s': exposed fields must be simple fields of the model.",
                                        endpoint.name))
            if endpoint.writable_field_ids - endpoint.field_ids:
                raise ValidationError(_("Endpoint '%s': writable fields must also be exposed.", endpoint.name))

    @api.constrains("domain", "model_id")
    def _check_domain(self):
        for endpoint in self:
            try:
                self.env[endpoint.model_name].search_count(endpoint._get_base_domain(), limit=1)
            except Exception as error:
                raise ValidationError(_("Endpoint '%(name)s': the base filter is not valid: %(error)s",
                                        name=endpoint.name, error=error)) from error

    @api.onchange("model_id")
    def _onchange_model_id(self):
        self.field_ids = self.writable_field_ids = False
        if self.model_id and not self.name:
            self.name = self.model_id.model.replace(".", "-")

    # ------------------------------------------------------------------
    # Helpers used by the controller (called in sudo on the endpoint, the
    # data access itself always runs as the client's user)
    # ------------------------------------------------------------------

    def _get_base_domain(self):
        self.ensure_one()
        return safe_eval(self.domain or "[]", {})

    def _exposed(self):
        return {"id"} | set(self.field_ids.mapped("name"))

    def _check_operation(self, operation):
        allowed = {"read": self.allow_read, "create": self.allow_create,
                   "write": self.allow_write, "unlink": self.allow_unlink}[operation]
        if not allowed:
            messages = {
                "read": _("Reading is not allowed on /%s.", self.name),
                "create": _("Creating records is not allowed on /%s.", self.name),
                "write": _("Updating records is not allowed on /%s.", self.name),
                "unlink": _("Deleting records is not allowed on /%s.", self.name),
            }
            raise ApiError(405, "method_not_allowed", messages[operation])

    def _parse_fields(self, raw):
        exposed = self._exposed()
        if not raw:
            return sorted(exposed)
        requested = {name.strip() for name in raw.split(",") if name.strip()}
        unknown = requested - exposed
        if unknown:
            raise ApiError(400, "invalid_fields", _("Unknown or hidden fields: %s", ", ".join(sorted(unknown))))
        return sorted(requested | {"id"})

    def _parse_domain(self, raw):
        """Validate a JSON domain sent by the caller: only exposed fields may be
        used, so that filters can't reveal hidden data."""
        if raw in (None, "", []):
            return []
        if not isinstance(raw, list):
            raise ApiError(400, "invalid_domain", _("The domain must be a JSON list."))
        exposed = self._exposed()
        model_fields = self.env[self.model_name]._fields
        for term in raw:
            if isinstance(term, str):
                if term not in ("&", "|", "!"):
                    raise ApiError(400, "invalid_domain", _("Unknown domain operator %r.", term))
                continue
            if not isinstance(term, (list, tuple)) or len(term) != 3:
                raise ApiError(400, "invalid_domain", _("Each condition must be [field, operator, value]."))
            path, operator, value = term
            if not isinstance(path, str) or path.split(".")[0] not in exposed:
                raise ApiError(400, "invalid_domain", _("Filtering on %r is not allowed.", path))
            if "." in path:
                raise ApiError(400, "invalid_domain", _("Filtering on related paths (%r) is not allowed.", path))
            if operator not in DOMAIN_OPERATORS:
                raise ApiError(400, "invalid_domain", _("Unsupported operator %r.", operator))
            if model_fields[path].relational and not self._is_id_condition(operator, value):
                # a text search on a relation runs the related model's name search,
                # which covers hidden fields (a partner's email, ref, vat...)
                raise ApiError(400, "invalid_domain", _(
                    "Relational fields are filtered by id: %r expects =, !=, in, not in, child_of or parent_of with ids.",
                    path))
        return [tuple(term) if isinstance(term, list) else term for term in raw]

    @staticmethod
    def _is_id_condition(operator, value):
        def is_id(v):
            return type(v) is int  # not bool, although bool is an int subclass
        if operator in ("=", "!="):
            return value is False or value is None or is_id(value)
        if operator in ("in", "not in", "child_of", "parent_of"):
            return isinstance(value, list) and all(is_id(v) for v in value)
        return False

    def _parse_order(self, raw):
        if not raw:
            return None
        exposed = self._exposed()
        parts = []
        for chunk in raw.split(","):
            tokens = chunk.strip().split()
            if not tokens or len(tokens) > 2 or tokens[0] not in exposed or (
                    len(tokens) == 2 and tokens[1].lower() not in ("asc", "desc")):
                raise ApiError(400, "invalid_order", _("Invalid sort expression %r.", chunk.strip()))
            parts.append(" ".join(tokens))
        return ", ".join(parts)

    def _serialize(self, records, field_names):
        result = []
        model_fields = records._fields
        for record in records:
            row = {}
            for name in field_names:
                field = model_fields[name]
                value = record[name]
                if field.type == "many2one":
                    row[name] = {"id": value.id, "name": value.display_name} if value else None
                elif field.type in ("one2many", "many2many"):
                    row[name] = value.ids
                elif field.type == "date":
                    row[name] = value.isoformat() if value else None
                elif field.type == "datetime":
                    row[name] = value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else None
                elif field.type == "boolean":
                    row[name] = bool(value)
                elif value is False and field.type not in ("integer", "float", "monetary"):
                    row[name] = None
                else:
                    row[name] = value
            result.append(row)
        return result

    def _deserialize(self, payload, model):
        """Turn a JSON body into ORM values, accepting only writable fields."""
        if not isinstance(payload, dict) or not payload:
            raise ApiError(400, "invalid_body", _("The body must be a non-empty JSON object."))
        writable = set(self.writable_field_ids.mapped("name"))
        unknown = set(payload) - writable
        if unknown:
            raise ApiError(422, "read_only_fields",
                           _("These fields can't be written: %s", ", ".join(sorted(unknown))))
        values = {}
        for name, value in payload.items():
            field = model._fields[name]
            if field.type in ("one2many", "many2many"):
                # type() rather than isinstance(): true/false are ints in Python
                if not isinstance(value, list) or not all(type(v) is int for v in value):
                    raise ApiError(422, "invalid_value", _("%s expects a list of ids.", name))
                self._check_ids_exist(model, field, value)
                values[name] = [Command.set(value)]
            elif field.type == "many2one":
                if value is not None and type(value) is not int:
                    raise ApiError(422, "invalid_value", _("%s expects an id or null.", name))
                if value:
                    self._check_ids_exist(model, field, [value])
                values[name] = value or False
            else:
                values[name] = value if value is not None else False
        return values

    def _check_ids_exist(self, model, field, ids):
        """An unknown related id is invalid data (422), not a missing record (404)."""
        missing = set(ids) - set(model.env[field.comodel_name].browse(ids).exists().ids)
        if missing:
            raise ApiError(422, "invalid_value", _("%(field)s: unknown id(s) %(ids)s.",
                                                   field=field.name, ids=", ".join(map(str, sorted(missing)))))

    def _openapi_schemas(self):
        """Return (read schema, write schema) of this endpoint."""
        model = self.env[self.model_name]
        read_props = {"id": {"type": "integer", "readOnly": True}}
        write_props = {}
        for field in self.field_ids:
            odoo_field = model._fields.get(field.name)
            if not odoo_field:
                continue
            if field.ttype == "many2one":
                schema = {"type": ["object", "null"], "properties": {
                    "id": {"type": "integer"}, "name": {"type": "string"}}}
                write_schema = {"type": ["integer", "null"], "description": f"id of {field.relation}"}
            elif field.ttype == "selection":
                keys = [key for key, _label in odoo_field._description_selection(self.env)]
                schema = write_schema = {"type": ["string", "null"], "enum": keys + [None]}
            else:
                schema = write_schema = dict(OPENAPI_TYPES.get(field.ttype, {"type": "string"}))
            schema = dict(schema, title=field.field_description)
            read_props[field.name] = schema
            if field in self.writable_field_ids:
                write_props[field.name] = dict(write_schema, title=field.field_description)
        required = [f.name for f in self.writable_field_ids if model._fields[f.name].required]
        write_schema = {"type": "object", "properties": write_props}
        if required:
            write_schema["required"] = required
        return {"type": "object", "properties": read_props}, write_schema
