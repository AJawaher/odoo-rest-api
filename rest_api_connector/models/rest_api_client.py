import hashlib
import hmac
import ipaddress
import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

KEY_PREFIX_LENGTH = 8


class RestApiClient(models.Model):
    _name = "rest.api.client"
    _description = "REST API Client"
    _order = "name"

    name = fields.Char(required=True, help="The external system, for example 'Web shop' or 'Mobile app'.")
    active = fields.Boolean(default=True)
    user_id = fields.Many2one(
        "res.users", string="Run As", required=True, ondelete="restrict",
        domain=[("share", "=", False)],
        help="Every API call runs with this user's access rights and record rules. "
             "Use a dedicated user with only the rights the integration needs.",
    )
    endpoint_ids = fields.Many2many("rest.api.endpoint", string="Allowed Endpoints")
    rate_limit = fields.Integer(string="Requests per Minute", default=60,
                                help="0 means no limit.")
    allowed_ips = fields.Char(
        string="Allowed IP Addresses",
        help="Comma-separated IP addresses or networks (e.g. 203.0.113.7, 10.0.0.0/8). Empty: any address.",
    )
    key_prefix = fields.Char(readonly=True, copy=False, index=True,
                             help="First characters of the API key, to recognise it.")
    key_hash = fields.Char(readonly=True, copy=False, groups="base.group_system")
    key_created = fields.Datetime(readonly=True, copy=False)
    log_ids = fields.One2many("rest.api.log", "client_id", string="Requests")
    request_count_24h = fields.Integer(compute="_compute_usage", string="Requests (24h)")
    last_request = fields.Datetime(compute="_compute_usage")

    _positive_rate = models.Constraint("CHECK(rate_limit >= 0)", "The rate limit can't be negative.")

    @api.model
    def _check_delegated_user(self, user):
        """An integration acts as ``user``: whoever configures it must not hand out
        more rights than they have themselves (otherwise a REST API administrator
        could run calls as an Odoo administrator and read anything)."""
        if not user:
            return
        if user._is_superuser():
            raise ValidationError(_("Integrations cannot run as the superuser."))
        if not user.active or user.share:
            raise ValidationError(_("%s must be an active internal user.", user.name))
        # constraints run as sudo: decide on the real user, not on env.su
        configurer = self.env.user
        if configurer._is_superuser() or configurer.has_group("base.group_system"):
            return
        extra = user.all_group_ids - configurer.all_group_ids
        if extra:
            raise ValidationError(_(
                "%(user)s has access rights that you don't have (%(groups)s): "
                "you can only choose a user with the same or fewer rights.",
                user=user.name, groups=", ".join(extra.with_context(lang=configurer.lang).mapped("full_name")),
            ))

    @api.constrains("user_id")
    def _check_user_id(self):
        for client in self:
            self._check_delegated_user(client.user_id)

    @api.constrains("allowed_ips")
    def _check_allowed_ips(self):
        for client in self:
            for item in client._ip_networks_raw():
                try:
                    ipaddress.ip_network(item, strict=False)
                except ValueError as error:
                    raise ValidationError(_("'%s' is not a valid IP address or network.", item)) from error

    def _compute_usage(self):
        Log = self.env["rest.api.log"]
        since = fields.Datetime.now() - timedelta(hours=24)
        counts = dict(Log._read_group([("client_id", "in", self.ids), ("create_date", ">=", since)],
                                      ["client_id"], ["__count"]))
        lasts = dict(Log._read_group([("client_id", "in", self.ids)], ["client_id"], ["create_date:max"]))
        for client in self:
            client.request_count_24h = counts.get(client, 0)
            client.last_request = lasts.get(client)

    # ------------------------------------------------------------------
    # Keys
    # ------------------------------------------------------------------

    @api.model
    def _hash_key(self, key):
        secret = self.env["ir.config_parameter"].sudo().get_param("database.secret")
        return hmac.new(secret.encode(), key.encode(), hashlib.sha256).hexdigest()

    def action_generate_key(self):
        """Create a new key (the previous one stops working) and show it once."""
        self.ensure_one()
        key = secrets.token_urlsafe(32)
        self.sudo().write({
            "key_prefix": key[:KEY_PREFIX_LENGTH],
            "key_hash": self._hash_key(key),
            "key_created": fields.Datetime.now(),
        })
        self.env["rest.api.key.wizard"].search([("create_uid", "=", self.env.uid)]).unlink()
        wizard = self.env["rest.api.key.wizard"].create({"client_id": self.id, "key": key})
        return {
            "type": "ir.actions.act_window",
            "name": _("New API key"),
            "res_model": "rest.api.key.wizard",
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
        }

    def action_revoke_key(self):
        self.sudo().write({"key_prefix": False, "key_hash": False, "key_created": False})

    @api.model
    def _authenticate(self, key):
        """Return the active client owning ``key``, or an empty recordset. A client
        whose run-as user was archived (someone who left, for example) is refused."""
        if not key or len(key) < KEY_PREFIX_LENGTH:
            return self.browse()
        candidates = self.sudo().search([("key_prefix", "=", key[:KEY_PREFIX_LENGTH])])
        digest = self._hash_key(key)
        for client in candidates:
            if client.key_hash and hmac.compare_digest(client.key_hash, digest):
                return client if client.user_id.active else self.browse()
        return self.browse()

    # ------------------------------------------------------------------
    # Limits
    # ------------------------------------------------------------------

    def _ip_networks_raw(self):
        return [item.strip() for item in (self.allowed_ips or "").split(",") if item.strip()]

    def _ip_allowed(self, address):
        self.ensure_one()
        networks = self._ip_networks_raw()
        if not networks:
            return True
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in ipaddress.ip_network(item, strict=False) for item in networks)

    def _rate_limited(self):
        self.ensure_one()
        if not self.rate_limit:
            return False
        since = fields.Datetime.now() - timedelta(minutes=1)
        # calls refused by the limit itself don't count: a client that retries
        # right after a 429 is not kept blocked (failed calls still count, so a
        # flood of bad requests is limited too)
        recent = self.env["rest.api.log"].sudo().search_count(
            [("client_id", "=", self.id), ("create_date", ">=", since), ("status", "!=", 429)],
            limit=self.rate_limit)
        return recent >= self.rate_limit

    def _get_endpoint(self, route):
        self.ensure_one()
        endpoint = self.endpoint_ids.filtered(lambda e: e.name == route and e.active)
        return endpoint[:1]

    def action_view_logs(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("rest_api_connector.action_rest_api_log")
        action["domain"] = [("client_id", "=", self.id)]
        return action
