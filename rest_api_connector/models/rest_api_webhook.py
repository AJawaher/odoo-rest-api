import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import uuid
from datetime import timedelta
from urllib.parse import urlparse

import requests

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .rest_api_endpoint import EXCLUDED_TYPES

_logger = logging.getLogger(__name__)

RETRY_DELAYS_MINUTES = [1, 5, 15, 60, 240]  # then the event is marked failed
DELIVERY_TIMEOUT = 10
BATCH_SIZE = 50
ALLOW_PRIVATE_PARAM = "rest_api_connector.allow_private_urls"


def is_private_address(address):
    ip = ipaddress.ip_address(address)
    return not ip.is_global or ip.is_multicast


class RestApiWebhook(models.Model):
    _name = "rest.api.webhook"
    _description = "REST API Webhook"
    _order = "name"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    model_id = fields.Many2one("ir.model", string="Model", required=True, ondelete="cascade",
                               domain=[("transient", "=", False), ("abstract", "=", False)])
    model_name = fields.Char(related="model_id.model", store=True, string="Model Name")
    user_id = fields.Many2one(
        "res.users", string="Read As", required=True, ondelete="restrict",
        default=lambda self: self.env.user, domain=[("share", "=", False)],
        help="The payload is read with this user's access rights: a field or record this "
             "user can't read is not sent.",
    )
    url = fields.Char(string="Target URL", required=True)
    secret = fields.Char(required=True, copy=False, groups="rest_api_connector.group_rest_api_manager",
                         default=lambda self: secrets.token_hex(24),
                         help="Used to sign each delivery (HMAC-SHA256 of the body), sent in "
                              "the X-Webhook-Signature header.")
    on_create = fields.Boolean(string="On Create", default=True)
    on_write = fields.Boolean(string="On Update", default=True)
    on_unlink = fields.Boolean(string="On Delete")
    field_ids = fields.Many2many("ir.model.fields", string="Fields Sent",
                                 domain="[('model_id', '=', model_id), ('ttype', 'not in', "
                                        f"{list(EXCLUDED_TYPES)!r})]",
                                 help="Values included in the payload. Empty: only the id.")
    automation_ids = fields.One2many("base.automation", "rest_api_webhook_id", string="Automation Rules",
                                     readonly=True)
    event_ids = fields.One2many("rest.api.webhook.event", "webhook_id", string="Deliveries")
    failed_count = fields.Integer(compute="_compute_counts", string="Failed Deliveries")
    pending_count = fields.Integer(compute="_compute_counts", string="Pending Deliveries")

    @api.constrains("url")
    def _check_url(self):
        for webhook in self:
            parsed = urlparse(webhook.url or "")
            if parsed.scheme not in ("https", "http") or not parsed.hostname:
                raise ValidationError(_("The webhook URL must start with https:// (or http:// for tests)."))
            if self._allow_private_urls():
                continue
            host = parsed.hostname
            try:
                private = is_private_address(host)
            except ValueError:  # a host name, checked again at each delivery
                private = host == "localhost" or host.endswith((".localhost", ".local", ".internal"))
            if private:
                raise ValidationError(_(
                    "Webhooks can't target internal addresses (%s). An administrator can allow it "
                    "with the system parameter rest_api_connector.allow_private_urls.", host))

    @api.constrains("user_id")
    def _check_user_id(self):
        for webhook in self:
            self.env["rest.api.client"]._check_delegated_user(webhook.user_id)

    @api.constrains("field_ids", "model_id")
    def _check_field_ids(self):
        for webhook in self:
            wrong = webhook.field_ids.filtered(
                lambda f, model=webhook.model_id: f.model_id != model or f.ttype in EXCLUDED_TYPES)
            if wrong:
                raise ValidationError(_("These fields can't be sent by webhook %(webhook)s: %(fields)s",
                                        webhook=webhook.name, fields=", ".join(wrong.mapped("name"))))

    @api.model
    def _allow_private_urls(self):
        return bool(self.env["ir.config_parameter"].sudo().get_param(ALLOW_PRIVATE_PARAM))

    def _compute_counts(self):
        groups = self.env["rest.api.webhook.event"]._read_group(
            [("webhook_id", "in", self.ids), ("state", "in", ("pending", "failed"))],
            ["webhook_id", "state"], ["__count"])
        counts = {(webhook.id, state): count for webhook, state, count in groups}
        for webhook in self:
            webhook.failed_count = counts.get((webhook.id, "failed"), 0)
            webhook.pending_count = counts.get((webhook.id, "pending"), 0)

    # ------------------------------------------------------------------
    # Automation rules: the triggers are delegated to base_automation
    # ------------------------------------------------------------------

    @api.model_create_multi
    def create(self, vals_list):
        webhooks = super().create(vals_list)
        webhooks._sync_automations()
        return webhooks

    def write(self, vals):
        result = super().write(vals)
        if {"model_id", "on_create", "on_write", "on_unlink", "active", "name"} & set(vals):
            self._sync_automations()
        return result

    def unlink(self):
        self.sudo().automation_ids.unlink()
        return super().unlink()

    def _sync_automations(self):
        Automation = self.env["base.automation"].sudo()
        for webhook in self:
            webhook.sudo().automation_ids.unlink()
            if not webhook.active:
                continue
            wanted = []
            if webhook.on_create or webhook.on_write:
                wanted.append(("on_create_or_write", "None", _("Webhook %s: create and update", webhook.name)))
            if webhook.on_unlink:
                wanted.append(("on_unlink", "'unlink'", _("Webhook %s: delete", webhook.name)))
            for trigger, event, name in wanted:
                Automation.create({
                    "name": name,
                    "model_id": webhook.model_id.id,
                    "trigger": trigger,
                    "rest_api_webhook_id": webhook.id,
                    "action_server_ids": [fields.Command.create({
                        "name": name,
                        "model_id": webhook.model_id.id,
                        "state": "code",
                        "code": f"env['rest.api.webhook'].sudo().browse({webhook.id})._enqueue(records, {event})",
                    })],
                })

    # ------------------------------------------------------------------
    # Queue
    # ------------------------------------------------------------------

    def _enqueue(self, records, event=None):
        """Called by the automation rule. ``event`` is None for create/update:
        base_automation puts the previous values of updated records in the
        context, which tells the two apart."""
        self.ensure_one()
        Event = self.env["rest.api.webhook.event"].sudo()
        old_values = self.env.context.get("old_values") or {}
        # Events not sent yet are coalesced: one update can trigger the rule several
        # times (stored computed fields are recomputed after the write), and an
        # update right after a creation is part of that creation.
        unsent = {
            (event.res_id, event.event): event
            for event in Event.search([
                ("webhook_id", "=", self.id), ("res_id", "in", records.ids),
                ("state", "=", "pending"), ("attempts", "=", 0), ("event", "in", ("create", "write")),
            ])
        }
        vals_list = []
        for record in records:
            kind = event or ("write" if record.id in old_values else "create")
            if (kind == "create" and not self.on_create) or (kind == "write" and not self.on_write):
                continue
            if kind == "write":
                existing = unsent.get((record.id, "create")) or unsent.get((record.id, "write"))
                if existing:
                    existing.payload = self._build_payload(record, existing.event)
                    continue
            elif kind == "create" and (existing := unsent.get((record.id, "write"))):
                # writes made while the record is being created (for example by
                # create() itself or a recomputation) fire the update rule first
                existing.write({"event": "create", "payload": self._build_payload(record, "create")})
                continue
            vals_list.append({
                "webhook_id": self.id,
                "event": kind,
                "res_id": record.id,
                "payload": self._build_payload(record, kind),
            })
        if vals_list:
            Event.create(vals_list)

    def _build_payload(self, record, event):
        """The values are read as the webhook's "Read As" user, never as superuser."""
        data = {"id": record.id}
        if self.field_ids:
            reader = record.with_user(self.user_id).with_context(lang=self.user_id.lang)
            names = self.field_ids.mapped("name")
            try:
                # explicit checks: values already in the cache are returned without them
                reader.check_access("read")
                for name in names:
                    reader._check_field_access(reader._fields[name], "read")
                data.update(self.env["rest.api.endpoint"]._serialize(reader, names)[0])
            except AccessError:
                _logger.info("Webhook %s: %s can't read %s, only its id is sent.",
                             self.name, self.user_id.login, record)
        return {
            "event": event,
            "model": record._name,
            "id": record.id,
            "data": data,
            "timestamp": fields.Datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    def _sign(self, body):
        self.ensure_one()
        return "sha256=" + hmac.new(self.sudo().secret.encode(), body, hashlib.sha256).hexdigest()

    def _target_is_private(self):
        """Resolve the host at delivery time: a public name can point to an
        internal address (or be changed to, after the URL was checked)."""
        self.ensure_one()
        if self._allow_private_urls():
            return False
        parsed = urlparse(self.url)
        try:
            infos = socket.getaddrinfo(parsed.hostname, parsed.port or None, proto=socket.IPPROTO_TCP)
        except (OSError, UnicodeError):
            return False  # unresolvable: the delivery fails on its own
        return any(is_private_address(info[4][0].split("%")[0]) for info in infos)

    def action_view_events(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("rest_api_connector.action_rest_api_webhook_event")
        action["domain"] = [("webhook_id", "=", self.id)]
        return action


class RestApiWebhookEvent(models.Model):
    _name = "rest.api.webhook.event"
    _description = "REST API Webhook Delivery"
    _order = "id desc"

    webhook_id = fields.Many2one("rest.api.webhook", string="Webhook", required=True, ondelete="cascade",
                                 index=True)
    uuid = fields.Char(string="Delivery ID", required=True, readonly=True, copy=False,
                       default=lambda self: str(uuid.uuid4()))
    event = fields.Selection([("create", "Created"), ("write", "Updated"), ("unlink", "Deleted")], required=True)
    res_id = fields.Integer(string="Record ID")
    payload = fields.Json(readonly=True)
    state = fields.Selection([("pending", "Pending"), ("done", "Delivered"), ("failed", "Failed")],
                             string="Status", default="pending", required=True, index=True)
    attempts = fields.Integer(readonly=True)
    next_attempt = fields.Datetime(default=fields.Datetime.now, index=True)
    response_status = fields.Integer(readonly=True)
    last_error = fields.Text(readonly=True)

    @api.depends("webhook_id.name", "event", "res_id")
    def _compute_display_name(self):
        events = dict(self._fields["event"]._description_selection(self.env))
        for event in self:
            event.display_name = f"{event.webhook_id.name} / {events.get(event.event, '')} #{event.res_id}"

    @api.model
    def _cron_deliver(self):
        events = self.search([
            ("state", "=", "pending"), ("next_attempt", "<=", fields.Datetime.now()),
            ("webhook_id.active", "=", True),
        ], order="id", limit=BATCH_SIZE)
        in_cron = bool(self.env.context.get("ir_cron_progress_id"))
        for index, event in enumerate(events, start=1):
            event._deliver()
            if in_cron:
                # commit each delivery, so a crash never re-sends what was already delivered
                self.env["ir.cron"]._commit_progress(1, remaining=len(events) - index)

    @api.autovacuum
    def _gc_delivered_events(self):
        days = int(self.env["ir.config_parameter"].sudo().get_param("rest_api_connector.log_retention_days", 30))
        self.search([("state", "=", "done"), ("create_date", "<", fields.Datetime.now() - timedelta(days=days))],
                    limit=10000).unlink()

    def action_retry(self):
        """A failed delivery gets a new series of attempts, with the same delivery ID
        so that the receiver can still tell a duplicate apart."""
        self.filtered(lambda event: event.state == "failed").write({"attempts": 0})
        self.write({"state": "pending", "next_attempt": fields.Datetime.now()})

    def _deliver(self):
        self.ensure_one()
        webhook = self.webhook_id
        body = json.dumps(self.payload, separators=(",", ":"), default=str).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Odoo-REST-API-Connector/1.0",
            "X-Webhook-Event": self.event,
            "X-Webhook-Id": self.uuid,
            "X-Webhook-Signature": webhook._sign(body),
        }
        if webhook._target_is_private():
            self.write({"state": "failed", "attempts": self.attempts + 1, "response_status": 0,
                        "last_error": _("Blocked: the URL resolves to an internal address.")})
            return
        try:
            # No redirects (they could lead to an internal address), and the response
            # body is never stored: only the status code is kept.
            response = requests.post(webhook.url, data=body, headers=headers, timeout=DELIVERY_TIMEOUT,
                                     allow_redirects=False)
            status = response.status_code
            error = None if 200 <= status < 300 else f"HTTP {status}"
        except requests.RequestException as exc:
            status, error = 0, type(exc).__name__
        attempts = self.attempts + 1
        if error is None:
            self.write({"state": "done", "attempts": attempts, "response_status": status, "last_error": False})
            return
        if attempts > len(RETRY_DELAYS_MINUTES):
            values = {"state": "failed"}
            _logger.warning("Webhook %s: delivery %s failed after %s attempts", webhook.name, self.uuid, attempts)
        else:
            values = {"next_attempt": fields.Datetime.now() + timedelta(minutes=RETRY_DELAYS_MINUTES[attempts - 1])}
        self.write(dict(values, attempts=attempts, response_status=status, last_error=error))


class BaseAutomation(models.Model):
    _inherit = "base.automation"

    rest_api_webhook_id = fields.Many2one("rest.api.webhook", ondelete="cascade", index="btree_not_null")
