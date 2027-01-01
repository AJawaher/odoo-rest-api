# REST API Connector for Odoo

[![CI](https://github.com/AJawaher/odoo-rest-api/actions/workflows/ci.yml/badge.svg)](https://github.com/AJawaher/odoo-rest-api/actions/workflows/ci.yml)
![Odoo](https://img.shields.io/badge/Odoo-19.0-714B67)
![License](https://img.shields.io/badge/license-LGPL--3-blue)

A secure, versioned JSON REST API for Odoo, configured without code. You choose which models, fields and
operations each external system may use. Every call runs with the access rights of a dedicated Odoo user,
and signed webhooks notify other systems when records change.

![API client form: run-as user, allowed endpoints, key prefix, rate limit and IP allow list](rest_api_connector/static/description/screenshots/01-client-form.png)

## Contents

- [Features](#features)
- [Screenshots](#screenshots)
- [Training videos and user guide](#training-videos-and-user-guide)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage: calling the API](#usage-calling-the-api)
- [Webhooks](#webhooks)
- [Security design](#security-design)
- [Technical details](#technical-details)
- [Tests](#tests)
- [Translations](#translations)
- [Author](#author)
- [License](#license)

## Features

**A versioned JSON API at `/api/v1`**
- `ping`, plus search, read, create, update (`PATCH` or `PUT`) and delete on each endpoint.
- Search takes a JSON `domain` and `fields`, `order`, `limit` and `offset` parameters, and returns the total `count`.
- Each endpoint publishes one model under its own route (for example `/api/v1/partners`), with:
  - a whitelist of **Exposed Fields** (returned, filterable, sortable) and of **Writable Fields**;
  - a **Base Filter** that is always applied: records outside it don't exist for the API;
  - the **Allowed operations** (Read, Create, Update, Delete) and a **Maximum Page Size**.

**API clients**
- One client per external system, with its own API key, sent as `Authorization: Bearer <key>` or `X-API-Key`.
- Keys are stored only as an HMAC-SHA256 hash and shown once, at creation. They can be regenerated (rotated) or revoked.
- Every call runs as the client's **Run As** user, so Odoo access rights and record rules always apply.
- Nobody can give an integration more rights than they have themselves. The superuser and archived users are refused.
- Per-client rate limit (**Requests per Minute**) and IP allow list (addresses or networks). Calls refused by the limit
  itself (429) don't count, so a client retrying after a 429 isn't kept blocked; other failed calls do count.

**Operations**
- A **Request Log** of every call (client, method, path, status, error code, duration, IP), with list and graph views.
  Lines older than 30 days are removed automatically.
- Consistent JSON errors: `400`, `401`, `403`, `404`, `405`, `422`, `429` (and `500` for unexpected errors).

**Documentation**
- An OpenAPI 3.1 specification generated for each client, from its own endpoints and fields (`/api/v1/openapi.json`).
- An interactive Swagger UI page at `/api/v1/docs`. Swagger UI (5.36.0) is bundled in the module, so the page works
  offline and loads nothing from a third-party server, and it sends a strict Content Security Policy.

**Signed webhooks**, built on Odoo automation rules (`base_automation`)
- Events on create, update and delete. Updates of an event that hasn't been sent yet are merged into it.
- The payload is read as a **Read As** user, never as superuser.
- Each delivery is a JSON `POST` signed with HMAC-SHA256 in the `X-Webhook-Signature` header.
- Failed deliveries are retried after 1, 5, 15, 60 and 240 minutes, then marked failed.
- SSRF protection: internal addresses are refused when the webhook is saved and checked again at each delivery.
  Redirects are not followed, and response bodies are never stored.
- A **Deliveries** list with status, attempts, next attempt and a **Retry Now** button.

**Translations:** French and Arabic (right-to-left).

## Screenshots

The red boxes and numbered badges point to the elements described below each image.

### API client and key

The client form is shown at the top of this page: **Run As** user and **Allowed Endpoints** (1), key prefix, rate limit and
IP allow list (2), **Regenerate Key** and **Revoke Key** (3), and the number of requests in the last 24 hours, which opens
the log (4).

**Generate API Key** shows the new key once (1). Only a hash is kept in Odoo. The key below is masked, and was replaced
right after the capture.

![New API key dialog showing the key once, with a warning that only a hash is kept](rest_api_connector/static/description/screenshots/02-key-dialog.png)

### Endpoint

The route under `/api/v1/` (1), the base filter and maximum page size (2), the allowed operations (3), and the exposed
and writable fields (4). Here the `partners` endpoint publishes companies only, and can't delete them.

![Endpoint form for /api/v1/partners on Contact, with base filter, allowed operations and field whitelists](rest_api_connector/static/description/screenshots/03-endpoint-form.png)

### Request log

Every call is logged, including refused ones. Here the **Errors** filter shows the status and error code of each refused
call (1): rate limit (`429`), missing or invalid key (`401`), unknown record or endpoint (`404`), forbidden operation
(`405`), read-only field (`422`) and hidden field (`400`).

![Request log filtered on errors, with status codes 429, 401, 404, 405, 422 and 400 and their error codes](rest_api_connector/static/description/screenshots/04-request-log.png)

The graph view, grouped by status:

![Bar chart of API requests grouped by HTTP status](rest_api_connector/static/description/screenshots/05-request-log-graph.png)

### Interactive documentation

`/api/v1/docs` asks for an API key, then shows the Swagger UI for the endpoints of that client only.

![Swagger UI page listing the search, create, read and update operations of /api/v1/partners](rest_api_connector/static/description/screenshots/06-swagger-docs.png)

### Webhook and deliveries

The target URL, **Read As** user and signing secret (1), the events that trigger a delivery (2), and the pending and
failed deliveries (3).

![Webhook form with target URL, Read As user, secret, events and fields sent](rest_api_connector/static/description/screenshots/07-webhook-form.png)

The test target refuses the `POST` with HTTP 405, so each delivery stays **Pending** and is retried on schedule (1).

![Deliveries list with attempts, response status 405, next attempt and Pending status](rest_api_connector/static/description/screenshots/08-webhook-deliveries.png)

### Arabic (right-to-left)

The whole interface is translated into French and Arabic.

![API client form in Arabic, right-to-left layout](rest_api_connector/static/description/screenshots/09-client-form-arabic.png)

## Training videos and user guide

Short videos with an English voice-over and subtitles, and a user guide, attached to the
[19.0.1.0 release](https://github.com/AJawaher/odoo-rest-api/releases/tag/v19.0.1.0):

| Video | Length | What it shows |
|---|---|---|
| [1. API client and key](https://github.com/AJawaher/odoo-rest-api/releases/download/v19.0.1.0/01-api-client-key.mp4) | 1:30 | A client with its Run As user, rate limit and IP allow list; the key is shown once |
| [2. Expose an endpoint](https://github.com/AJawaher/odoo-rest-api/releases/download/v19.0.1.0/02-expose-endpoint.mp4) | 2:05 | Contacts exposed with a base filter, allowed operations and writable fields |
| [3. OpenAPI docs](https://github.com/AJawaher/odoo-rest-api/releases/download/v19.0.1.0/03-openapi-docs.mp4) | 1:59 | Swagger UI with the client's key: a search, a refused filter and a create, then the Request Log |
| [4. Signed webhooks](https://github.com/AJawaher/odoo-rest-api/releases/download/v19.0.1.0/04-signed-webhooks.mp4) | 2:35 | SSRF refusal, signing secret, a queued delivery, retries and Retry Now |

**User guide (PDF, 31 pages):** [rest-api-user-guide.pdf](https://github.com/AJawaher/odoo-rest-api/releases/download/v19.0.1.0/rest-api-user-guide.pdf)

## Installation

**Requirements**
- Odoo 19.0, Community or Enterprise.
- Dependency: `base_automation` (Community, installed automatically).
- No extra Python package: the module uses `requests`, which Odoo already requires.

**Steps**
1. Copy the `rest_api_connector` folder into a directory of your addons path (or add this repository's root to it).
2. Restart Odoo, update the apps list, and install **REST API Connector**. From the command line:

   ```bash
   odoo-bin -d <db> -i rest_api_connector
   ```

3. Users who configure the API need the **REST API / Administrator** group. The admin user gets it at installation; add
   other users in **Settings › Users & Companies › Groups** (developer mode).

## Configuration

All menus are under the **REST API** app.

### 1. Create a dedicated user

Create an internal user for the integration (for example "Web Shop Integration"), with **only** the rights it needs, for
example the right to create contacts for a contacts sync. API calls run as this user, so its access rights and record rules decide what the
API can read and change.

### 2. Expose a model: **REST API › Endpoints**

| Field | Meaning |
|---|---|
| **Route** | URL segment: `/api/v1/<route>`. 2 to 64 lowercase letters, digits, `-` or `_`. `ping`, `docs` and `openapi.json` are reserved. |
| **Model** | The Odoo model to publish. |
| **Base Filter** | A domain always applied. Records outside it can't be read, and creates or updates that would leave it are refused. |
| **Maximum Page Size** | Upper bound for `limit` (default 100). |
| **Allowed operations** | **Read**, **Create**, **Update**, **Delete**. |
| **Exposed Fields** | Fields returned and usable in `domain`, `fields` and `order`. `id` is always returned. Binary, JSON, properties and reference fields can't be exposed. |
| **Writable Fields** | Fields the API may set on create and update. They must also be exposed. |
| **Description** (Documentation tab) | Shown in the API documentation. |

### 3. Create a client: **REST API › Clients**

1. Enter a **Name**, the **Run As** user and the **Allowed Endpoints**.
2. Optionally set **Requests per Minute** (default 60, `0` = no limit) and **Allowed IP Addresses**
   (comma-separated, for example `203.0.113.7, 10.0.0.0/8`; empty = any address).
3. Click **Generate API Key** and copy the key into the external system. It isn't shown again.

To rotate a key, click **Regenerate Key**: the previous key stops working at once. **Revoke Key** removes it.

### System parameters (optional)

| Parameter | Default | Effect |
|---|---|---|
| `rest_api_connector.log_retention_days` | `30` | Days the request log and the delivered webhook events are kept. |
| `rest_api_connector.allow_private_urls` | not set | When set, webhooks may target internal addresses. For tests only. |

## Usage: calling the API

The examples below use the `partners` endpoint shown above, with `ODOO=https://odoo.example.com` and `KEY` set to the
client's API key. The responses are real responses from a test database.

### Ping

```bash
curl -H "Authorization: Bearer $KEY" "$ODOO/api/v1/ping"
```

```json
{"status": "ok", "client": "Web shop", "user": "Web Shop Integration", "endpoints": ["partners"]}
```

### Search with a domain

```bash
curl -G -H "Authorization: Bearer $KEY" "$ODOO/api/v1/partners" \
  --data-urlencode 'domain=[["city", "ilike", "a"]]' \
  --data-urlencode 'fields=name,city,country_id' \
  --data-urlencode 'order=name asc' \
  --data-urlencode 'limit=3'
```

```json
{"count": 6, "limit": 3, "offset": 0, "results": [
  {"city": "Pleasant Hill", "country_id": {"id": 233, "name": "United States"}, "id": 9, "name": "Acme Corporation"},
  {"city": "Serravalle", "country_id": {"id": 203, "name": "San Marino"}, "id": 10, "name": "Gemini Furniture"},
  {"city": "Uuearu", "country_id": {"id": 139, "name": "Montenegro"}, "id": 13, "name": "LightsUp"}]}
```

- `domain` is a JSON list of `[field, operator, value]` conditions, with `&`, `|` and `!`. Only exposed fields can be used,
  without related paths (`partner_id.name`). Operators: `=`, `!=`, `>`, `>=`, `<`, `<=`, `like`, `ilike`, `not like`,
  `not ilike`, `=like`, `=ilike`, `in`, `not in`, `child_of`, `parent_of`. Relational fields are filtered by id only
  (`=`, `!=` with an id or `null`; `in`, `not in`, `child_of`, `parent_of` with a list of ids): a text search on a
  relation would search the related records' own name fields, some of which may be hidden (a contact's email, for
  example).
- `count` is the total number of matching records, for pagination with `limit` and `offset`.
- Read one record with `GET /api/v1/partners/<id>` (optional `fields` parameter).

Values are returned as JSON: many2one fields as `{"id", "name"}` (or `null`), one2many and many2many fields as lists of
ids, dates as `YYYY-MM-DD`, and datetimes in UTC (`2026-12-31T19:41:59Z`).

### Create

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" "$ODOO/api/v1/partners" \
  -d '{"name": "Northwind Traders", "email": "orders@northwind.example", "city": "Lyon", "is_company": true}'
```

```json
{"city": "Lyon", "country_id": null, "email": "orders@northwind.example", "id": 43, "is_company": true,
 "name": "Northwind Traders", "phone": null, "write_date": "2026-12-31T19:41:59Z"}
```

The response status is `201 Created`. For a many2one field, send an id or `null`; for a one2many or many2many field, a list
of ids (it replaces the current list).

### Update (PATCH)

```bash
curl -X PATCH -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" "$ODOO/api/v1/partners/43" \
  -d '{"phone": "+33 4 00 00 00 00", "city": "Paris"}'
```

```json
{"city": "Paris", "country_id": null, "email": "orders@northwind.example", "id": 43, "is_company": true,
 "name": "Northwind Traders", "phone": "+33 4 00 00 00 00", "write_date": "2026-12-31T19:41:59Z"}
```

`PUT` behaves the same way: only the fields sent are changed. `DELETE /api/v1/partners/<id>` returns `{"deleted": <id>}`
when the endpoint allows deletion.

### Errors

Errors always have the same shape:

```bash
curl -X DELETE -H "Authorization: Bearer $KEY" "$ODOO/api/v1/partners/43"
```

```json
{"error": {"code": "method_not_allowed", "message": "Deleting records is not allowed on /partners."}}
```

| Status | Codes | When |
|---|---|---|
| `400` | `invalid_json`, `invalid_parameters`, `invalid_fields`, `invalid_domain`, `invalid_order`, `invalid_body` | Malformed request, a value out of range or of the wrong type, or a hidden field in `fields`, `domain` or `order`. |
| `401` | `unauthorized` | Missing or invalid API key, or the Run As user is archived. |
| `403` | `ip_not_allowed`, `forbidden` | Address not in the allow list, or Odoo access rights or record rules refuse the operation. |
| `404` | `unknown_endpoint`, `not_found` | Route not allowed for this client, or record missing or outside the base filter. |
| `405` | `method_not_allowed` | Operation not allowed on the endpoint. |
| `422` | `read_only_fields`, `invalid_value`, `outside_base_filter`, `constraint_violation`, `invalid` | Non-writable field, wrong value type or unknown related id, record leaving the base filter, or an Odoo constraint or validation error. |
| `429` | `rate_limited` | More requests in the last minute than the client's limit. |
| `500` | `internal_error` | Unexpected error. The details are logged on the server, not returned. |

Error messages written by the endpoint checks and by Odoo are in the Run As user's language.

### OpenAPI specification

```bash
curl -H "Authorization: Bearer $KEY" "$ODOO/api/v1/openapi.json"
```

The specification only contains the endpoints, operations and fields of the calling client. Import it into Postman or a
code generator, or open `/api/v1/docs` (menu **REST API › Documentation**) and paste the key.

## Webhooks

### Configuration: **REST API › Webhooks › Webhooks**

| Field | Meaning |
|---|---|
| **Model** | The model to watch. |
| **Target URL** | `https://` (or `http://` for tests). Internal addresses are refused. |
| **Read As** | User whose access rights are used to read the payload. A record or field this user can't read is not sent: only the id is. |
| **Secret** | Generated automatically, used to sign each delivery. Visible to REST API administrators only. |
| **On Create** / **On Update** / **On Delete** | Events that trigger a delivery. |
| **Fields Sent** | Values included in the payload. Empty: only the id. |

Saving a webhook creates the matching automation rules. They are listed on the webhook form in developer mode, and removed
when the webhook is archived or deleted.

### Delivery

A scheduled action (**REST API: deliver webhooks**, every minute) sends pending events in batches of 50, with a 10-second
timeout. Each delivery is a `POST` with these headers:

| Header | Value |
|---|---|
| `Content-Type` | `application/json` |
| `X-Webhook-Event` | `create`, `write` or `unlink` |
| `X-Webhook-Id` | Unique id of the event, the same for every retry. Use it to ignore duplicates. |
| `X-Webhook-Signature` | `sha256=<hex>`: HMAC-SHA256 of the raw body with the webhook secret. |

Example body (a creation followed by an update before delivery, merged into one event):

```json
{"data": {"city": "Paris", "country_id": null, "email": "orders@northwind.example", "id": 43, "name": "Northwind Traders"},
 "event": "create", "id": 43, "model": "res.partner", "timestamp": "2026-12-31T19:41:59Z"}
```

Any `2xx` response marks the event **Delivered**. Any other answer, a redirect or a network error schedules a retry after
1, 5, 15, 60 and then 240 minutes. After the last retry, the event is marked **Failed**. A delivery whose host now resolves
to an internal address is marked **Failed** at once. **Retry Now**, on a delivered or failed event, puts it back in the
queue; a failed event starts a new series of retries, with the same delivery ID. Delivered events are removed after the retention period.

### Verifying the signature (Python)

Compute the HMAC on the **raw** request body, exactly as received, before parsing the JSON:

```python
import hashlib
import hmac


def is_valid_signature(raw_body: bytes, signature_header: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header or "")


# Example with Flask
from flask import Flask, abort, request

app = Flask(__name__)
WEBHOOK_SECRET = "..."  # the Secret field of the webhook, kept out of the source code


@app.post("/hook")
def odoo_hook():
    if not is_valid_signature(request.get_data(), request.headers.get("X-Webhook-Signature"), WEBHOOK_SECRET):
        abort(401)
    event = request.get_json()
    # ... process the event (ignore it if X-Webhook-Id was already processed) ...
    return "", 204
```

## Security design

- **No privilege escalation through the API.** Every call runs as the client's Run As user (`su=False`), so Odoo access
  rights and record rules apply to each read and write. Only the configuration lookups and the request log run as
  superuser.
- **Delegation is capped.** A client's Run As user or a webhook's Read As user must be an active internal user, never the
  superuser, and can't have groups that the person configuring it doesn't have (Settings administrators excepted). A
  client whose Run As user is archived, for example someone who left, is refused with `401`.
- **Keys are never stored.** A key is 32 random bytes (`secrets.token_urlsafe`). Odoo keeps its first 8 characters, to
  recognise it, and an HMAC-SHA256 hash keyed with the database secret. Hashes are compared in constant time. The key is
  shown once, in a dialog only its creator can read, and deleted when the dialog is closed.
- **Least exposure.** Only whitelisted fields can be returned, filtered or sorted, so a filter can't reveal a hidden value.
  Related paths and the `any` operators are refused for the same reason. Only writable fields can be set, and the base
  filter is enforced on read, create and update.
- **All or nothing.** Each call runs in a savepoint: a call that fails, for example a create outside the base filter,
  leaves no partial change.
- **Abuse limits.** Rate limit per client, IP allow list, and a page size cap. Refused calls without a valid key are logged
  at most 20 times per minute and per address, so anonymous traffic can't fill the log.
- **Errors don't leak internals.** Unexpected errors return a generic `500`. The traceback goes to the server log only.
- **Documentation page.** It is public but holds no data: it loads the specification of the client whose key is pasted.
  Swagger UI 5.36.0 is bundled in `static/lib/swagger-ui` (Apache-2.0), and the page sends a nonce-based Content Security
  Policy (`script-src 'self'`, `connect-src 'self'`, `frame-ancestors 'none'`) and `Referrer-Policy: no-referrer`.
- **Webhooks and SSRF.** Target URLs pointing to private, loopback, link-local or other non-global addresses (or
  `localhost`, `.local`, `.internal`) are refused when saved. The host name is resolved again at each delivery, so a name
  that later points to an internal address is blocked too. Redirects are not followed, and only the response status code is
  stored, never the body.
- **Signed payloads.** Every delivery is signed with a per-webhook secret (HMAC-SHA256), and the payload is read with the
  Read As user's rights.
- **Access to the configuration.** All menus, models and secrets are limited to the **REST API / Administrator** group.

## Technical details

### Models

| Model | Type | Purpose |
|---|---|---|
| `rest.api.client` | New | External system: Run As user, allowed endpoints, key prefix and hash, rate limit, IP allow list. |
| `rest.api.endpoint` | New | A model published at `/api/v1/<route>`: fields, writable fields, operations, base filter, page size. |
| `rest.api.log` | New | One line per API call. Cleaned up by autovacuum after the retention period. |
| `rest.api.webhook` | New | Webhook configuration; creates and syncs its automation rules. |
| `rest.api.webhook.event` | New | Delivery queue: payload, status, attempts, next attempt, response status. |
| `rest.api.key.wizard` | New (transient) | Shows a new key once. |
| `base.automation` | Extended | Adds `rest_api_webhook_id`, the webhook that owns the rule. |

### HTTP routes

All routes use `auth="none"` and authenticate with the API key, except the public documentation page.

| Method | Route | Operation |
|---|---|---|
| `GET` | `/api/v1/ping` | Check the key; returns the client, user and endpoints. |
| `GET` | `/api/v1/<route>` | Search. |
| `GET` | `/api/v1/<route>/<id>` | Read one record. |
| `POST` | `/api/v1/<route>` | Create. |
| `PATCH`, `PUT` | `/api/v1/<route>/<id>` | Update. |
| `DELETE` | `/api/v1/<route>/<id>` | Delete. |
| `GET` | `/api/v1/openapi.json` | OpenAPI 3.1 specification of the client. |
| `GET` | `/api/v1/docs` | Swagger UI page (public). |

### Security

- Group **REST API / Administrator** (`rest_api_connector.group_rest_api_manager`), implying Internal User. It gives full
  access to clients, endpoints and webhooks, read and delete access to the log, and read, write and delete access to
  deliveries.
- Record rule: a new-key dialog can only be read by the user who created it.
- The key hash is restricted to Settings administrators, the webhook secret to REST API administrators.

### Scheduled actions

- **REST API: deliver webhooks**, every minute. Each delivery is committed on its own, so a crash never re-sends an event
  that was already delivered.
- Autovacuum: request log lines, and delivered webhook events, older than `rest_api_connector.log_retention_days`.

## Tests

The module has 137 tests (`rest_api_connector/tests/`, 99% line coverage): authentication and key rotation, field,
domain and order whitelists, base filter, pagination, access rights and record rules, delegation limits, rate limit,
IP allow list, OpenAPI output, webhook queueing and coalescing, signatures, retries and backoff timing, SSRF
protection, Read As rights, and regressions. Outgoing HTTP calls and DNS lookups are mocked.

```bash
odoo-bin -d <db> -i rest_api_connector --test-tags /rest_api_connector --stop-after-init
```

Use a throwaway database. CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs `ruff check` and the tests
on Odoo 19.0 with PostgreSQL 16 on every push and pull request.

## Translations

- French (`fr`)
- Arabic (`ar`), with right-to-left layout

The template is `rest_api_connector/i18n/rest_api_connector.pot`.

## Author

**Jawaher Amara**, Senior Odoo Developer: [LinkedIn](https://www.linkedin.com/in/jawaher-amara-25aa5b112) · [GitHub](https://github.com/AJawaher). Open to Odoo development and consulting work.

## License

[LGPL-3](LICENSE). See the `LICENSE` file.
