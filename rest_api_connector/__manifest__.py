{
    "name": "REST API Connector",
    "version": "19.0.1.0.0",
    "category": "Technical",
    "summary": "Secure JSON REST API with API keys, field whitelists, rate limiting, "
               "OpenAPI docs and signed webhooks",
    "description": """
Expose selected Odoo models to external systems through a clean, versioned REST API.

* API clients with hashed API keys (shown once), optional IP allow-list and rate limit.
* Endpoints configured per model: allowed operations, exposed and writable fields,
  base filter and page size. Every call runs as the client's user, so Odoo access
  rights and record rules always apply.
* Auto-generated OpenAPI 3.1 specification and an interactive documentation page.
* Request log with automatic clean-up.
* Signed outgoing webhooks (HMAC-SHA256) on create, update and delete, delivered by a
  queue with retries and exponential back-off.
""",
    "author": "Jawaher Amara",
    "website": "https://github.com/AJawaher/odoo-rest-api",
    "license": "LGPL-3",
    "images": ["static/description/banner.png"],
    "depends": ["base_automation"],
    "data": [
        "security/rest_api_security.xml",
        "security/ir.model.access.csv",
        "data/ir_cron_data.xml",
        "wizard/rest_api_key_wizard_views.xml",
        "views/rest_api_endpoint_views.xml",
        "views/rest_api_client_views.xml",
        "views/rest_api_webhook_views.xml",
        "views/rest_api_log_views.xml",
        "views/rest_api_menus.xml",
    ],
    "application": True,
    "installable": True,
}
