from odoo import fields, models


class RestApiKeyWizard(models.TransientModel):
    """Shows a newly generated key once. Only its hash is kept on the client."""

    _name = "rest.api.key.wizard"
    _description = "New REST API Key"
    _transient_max_hours = 0.1

    client_id = fields.Many2one("rest.api.client", required=True, readonly=True)
    key = fields.Char(readonly=True)

    def action_done(self):
        """The key is deleted when the dialog is closed: only its hash remains."""
        self.unlink()
        return {"type": "ir.actions.act_window_close"}
