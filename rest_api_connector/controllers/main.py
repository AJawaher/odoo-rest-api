import json
import logging
import secrets
import time
from datetime import timedelta

import psycopg2
from markupsafe import Markup

from odoo import fields, http
from odoo.exceptions import AccessError, MissingError, UserError, ValidationError
from odoo.http import request
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

from ..models.rest_api_endpoint import ApiError

_logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
# Refused calls without a valid key are logged, but at most this many per minute
# and per address, so that anonymous traffic can't fill the log table.
ANONYMOUS_LOG_LIMIT = 20
# readonly=False: every call writes a log line (and the rate limit reads them),
# so even GET requests need a read/write cursor.
ROUTE_OPTIONS = {"type": "http", "auth": "none", "csrf": False, "save_session": False, "readonly": False}


class RestApiController(http.Controller):

    # ------------------------------------------------------------------
    # Plumbing: authentication, limits, errors, logging
    # ------------------------------------------------------------------

    @staticmethod
    def _json(data, status=200):
        return request.make_json_response(data, status=status)

    @staticmethod
    def _api_key():
        header = request.httprequest.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return request.httprequest.headers.get("X-API-Key", "").strip()

    def _dispatch(self, handler, *args):
        """Authenticate, rate-limit, run ``handler(client, env, *args)`` in a
        savepoint, map errors to JSON and log the call."""
        started = time.monotonic()
        env_sudo = request.env(su=True)
        client = env_sudo["rest.api.client"].browse()
        error_code = None
        try:
            client = env_sudo["rest.api.client"]._authenticate(self._api_key())
            if not client:
                raise ApiError(401, "unauthorized", "Missing or invalid API key.")
            if not client._ip_allowed(request.httprequest.remote_addr):
                raise ApiError(403, "ip_not_allowed", "Requests from this address are not allowed.")
            if client._rate_limited():
                raise ApiError(429, "rate_limited", f"Rate limit of {client.rate_limit} requests per minute exceeded.")
            user = client.user_id
            context = {"lang": user.lang, "tz": user.tz}
            env = request.env(user=user.id, su=False, context=context)
            client = client.with_context(**context)  # messages of the endpoint checks, in the user's language
            with request.env.cr.savepoint():
                data, status = handler(client, env, *args)
            response = self._json(data, status)
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise  # Odoo retries the whole request
        except psycopg2.IntegrityError:
            error_code = "constraint_violation"
            response = self._json({"error": {"code": error_code, "message":
                                   "The data conflicts with existing records (unique or required value)."}}, 422)
        except psycopg2.DataError:
            # values PostgreSQL refuses (offset beyond bigint, text compared to an id...):
            # the request is wrong, not the server
            error_code = "invalid_parameters"
            response = self._json({"error": {"code": error_code, "message":
                                   "A value is out of range or of the wrong type."}}, 400)
        except ApiError as error:
            error_code = error.code
            response = self._json({"error": {"code": error.code, "message": error.message}}, error.status)
        except AccessError as error:
            error_code = "forbidden"
            response = self._json({"error": {"code": error_code, "message": str(error)}}, 403)
        except MissingError as error:
            error_code = "not_found"
            response = self._json({"error": {"code": error_code, "message": str(error)}}, 404)
        except (ValidationError, UserError, ValueError, TypeError) as error:
            error_code = "invalid"
            response = self._json({"error": {"code": error_code, "message": str(error)}}, 422)
        except Exception:
            _logger.exception("REST API: unexpected error on %s %s", request.httprequest.method,
                              request.httprequest.path)
            error_code = "internal_error"
            response = self._json({"error": {"code": error_code, "message": "Internal server error."}}, 500)
        if not client and self._anonymous_log_full(env_sudo):
            return response
        env_sudo["rest.api.log"].create({
            "client_id": client.id or False,
            "method": request.httprequest.method,
            "path": request.httprequest.full_path.rstrip("?")[:500],
            "status": response.status_code,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "ip_address": request.httprequest.remote_addr,
            "error_code": error_code,
        })
        return response

    @staticmethod
    def _anonymous_log_full(env_sudo):
        since = fields.Datetime.now() - timedelta(minutes=1)
        return env_sudo["rest.api.log"].search_count([
            ("client_id", "=", False), ("ip_address", "=", request.httprequest.remote_addr),
            ("create_date", ">=", since),
        ], limit=ANONYMOUS_LOG_LIMIT) >= ANONYMOUS_LOG_LIMIT

    @staticmethod
    def _endpoint(client, route, operation):
        endpoint = client._get_endpoint(route)
        if not endpoint:
            raise ApiError(404, "unknown_endpoint", f"No endpoint /{route} for this client.")
        endpoint._check_operation(operation)
        return endpoint

    @staticmethod
    def _body():
        try:
            return json.loads(request.httprequest.get_data() or b"null")
        except ValueError as error:
            raise ApiError(400, "invalid_json", "The body is not valid JSON.") from error

    @staticmethod
    def _find(endpoint, env, record_id):
        records = env[endpoint.model_name].search(
            endpoint._get_base_domain() + [("id", "=", record_id)], limit=1)
        if not records:
            raise ApiError(404, "not_found", f"Record {record_id} not found.")
        return records

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    @http.route(f"{API_PREFIX}/ping", methods=["GET"], **ROUTE_OPTIONS)
    def ping(self):
        def handler(client, env):
            return {"status": "ok", "client": client.name, "user": env.user.name,
                    "endpoints": sorted(client.endpoint_ids.filtered("active").mapped("name"))}, 200
        return self._dispatch(handler)

    @http.route(f"{API_PREFIX}/<string:route>", methods=["GET"], **ROUTE_OPTIONS)
    def search_records(self, route, **params):
        def handler(client, env):
            endpoint = self._endpoint(client, route, "read")
            try:
                domain = json.loads(params.get("domain") or "[]")
                limit = min(int(params.get("limit") or endpoint.max_limit), endpoint.max_limit)
                offset = max(int(params.get("offset") or 0), 0)
            except ValueError as error:
                raise ApiError(400, "invalid_parameters", "domain must be JSON; limit and offset integers.") from error
            if limit <= 0:
                raise ApiError(400, "invalid_parameters", "limit must be positive.")
            field_names = endpoint._parse_fields(params.get("fields"))
            full_domain = endpoint._get_base_domain() + endpoint._parse_domain(domain)
            Model = env[endpoint.model_name]
            records = Model.search(full_domain, limit=limit, offset=offset,
                                   order=endpoint._parse_order(params.get("order")))
            return {
                "count": Model.search_count(full_domain),
                "limit": limit,
                "offset": offset,
                "results": endpoint._serialize(records, field_names),
            }, 200
        return self._dispatch(handler)

    @http.route(f"{API_PREFIX}/<string:route>/<int:record_id>", methods=["GET"], **ROUTE_OPTIONS)
    def read_record(self, route, record_id, **params):
        def handler(client, env):
            endpoint = self._endpoint(client, route, "read")
            record = self._find(endpoint, env, record_id)
            return endpoint._serialize(record, endpoint._parse_fields(params.get("fields")))[0], 200
        return self._dispatch(handler)

    @http.route(f"{API_PREFIX}/<string:route>", methods=["POST"], **ROUTE_OPTIONS)
    def create_record(self, route):
        def handler(client, env):
            endpoint = self._endpoint(client, route, "create")
            Model = env[endpoint.model_name]
            record = Model.create(endpoint._deserialize(self._body(), Model))
            if not record.filtered_domain(endpoint._get_base_domain()):
                raise ApiError(422, "outside_base_filter", "The new record would be outside this endpoint.")
            return endpoint._serialize(record, endpoint._parse_fields(None))[0], 201
        return self._dispatch(handler)

    @http.route(f"{API_PREFIX}/<string:route>/<int:record_id>", methods=["PATCH", "PUT"], **ROUTE_OPTIONS)
    def update_record(self, route, record_id):
        def handler(client, env):
            endpoint = self._endpoint(client, route, "write")
            record = self._find(endpoint, env, record_id)
            record.write(endpoint._deserialize(self._body(), record))
            if not record.filtered_domain(endpoint._get_base_domain()):
                raise ApiError(422, "outside_base_filter", "The update would move the record outside this endpoint.")
            return endpoint._serialize(record, endpoint._parse_fields(None))[0], 200
        return self._dispatch(handler)

    @http.route(f"{API_PREFIX}/<string:route>/<int:record_id>", methods=["DELETE"], **ROUTE_OPTIONS)
    def delete_record(self, route, record_id):
        def handler(client, env):
            endpoint = self._endpoint(client, route, "unlink")
            self._find(endpoint, env, record_id).unlink()
            return {"deleted": record_id}, 200
        return self._dispatch(handler)

    # ------------------------------------------------------------------
    # Documentation
    # ------------------------------------------------------------------

    @http.route(f"{API_PREFIX}/openapi.json", methods=["GET"], **ROUTE_OPTIONS)
    def openapi(self):
        def handler(client, env):
            return self._openapi_spec(client), 200
        return self._dispatch(handler)

    def _openapi_spec(self, client):
        error = {"$ref": "#/components/schemas/Error"}
        paths, schemas = {}, {
            "Error": {"type": "object", "properties": {"error": {"type": "object", "properties": {
                "code": {"type": "string"}, "message": {"type": "string"}}}}},
        }

        def responses(ok_status, ok_schema, description):
            result = {str(ok_status): {"description": description,
                                       "content": {"application/json": {"schema": ok_schema}}}}
            for status, text in (("400", "Invalid request (JSON, parameters, domain, order or fields)"),
                                 ("401", "Missing or invalid API key"), ("403", "Forbidden"),
                                 ("404", "Not found"), ("422", "Invalid data"), ("429", "Rate limit exceeded")):
                result[status] = {"description": text, "content": {"application/json": {"schema": error}}}
            return result

        id_param = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
        fields_param = {"name": "fields", "in": "query", "schema": {"type": "string"},
                        "description": "Comma-separated field names (default: all exposed fields)"}
        for endpoint in client.endpoint_ids.filtered("active").sorted("name"):
            read_schema, write_schema = endpoint._openapi_schemas()
            # unique key: "error" must not replace the shared Error schema, and
            # "partners" / "partners_" must not share one (endpoints are sorted, so
            # the keys are stable)
            base = "".join(part.capitalize() for part in endpoint.name.replace("-", "_").split("_"))
            key, suffix = base, 1
            while key in schemas or f"{key}Input" in schemas:
                suffix += 1
                key = f"{base}{suffix}"
            schemas[key] = read_schema
            if endpoint.allow_create or endpoint.allow_write:  # no input schema for a read-only endpoint
                schemas[f"{key}Input"] = write_schema
            ref, input_ref = {"$ref": f"#/components/schemas/{key}"}, {"$ref": f"#/components/schemas/{key}Input"}
            body = {"required": True, "content": {"application/json": {"schema": input_ref}}}
            collection, item = {}, {}
            tag = [endpoint.name]
            if endpoint.allow_read:
                collection["get"] = {
                    "tags": tag, "summary": f"Search {endpoint.model_id.name}",
                    "description": endpoint.description or "",
                    "parameters": [
                        {"name": "domain", "in": "query", "schema": {"type": "string"},
                         "description": 'JSON domain, e.g. [["name", "ilike", "acme"]]'},
                        fields_param,
                        {"name": "order", "in": "query", "schema": {"type": "string"}, "example": "name asc"},
                        {"name": "limit", "in": "query", "schema": {"type": "integer",
                                                                     "maximum": endpoint.max_limit}},
                        {"name": "offset", "in": "query", "schema": {"type": "integer", "minimum": 0}},
                    ],
                    "responses": responses(200, {"type": "object", "properties": {
                        "count": {"type": "integer"}, "limit": {"type": "integer"},
                        "offset": {"type": "integer"}, "results": {"type": "array", "items": ref}}}, "Records"),
                }
                item["get"] = {"tags": tag, "summary": f"Read one {endpoint.model_id.name}",
                               "parameters": [id_param, fields_param], "responses": responses(200, ref, "Record")}
            if endpoint.allow_create:
                collection["post"] = {"tags": tag, "summary": f"Create a {endpoint.model_id.name}",
                                      "requestBody": body, "responses": responses(201, ref, "Created")}
            if endpoint.allow_write:
                item["patch"] = {"tags": tag, "summary": f"Update a {endpoint.model_id.name}",
                                 "parameters": [id_param], "requestBody": body,
                                 "responses": responses(200, ref, "Updated")}
                # PUT is accepted too and behaves like PATCH (only the fields sent are changed)
                item["put"] = {**item["patch"], "summary": f"Update a {endpoint.model_id.name} (same as PATCH)"}
            if endpoint.allow_unlink:
                item["delete"] = {"tags": tag, "summary": f"Delete a {endpoint.model_id.name}",
                                  "parameters": [id_param],
                                  "responses": responses(200, {"type": "object", "properties": {
                                      "deleted": {"type": "integer"}}}, "Deleted")}
            if collection:
                paths[f"{API_PREFIX}/{endpoint.name}"] = collection
            if item:
                paths[f"{API_PREFIX}/{endpoint.name}/{{id}}"] = item
        return {
            "openapi": "3.1.0",
            "info": {"title": f"Odoo REST API — {client.name}", "version": "1.0.0"},
            "servers": [{"url": request.httprequest.host_url.rstrip("/")}],
            "security": [{"bearerAuth": []}],
            "paths": paths,
            "components": {"schemas": schemas, "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer", "description": "API key of the client"}}},
        }

    @http.route(f"{API_PREFIX}/docs", methods=["GET"], type="http", auth="none", csrf=False, save_session=False)
    def docs(self):
        """Interactive documentation. The page itself is public; it asks for an
        API key and loads the specification of that client only."""
        nonce = secrets.token_urlsafe(16)
        html = Markup(DOCS_PAGE.replace("{nonce}", nonce))
        csp = (
            f"default-src 'none'; script-src 'nonce-{nonce}' 'self'; "
            "style-src 'unsafe-inline' 'self'; img-src 'self' data:; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )
        return request.make_response(html, headers=[
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Security-Policy", csp),
            ("Referrer-Policy", "no-referrer"),
        ])


# Swagger UI 5.36.0 is bundled in static/lib/swagger-ui (Apache-2.0): the page works
# offline and loads nothing from a third-party server.
DOCS_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Odoo REST API</title>
  <link rel="stylesheet" href="/rest_api_connector/static/lib/swagger-ui/swagger-ui.css"/>
  <style>
    body { margin: 0; font-family: system-ui, sans-serif; }
    #key-bar { display: flex; gap: .5rem; padding: .75rem 1rem; background: #714B67; color: #fff; align-items: center; }
    #key-bar input { flex: 1; max-width: 32rem; padding: .4rem; border-radius: 4px; border: 0; }
    #key-bar button { padding: .4rem .9rem; border: 0; border-radius: 4px; cursor: pointer; }
    #message { padding: 1rem; }
  </style>
</head>
<body>
  <div id="key-bar">
    <strong>Odoo REST API</strong>
    <input id="key" type="password" placeholder="Paste your API key" autocomplete="off"/>
    <button id="load">Load documentation</button>
  </div>
  <div id="message">Enter an API key to see the endpoints available to that client.</div>
  <div id="swagger"></div>
  <script src="/rest_api_connector/static/lib/swagger-ui/swagger-ui-bundle.js"></script>
  <script nonce="{nonce}">
    document.getElementById("load").addEventListener("click", async () => {
      const key = document.getElementById("key").value.trim();
      const message = document.getElementById("message");
      const response = await fetch("openapi.json", { headers: { Authorization: "Bearer " + key } });
      if (!response.ok) { message.textContent = "This API key was refused (" + response.status + ")."; return; }
      message.textContent = "";
      SwaggerUIBundle({
        spec: await response.json(), dom_id: "#swagger",
        requestInterceptor: (req) => { req.headers.Authorization = "Bearer " + key; return req; },
      });
    });
  </script>
</body>
</html>
"""
