from datetime import timedelta

from odoo import api, fields, models


class RestApiLog(models.Model):
    _name = "rest.api.log"
    _description = "REST API Request Log"
    _order = "id desc"
    _log_access = True

    client_id = fields.Many2one("rest.api.client", ondelete="cascade", index=True)
    method = fields.Char(required=True)
    path = fields.Char(required=True)
    status = fields.Integer(required=True, index=True)
    duration_ms = fields.Integer(string="Duration (ms)")
    ip_address = fields.Char(string="IP Address")
    error_code = fields.Char()

    _client_date_idx = models.Index("(client_id, create_date)")

    @api.autovacuum
    def _gc_old_logs(self):
        days = int(self.env["ir.config_parameter"].sudo().get_param("rest_api_connector.log_retention_days", 30))
        self.sudo().search([("create_date", "<", fields.Datetime.now() - timedelta(days=days))]).unlink()
