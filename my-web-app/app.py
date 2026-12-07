
import base64
import hashlib
import hmac
import json
import os
import secrets
import smtplib
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from email.utils import parseaddr
from html import escape
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv
from flask import (
    Flask, abort, g, has_app_context, jsonify, redirect, render_template, request,
    session, url_for,
)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from postgrest.exceptions import APIError
from supabase import create_client
from supabase_auth.errors import AuthError, AuthRetryableError
from werkzeug.exceptions import HTTPException, InternalServerError
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

url = os.getenv("SUPABASE_URL")
key = os.getenv("SUPABASE_KEY")
service_role_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

if not url or not key:
    raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be set in .env")


def configure_hosting(flask_app):
    """Apply HTTPS settings on Render, which sets RENDER=true for its services."""
    if os.getenv("RENDER", "").lower() != "true":
        return
    if not os.getenv("FLASK_SECRET_KEY"):
        raise RuntimeError("FLASK_SECRET_KEY must be set on the hosted site")
    # Render ends HTTPS at its proxy. Trusting its protocol header keeps the
    # Google callback and password reset links on https://.
    flask_app.wsgi_app = ProxyFix(
        flask_app.wsgi_app, x_for=0, x_proto=1, x_host=0, x_port=0, x_prefix=0
    )
    flask_app.config.update(
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )


app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_urlsafe(32)
configure_hosting(app)
reset_token_serializer = URLSafeTimedSerializer(app.secret_key)
MANILA_TIMEZONE = timezone(timedelta(hours=8))
RESET_TOKEN_MAX_AGE = 3600
REPORTS = (
    {
        "slug": "top-customers",
        "name": "Top Customers",
        "description": "Rank customers by sales for a selected date range.",
        "right_code": "reports.topCustomers.view",
        "resource_code": "top_customers",
        "filters": ("dates", "top_n"),
    },
    {
        "slug": "product-master-list",
        "name": "Product Master List",
        "description": "Browse active products and their current prices.",
        "right_code": "reports.productsMaster.view",
        "resource_code": "products_master",
        "filters": (),
    },
    {
        "slug": "top-products",
        "name": "Top Products",
        "description": "Rank products by quantity sold and sales amount.",
        "right_code": "reports.topProducts.view",
        "resource_code": "top_products",
        "filters": ("dates", "top_n"),
    },
    {
        "slug": "active-employees",
        "name": "Active Employees",
        "description": "Employees who have not separated from the company.",
        "right_code": "reports.activeEmployees.view",
        "resource_code": "active_employees",
        "filters": (),
    },
    {
        "slug": "all-employees",
        "name": "All Employees",
        "description": "All employees, including those who have separated.",
        "right_code": "reports.allEmployees.view",
        "resource_code": "all_employees",
        "filters": (),
    },
    {
        "slug": "employee-job-history",
        "name": "Employee Job History",
        "description": "Review job and salary history for a selected employee.",
        "right_code": "reports.employeeJobHistory.view",
        "resource_code": "employee_job_history",
        "filters": ("employee",),
    },
    {
        "slug": "top-sales",
        "name": "Top Sales",
        "description": "Rank individual sales by total for a selected date range.",
        "right_code": "reports.topSales.view",
        "resource_code": "top_sales",
        "filters": ("dates", "top_n"),
    },
)
SALES_HEADER_CONFIG = {
    "permission": "Sales",
    "rights_module": "sales",
    "rights_resource": "sales",
    "rights_view_resource": "sales",
}
SALES_DETAIL_CONFIG = {
    "permission": "Sales",
    "rights_module": "sales",
    "rights_resource": "sale_details",
    "rights_view_resource": "sale_details",
}


@app.errorhandler(httpx.TimeoutException)
def handle_upstream_timeout(_error):
    app.logger.warning(
        "Supabase request timed out while handling %s",
        request.path,
        exc_info=(type(_error), _error, _error.__traceback__),
    )
    message = "The application could not reach Supabase in time. Please try again."
    if request.path.startswith("/api/"):
        return jsonify(error=message), 503, {"Retry-After": "3"}
    return render_template("service_unavailable.html"), 503, {"Retry-After": "3"}


@app.errorhandler(HTTPException)
def handle_api_http_error(error):
    # Redirects (3xx) keep their normal response; only errors become JSON.
    if request.path.startswith("/api/") and error.code and error.code >= 400:
        return jsonify(error=error.description), error.code
    return error.get_response()


def temporary_service_error(message):
    if request.path.startswith("/api/"):
        return jsonify(error=message), 503, {"Retry-After": "3"}
    return render_template("service_unavailable.html"), 503, {"Retry-After": "3"}


@app.errorhandler(AuthRetryableError)
def handle_temporary_auth_error(_error):
    app.logger.warning("Supabase Auth is temporarily unavailable", exc_info=True)
    return temporary_service_error(
        "The sign-in service is temporarily unavailable. Your session has not "
        "been cleared; please try again shortly."
    )


@app.errorhandler(httpx.HTTPError)
def handle_temporary_supabase_http_error(_error):
    app.logger.warning("A Supabase HTTP request failed temporarily", exc_info=True)
    return temporary_service_error(
        "A required service is temporarily unavailable. Your session has not "
        "been cleared; please try again shortly."
    )


@app.errorhandler(Exception)
def handle_unexpected_error(error):
    if isinstance(error, HTTPException):
        return handle_api_http_error(error)
    if request.path.startswith("/api/"):
        app.logger.exception(
            "Unhandled API request failed: %s %s", request.method, request.path
        )
        return jsonify(
            error="The server could not complete this request. Try again, and "
            "contact an administrator if it continues."
        ), 500
    app.logger.exception("Unhandled server request failed")
    return InternalServerError().get_response()


RIGHTS_MODULES = (
    "Customer",
    "Product",
    "Human Resources",
    "Sales",
    "Reports",
)
RIGHTS_ACTIONS = ("view", "create", "edit", "delete")
MODULE_SLUGS = {
    "Customer": "customer",
    "Product": "product",
    "Human Resources": "human-resources",
    "Sales": "sales",
    "Reports": "reports",
}
WORKSPACE_MODULES = (
    {
        "name": "Customer",
        "slug": "customers",
        "permission": "Customer",
        "icon": "fa-address-book",
    },
    {
        "name": "Product",
        "slug": "products",
        "permission": "Product",
        "icon": "fa-boxes-stacked",
    },
    {
        "name": "Human Resources",
        "slug": "human-resources",
        "permission": "Human Resources",
        "icon": "fa-id-card",
    },
    {"name": "Sales", "slug": "sales", "permission": "Sales", "icon": "fa-cart-shopping"},
    {"name": "Reports", "slug": "reports", "permission": "Reports", "icon": "fa-chart-column"},
)
RECORD_MODULES = {
    "employees": {
        "module_slug": "employees",
        "name": "Employees",
        "singular": "Employee",
        "permission": "Human Resources",
        "rights_module": "hr",
        "rights_resource": "employees",
        "rights_view_resource": "hr",
        "table": "employee",
        "active_view": "employee_active",
        "key": "empno",
        "key_field": "empNo",
        "display_field": "lastName",
        "allowed_actions": ("view", "create", "edit", "delete"),
        "filters": (
            {
                "name": "gender",
                "label": "Gender",
                "options": (
                    {"value": "all", "label": "All genders"},
                    {"value": "F", "label": "Female"},
                    {"value": "M", "label": "Male"},
                ),
            },
            {
                "name": "employment",
                "label": "Employment",
                "options": (
                    {"value": "all", "label": "All employees"},
                    {"value": "current", "label": "Current"},
                    {"value": "separated", "label": "Separated"},
                ),
            },
        ),
        "fields": (
            {
                "name": "empNo",
                "column": "empno",
                "label": "Employee No",
                "maxlength": 5,
                "required": True,
            },
            {
                "name": "lastName",
                "column": "lastname",
                "label": "Last Name",
                "maxlength": 15,
                "required": False,
            },
            {
                "name": "firstName",
                "column": "firstname",
                "label": "First Name",
                "maxlength": 15,
                "required": False,
            },
            {
                "name": "gender",
                "column": "gender",
                "label": "Gender",
                "maxlength": 1,
                "required": False,
                "options": (
                    {"value": "F", "label": "Female"},
                    {"value": "M", "label": "Male"},
                ),
            },
            {
                "name": "birthDate",
                "column": "birthdate",
                "label": "Birth Date",
                "maxlength": 10,
                "required": False,
                "type": "date",
            },
            {
                "name": "hireDate",
                "column": "hiredate",
                "label": "Hire Date",
                "maxlength": 10,
                "required": False,
                "type": "date",
            },
            {
                "name": "sepDate",
                "column": "sepdate",
                "label": "Separation Date",
                "maxlength": 10,
                "required": False,
                "type": "date",
            },
        ),
    },
    "jobs": {
        "module_slug": "jobs",
        "name": "Jobs",
        "singular": "Job",
        "permission": "Human Resources",
        "rights_module": "hr",
        "rights_resource": "jobs",
        "rights_view_resource": "hr",
        "table": "job",
        "active_view": "job_active",
        "key": "jobcode",
        "key_field": "jobCode",
        "display_field": "jobDesc",
        "fields": (
            {
                "name": "jobCode",
                "column": "jobcode",
                "label": "Job Code",
                "maxlength": 4,
                "required": True,
            },
            {
                "name": "jobDesc",
                "column": "jobdesc",
                "label": "Job Description",
                "maxlength": 20,
                "required": True,
            },
        ),
    },
    "departments": {
        "module_slug": "departments",
        "name": "Departments",
        "singular": "Department",
        "permission": "Human Resources",
        "rights_module": "hr",
        "rights_resource": "departments",
        "rights_view_resource": "hr",
        "table": "department",
        "active_view": "department_active",
        "key": "deptcode",
        "key_field": "deptCode",
        "display_field": "deptName",
        "fields": (
            {
                "name": "deptCode",
                "column": "deptcode",
                "label": "Department Code",
                "maxlength": 3,
                "required": True,
            },
            {
                "name": "deptName",
                "column": "deptname",
                "label": "Department Name",
                "maxlength": 20,
                "required": True,
            },
        ),
    },
    "customers": {
        "module_slug": "customers",
        "name": "Customers",
        "singular": "Customer",
        "permission": "Customer",
        "table": "customer",
        "active_view": "customer_active",
        "key": "custno",
        "key_field": "custNo",
        "display_field": "custName",
        "fields": (
            {
                "name": "custNo",
                "column": "custno",
                "label": "Customer No",
                "maxlength": 5,
                "required": True,
            },
            {
                "name": "custName",
                "column": "custname",
                "label": "Customer Name",
                "maxlength": 20,
                "required": True,
            },
            {
                "name": "address",
                "column": "address",
                "label": "Address",
                "maxlength": 50,
                "required": False,
            },
            {
                "name": "payTerms",
                "column": "payterm",
                "label": "Payment Terms",
                "maxlength": 3,
                "required": True,
                "options": ("COD", "30D", "45D"),
            },
        ),
    },
    "products": {
        "module_slug": "products",
        "name": "Products",
        "singular": "Product",
        "permission": "Product",
        "table": "product",
        "active_view": "product_active",
        "key": "prodcode",
        "key_field": "prodCode",
        "display_field": "description",
        "fields": (
            {
                "name": "prodCode",
                "column": "prodcode",
                "label": "Product Code",
                "maxlength": 6,
                "required": True,
            },
            {
                "name": "description",
                "column": "description",
                "label": "Description",
                "maxlength": 30,
                "required": False,
            },
            {
                "name": "unit",
                "column": "unit",
                "label": "Unit",
                "maxlength": 3,
                "required": False,
                "options": ("pc", "ea", "mtr", "pkg", "ltr"),
            },
        ),
    },
    "sales": {
        "module_slug": "sales",
        "name": "Sales",
        "singular": "Sale",
        "permission": "Sales",
        "rights_module": "sales",
        "rights_resource": "sales",
        "rights_view_resource": "sales",
        "table": "sales",
        "active_view": "sales_active",
        "key": "transno",
        "key_field": "transNo",
        "display_field": "transNo",
        "allowed_actions": ("view", "create", "delete"),
        "fields": (
            {
                "name": "transNo",
                "column": "transno",
                "label": "Transaction No",
                "maxlength": 8,
                "required": True,
            },
            {
                "name": "salesDate",
                "column": "salesdate",
                "label": "Sale Date",
                "maxlength": 10,
                "required": True,
                "type": "date",
            },
            {
                "name": "custNo",
                "column": "custno",
                "label": "Customer",
                "maxlength": 5,
                "required": True,
            },
            {
                "name": "empNo",
                "column": "empno",
                "label": "Salesperson",
                "maxlength": 5,
                "required": True,
            },
        ),
    },
}


def get_supabase_client():
    return create_client(url, key)


def get_admin_client():
    if not service_role_key:
        raise RuntimeError("SUPABASE_SERVICE_ROLE_KEY must be set for administration")
    return create_client(url, service_role_key)


# Each Supabase query is a network round trip (about 300 ms), so a page that
# runs several independent queries one after another is slow. run_parallel
# sends them at the same time and returns their results in order; the first
# exception raised by any call is re-raised, so callers keep their existing
# error handling. The calls run on worker threads: they must only use the
# Supabase clients passed in, never Flask's request, session or g.
_QUERY_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="supabase-query")


def run_parallel(*calls):
    futures = [_QUERY_POOL.submit(call) for call in calls]
    return [future.result() for future in futures]


def query_rows(query):
    """Return a callable that executes a Supabase query and returns its rows."""
    return lambda: query.execute().data or []


def _request_cache():
    """A dict that lives for the current request only (empty outside one)."""
    if not has_app_context():
        return {}
    if not hasattr(g, "_supabase_cache"):
        g._supabase_cache = {}
    return g._supabase_cache


def user_right_assignments(client, user_id):
    """The user's active right assignments, read once per request.

    Returns the rows, or None when the user_permission table does not exist.
    """
    cache = _request_cache()
    cache_key = ("user_permission", user_id)
    if cache_key not in cache:
        try:
            cache[cache_key] = (
                client.table("user_permission")
                .select("right_code")
                .eq("user_id", user_id)
                .eq("is_deleted", False)
                .execute()
                .data or []
            )
        except APIError as error:
            if error.code not in {"PGRST205", "42P01"}:
                raise
            cache[cache_key] = None
    return cache[cache_key]


def right_catalog_rows(client):
    """The rights catalog, read once per request."""
    cache = _request_cache()
    if "right_catalog" not in cache:
        cache["right_catalog"] = (
            client.table("right_catalog")
            .select("right_code, module_code, resource_code, action")
            .execute()
            .data or []
        )
    return cache["right_catalog"]


@app.context_processor
def inject_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return {"csrf_token": session["csrf_token"]}


@app.before_request
def validate_api_csrf_token():
    protected_paths = (
        request.path.startswith("/api/records/")
        or request.path.startswith("/api/products/")
        or request.path.startswith("/api/sales/")
        or request.path == "/api/sales"
        or request.path.startswith("/api/users")
        or request.path.startswith("/api/sales")
        or request.path in {"/api/logout", "/logout"}
    )
    if request.method not in {"POST", "PATCH", "DELETE"} or not protected_paths:
        return None

    expected = session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
    if (
        not isinstance(expected, str)
        or not isinstance(supplied, str)
        or not hmac.compare_digest(expected, supplied)
    ):
        return jsonify(error="This request could not be verified. Reload the page and try again."), 400
    return None


def send_brevo_email(api_key, sender, recipient, subject, text):
    """Send through Brevo's HTTPS API, for hosts that block SMTP ports."""
    sender_name, sender_email = parseaddr(sender)
    try:
        response = httpx.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": api_key, "accept": "application/json"},
            json={
                "sender": {"name": sender_name or "PentadERP", "email": sender_email},
                "to": [{"email": recipient}],
                "subject": subject,
                "textContent": text,
                "htmlContent": f"<p>{escape(text).replace(chr(10), '<br>')}</p>",
            },
            timeout=15,
        )
    except httpx.HTTPError as error:
        raise RuntimeError("Brevo could not be reached") from error
    if not response.is_success:
        raise RuntimeError(
            f"Brevo rejected the email ({response.status_code}): {response.text[:300]}"
        )


def send_password_reset_email(email, reset_url):
    brevo_api_key = os.getenv("BREVO_API_KEY")
    server = os.getenv("MAIL_SERVER")
    username = os.getenv("MAIL_USERNAME")
    password = os.getenv("MAIL_PASSWORD")
    sender = os.getenv("MAIL_DEFAULT_SENDER") or username
    if not sender or not (brevo_api_key or server):
        raise RuntimeError(
            "MAIL_DEFAULT_SENDER and either BREVO_API_KEY or MAIL_SERVER must be configured"
        )

    subject = "Reset your PentadERP password"
    text = (
        "Use this link to reset your PentadERP password. "
        f"The link expires in one hour:\n\n{reset_url}\n"
    )
    if brevo_api_key:
        send_brevo_email(brevo_api_key, sender, email, subject, text)
        return

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = email
    message.set_content(text)

    port = int(os.getenv("MAIL_PORT", "587"))
    use_tls = os.getenv("MAIL_USE_TLS", "true").lower() == "true"
    with smtplib.SMTP(server, port, timeout=15) as smtp:
        if use_tls:
            smtp.starttls()
        if username and password:
            smtp.login(username, password)
        smtp.send_message(message)


def get_reset_user(email):
    users = get_admin_client().auth.admin.list_users()
    return next((user for user in users if user.email == email), None)


def access_token_expiry_hint(access_token):
    try:
        payload_segment = access_token.split(".")[1]
        payload_bytes = base64.urlsafe_b64decode(
            payload_segment + "=" * (-len(payload_segment) % 4)
        )
        payload = json.loads(payload_bytes)
    except (IndexError, TypeError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    expires_at = payload.get("exp")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    return expires_at


def get_authenticated_client():
    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    if not access_token or not refresh_token:
        return None

    client = get_supabase_client()
    expires_at = session.get("access_token_expires_at")
    if not isinstance(expires_at, (int, float)):
        expires_at = access_token_expiry_hint(access_token)
        if expires_at is not None:
            session["access_token_expires_at"] = expires_at

    # Expiry is only a refresh-timing hint. PostgREST still validates the
    # signed token and applies RLS to every database request.
    if isinstance(expires_at, (int, float)) and expires_at > time.time() + 60:
        client.postgrest.auth(access_token)
        return client

    try:
        if isinstance(expires_at, (int, float)):
            auth_response = client.auth.refresh_session(refresh_token)
        else:
            auth_response = client.auth.set_session(access_token, refresh_token)
    except AuthRetryableError:
        raise
    except AuthError:
        session.clear()
        return None
    refreshed_session = auth_response.session
    if refreshed_session is None:
        session.clear()
        return None
    session["access_token"] = refreshed_session.access_token
    session["refresh_token"] = refreshed_session.refresh_token
    session["access_token_expires_at"] = refreshed_session.expires_at
    client.postgrest.auth(refreshed_session.access_token)
    refreshed_user = getattr(refreshed_session, "user", None)
    if refreshed_user is not None:
        session["must_set_password"] = must_set_password(refreshed_user)
    return client


def get_current_profile(client, user_id=None):
    profile_user_id = user_id or session.get("user_id")
    if not isinstance(profile_user_id, str) or not profile_user_id:
        return None
    response = (
        client.table("profiles")
        .select("id, email, full_name, status, role, blocked, created_at")
        .eq("id", profile_user_id)
        .maybe_single()
        .execute()
    )
    return response.data


def profile_is_active(profile):
    return (
        profile is not None
        and profile.get("status") not in {"blocked", "rejected", "pending"}
        and profile.get("blocked") is not True
        and profile.get("is_deleted") is not True
    )


def make_stamp(action, actor):
    actor_name = str(actor.get("email") or actor.get("id") or "system")[:24]
    timestamp = datetime.now(MANILA_TIMEZONE).strftime("%Y-%m-%d %I:%M %p")
    return f"{action} {actor_name} {timestamp}"[:60]


def display_stamp(stamp):
    if not isinstance(stamp, str):
        return stamp
    parts = stamp.split(" ", 1)
    action_labels = {
        "ADD": "CREATED",
        "EDIT": "EDITED",
        "DELETE": "DELETED",
        "RESTORE": "RESTORED",
    }
    if parts[0] in action_labels:
        return f"{action_labels[parts[0]]} {parts[1]}" if len(parts) == 2 else action_labels[parts[0]]
    return stamp


def employee_is_current(separation_date, today=None):
    if not separation_date:
        return True
    if isinstance(separation_date, datetime):
        separation_date = separation_date.date()
    if isinstance(separation_date, date):
        return separation_date >= (today or datetime.now(MANILA_TIMEZONE).date())
    try:
        parsed_date = date.fromisoformat(str(separation_date)[:10])
    except ValueError:
        return False
    return parsed_date >= (today or datetime.now(MANILA_TIMEZONE).date())


def get_management_profile():
    client = get_authenticated_client()
    if client is None:
        return None, None
    profile = get_current_profile(client)
    if not profile_is_active(profile) or profile.get("role") not in {"admin", "superadmin"}:
        return client, None
    return client, profile


def get_user_payload():
    payload = request.get_json(silent=True) if request.is_json else request.form
    return payload if isinstance(payload, Mapping) else None


def empty_permissions():
    return {
        module: {action: False for action in RIGHTS_ACTIONS}
        for module in RIGHTS_MODULES
    }


def validate_permissions(value):
    if not isinstance(value, Mapping) or set(value) != set(RIGHTS_MODULES):
        return None
    permissions = empty_permissions()
    for module in RIGHTS_MODULES:
        module_permissions = value[module]
        if not isinstance(module_permissions, Mapping) or set(module_permissions) != set(
            RIGHTS_ACTIONS
        ):
            return None
        if not all(isinstance(module_permissions[action], bool) for action in RIGHTS_ACTIONS):
            return None
        permissions[module] = dict(module_permissions)
    return permissions


def write_audit_log(
    admin_client,
    actor_id,
    target_user_id,
    old_rights,
    new_rights,
    event_type="user_permission.EDIT",
):
    admin_client.table("audit_log").insert(
        {
            "actor_id": str(actor_id),
            "event_type": event_type,
            "old_values": {
                "user_id": str(target_user_id),
                "rights": sorted(old_rights),
            },
            "new_values": {
                "user_id": str(target_user_id),
                "rights": sorted(new_rights),
            },
        }
    ).execute()


def write_profile_audit_log(admin_client, actor_id, target_user_id, event_type, old_values, new_values):
    admin_client.table("audit_log").insert(
        {
            "actor_id": str(actor_id),
            "event_type": event_type,
            "old_values": old_values,
            "new_values": new_values,
        }
    ).execute()


def get_permissions_for_user(client, profile):
    if profile["role"] in {"admin", "superadmin"}:
        return {
            module: {action: True for action in RIGHTS_ACTIONS}
            for module in RIGHTS_MODULES
        }
    assignments = user_right_assignments(client, profile["id"])
    if assignments:
        catalog = [
            {
                "right_code": row["right_code"],
                "module_code": row["module_code"],
                "resource_code": row["resource_code"],
                "action": row["action"],
            }
            for row in right_catalog_rows(client)
        ]
        return rights_to_permissions(catalog, assignments)

    response = (
        client.table("user_permissions")
        .select("permissions")
        .eq("user_id", profile["id"])
        .maybe_single()
        .execute()
    )
    response_data = response.data if response is not None else None
    return (
        validate_permissions(response_data["permissions"])
        if response_data
        else empty_permissions()
    )


def rights_to_permissions(catalog, assignments):
    module_names = {
        "customers": "Customer",
        "products": "Product",
        "hr": "Human Resources",
        "sales": "Sales",
        "reports": "Reports",
    }
    permissions = empty_permissions()
    granted = {row["right_code"] for row in assignments}
    for right in catalog:
        if right["right_code"] not in granted:
            continue
        if (
            right["action"] == "view"
            and right.get("resource_code") != right["module_code"]
        ):
            continue
        if right.get("resource_code") in {
            report["resource_code"] for report in REPORTS
        }:
            continue
        module = module_names.get(right["module_code"])
        if module is None:
            continue
        action = right["action"]
        permissions[module][action if action == "view" else {
            "add": "create",
            "edit": "edit",
            "delete": "delete",
        }[action]] = True
    return permissions


def permissions_to_rights(catalog, permissions):
    selected = []
    for right in catalog:
        if right.get("resource_code") in {
            report["resource_code"] for report in REPORTS
        }:
            continue
        module = {
            "customers": "Customer",
            "products": "Product",
            "hr": "Human Resources",
            "sales": "Sales",
            "reports": "Reports",
        }.get(right["module_code"])
        if module is None:
            continue
        action = right["action"]
        permission_action = "create" if action == "add" else action
        if permissions[module].get(permission_action) is True:
            selected.append(right["right_code"])
    return selected


def legacy_right_catalog():
    module_codes = {
        "Customer": "customers",
        "Product": "products",
        "Human Resources": "hr",
        "Sales": "sales",
        "Reports": "reports",
    }
    return [
        {
            "right_code": f"{module_code}.{'add' if action == 'create' else action}",
            "module_code": module_code,
            "resource_code": module_code,
            "action": "add" if action == "create" else action,
        }
        for module, module_code in module_codes.items()
        for action in RIGHTS_ACTIONS
    ]


def is_missing_rights_table(error):
    return error.code == "PGRST205" and any(
        f"public.{table}" in str(error)
        for table in ("right_catalog", "user_permission")
    )


def has_permission(permissions, module, action):
    return (
        module in RIGHTS_MODULES
        and action in RIGHTS_ACTIONS
        and permissions.get(module, {}).get(action) is True
    )


def module_cards(permissions):
    return [
        {
            "name": module,
            "slug": next(item["slug"] for item in WORKSPACE_MODULES if item["permission"] == module),
            "api_slug": MODULE_SLUGS[module],
            "icon": next(item["icon"] for item in WORKSPACE_MODULES if item["permission"] == module),
            "actions": permissions[module],
        }
        for module in RIGHTS_MODULES
        if has_permission(permissions, module, "view")
    ]


def get_dashboard_stats(client, permissions):
    stats = {
        "customers": 0,
        "products": 0,
        "open_orders": 0,
        "revenue": Decimal("0"),
    }

    def guarded(label, query):
        # Each card loads on its own: a failure is logged and leaves that
        # card at 0 instead of breaking the dashboard.
        def load():
            try:
                return query.execute().data or []
            except (APIError, httpx.HTTPError, KeyError, TypeError):
                app.logger.exception("%s dashboard statistics could not be loaded", label)
                return None
        return load

    show_customers = has_permission(permissions, "Customer", "view")
    show_products = has_permission(permissions, "Product", "view")
    show_sales = has_permission(permissions, "Sales", "view")
    # The dashboard shows only the cards the user may view, so a user without
    # Sales access never sees a misleading "$0.00" revenue.
    stats["visible"] = {
        "customers": show_customers,
        "products": show_products,
        "sales": show_sales,
    }
    customers, products, sales, balances = run_parallel(
        guarded("Customer", client.table("customer_active").select("custno"))
        if show_customers else (lambda: None),
        guarded("Product", client.table("product_active").select("prodcode"))
        if show_products else (lambda: None),
        guarded("Sales", client.table("sales_active").select("transno,salesdate"))
        if show_sales else (lambda: None),
        guarded(
            "Sales",
            client.table("v_sale_payment_balance").select("transno,total_amount,status"),
        ) if show_sales else (lambda: None),
    )
    if customers is not None:
        stats["customers"] = len(customers)
    if products is not None:
        stats["products"] = len(products)

    if sales is not None and balances is not None:
        try:
            balance_map = {
                row["transno"]: row
                for row in balances
                if isinstance(row, Mapping)
            }
            stats["open_orders"] = sum(
                1
                for row in sales
                if str(balance_map.get(row["transno"], {}).get("status", "")).lower() in {
                    "unpaid",
                    "partial",
                }
            )

            total_revenue = Decimal("0")
            for sale in sales:
                try:
                    total_revenue += Decimal(
                        str(balance_map.get(sale["transno"], {}).get("total_amount", "0"))
                    )
                except (InvalidOperation, KeyError, TypeError):
                    continue
            stats["revenue"] = total_revenue
        except (APIError, httpx.HTTPError, KeyError, TypeError):
            app.logger.exception("Sales dashboard statistics could not be loaded")

    return stats


def must_set_password(user):
    metadata = user.user_metadata or {}
    return metadata.get("must_set_password") is True


@app.get("/")
def index():
    client = get_authenticated_client()
    if client is None:
        return render_template("index.html")

    profile = get_current_profile(client)
    if profile is None:
        session.clear()
        return redirect(url_for("login"))
    if not profile_is_active(profile):
        session.clear()
        return redirect(url_for("login"))
    if session.get("must_set_password") is True:
        return redirect(url_for("set_password"))
    try:
        permissions = get_permissions_for_user(client, profile)
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Workspace permissions could not be loaded")
        permissions = empty_permissions()
        permission_error = "Modules are unavailable until permissions are configured."
    else:
        permission_error = None
    return render_template(
        "index.html",
        profile=profile,
        module_cards=module_cards(permissions),
        sidebar_modules=module_cards(permissions),
        permission_error=permission_error,
        dashboard_stats=get_dashboard_stats(client, permissions),
    )


@app.get("/api/modules/<module>/<action>")
def api_check_module_permission(module, action):
    client = get_authenticated_client()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        return jsonify(error="Profile not found."), 403
    module_name = next(
        (name for name, slug in MODULE_SLUGS.items() if slug == module),
        None,
    )
    if module_name is None or action not in RIGHTS_ACTIONS:
        return jsonify(error="Unknown module or action."), 400
    try:
        permissions = get_permissions_for_user(client, profile)
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Module permission check failed")
        return jsonify(error="Permissions could not be checked."), 503
    if not has_permission(permissions, module_name, action):
        return jsonify(error="You do not have permission for this action."), 403
    return jsonify(allowed=True)


@app.get("/customers")
@app.get("/products")
@app.get("/human-resources")
@app.get("/human-resources/jobs")
@app.get("/human-resources/employees")
@app.get("/sales")
@app.get("/reports")
def module_workspace():
    client = get_authenticated_client()
    if client is None:
        return redirect(url_for("login"))
    profile = get_current_profile(client)
    if profile is None:
        session.clear()
        return redirect(url_for("login"))
    if not profile_is_active(profile):
        session.clear()
        return redirect(url_for("login"))
    if session.get("must_set_password") is True:
        return redirect(url_for("set_password"))

    path_parts = request.path.strip("/").split("/")
    slug = path_parts[0]
    module = next((item for item in WORKSPACE_MODULES if item["slug"] == slug), None)
    if module is None:
        return redirect(url_for("index"))
    try:
        permissions = get_permissions_for_user(client, profile)
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Module workspace permissions could not be loaded")
        return render_template(
            "module_workspace.html",
            profile=profile,
            module=module,
            allowed=False,
            permission_error=True,
            sidebar_modules=[],
        ), 503

    allowed = has_permission(permissions, module["permission"], "view")
    if allowed and slug == "sales":
        try:
            sales_actions, detail_actions = get_sales_actions(
                client, profile, permissions
            )
        except (APIError, httpx.HTTPError):
            app.logger.exception("Sales permissions could not be loaded")
            return render_template(
                "module_workspace.html",
                profile=profile,
                module=module,
                allowed=False,
                permission_error=True,
                sidebar_modules=module_cards(permissions),
            ), 503
        return render_template(
            "sales.html",
            profile=profile,
            module=module,
            is_admin=profile["role"] in {"admin", "superadmin"},
            sales_actions=sales_actions,
            detail_actions=detail_actions,
            sidebar_modules=module_cards(permissions),
        )
    if allowed and slug == "reports":
        try:
            report_rights = get_report_rights(client, profile, permissions)
        except (APIError, httpx.HTTPError):
            app.logger.exception("Report permissions could not be loaded")
            return render_template(
                "module_workspace.html",
                profile=profile,
                module=module,
                allowed=False,
                permission_error=True,
                sidebar_modules=module_cards(permissions),
            ), 503
        accessible_reports = [
            report for report in REPORTS
            if profile["role"] in {"admin", "superadmin"}
            or report["right_code"] in report_rights
        ]
        return render_template(
            "reports.html",
            profile=profile,
            module=module,
            reports=accessible_reports,
            sidebar_modules=module_cards(permissions),
        )
    record_slug = (
        path_parts[1] if len(path_parts) > 1 else "departments"
    ) if slug == "human-resources" else slug
    if allowed and record_slug in RECORD_MODULES:
        record_config = RECORD_MODULES[record_slug]
        return render_template(
            "record_list.html",
            profile=profile,
            module=module,
            record_config=record_config,
            is_admin=profile["role"] in {"admin", "superadmin"},
            sidebar_modules=module_cards(permissions),
        )
    return render_template(
        "module_workspace.html",
        profile=profile,
        module=module,
        allowed=allowed,
        permission_error=False,
        sidebar_modules=module_cards(permissions),
    ), 200 if allowed else 403


@app.get("/human-resources/employees/<employee_no>/job-history")
def employee_job_history(employee_no):
    client, profile, context, _actions, error = get_employee_job_history_access(
        employee_no, "view"
    )
    if error:
        if error[1] == 401:
            return redirect(url_for("login"))
        if error[1] == 403:
            return redirect(url_for("index"))
        return error
    try:
        permissions = get_permissions_for_user(client, profile)
        jobs = (
            client.table("job_active")
            .select("jobcode, jobdesc")
            .order("jobcode")
            .execute()
            .data or []
        )
        departments = (
            client.table("department_active")
            .select("deptcode, deptname")
            .order("deptcode")
            .execute()
            .data or []
        )
    except (APIError, httpx.HTTPError, RuntimeError, KeyError, TypeError):
        app.logger.exception("Job history form options could not be loaded")
        return jsonify(error="Job History, Job, or Department data needs database setup or could not be loaded."), 503
    is_admin = profile["role"] in {"admin", "superadmin"}
    actions = {
        action: is_admin or JOB_HISTORY_RIGHTS[action] in context["rights"]
        for action in ("create", "edit", "delete")
    }
    return render_template(
        "job_history.html",
        profile=profile,
        employee=context["employee"],
        jobs=jobs,
        departments=departments,
        is_admin=is_admin,
        actions=actions,
        sidebar_modules=module_cards(permissions),
    )


@app.get("/human-resources/employees/<employee_no>")
def employee_profile(employee_no):
    client, profile, _config, _actions, error = get_record_access(
        "employees", "view"
    )
    if error:
        if error[1] == 401:
            return redirect(url_for("login"))
        if error[1] == 403:
            return redirect(url_for("index"))
        return error

    is_admin = profile["role"] in {"admin", "superadmin"}
    employee_columns = (
        "empno, lastname, firstname, gender, birthdate, hiredate, sepdate, is_deleted, stamp"
        if is_admin
        else "empno, lastname, firstname, gender, birthdate, hiredate, sepdate"
    )
    try:
        employee = (
            client.table("employee" if is_admin else "employee_active")
            .select(employee_columns)
            .eq("empno", employee_no)
            .maybe_single()
            .execute()
            .data
        )
        if employee is None:
            abort(404)

        history_rights = get_job_history_rights(client, profile)
        history = []
        can_view_history = JOB_HISTORY_RIGHTS["view"] in history_rights
        if can_view_history and not employee.get("is_deleted"):
            history = (
                client.table("jobhistory_active")
                .select("jobcode, deptcode, effdate, salary")
                .eq("empno", employee_no)
                .order("effdate", desc=True)
                .execute()
                .data or []
            )
            jobs = (
                client.table("job_active")
                .select("jobcode, jobdesc")
                .execute()
                .data or []
            )
            departments = (
                client.table("department_active")
                .select("deptcode, deptname")
                .execute()
                .data or []
            )
    except (APIError, httpx.HTTPError, RuntimeError, KeyError, TypeError):
        app.logger.exception("Employee profile could not be loaded")
        return jsonify(error="Employee profile data needs database setup or could not be loaded."), 503

    today = datetime.now(MANILA_TIMEZONE).date()
    current_history = None
    for row in history:
        try:
            effective_date = date.fromisoformat(str(row.get("effdate"))[:10])
        except ValueError:
            continue
        if effective_date <= today:
            current_history = row
            break
    job_labels = {
        row["jobcode"]: row.get("jobdesc")
        for row in jobs
    } if can_view_history and not employee.get("is_deleted") else {}
    department_labels = {
        row["deptcode"]: row.get("deptname")
        for row in departments
    } if can_view_history and not employee.get("is_deleted") else {}
    timeline = []
    for row in history:
        try:
            effective_date = date.fromisoformat(str(row.get("effdate"))[:10])
        except ValueError:
            continue
        timeline.append({
            "effDate": row.get("effdate"),
            "jobCode": row.get("jobcode"),
            "jobTitle": job_labels.get(row.get("jobcode")),
            "deptCode": row.get("deptcode"),
            "departmentName": department_labels.get(row.get("deptcode")),
            "salary": row.get("salary"),
            "status": (
                "Upcoming" if effective_date > today
                else "Current" if row is current_history and employee_is_current(employee.get("sepdate"))
                else "Previous"
            ),
        })

    try:
        permissions = get_permissions_for_user(client, profile)
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Employee profile permissions could not be loaded")
        return jsonify(error="Employee profile permissions could not be checked."), 503
    return render_template(
        "employee_profile.html",
        profile=profile,
        employee=employee,
        timeline=timeline,
        can_view_history=can_view_history,
        is_current=employee_is_current(employee.get("sepdate")),
        is_admin=is_admin,
        sidebar_modules=module_cards(permissions),
    )


@app.get("/api/hr/employees/<employee_no>/job-history")
def api_list_employee_job_history(employee_no):
    client, profile, context, _actions, error = get_employee_job_history_access(
        employee_no, "view"
    )
    if error:
        return error
    requested_status = request.args.get("status", "active")
    if requested_status not in {"active", "inactive", "all"}:
        return jsonify(error="Choose Active, Inactive, or All."), 400
    is_admin = profile["role"] in {"admin", "superadmin"}
    status_filter = requested_status if is_admin else "active"
    columns = "empno, jobcode, deptcode, effdate, salary"
    admin_columns = f"{columns}, is_deleted, stamp"
    try:
        active_rows = (
            client.table("jobhistory_active")
            .select(admin_columns if is_admin else columns)
            .eq("empno", employee_no)
            .order("effdate", desc=True)
            .execute()
            .data or []
        )
        inactive_rows = []
        if is_admin:
            inactive_rows = (
                client.table("jobhistory")
                .select(admin_columns)
                .eq("empno", employee_no)
                .eq("is_deleted", True)
                .order("effdate", desc=True)
                .execute()
                .data or []
            )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Job History"})
    counts = {
        "active": len(active_rows),
        "inactive": len(inactive_rows),
        "all": len(active_rows) + len(inactive_rows),
    }
    rows = (
        active_rows if status_filter == "active"
        else inactive_rows if status_filter == "inactive"
        else active_rows + inactive_rows
    )
    search = request.args.get("search", "").strip().casefold()
    if search:
        rows = [
            row for row in rows
            if any(
                search in str(row.get(column) or "").casefold()
                for column in ("jobcode", "deptcode", "effdate", "salary")
            )
        ]
    return jsonify(
        employee={
            "empNo": context["employee"]["empno"],
            "name": " ".join(
                part for part in (
                    context["employee"].get("firstname"),
                    context["employee"].get("lastname"),
                ) if part
            ),
        },
        records=[job_history_response_record(row, is_admin) for row in rows],
        counts=counts if is_admin else None,
        is_admin=is_admin,
        actions={
            action: is_admin or JOB_HISTORY_RIGHTS[action] in context["rights"]
            for action in ("create", "edit", "delete")
        },
    )


@app.post("/api/hr/employees/<employee_no>/job-history")
def api_create_employee_job_history(employee_no):
    client, profile, _context, _actions, error = get_employee_job_history_access(
        employee_no, "create"
    )
    if error:
        return error
    values, validation_error = job_history_form_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    relation_error = validate_job_history_relations(client, values)
    if relation_error:
        return relation_error
    values["empno"] = employee_no
    try:
        response = client.table("jobhistory").insert(values).execute()
    except APIError as error:
        if error.code == "23503":
            return jsonify(error="Choose an active Job and, if provided, Department."), 400
        if error.code in {"23505", "P0001"}:
            return jsonify(error="An active job-history record already exists for that effective date."), 409
        return record_error_response(error, {"name": "Job History"})
    except (httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Job History"})
    if not response.data:
        return jsonify(error="Job History could not be created."), 502
    return jsonify(
        message="Job history added.",
        record=job_history_response_record(
            response.data[0], profile["role"] in {"admin", "superadmin"}
        ),
    ), 201


@app.patch("/api/hr/employees/<employee_no>/job-history/<effective_date>")
def api_edit_employee_job_history(employee_no, effective_date):
    client, profile, _context, _actions, error = get_employee_job_history_access(
        employee_no, "edit"
    )
    if error:
        return error
    if not is_iso_date(effective_date):
        return jsonify(error="Enter a valid effective date."), 400
    values, validation_error = job_history_form_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    relation_error = validate_job_history_relations(client, values)
    if relation_error:
        return relation_error
    try:
        current = (
            client.table("jobhistory")
            .select("is_deleted")
            .eq("empno", employee_no)
            .eq("effdate", effective_date)
            .eq("is_deleted", False)
            .maybe_single()
            .execute()
        )
        if current.data is None:
            return jsonify(error="Active job-history record not found."), 404
        response = (
            client.table("jobhistory")
            .update(values)
            .eq("empno", employee_no)
            .eq("effdate", effective_date)
            .eq("is_deleted", False)
            .execute()
        )
    except APIError as error:
        if error.code == "23503":
            return jsonify(error="Choose an active Job and, if provided, Department."), 400
        if error.code in {"23505", "P0001"}:
            return jsonify(error="An active job-history record already exists for that effective date."), 409
        return record_error_response(error, {"name": "Job History"})
    except (httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Job History"})
    if not response.data:
        return jsonify(error="Active job-history record not found."), 404
    return jsonify(
        message="Job history updated.",
        record=job_history_response_record(
            response.data[0], profile["role"] in {"admin", "superadmin"}
        ),
    )


@app.patch("/api/hr/employees/<employee_no>/job-history/<effective_date>/delete")
def api_delete_employee_job_history(employee_no, effective_date):
    client, _profile, _context, _actions, error = get_employee_job_history_access(
        employee_no, "delete"
    )
    if error:
        return error
    if not is_iso_date(effective_date):
        return jsonify(error="Enter a valid effective date."), 400
    try:
        response = (
            client.table("jobhistory")
            .update({"is_deleted": True})
            .eq("empno", employee_no)
            .eq("effdate", effective_date)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Job History"})
    if not response.data:
        return jsonify(error="Active job-history record not found."), 404
    return jsonify(message="Job history moved to Inactive.")


@app.get("/user-management")
def user_management():
    client, profile = get_management_profile()
    if client is None:
        return redirect(url_for("login"))
    if profile is None:
        return redirect(url_for("index"))
    try:
        sidebar_modules = module_cards(get_permissions_for_user(client, profile))
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Sidebar permissions could not be loaded")
        sidebar_modules = []
    return render_template(
        "user_management.html",
        profile=profile,
        is_superadmin=profile["role"] == "superadmin",
        sidebar_modules=sidebar_modules,
    )


@app.get("/audit-log")
def audit_log_viewer():
    client, profile = get_management_profile()
    if client is None:
        return redirect(url_for("login"))
    if profile is None or profile.get("role") != "superadmin":
        abort(403)
    try:
        sidebar_modules = module_cards(get_permissions_for_user(client, profile))
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Sidebar permissions could not be loaded")
        sidebar_modules = []
    return render_template(
        "audit_log.html",
        profile=profile,
        sidebar_modules=sidebar_modules,
    )


def parse_audit_log_filters(args):
    search = args.get("search", "").strip()
    if len(search) > 200:
        return None, "Search must be 200 characters or fewer."
    try:
        page = int(args.get("page", "1"))
    except (TypeError, ValueError):
        return None, "Choose a valid page."
    if page < 1 or page > 20001:
        return None, "Choose a valid page."
    page_size = 50
    return {
        "search": search,
        "page": page,
        "page_size": page_size,
        "offset": (page - 1) * page_size,
    }, None


@app.get("/api/audit-log")
def api_audit_log():
    try:
        client, profile = get_management_profile()
    except (APIError, httpx.HTTPError, RuntimeError):
        app.logger.exception("Audit log access could not be checked")
        return jsonify(error="Audit log access could not be checked. Try again shortly."), 503
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None or profile.get("role") != "superadmin":
        return jsonify(error="Superadmin access is required."), 403
    filters, validation_error = parse_audit_log_filters(request.args)
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        response = client.rpc(
            "hope_read_audit_log",
            {
                "p_search": filters["search"],
                "p_limit": filters["page_size"],
                "p_offset": filters["offset"],
            },
        ).execute()
    except APIError as error:
        if error.code == "42501":
            return jsonify(error="Superadmin access is required."), 403
        return record_error_response(error, {"name": "Audit log"})
    except (httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Audit log"})
    data = response.data
    if (
        not isinstance(data, Mapping)
        or not isinstance(data.get("rows"), list)
        or not isinstance(data.get("total"), int)
    ):
        app.logger.error("Audit log RPC returned an invalid response")
        return jsonify(error="Audit log could not be loaded."), 502
    return jsonify(
        rows=data["rows"],
        total=data["total"],
        page=filters["page"],
        pageSize=filters["page_size"],
    )


def get_record_access(module_slug, action):
    try:
        client = get_authenticated_client()
    except AuthRetryableError:
        app.logger.exception("Supabase session refresh is temporarily unavailable")
        return None, None, None, None, (
            jsonify(error="The sign-in service could not refresh your session. Try again shortly; you do not need to sign in again yet."),
            503,
        )
    except (APIError, httpx.HTTPError, RuntimeError):
        app.logger.exception("Record session could not be validated")
        return None, None, None, None, (
            jsonify(error="The sign-in service could not verify your session right now. Try again shortly."),
            503,
        )
    if client is None:
        return None, None, None, None, (jsonify(error="You must be logged in."), 401)
    try:
        profile = get_current_profile(client)
    except AuthRetryableError:
        app.logger.exception("Record session validation is temporarily unavailable")
        return None, None, None, None, (
            jsonify(error="Your session could not be verified right now. Try again shortly."),
            503,
        )
    except AuthError:
        session.clear()
        return None, None, None, None, (
            jsonify(error="Your session expired. Sign in again and retry."),
            401,
        )
    except APIError as error:
        app.logger.exception("Record profile could not be loaded")
        if error.code == "PGRST116":
            message = "No application profile was found for this signed-in account. Ask an administrator to check the profile record."
        else:
            message = (
                "Your account profile could not be loaded "
                f"(database error {error.code or 'unknown'}). Check the server log for details."
            )
        return None, None, None, None, (jsonify(error=message), 503)
    except (httpx.HTTPError, RuntimeError):
        app.logger.exception("Record profile could not be loaded")
        return None, None, None, None, (
            jsonify(error="The account profile service is temporarily unavailable. Try again shortly."),
            503,
        )
    if profile is None:
        return None, None, None, None, (
            jsonify(error="No application profile was found for this signed-in account. Ask an administrator to check the profile record."),
            403,
        )
    if not profile_is_active(profile):
        return None, None, None, None, (jsonify(error="This account is not active."), 403)
    config = RECORD_MODULES.get(module_slug)
    if config is None:
        return None, None, None, None, (jsonify(error="Unknown module."), 404)
    if action not in config.get("allowed_actions", RIGHTS_ACTIONS):
        return None, None, None, None, (
            jsonify(error=f"{action.title()} is not available for {config['name'].lower()} records."),
            403,
        )
    try:
        permissions = get_permissions_for_user(client, profile)
        actions = get_record_actions(client, profile, config, permissions)
    except (APIError, httpx.HTTPError, RuntimeError, KeyError, TypeError):
        app.logger.exception("Record permissions could not be loaded")
        return None, None, None, None, (
            jsonify(error="Module access needs database setup or could not be checked."),
            503,
        )
    if not actions["view"]:
        return None, None, None, None, (
            jsonify(error="View access is required for this module."),
            403,
        )
    if not actions[action]:
        return None, None, None, None, (
            jsonify(error="You do not have permission for this action."),
            403,
        )
    return client, profile, config, actions, None


def get_record_actions(client, profile, config, permissions):
    if profile["role"] in {"admin", "superadmin"}:
        return {action: True for action in RIGHTS_ACTIONS}

    rights_module = config.get("rights_module")
    rights_resource = config.get("rights_resource")
    if not rights_module or not rights_resource:
        return {
            action: has_permission(permissions, config["permission"], action)
            for action in RIGHTS_ACTIONS
        }

    assignments = user_right_assignments(client, profile["id"])
    if not assignments:
        return {
            action: has_permission(permissions, config["permission"], action)
            for action in RIGHTS_ACTIONS
        }

    right_codes = {row["right_code"] for row in assignments}
    granted = {
        (row["resource_code"], row["action"])
        for row in right_catalog_rows(client)
        if row["module_code"] == rights_module and row["right_code"] in right_codes
    }
    return {
        action: (
            config.get("rights_view_resource", rights_resource)
            if action == "view"
            else rights_resource,
            "add" if action == "create" else action,
        ) in granted
        for action in RIGHTS_ACTIONS
    }


def record_error_response(error, config):
    app.logger.exception("Record request could not be completed")
    if isinstance(error, APIError):
        error_code = getattr(error, "code", None)
        if error_code == "42501":
            message = (
                f"{config['name']} access was denied by a database policy or missing permission. "
                "Check this account's rights and the table's Row Level Security policies."
            )
            status = 403
        elif error_code in {"42P01", "PGRST205"}:
            message = (
                f"{config['name']} database setup is missing a required table or view. "
                "Apply the required migrations."
            )
            status = 503
        elif error_code in {"42703", "PGRST200", "PGRST204"}:
            message = (
                f"{config['name']} database returned schema error {error_code}. "
                "Check the server log for the missing column or relationship and verify the corresponding migration."
            )
            status = 503
        elif error_code == "23505":
            message = f"A {config['singular'].lower()} with that code already exists."
            status = 409
        elif error_code in {"23502", "23503", "23514"}:
            message = (
                f"{config['singular']} details do not satisfy the database requirements. "
                "Check required fields and linked records."
            )
            status = 400
        else:
            message = (
                f"{config['name']} data could not be saved or loaded. "
                "Check database migrations, access policies, and the server log."
            )
            status = 503
        return jsonify(error=message), status
    if isinstance(error, RuntimeError):
        return jsonify(
            error=f"{config['name']} database connection is not configured correctly."
        ), 503
    return jsonify(error=f"{config['name']} request could not be completed. Please try again."), 502


def record_form_values(config, payload, editing=False):
    if not isinstance(payload, Mapping):
        return None, f"Submit {config['name'].lower()} details."
    valid_names = {field["name"] for field in config["fields"]}
    if editing:
        valid_names.remove(config["key_field"])
    if set(payload) != valid_names:
        return None, f"{config['singular']} details are incomplete or contain unsupported fields."
    values = {}
    for field in config["fields"]:
        name = field["name"]
        if editing and name == config["key_field"]:
            continue
        value = payload.get(name)
        if not isinstance(value, str):
            return None, f"{field['label']} is required."
        value = value.strip()
        if field["required"] and not value:
            return None, f"{field['label']} is required."
        if len(value) > field["maxlength"]:
            return None, f"{field['label']} must be {field['maxlength']} characters or fewer."
        options = field.get("options", ())
        option_values = {
            option["value"] if isinstance(option, Mapping) else option
            for option in options
        }
        if options and value and value not in option_values:
            return None, f"Choose valid {field['label'].lower()}."
        if value and field.get("type") == "date":
            try:
                parsed_date = date.fromisoformat(value)
            except ValueError:
                return None, f"Enter a valid {field['label'].lower()}."
            if parsed_date.isoformat() != value:
                return None, f"Enter a valid {field['label'].lower()}."
        values[field["column"]] = value or None
    return values, None


def record_response_record(row, config, is_admin):
    record = {
        field["name"]: row.get(field["column"])
        for field in config["fields"]
    }
    if is_admin:
        record.update(
            isDeleted=row.get("is_deleted") is True,
            stamp=display_stamp(row.get("stamp")),
        )
    return record


PRICE_HISTORY_RIGHTS = {
    "create": "products.priceHistory.add",
    "edit": "products.priceHistory.edit",
    "delete": "products.priceHistory.delete",
}
JOB_HISTORY_RIGHTS = {
    "view": "hr.jobHistory.view",
    "create": "hr.jobHistory.add",
    "edit": "hr.jobHistory.edit",
    "delete": "hr.jobHistory.delete",
}


def get_job_history_rights(client, profile):
    if profile["role"] in {"admin", "superadmin"}:
        return set(JOB_HISTORY_RIGHTS.values())
    assignments = (
        client.table("user_permission")
        .select("right_code")
        .eq("user_id", profile["id"])
        .eq("is_deleted", False)
        .in_("right_code", list(JOB_HISTORY_RIGHTS.values()))
        .execute()
    )
    return {row["right_code"] for row in assignments.data or []}


def get_employee_job_history_access(employee_no, action):
    client = get_authenticated_client()
    if client is None:
        return None, None, None, None, (jsonify(error="You must be logged in."), 401)
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        return None, None, None, None, (jsonify(error="This account is not active."), 403)
    if action not in JOB_HISTORY_RIGHTS:
        return None, None, None, None, (jsonify(error="Unknown job history action."), 400)
    try:
        employee = (
            client.table("employee")
            .select("empno, lastname, firstname, is_deleted")
            .eq("empno", employee_no)
            .maybe_single()
            .execute()
            .data
        )
        if employee is None:
            return None, None, None, None, (jsonify(error="Employee not found."), 404)
        rights = get_job_history_rights(client, profile)
    except (APIError, httpx.HTTPError, RuntimeError, KeyError, TypeError) as error:
        app.logger.exception("Job history access could not be checked")
        return None, None, None, None, (
            jsonify(error="Job History rights or employee data need database setup or could not be checked."),
            503,
        )
    if JOB_HISTORY_RIGHTS["view"] not in rights:
        return None, None, None, None, (
            jsonify(error="Job History view permission is required."),
            403,
        )
    if action != "view" and JOB_HISTORY_RIGHTS[action] not in rights:
        return None, None, None, None, (
            jsonify(error=f"Job History {action} permission is required."),
            403,
        )
    if action != "view" and employee.get("is_deleted"):
        return None, None, None, None, (
            jsonify(error="Restore this employee before changing job history."),
            409,
        )
    return client, profile, {"employee": employee, "rights": rights}, None, None


def job_history_form_values(payload):
    fields = {"effDate", "jobCode", "deptCode", "salary"}
    if not isinstance(payload, Mapping) or set(payload) != fields:
        return None, "Enter an effective date, job, department, and salary."
    effective_date = payload.get("effDate")
    if not isinstance(effective_date, str):
        return None, "Enter a valid effective date."
    try:
        parsed_date = date.fromisoformat(effective_date)
    except ValueError:
        return None, "Enter a valid effective date."
    if parsed_date.isoformat() != effective_date:
        return None, "Enter a valid effective date."
    job_code = payload.get("jobCode")
    department_code = payload.get("deptCode")
    if not isinstance(job_code, str) or not job_code.strip() or len(job_code.strip()) > 4:
        return None, "Choose a valid job."
    if not isinstance(department_code, str) or len(department_code.strip()) > 4:
        return None, "Choose a valid department."
    raw_salary = payload.get("salary")
    if not isinstance(raw_salary, str):
        return None, "Enter a valid salary."
    try:
        salary = Decimal(raw_salary)
    except InvalidOperation:
        return None, "Enter a valid salary."
    if (
        not salary.is_finite()
        or salary < 0
        or salary.as_tuple().exponent < -2
        or salary > Decimal("99999999.99")
    ):
        return None, "Salary must be zero or more and have at most 2 decimal places."
    return {
        "effdate": parsed_date.isoformat(),
        "jobcode": job_code.strip(),
        "deptcode": department_code.strip() or None,
        "salary": format(salary.quantize(Decimal("0.01")), "f"),
    }, None


def validate_job_history_relations(client, values):
    try:
        job = (
            client.table("job_active")
            .select("jobcode")
            .eq("jobcode", values["jobcode"])
            .maybe_single()
            .execute()
        )
        if job.data is None:
            return jsonify(error="Choose an active Job."), 400
        if values["deptcode"]:
            department = (
                client.table("department_active")
                .select("deptcode")
                .eq("deptcode", values["deptcode"])
                .maybe_single()
                .execute()
            )
            if department.data is None:
                return jsonify(error="Choose an active Department."), 400
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        app.logger.exception("Job history Job/Department choices could not be verified")
        return jsonify(error="Job and Department choices could not be verified."), 503
    return None


def job_history_response_record(row, is_admin):
    record = {
        "empNo": row.get("empno"),
        "jobCode": row.get("jobcode"),
        "effDate": row.get("effdate"),
        "salary": row.get("salary"),
        "deptCode": row.get("deptcode"),
    }
    if is_admin:
        record.update(
            isDeleted=row.get("is_deleted") is True,
            stamp=display_stamp(row.get("stamp")),
        )
    return record


def get_price_history_access(product_code, action):
    client = get_authenticated_client()
    if client is None:
        return None, None, None, (
            jsonify(error="You must be logged in."),
            401,
        )
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        return None, None, None, (
            jsonify(error="This account is not active."),
            403,
        )

    is_admin = profile["role"] in {"admin", "superadmin"}
    rights = set()
    try:
        permissions = get_permissions_for_user(client, profile)
        if not is_admin and not permissions["Product"]["view"]:
            return None, None, None, (
                jsonify(error="Product view access is required."),
                403,
            )
        if not is_admin:
            response = (
                client.table("user_permission")
                .select("right_code")
                .eq("user_id", profile["id"])
                .eq("is_deleted", False)
                .in_("right_code", list(PRICE_HISTORY_RIGHTS.values()))
                .execute()
            )
            rights = {row["right_code"] for row in response.data or []}
    except (APIError, httpx.HTTPError):
        app.logger.exception("Price history permissions could not be loaded")
        return None, None, None, (
            jsonify(error="Price History rights need database setup or could not be checked."),
            503,
        )

    if not is_admin and action in PRICE_HISTORY_RIGHTS:
        if PRICE_HISTORY_RIGHTS[action] not in rights:
            return None, None, None, (
                jsonify(error=f"Price History {action} permission is required."),
                403,
            )

    try:
        product = (
            client.table("product")
            .select("prodcode, description, unit, is_deleted")
            .eq("prodcode", product_code)
            .maybe_single()
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return None, None, None, record_error_response(
            error, {"name": "Price History"}
        )
    if product.data is None:
        return None, None, None, (
            jsonify(error="Product not found."),
            404,
        )
    if action in {"create", "edit", "delete"} and product.data.get("is_deleted"):
        return None, None, None, (
            jsonify(error="Restore this product before changing its price history."),
            409,
        )
    return client, profile, {"product": product.data, "rights": rights}, None


def price_history_form_values(payload):
    if not isinstance(payload, Mapping) or set(payload) != {"effDate", "unitPrice"}:
        return None, "Enter an effective date and unit price."
    effective_date = payload.get("effDate")
    if not isinstance(effective_date, str):
        return None, "Enter a valid effective date."
    try:
        parsed_date = date.fromisoformat(effective_date)
    except ValueError:
        return None, "Enter a valid effective date."
    if parsed_date.isoformat() != effective_date:
        return None, "Enter a valid effective date."

    raw_price = payload.get("unitPrice")
    if not isinstance(raw_price, str):
        return None, "Enter a valid unit price."
    try:
        unit_price = Decimal(raw_price)
    except InvalidOperation:
        return None, "Enter a valid unit price."
    if (
        not unit_price.is_finite()
        or unit_price <= 0
        or unit_price.as_tuple().exponent < -2
        or unit_price > Decimal("99999999.99")
    ):
        return None, "Unit price must be greater than zero and have at most 2 decimal places."
    return {
        "effdate": parsed_date.isoformat(),
        "unitprice": format(unit_price.quantize(Decimal("0.01")), "f"),
    }, None


def is_iso_date(value):
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def price_history_response_record(row, is_admin):
    record = {
        "prodCode": row.get("prodcode"),
        "effDate": row.get("effdate"),
        "unitPrice": row.get("unitprice"),
    }
    if is_admin:
        record.update(
            isDeleted=row.get("is_deleted") is True,
            stamp=display_stamp(row.get("stamp")),
        )
    return record


@app.get("/products/<product_code>/price-history")
def product_price_history(product_code):
    client, profile, context, error = get_price_history_access(product_code, "view")
    if error:
        if error[1] == 401:
            return redirect(url_for("login"))
        if error[1] == 403:
            return redirect(url_for("index"))
        return error

    permissions = get_permissions_for_user(client, profile)
    is_admin = profile["role"] in {"admin", "superadmin"}
    actions = {
        action: is_admin or PRICE_HISTORY_RIGHTS[action] in context["rights"]
        for action in PRICE_HISTORY_RIGHTS
    }
    return render_template(
        "price_history.html",
        profile=profile,
        product=context["product"],
        is_admin=is_admin,
        actions=actions,
        sidebar_modules=module_cards(permissions),
    )


@app.get("/api/products/<product_code>/price-history")
def api_list_price_history(product_code):
    client, profile, context, error = get_price_history_access(product_code, "view")
    if error:
        return error
    requested_status = request.args.get("status", "active")
    if requested_status not in {"active", "inactive", "all"}:
        return jsonify(error="Choose Active, Inactive, or All."), 400
    is_admin = profile["role"] in {"admin", "superadmin"}
    status_filter = requested_status if is_admin else "active"
    columns = "prodcode, effdate, unitprice"
    admin_columns = f"{columns}, is_deleted, stamp"
    try:
        active = (
            client.table("pricehist_active")
            .select(admin_columns if is_admin else columns)
            .eq("prodcode", product_code)
            .order("effdate", desc=True)
            .execute()
        )
        active_rows = active.data or []
        inactive_rows = []
        if is_admin:
            inactive = (
                client.table("pricehist")
                .select(admin_columns)
                .eq("prodcode", product_code)
                .eq("is_deleted", True)
                .order("effdate", desc=True)
                .execute()
            )
            inactive_rows = inactive.data or []
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Price History"})

    search = request.args.get("search", "").strip().casefold()
    rows = active_rows + inactive_rows if status_filter == "all" else (
        inactive_rows if status_filter == "inactive" else active_rows
    )
    if search:
        rows = [
            row for row in rows
            if search in str(row.get("effdate") or "").casefold()
            or search in str(row.get("unitprice") or "").casefold()
        ]
    counts = {
        "active": len(active_rows),
        "inactive": len(inactive_rows),
        "all": len(active_rows) + len(inactive_rows),
    }
    actions = {
        action: is_admin or PRICE_HISTORY_RIGHTS[action] in context["rights"]
        for action in PRICE_HISTORY_RIGHTS
    }
    return jsonify(
        product=context["product"],
        records=[price_history_response_record(row, is_admin) for row in rows],
        counts=counts if is_admin else None,
        is_admin=is_admin,
        actions=actions,
    )


@app.post("/api/products/<product_code>/price-history")
def api_create_price_history(product_code):
    client, profile, _context, error = get_price_history_access(product_code, "create")
    if error:
        return error
    values, validation_error = price_history_form_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    values["prodcode"] = product_code
    try:
        response = client.table("pricehist").insert(values).execute()
    except APIError as error:
        if error.code == "23505":
            return jsonify(error="A price already exists for that effective date."), 409
        return record_error_response(error, {"name": "Price History"})
    except (httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Price History"})
    return jsonify(
        message="Price added.",
        record=price_history_response_record(
            response.data[0], profile["role"] in {"admin", "superadmin"}
        )
        if response.data else None,
    ), 201


@app.patch("/api/products/<product_code>/price-history/<effective_date>")
def api_edit_price_history(product_code, effective_date):
    client, profile, _context, error = get_price_history_access(product_code, "edit")
    if error:
        return error
    if not is_iso_date(effective_date):
        return jsonify(error="Enter a valid effective date."), 400
    values, validation_error = price_history_form_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        current = (
            client.table("pricehist")
            .select("is_deleted")
            .eq("prodcode", product_code)
            .eq("effdate", effective_date)
            .maybe_single()
            .execute()
        )
        if current.data is None:
            return jsonify(error="Price history entry not found."), 404
        if current.data.get("is_deleted"):
            return jsonify(error="Restore this price history entry before editing."), 409
        response = (
            client.table("pricehist")
            .update(values)
            .eq("prodcode", product_code)
            .eq("effdate", effective_date)
            .eq("is_deleted", False)
            .execute()
        )
    except APIError as error:
        if error.code == "23505":
            return jsonify(error="A price already exists for that effective date."), 409
        return record_error_response(error, {"name": "Price History"})
    except (httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Price History"})
    return jsonify(
        message="Price updated.",
        record=price_history_response_record(
            response.data[0], profile["role"] in {"admin", "superadmin"}
        )
        if response.data else None,
    )


@app.patch("/api/products/<product_code>/price-history/<effective_date>/delete")
def api_delete_price_history(product_code, effective_date):
    client, _profile, _context, error = get_price_history_access(product_code, "delete")
    if error:
        return error
    if not is_iso_date(effective_date):
        return jsonify(error="Enter a valid effective date."), 400
    try:
        response = (
            client.table("pricehist")
            .update({"is_deleted": True})
            .eq("prodcode", product_code)
            .eq("effdate", effective_date)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Price History"})
    if not response.data:
        return jsonify(error="Price history entry not found or already inactive."), 404
    return jsonify(message="Price history entry moved to Inactive.")


@app.patch("/api/products/<product_code>/price-history/<effective_date>/restore")
def api_restore_price_history(product_code, effective_date):
    client, profile, _context, error = get_price_history_access(product_code, "delete")
    if error:
        return error
    if not is_iso_date(effective_date):
        return jsonify(error="Enter a valid effective date."), 400
    if profile["role"] not in {"admin", "superadmin"}:
        return jsonify(error="Only administrators can restore inactive price history."), 403
    try:
        response = (
            client.table("pricehist")
            .update({"is_deleted": False})
            .eq("prodcode", product_code)
            .eq("effdate", effective_date)
            .eq("is_deleted", True)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, {"name": "Price History"})
    if not response.data:
        return jsonify(error="Inactive price history entry not found."), 404
    return jsonify(message="Price history entry restored.")


@app.get("/api/records/<module_slug>")
def api_list_records(module_slug):
    client, profile, config, actions, error = get_record_access(module_slug, "view")
    if error:
        return error

    requested_status = request.args.get("status", "active")
    if requested_status not in {"active", "inactive", "all"}:
        return jsonify(error="Choose Active, Inactive, or All."), 400
    employee_gender = request.args.get("gender", "all")
    employee_status = request.args.get("employment", "all")
    if module_slug == "employees":
        if employee_gender not in {"all", "F", "M"}:
            return jsonify(error="Choose a valid gender filter."), 400
        if employee_status not in {"all", "current", "separated"}:
            return jsonify(error="Choose a valid employment filter."), 400

    is_admin = profile["role"] in {"admin", "superadmin"}
    status_filter = requested_status if is_admin else "active"
    business_columns = [field["column"] for field in config["fields"]]
    admin_columns = business_columns + ["is_deleted", "stamp"]

    def load_current_prices():
        # Errors are returned, not raised, so they keep their own messages
        # below instead of failing the whole list.
        try:
            return client.table("v_product_current_price").select(
                "prodcode, unitprice"
            ).execute()
        except (APIError, httpx.HTTPError, RuntimeError) as error:
            return error

    try:
        active_rows, inactive_rows, prices = run_parallel(
            query_rows(
                client.table(config["active_view"]).select(
                    ", ".join(admin_columns if is_admin else business_columns)
                )
            ),
            query_rows(
                client.table(config["table"])
                .select(", ".join(admin_columns))
                .eq("is_deleted", True)
            ) if is_admin else list,
            load_current_prices if module_slug == "products" else (lambda: None),
        )
        counts = {"active": len(active_rows), "inactive": len(inactive_rows)}
        counts["all"] = counts["active"] + counts["inactive"]
        rows = (
            active_rows if status_filter == "active"
            else inactive_rows if status_filter == "inactive"
            else active_rows + inactive_rows
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, config)

    search = request.args.get("search", "").strip().casefold()
    if search:
        rows = [
            row for row in rows
            if any(search in str(row.get(column) or "").casefold() for column in business_columns)
        ]
    if module_slug == "employees":
        if employee_gender != "all":
            rows = [row for row in rows if row.get("gender") == employee_gender]
        if employee_status != "all":
            is_current = employee_status == "current"
            rows = [
                row for row in rows
                if employee_is_current(row.get("sepdate")) is is_current
            ]
    records = [
        record_response_record(row, config, is_admin)
        for row in rows
    ]
    if module_slug == "products":
        try:
            if isinstance(prices, Exception):
                raise prices
            price_map = {
                row["prodcode"]: row["unitprice"]
                for row in (prices.data or [])
            }
        except (APIError, httpx.HTTPError, RuntimeError) as error:
            return record_error_response(error, config)
        except (KeyError, TypeError):
            app.logger.exception("Current product prices returned an invalid response")
            return jsonify(
                error="Product prices could not be loaded because the database returned an invalid response."
            ), 502
        for record in records:
            record["currentPrice"] = price_map.get(record.get("prodCode"))
    response_actions = {
        action: (
            actions[action]
            and action in config.get("allowed_actions", RIGHTS_ACTIONS)
        )
        for action in ("create", "edit", "delete")
    }
    if module_slug == "employees":
        try:
            history_rights = get_job_history_rights(client, profile)
        except (APIError, httpx.HTTPError, RuntimeError, KeyError, TypeError):
            app.logger.exception("Employee Job History rights could not be loaded")
            return jsonify(error="Job History permissions need database setup or could not be checked."), 503
        response_actions["jobHistoryView"] = (
            JOB_HISTORY_RIGHTS["view"] in history_rights
        )
        response_actions["profileView"] = True
    return jsonify(
        records=records,
        counts=counts if is_admin else None,
        is_admin=is_admin,
        actions=response_actions,
    )


@app.post("/api/records/<module_slug>")
def api_create_record(module_slug):
    client, profile, config, _actions, error = get_record_access(module_slug, "create")
    if error:
        return error
    values, validation_error = record_form_values(config, get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        response = client.table(config["table"]).insert(values).execute()
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, config)
    return jsonify(
        message=f"{config['singular']} added.",
        record=record_response_record(
            response.data[0],
            config,
            profile["role"] in {"admin", "superadmin"},
        ) if response.data else None,
    ), 201


@app.patch("/api/records/<module_slug>/<record_id>")
def api_edit_record(module_slug, record_id):
    client, profile, config, _actions, error = get_record_access(module_slug, "edit")
    if error:
        return error
    values, validation_error = record_form_values(config, get_user_payload(), editing=True)
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        current = (
            client.table(config["table"])
            .select("is_deleted")
            .eq(config["key"], record_id)
            .maybe_single()
            .execute()
        )
        if current.data is None:
            return jsonify(error=f"{config['singular']} not found."), 404
        if current.data.get("is_deleted"):
            return jsonify(error=f"Restore this {config['singular'].lower()} before editing."), 409
        response = (
            client.table(config["table"])
            .update(values)
            .eq(config["key"], record_id)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, config)
    return jsonify(
        message=f"{config['singular']} updated.",
        record=record_response_record(
            response.data[0],
            config,
            profile["role"] in {"admin", "superadmin"},
        ) if response.data else None,
    )


@app.patch("/api/records/<module_slug>/<record_id>/delete")
def api_delete_record(module_slug, record_id):
    client, profile, config, _actions, error = get_record_access(module_slug, "delete")
    if error:
        return error
    try:
        if module_slug == "customers":
            sales_check = client.rpc(
                "hope_customer_has_active_sales",
                {"p_custno": record_id},
            ).execute()
            if sales_check.data is True:
                return jsonify(
                    error="This customer cannot be deleted while active sales are linked."
                ), 409
        if module_slug == "products":
            active_prices = (
                client.table("pricehist_active")
                .select("prodcode")
                .eq("prodcode", record_id)
                .execute()
            )
            if active_prices.data:
                return jsonify(
                    error="This product cannot be deleted while active prices are linked."
                ), 409
            active_sales = (
                client.table("salesdetail_active")
                .select("prodcode")
                .eq("prodcode", record_id)
                .execute()
            )
            if active_sales.data:
                return jsonify(
                    error="This product cannot be deleted while active sale lines are linked."
                ), 409
        response = (
            client.table(config["table"])
            .update({"is_deleted": True})
            .eq(config["key"], record_id)
            .eq("is_deleted", False)
            .execute()
        )
    except APIError as error:
        if module_slug == "employees" and error.code in {"P0001", "23514"}:
            if "linked user profile" in str(error).lower():
                return jsonify(
                    error="This employee cannot be deleted while a user profile is linked. Unlink the profile first."
                ), 409
            if "cannot delete employee" in str(error).lower():
                return jsonify(
                    error="This employee cannot be deleted while active Job History or Sales records are linked."
                ), 409
        if (
            module_slug == "customers"
            and error.code in {"P0001", "23514"}
            and "Cannot delete customer" in str(error)
        ):
            return jsonify(
                error="This customer cannot be deleted while active sales are linked."
            ), 409
        if (
            module_slug == "departments"
            and error.code == "P0001"
            and "Cannot delete department row:" in str(error)
        ):
            return jsonify(
                error="This department cannot be deleted while active job history is linked."
            ), 409
        if (
            module_slug == "jobs"
            and error.code == "P0001"
            and "Cannot delete job row:" in str(error)
        ):
            return jsonify(
                error="This job cannot be deleted while active job history is linked."
            ), 409
        return record_error_response(error, config)
    except (httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, config)
    if not response.data:
        return jsonify(error=f"{config['singular']} not found or already inactive."), 404
    return jsonify(message=f"{config['singular']} moved to Inactive.")


@app.patch("/api/records/<module_slug>/<record_id>/restore")
def api_restore_record(module_slug, record_id):
    client, profile, config, _actions, error = get_record_access(module_slug, "delete")
    if error:
        return error
    if profile["role"] not in {"admin", "superadmin"}:
        return jsonify(error="Only administrators can restore inactive records."), 403
    try:
        response = (
            client.table(config["table"])
            .update({"is_deleted": False})
            .eq(config["key"], record_id)
            .eq("is_deleted", True)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return record_error_response(error, config)
    if not response.data:
        return jsonify(error=f"Inactive {config['singular'].lower()} not found."), 404
    return jsonify(message=f"{config['singular']} restored.")


@app.get("/api/users")
def api_users():
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403

    requested_status = request.args.get("status", "active")
    if requested_status not in {"active", "inactive", "all"}:
        return jsonify(error="Choose Active, Inactive, or All."), 400
    columns = "id, email, full_name, status, role, blocked, is_deleted, stamp, created_at"
    try:
        admin_client = get_admin_client()
        active_query = admin_client.table("profiles_active").select(columns)
        inactive_query = (
            admin_client.table("profiles")
            .select(columns)
            .eq("is_deleted", True)
        )
        if profile["role"] == "admin":
            active_query = active_query.in_("role", ["admin", "user"])
            inactive_query = inactive_query.in_("role", ["admin", "user"])
        active_rows = active_query.order("created_at", desc=True).execute().data or []
        inactive_rows = inactive_query.order("created_at", desc=True).execute().data or []
    except (RuntimeError, APIError, httpx.HTTPError):
        app.logger.exception("User list could not be loaded")
        return jsonify(error="Users could not be loaded. Please try again."), 502

    counts = {
        "active": len(active_rows),
        "inactive": len(inactive_rows),
        "all": len(active_rows) + len(inactive_rows),
    }
    if requested_status == "active":
        rows = active_rows
    elif requested_status == "inactive":
        rows = inactive_rows
    else:
        rows = active_rows + inactive_rows

    search = request.args.get("search", "").strip().casefold()
    if search:
        rows = [
            row for row in rows
            if search in str(row.get("full_name") or "").casefold()
            or search in str(row.get("email") or "").casefold()
            or search in str(row.get("role") or "").casefold()
        ]

    active_superadmins = [
        row for row in active_rows
        if row.get("role") == "superadmin"
        and not row.get("blocked")
        and row.get("status") == "approved"
    ]
    undeleted_superadmins = [
        row for row in active_rows
        if row.get("role") == "superadmin"
    ]
    users = []
    for row in rows:
        user = dict(row)
        user["status"] = (
            "blocked"
            if user.get("blocked") or user.get("status") == "blocked"
            else user.get("status")
        )
        user["isLastSuperadmin"] = (
            user.get("role") == "superadmin"
            and not user.get("is_deleted")
            and user.get("status") == "approved"
            and len(active_superadmins) == 1
        )
        user["isOnlySuperadmin"] = (
            user.get("role") == "superadmin"
            and not user.get("is_deleted")
            and len(undeleted_superadmins) == 1
        )
        user["isDeleted"] = user.get("is_deleted") is True
        user["stamp"] = display_stamp(user.get("stamp"))
        users.append(user)
    return jsonify(users=users, counts=counts, is_admin=True)


def get_managed_user(admin_client, profile, user_id, include_deleted=False):
    query = (
        admin_client.table("profiles")
        .select("id, email, full_name, status, role, blocked, is_deleted, stamp")
        .eq("id", user_id)
    )
    if profile["role"] == "admin":
        query = query.eq("role", "user")
    if not include_deleted:
        query = query.eq("is_deleted", False)
    return query.maybe_single().execute().data


@app.post("/api/users")
def api_add_user():
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403

    payload = get_user_payload()
    full_name = payload.get("full_name") if payload else None
    email = payload.get("email") if payload else None
    password = payload.get("password") if payload else None
    if not all(isinstance(value, str) for value in (full_name, email, password)):
        return jsonify(error="Name, email, and password are required."), 400

    full_name = full_name.strip()
    email = email.strip().lower()
    if not full_name or len(full_name) > 120:
        return jsonify(error="Enter a name between 1 and 120 characters."), 400
    if not email or "@" not in email or any(character.isspace() for character in email):
        return jsonify(error="Enter a valid email address."), 400
    if len(password) < 8:
        return jsonify(error="Password must be at least 8 characters."), 400

    try:
        admin_client = get_admin_client()
        response = admin_client.auth.admin.create_user(
            {
                "email": email,
                "password": password,
                "email_confirm": True,
                "user_metadata": {
                    "full_name": full_name,
                    "must_set_password": True,
                },
            }
        )
        if response.user is None:
            return jsonify(error="User could not be created."), 502
        profile_response = admin_client.table("profiles").update(
            {
                "full_name": full_name,
                "role": "user",
                "status": "approved",
                "blocked": False,
                "is_deleted": False,
                "stamp": make_stamp("CREATED", profile),
            }
        ).eq("id", response.user.id).execute()
        if not profile_response.data:
            admin_client.auth.admin.delete_user(response.user.id)
            return jsonify(error="User profile could not be created."), 502
        write_profile_audit_log(
            admin_client,
            profile["id"],
            response.user.id,
            "profile.CREATED",
            {},
            {
                "email": email,
                "full_name": full_name,
                "role": "user",
                "status": "approved",
            },
        )
    except AuthError:
        app.logger.exception("Administrator user creation failed")
        return jsonify(error="User could not be created. Check the email and try again."), 400
    except APIError:
        app.logger.exception("Administrator user profile or audit entry could not be saved")
        return jsonify(error="User setup or audit logging failed. Contact an administrator."), 502
    except httpx.HTTPError:
        app.logger.exception("Administrator user creation request failed")
        return jsonify(error="User could not be created. Please try again."), 502
    except RuntimeError:
        app.logger.exception("Administrator user creation is not configured")
        return jsonify(error="User management is not configured on the server."), 503

    return jsonify(message="User added successfully."), 201


@app.patch("/api/users/<user_id>")
def api_edit_user(user_id):
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403

    payload = get_user_payload()
    full_name = payload.get("full_name") if payload else None
    if not isinstance(full_name, str):
        return jsonify(error="Name is required."), 400
    full_name = full_name.strip()
    if not full_name or len(full_name) > 120:
        return jsonify(error="Enter a name between 1 and 120 characters."), 400

    try:
        admin_client = get_admin_client()
        target = get_managed_user(admin_client, profile, user_id)
        if target is None:
            return jsonify(error="User not found."), 404
        update_query = admin_client.table("profiles").update(
            {"full_name": full_name, "stamp": make_stamp("EDITED", profile)}
        ).eq("id", user_id).eq("is_deleted", False)
        if profile["role"] == "admin":
            update_query = update_query.eq("role", "user")
        if not update_query.execute().data:
            return jsonify(error="User not found."), 404
        write_profile_audit_log(
            admin_client,
            profile["id"],
            user_id,
            "profile.EDITED",
            {"full_name": target.get("full_name")},
            {"full_name": full_name},
        )
    except (RuntimeError, APIError, httpx.HTTPError):
        app.logger.exception("Administrator user edit failed")
        return jsonify(error="User could not be updated. Please try again."), 502

    return jsonify(message="User updated successfully.")


@app.patch("/api/users/<user_id>/status")
def api_update_user_status(user_id):
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403

    payload = get_user_payload()
    requested_status = payload.get("status") if payload else None
    if requested_status not in {"approved", "blocked"}:
        return jsonify(error="Status must be approved or blocked."), 400

    try:
        admin_client = get_admin_client()
        target = get_managed_user(admin_client, profile, user_id)
        if target is None:
            return jsonify(error="User not found."), 404
        if (
            profile["role"] != "superadmin"
            and target["status"] == "pending"
            and requested_status == "approved"
        ):
            return jsonify(error="Only a superadmin can approve pending users."), 403

        updates = {"stamp": make_stamp("EDITED", profile)}
        if requested_status == "blocked":
            updates["blocked"] = True
            event_type = "profile.BLOCKED"
        else:
            updates["blocked"] = False
            if target["status"] in {"pending", "blocked", "rejected"}:
                updates["status"] = "approved"
            event_type = (
                "profile.APPROVED"
                if target["status"] == "pending"
                else "profile.UNBLOCKED"
            )
        update_query = (
            admin_client.table("profiles")
            .update(updates)
            .eq("id", user_id)
            .eq("is_deleted", False)
        )
        if profile["role"] == "admin":
            update_query = update_query.eq("role", "user")
        if not update_query.execute().data:
            return jsonify(error="User not found."), 404
        old_values = {"status": target["status"], "blocked": target["blocked"]}
        new_values = {
            "status": updates.get("status", target["status"]),
            "blocked": updates["blocked"],
        }
        write_profile_audit_log(
            admin_client,
            profile["id"],
            user_id,
            event_type,
            old_values,
            new_values,
        )
    except APIError as error:
        if error.code == "23514" and "last superadmin" in str(error).casefold():
            return jsonify(error="The last active Superadmin cannot be blocked or removed."), 409
        app.logger.exception("Administrator user status update failed")
        return jsonify(error="User status could not be updated. Please try again."), 502
    except (RuntimeError, httpx.HTTPError):
        app.logger.exception("Administrator user status update failed")
        return jsonify(error="User status could not be updated. Please try again."), 502

    return jsonify(message="User status updated.")


@app.patch("/api/users/<user_id>/role")
def api_update_user_role(user_id):
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403
    if profile["role"] != "superadmin":
        return jsonify(error="Superadmin access is required."), 403

    payload = get_user_payload()
    role = payload.get("role") if payload else None
    if role not in {"admin", "user"}:
        return jsonify(error="Role must be admin or user."), 400

    try:
        admin_client = get_admin_client()
        target = get_managed_user(admin_client, profile, user_id)
        if target is None:
            return jsonify(error="User not found."), 404
        if target["role"] == "superadmin":
            return jsonify(error="Superadmin accounts cannot be demoted."), 403
        updated = (
            admin_client.table("profiles")
            .update({"role": role, "stamp": make_stamp("EDITED", profile)})
            .eq("id", user_id)
            .eq("is_deleted", False)
            .neq("role", "superadmin")
            .execute()
        )
        if not updated.data:
            return jsonify(error="User not found."), 404
        write_profile_audit_log(
            admin_client,
            profile["id"],
            user_id,
            "profile.ROLE_EDITED",
            {"role": target["role"]},
            {"role": role},
        )
    except (RuntimeError, APIError, httpx.HTTPError):
        app.logger.exception("Superadmin role update failed")
        return jsonify(error="User role could not be updated. Please try again."), 502

    return jsonify(message="User role updated.")


@app.delete("/api/users/<user_id>")
def api_remove_user(user_id):
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403
    if profile["role"] != "superadmin":
        return jsonify(error="Superadmin access is required."), 403

    try:
        admin_client = get_admin_client()
        target = get_managed_user(admin_client, profile, user_id)
        if target is None:
            return jsonify(error="User not found."), 404
        updated = (
            admin_client.table("profiles")
            .update(
                {
                    "is_deleted": True,
                    "stamp": make_stamp("DELETED", profile),
                }
            )
            .eq("id", user_id)
            .eq("is_deleted", False)
            .execute()
        )
        if not updated.data:
            return jsonify(error="User not found or already inactive."), 404
        write_profile_audit_log(
            admin_client,
            profile["id"],
            user_id,
            "profile.DELETED",
            {"is_deleted": False},
            {"is_deleted": True},
        )
    except APIError as error:
        if error.code == "23514" and "last superadmin" in str(error).casefold():
            return jsonify(error="The last Superadmin cannot be removed or disabled."), 409
        app.logger.exception("Superadmin user removal failed")
        return jsonify(error="User could not be removed. Please try again."), 502
    except (RuntimeError, httpx.HTTPError):
        app.logger.exception("Superadmin user removal failed")
        return jsonify(error="User could not be removed. Please try again."), 502

    return jsonify(message="User moved to Inactive.")


@app.patch("/api/users/<user_id>/restore")
def api_restore_user(user_id):
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403

    try:
        admin_client = get_admin_client()
        target = get_managed_user(admin_client, profile, user_id, include_deleted=True)
        if target is None or not target["is_deleted"]:
            return jsonify(error="Inactive user not found."), 404
        updated = (
            admin_client.table("profiles")
            .update(
                {
                    "is_deleted": False,
                    "stamp": make_stamp("RESTORED", profile),
                }
            )
            .eq("id", user_id)
            .eq("is_deleted", True)
            .execute()
        )
        if not updated.data:
            return jsonify(error="Inactive user not found."), 404
        write_profile_audit_log(
            admin_client,
            profile["id"],
            user_id,
            "profile.RESTORED",
            {"is_deleted": True},
            {"is_deleted": False},
        )
    except (RuntimeError, APIError, httpx.HTTPError):
        app.logger.exception("Administrator user restore failed")
        return jsonify(error="User could not be restored. Please try again."), 502

    return jsonify(message="User restored.")


def get_rights_target(profile, user_id):
    target = (
        get_admin_client()
        .table("profiles")
        .select("id, role, is_deleted")
        .eq("id", user_id)
        .maybe_single()
        .execute()
    )
    if target.data is None or target.data["is_deleted"]:
        return None
    if target.data["role"] == "superadmin":
        return None
    if profile["role"] == "admin" and target.data["role"] != "user":
        return None
    return target.data


@app.get("/api/users/<user_id>/permissions")
def api_get_user_permissions(user_id):
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403

    try:
        if get_rights_target(profile, user_id) is None:
            return jsonify(error="User not found."), 404
        admin_client = get_admin_client()
        try:
            catalog_response = admin_client.table("right_catalog").select(
                "right_code, module_code, resource_code, action"
            ).order("module_code").order("right_code").execute()
            assignment_response = (
                admin_client.table("user_permission")
                .select("right_code")
                .eq("user_id", user_id)
                .eq("is_deleted", False)
                .execute()
            )
        except APIError as error:
            if not is_missing_rights_table(error):
                raise
            catalog = legacy_right_catalog()
            legacy = (
                admin_client.table("user_permissions")
                .select("permissions")
                .eq("user_id", user_id)
                .maybe_single()
                .execute()
            )
            legacy_data = legacy.data if legacy is not None else None
            legacy_permissions = (
                validate_permissions(legacy_data["permissions"]) if legacy_data else None
            )
            selected = (
                permissions_to_rights(catalog, legacy_permissions)
                if legacy_permissions
                else []
            )
            return jsonify(catalog=catalog, selected=selected)
    except (RuntimeError, APIError, httpx.HTTPError):
        app.logger.exception("User permissions could not be loaded")
        return jsonify(error="Rights catalogue needs database setup or could not be loaded."), 503

    catalog = catalog_response.data or []
    selected = [row["right_code"] for row in assignment_response.data or []]
    if not selected:
        legacy = (
            admin_client.table("user_permissions")
            .select("permissions")
            .eq("user_id", user_id)
            .maybe_single()
            .execute()
        )
        legacy_data = legacy.data if legacy is not None else None
        legacy_permissions = (
            validate_permissions(legacy_data["permissions"]) if legacy_data else None
        )
        if legacy_permissions:
            selected = permissions_to_rights(catalog, legacy_permissions)
    return jsonify(catalog=catalog, selected=selected)


@app.patch("/api/users/<user_id>/permissions")
def api_update_user_permissions(user_id):
    client, profile = get_management_profile()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    if profile is None:
        return jsonify(error="Administrator access is required."), 403

    payload = get_user_payload()
    selected = payload.get("rights") if payload else None
    if not isinstance(selected, list) or not all(
        isinstance(right, str) for right in selected
    ) or len(selected) != len(set(selected)):
        return jsonify(error="Invalid rights payload."), 400

    try:
        target = get_rights_target(profile, user_id)
        if target is None:
            return jsonify(error="User not found."), 404
        admin_client = get_admin_client()
        legacy_mode = False
        try:
            catalog_response = admin_client.table("right_catalog").select(
                "right_code, module_code, resource_code, action"
            ).order("module_code").order("right_code").execute()
            catalog = catalog_response.data or []
            current = admin_client.table("user_permission").select(
                "right_code, is_deleted, stamp"
            ).eq("user_id", user_id).execute()
        except APIError as error:
            if not is_missing_rights_table(error):
                raise
            catalog = legacy_right_catalog()
            legacy = (
                admin_client.table("user_permissions")
                .select("permissions")
                .eq("user_id", user_id)
                .maybe_single()
                .execute()
            )
            legacy_data = legacy.data if legacy is not None else None
            legacy_permissions = (
                validate_permissions(legacy_data["permissions"]) if legacy_data else None
            )
            active_rights = (
                set(permissions_to_rights(catalog, legacy_permissions))
                if legacy_permissions
                else set()
            )
            legacy_mode = True
        known_rights = {right["right_code"] for right in catalog}
        if not set(selected).issubset(known_rights):
            return jsonify(error="Rights include entries not in the database catalogue."), 400
        permissions = rights_to_permissions(
            catalog, [{"right_code": right_code} for right_code in selected]
        )
        if legacy_mode:
            admin_client.table("user_permissions").upsert(
                {"user_id": user_id, "permissions": permissions}
            ).execute()
        else:
            current_rows = current.data or []
            current_by_code = {row["right_code"]: row for row in current_rows}
            active_rights = {
                right_code
                for right_code, row in current_by_code.items()
                if not row["is_deleted"]
            }
            to_soft_delete = active_rights.difference(selected)
            if to_soft_delete:
                admin_client.table("user_permission").update(
                    {
                        "is_deleted": True,
                        "stamp": make_stamp("DELETED", profile),
                    }
                ).eq("user_id", user_id).in_("right_code", list(to_soft_delete)).execute()
            to_restore_or_create = set(selected).difference(active_rights)
            if to_restore_or_create:
                admin_client.table("user_permission").upsert(
                    [
                        {
                            "user_id": user_id,
                            "right_code": right_code,
                            "is_deleted": False,
                            "stamp": make_stamp(
                                "RESTORED" if right_code in current_by_code else "CREATED",
                                profile,
                            ),
                        }
                        for right_code in to_restore_or_create
                    ]
                ).execute()
            # Keep the original JSON contract synchronized for deployments that still read it.
            admin_client.table("user_permissions").upsert(
                {"user_id": user_id, "permissions": permissions, "updated_by": profile["id"]}
            ).execute()
        write_audit_log(admin_client, profile["id"], user_id, active_rights, selected)
    except (RuntimeError, APIError, httpx.HTTPError):
        app.logger.exception("User permissions update failed")
        return jsonify(error="Rights need database setup or could not be updated."), 503

    return jsonify(message="Rights updated.", rights=selected)


@app.get("/login")
def login():
    if get_authenticated_client() is not None:
        return redirect(url_for("index"))
    return render_template("login.html")


@app.get("/auth/google")
def google_login():
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    session["google_oauth_code_verifier"] = code_verifier

    oauth_params = urlencode(
        {
            "provider": "google",
            "redirect_to": url_for("google_callback", _external=True),
            "code_challenge": code_challenge,
            "code_challenge_method": "s256",
        }
    )
    authorization_url = f"{url.rstrip('/')}/auth/v1/authorize?{oauth_params}"
    return redirect(authorization_url)


@app.get("/auth/google/callback")
def google_callback():
    code_verifier = session.pop("google_oauth_code_verifier", None)
    if request.args.get("error"):
        return render_template(
            "login.html", oauth_error="Google sign-in was cancelled or not completed."
        ), 400
    auth_code = request.args.get("code")
    if not auth_code or not isinstance(code_verifier, str):
        return render_template(
            "login.html", oauth_error="Google sign-in could not be verified. Please try again."
        ), 400

    client = get_supabase_client()
    try:
        response = client.auth.exchange_code_for_session(
            {"auth_code": auth_code, "code_verifier": code_verifier}
        )
    except AuthRetryableError:
        app.logger.exception("Supabase Google sign-in service is temporarily unavailable")
        return render_template(
            "login.html", oauth_error="Google sign-in is unavailable. Please try again later."
        ), 502
    except AuthError:
        return render_template(
            "login.html", oauth_error="Google sign-in could not be completed. Please try again."
        ), 401
    except httpx.HTTPError:
        app.logger.exception("Supabase Google sign-in request failed")
        return render_template(
            "login.html", oauth_error="Google sign-in is unavailable. Please try again later."
        ), 502

    if response.session is None or response.user is None:
        return render_template(
            "login.html", oauth_error="Google sign-in could not be completed. Please try again."
        ), 401

    try:
        client.postgrest.auth(response.session.access_token)
        profile = get_current_profile(client, response.user.id)
        if profile is None:
            return render_template(
                "login.html", oauth_error="Your account profile is unavailable."
            ), 403
        if (
            profile["status"] in {"blocked", "rejected"}
            or profile.get("blocked") is True
            or profile.get("is_deleted") is True
        ):
            return render_template(
                "login.html", oauth_error="This account is blocked. Contact an administrator."
            ), 403
        if profile["status"] == "pending":
            return render_template(
                "login.html",
                oauth_error="Your account is pending administrator approval.",
            ), 403
    except AuthRetryableError:
        app.logger.exception("Supabase Google sign-in service is temporarily unavailable")
        return render_template(
            "login.html", oauth_error="Google sign-in is unavailable. Please try again later."
        ), 502
    except APIError:
        app.logger.exception("Google sign-in profile could not be loaded")
        return render_template(
            "login.html", oauth_error="Account profile could not be loaded. Please try again later."
        ), 503
    except (AuthError, httpx.HTTPError):
        app.logger.exception("Authenticated Google sign-in session could not be established")
        return render_template(
            "login.html", oauth_error="Google sign-in could not be verified. Please try again later."
        ), 502

    session.clear()
    session["access_token"] = response.session.access_token
    session["refresh_token"] = response.session.refresh_token
    session["access_token_expires_at"] = response.session.expires_at
    session["user_id"] = response.user.id
    session["must_set_password"] = must_set_password(response.user)
    return redirect(url_for("set_password" if session["must_set_password"] else "index"))


@app.get("/forgot-password")
def forgot_password():
    return render_template("forgot_password.html")


@app.post("/api/forgot-password")
def api_forgot_password():
    payload = request.get_json(silent=True) if request.is_json else request.form
    email = payload.get("email") if isinstance(payload, Mapping) else None
    if not isinstance(email, str):
        return jsonify(error="Email is required."), 400

    email = email.strip().lower()
    if not email or "@" not in email or any(character.isspace() for character in email):
        return jsonify(error="Enter a valid email address."), 400

    try:
        user = get_reset_user(email)
        if user is not None:
            token = reset_token_serializer.dumps({"user_id": user.id, "email": email})
            reset_url = url_for("reset_password", token=token, _external=True)
            send_password_reset_email(email, reset_url)
    except (RuntimeError, ValueError, OSError):
        # OSError covers SMTP errors and blocked or timed-out mail connections.
        app.logger.exception("Password reset email could not be sent")
        return jsonify(error="Password reset service is unavailable. Please try again later."), 502
    except (AuthError, httpx.HTTPError):
        app.logger.exception("Supabase password reset lookup failed")
        return jsonify(error="Password reset service is unavailable. Please try again later."), 502

    return jsonify(
        message="If an account exists for that email, a password reset link is on its way."
    )


@app.get("/reset-password")
def reset_password():
    return render_template("reset_password.html", token=request.args.get("token", ""))


@app.post("/api/reset-password")
def api_reset_password():
    payload = request.get_json(silent=True) if request.is_json else request.form
    token = payload.get("token") if isinstance(payload, Mapping) else None
    password = payload.get("password") if isinstance(payload, Mapping) else None
    confirmation = payload.get("confirmation") if isinstance(payload, Mapping) else None
    if not all(isinstance(value, str) and value for value in (token, password, confirmation)):
        return jsonify(error="Reset token, password, and confirmation are required."), 400
    if len(password) < 8:
        return jsonify(error="Password must be at least 8 characters."), 400
    if password != confirmation:
        return jsonify(error="Passwords do not match."), 400

    try:
        data = reset_token_serializer.loads(token, max_age=RESET_TOKEN_MAX_AGE)
    except SignatureExpired:
        return jsonify(error="This reset link has expired. Request a new one."), 400
    except BadSignature:
        return jsonify(error="This reset link is invalid. Request a new one."), 400

    try:
        user = get_reset_user(data["email"])
        if user is None or user.id != data["user_id"]:
            return jsonify(error="This reset link is invalid. Request a new one."), 400
        get_admin_client().auth.admin.update_user_by_id(user.id, {"password": password})
    except (KeyError, TypeError):
        return jsonify(error="This reset link is invalid. Request a new one."), 400
    except (RuntimeError, AuthError, httpx.HTTPError):
        app.logger.exception("Supabase password reset failed")
        return jsonify(error="Password could not be reset. Please try again."), 502

    return jsonify(message="Password reset. You can now log in.", redirect=url_for("login"))


@app.post("/api/login")
def api_login():
    payload = request.get_json(silent=True) if request.is_json else request.form
    if not isinstance(payload, Mapping):
        return jsonify(error="Submit login details as JSON or form data."), 400

    email = payload.get("email")
    password = payload.get("password")
    if not all(isinstance(value, str) for value in (email, password)):
        return jsonify(error="Email and password are required."), 400

    email = email.strip().lower()
    if not email or not password:
        return jsonify(error="Email and password are required."), 400

    client = get_supabase_client()
    try:
        response = client.auth.sign_in_with_password(
            {"email": email, "password": password}
        )
    except AuthRetryableError:
        app.logger.exception("Supabase login service is temporarily unavailable")
        return jsonify(error="Login service is unavailable. Please try again later."), 502
    except AuthError:
        return jsonify(error="Invalid email or password."), 401
    except httpx.HTTPError:
        app.logger.exception("Supabase sign-in request failed")
        return jsonify(error="Login service is unavailable. Please try again later."), 502

    if response.session is None or response.user is None:
        return jsonify(error="Login could not be completed."), 401

    try:
        client.postgrest.auth(response.session.access_token)
        profile = get_current_profile(client, response.user.id)
        if profile is None:
            return jsonify(error="Your account profile is unavailable."), 403
        if (
            profile["status"] in {"blocked", "rejected"}
            or profile.get("blocked") is True
            or profile.get("is_deleted") is True
        ):
            return jsonify(error="This account is blocked. Contact an administrator."), 403
        if profile["status"] == "pending":
            return jsonify(error="Your account is pending administrator approval."), 403
    except AuthRetryableError:
        app.logger.exception("Supabase login service is temporarily unavailable")
        return jsonify(error="Login service is unavailable. Please try again later."), 502
    except APIError:
        app.logger.exception("Login profile could not be loaded")
        return jsonify(error="Account profile could not be loaded. Please try again later."), 503
    except (AuthError, httpx.HTTPError):
        app.logger.exception("Authenticated login session could not be established")
        return jsonify(
            error="Authentication succeeded, but your login session could not be established. Please try again later."
        ), 502

    session.clear()
    session["access_token"] = response.session.access_token
    session["refresh_token"] = response.session.refresh_token
    session["access_token_expires_at"] = response.session.expires_at
    session["user_id"] = response.user.id
    session["must_set_password"] = must_set_password(response.user)
    require_password = must_set_password(response.user)
    return jsonify(
        message="Login successful.",
        must_set_password=require_password,
        redirect=url_for("set_password" if require_password else "index"),
    )


@app.post("/api/logout")
def api_logout():
    client = get_authenticated_client()
    if client is not None:
        try:
            client.auth.sign_out()
        except (AuthError, httpx.HTTPError):
            app.logger.exception("Supabase logout failed")
    session.clear()
    return jsonify(message="Logged out.")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    api_logout()
    return redirect(url_for("index"))


@app.get("/set-password")
def set_password():
    client = get_authenticated_client()
    if client is None:
        return redirect(url_for("login"))
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        session.clear()
        return redirect(url_for("login"))
    if session.get("must_set_password") is not True:
        return redirect(url_for("index"))
    return render_template("set_password.html")


@app.post("/api/set-password")
def api_set_password():
    client = get_authenticated_client()
    if client is None:
        return jsonify(error="You must be logged in."), 401
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        session.clear()
        return jsonify(error="This account is not active."), 403

    payload = request.get_json(silent=True) if request.is_json else request.form
    password = payload.get("password") if isinstance(payload, Mapping) else None
    confirmation = (
        payload.get("confirmation") if isinstance(payload, Mapping) else None
    )
    if not isinstance(password, str) or not isinstance(confirmation, str):
        return jsonify(error="Password and confirmation are required."), 400
    if len(password) < 8:
        return jsonify(error="Password must be at least 8 characters."), 400
    if password != confirmation:
        return jsonify(error="Passwords do not match."), 400

    try:
        client.auth.set_session(
            session["access_token"],
            session["refresh_token"],
        )
        client.auth.update_user(
            {"password": password, "data": {"must_set_password": False}}
        )
    except AuthRetryableError:
        app.logger.exception("Supabase password update service is temporarily unavailable")
        return jsonify(error="Password service is unavailable. Please try again later."), 502
    except (AuthError, httpx.HTTPError):
        app.logger.exception("Supabase password update failed")
        return jsonify(error="Password could not be updated. Please try again."), 502

    session["must_set_password"] = False
    return jsonify(message="Password updated.", redirect=url_for("index"))


@app.get("/register")
def register():
    return render_template("register.html")

@app.post("/api/register")
def api_register():
    payload = request.get_json(silent=True) if request.is_json else request.form
    if not isinstance(payload, Mapping):
        return jsonify(error="Submit registration details as JSON or form data."), 400

    full_name = payload.get("full_name")
    email = payload.get("email")
    password = payload.get("password")

    if not all(isinstance(value, str) for value in (full_name, email, password)):
        return jsonify(error="Name, email, and password are required."), 400

    full_name = full_name.strip()
    email = email.strip().lower()
    if not full_name or len(full_name) > 120:
        return jsonify(error="Enter a name between 1 and 120 characters."), 400
    if not email or "@" not in email or any(character.isspace() for character in email):
        return jsonify(error="Enter a valid email address."), 400
    if len(password) < 8:
        return jsonify(error="Password must be at least 8 characters."), 400

    try:
        response = get_supabase_client().auth.sign_up(
            {
                "email": email,
                "password": password,
                "options": {
                    "data": {
                        "full_name": full_name,
                        "must_set_password": False,
                        "status": "pending",
                    }
                },
            }
        )
        """pwede nyo toh baguhin yung sinasabi netong supabase. kung trip nyo lang"""
    except AuthRetryableError:
        app.logger.exception("Supabase registration service is temporarily unavailable")
        return (
            jsonify(error="Registration service is unavailable. Please try again later."),
            502,
        )
    except AuthError as error:
        if "rate limit" in str(error).lower():
            return (
                jsonify(
                    error=(
                        "Supabase email rate limit reached. Wait before trying again, "
                        "or disable email confirmation in Supabase Auth settings."
                    )
                ),
                429,
            )
        app.logger.exception("Supabase rejected registration")
        return (
            jsonify(
                error="Supabase rejected the registration. Check the details and try again."
            ),
            400,
        )
    except httpx.HTTPError:
        app.logger.exception("Supabase registration request failed")
        return (
            jsonify(error="Registration service is unavailable. Please try again later."),
            502,
        )

    if response.user is None:
        app.logger.error("Supabase signup returned no user for a registration request")
        return jsonify(error="Registration could not be completed. Please try again."), 502

    try:
        get_admin_client().table("profiles").update(
            {"full_name": full_name, "status": "pending"}
        ).eq("id", response.user.id).execute()
    except (RuntimeError, httpx.HTTPError):
        app.logger.exception("New registration profile status could not be set to pending")
        return (
            jsonify(
                error="Registration completed, but the account could not be placed in the approval queue."
            ),
            502,
        )

    return (
        jsonify(
            message="Registration completed. Your account is pending administrator approval.",
            status="pending",
        ),
        201,
    )


def get_sales_actions(client, profile, permissions):
    return (
        get_record_actions(client, profile, SALES_HEADER_CONFIG, permissions),
        get_record_actions(client, profile, SALES_DETAIL_CONFIG, permissions),
    )


def get_sales_access(action=None, details=False):
    client = get_authenticated_client()
    if client is None:
        return None, None, None, None, (
            jsonify(error="You must be logged in."),
            401,
        )
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        return None, None, None, None, (
            jsonify(error="This account is not active."),
            403,
        )
    try:
        permissions = get_permissions_for_user(client, profile)
        sales_actions, detail_actions = get_sales_actions(
            client, profile, permissions
        )
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Sales permissions could not be loaded")
        return None, None, None, None, (
            jsonify(error="Sales permissions could not be checked."),
            503,
        )
    if not sales_actions["view"]:
        return None, None, None, None, (
            jsonify(error="Sales view access is required."),
            403,
        )
    actions = detail_actions if details else sales_actions
    if details and not detail_actions["view"]:
        return None, None, None, None, (
            jsonify(error="Sale detail view access is required."),
            403,
        )
    if action and not actions[action]:
        return None, None, None, None, (
            jsonify(error="You do not have permission for this action."),
            403,
        )
    return client, profile, sales_actions, detail_actions, None


def report_rights_for_user(client, profile, permissions):
    if profile["role"] in {"admin", "superadmin"}:
        return {report["right_code"] for report in REPORTS}
    assignments = user_right_assignments(client, profile["id"])
    if assignments:
        return {row["right_code"] for row in assignments}
    if permissions["Reports"]["view"]:
        return {report["right_code"] for report in REPORTS}
    return set()


def get_report_rights(client, profile, permissions):
    return report_rights_for_user(client, profile, permissions)


def report_access(report_slug):
    report = next((item for item in REPORTS if item["slug"] == report_slug), None)
    if report is None:
        return None, None, None, (
            jsonify(error="Report not found."),
            404,
        )
    client = get_authenticated_client()
    if client is None:
        return None, None, None, (
            jsonify(error="You must be logged in."),
            401,
        )
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        return None, None, None, (
            jsonify(error="This account is not active."),
            403,
        )
    try:
        permissions = get_permissions_for_user(client, profile)
        granted = report_rights_for_user(client, profile, permissions)
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Report permissions could not be loaded")
        return None, None, None, (
            jsonify(error="Report permissions could not be checked."),
            503,
        )
    if report["right_code"] not in granted:
        return None, None, None, (
            jsonify(error="You do not have permission to open this report."),
            403,
        )
    return client, profile, report, None


def parse_iso_date(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def sales_header_values(payload):
    if not isinstance(payload, Mapping) or set(payload) != {
        "salesDate", "custNo", "empNo"
    }:
        return None, "Enter a sale date, customer, and employee."
    sales_date = parse_iso_date(payload.get("salesDate"))
    if sales_date is None:
        return None, "Enter a valid sale date."
    values = {"salesdate": sales_date.isoformat()}
    for key, column, label in (
        ("custNo", "custno", "Customer"),
        ("empNo", "empno", "Employee"),
    ):
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            return None, f"Choose a {label.lower()}."
        value = value.strip()
        if len(value) > 5:
            return None, f"Choose a valid {label.lower()}."
        values[column] = value
    return values, None


def decimal_form_value(value, label, maximum, allow_zero=False):
    if not isinstance(value, str):
        return None, f"Enter a valid {label.lower()}."
    try:
        parsed = Decimal(value.strip())
    except InvalidOperation:
        return None, f"Enter a valid {label.lower()}."
    if (
        not parsed.is_finite()
        or parsed < 0
        or (parsed == 0 and not allow_zero)
        or parsed > maximum
        or parsed.as_tuple().exponent < -2
    ):
        return None, f"{label} must be a positive amount with at most 2 decimal places."
    return format(parsed.quantize(Decimal("0.01")), "f"), None


def sales_detail_values(payload):
    if not isinstance(payload, Mapping) or set(payload) != {"quantity"}:
        return None, "Enter a quantity."
    quantity, error = decimal_form_value(
        payload.get("quantity"),
        "Quantity",
        Decimal("99999999.99"),
    )
    if error:
        return None, error
    return {"quantity": quantity}, None


def payment_values(payload):
    if not isinstance(payload, Mapping) or set(payload) != {"payDate", "amount"}:
        return None, "Enter a payment date and amount."
    pay_date = parse_iso_date(payload.get("payDate"))
    if pay_date is None:
        return None, "Enter a valid payment date."
    amount, error = decimal_form_value(
        payload.get("amount"),
        "Amount",
        Decimal("99999999.99"),
    )
    if error:
        return None, error
    return {"paydate": pay_date.isoformat(), "amount": amount}, None


def next_number(existing, prefix):
    highest = 0
    for row in existing:
        value = row.get("transno" if prefix == "TR" else "orno")
        if (
            isinstance(value, str)
            and value.startswith(prefix)
            and len(value) == 8
            and value[2:].isdigit()
        ):
            highest = max(highest, int(value[2:]))
    if highest >= 999999:
        raise ValueError(f"No {prefix} numbers are available.")
    return f"{prefix}{highest + 1:06d}"


def sales_error_response(error):
    app.logger.exception("Sales request could not be completed")
    if isinstance(error, (APIError, RuntimeError)):
        return jsonify(error="Sales data needs database setup or is blocked by access policies."), 503
    return jsonify(error="Sales request could not be completed. Please try again."), 502


def report_error_response(error):
    app.logger.exception("Report request could not be completed")
    if isinstance(error, (APIError, RuntimeError)):
        return jsonify(error="Report data needs database setup or is blocked by access policies."), 503
    return jsonify(error="Report could not be generated. Please try again."), 502


def active_product_reference_queries(admin_client):
    return (
        query_rows(
            admin_client.table("product_active")
            .select("prodcode,description,unit")
            .order("description")
        ),
        query_rows(
            admin_client.table("pricehist_current")
            .select("prodcode,effdate,unitprice")
        ),
    )


def active_customer_employee_queries(admin_client):
    return (
        query_rows(
            admin_client.table("customer_active")
            .select("custno,custname")
            .order("custname")
        ),
        query_rows(
            admin_client.table("employee_active")
            .select("empno,firstname,lastname")
            .order("lastname")
        ),
    )


def active_product_references(admin_client):
    products, prices = run_parallel(*active_product_reference_queries(admin_client))
    return (
        {row["prodcode"]: row for row in products},
        {row["prodcode"]: row for row in prices},
    )


def active_customer_employee_references(admin_client):
    customers, employees = run_parallel(
        *active_customer_employee_queries(admin_client)
    )
    return (
        {row["custno"]: row for row in customers},
        {row["empno"]: row for row in employees},
    )


def sale_reference_error(admin_client, values):
    customer = (
        admin_client.table("customer_active")
        .select("custno")
        .eq("custno", values["custno"])
        .maybe_single()
        .execute()
    )
    if customer.data is None:
        return "Choose an active customer."
    employee = (
        admin_client.table("employee_active")
        .select("empno")
        .eq("empno", values["empno"])
        .maybe_single()
        .execute()
    )
    if employee.data is None:
        return "Choose an active employee."
    return None


@app.get("/api/sales")
def api_list_sales():
    client, profile, sales_actions, detail_actions, error = get_sales_access()
    if error:
        return error
    requested_status = request.args.get("status", "active")
    if requested_status not in {"active", "inactive", "all"}:
        return jsonify(error="Choose Active, Inactive, or All."), 400
    is_admin = profile["role"] in {"admin", "superadmin"}
    if not is_admin:
        requested_status = "active"
    try:
        admin_client = get_admin_client()
        active_rows, inactive_rows, customers, employees, balances = run_parallel(
            query_rows(
                client.table("sales_active")
                .select("transno,salesdate,custno,empno,stamp")
                .order("salesdate", desc=True)
                .order("transno", desc=True)
            ),
            query_rows(
                client.table("sales")
                .select("transno,salesdate,custno,empno,is_deleted,stamp")
                .eq("is_deleted", True)
                .order("salesdate", desc=True)
                .order("transno", desc=True)
            ) if is_admin else list,
            query_rows(
                admin_client.table("customer_active")
                .select("custno,custname")
                .order("custname")
            ),
            query_rows(
                admin_client.table("employee_active")
                .select("empno,firstname,lastname")
                .order("lastname")
            ),
            query_rows(
                admin_client.table("v_sale_payment_balance")
                .select("transno,total_amount,total_paid,balance,status")
            ),
        )
        customer_map = {row["custno"]: row for row in customers}
        employee_map = {row["empno"]: row for row in employees}
        active_rows = [
            {**row, "is_deleted": False}
            for row in active_rows
        ]
        counts = {
            "active": len(active_rows),
            "inactive": len(inactive_rows),
            "all": len(active_rows) + len(inactive_rows),
        }
        rows = (
            active_rows if requested_status == "active"
            else inactive_rows if requested_status == "inactive"
            else active_rows + inactive_rows
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)

    balance_map = {row["transno"]: row for row in balances}
    records = []
    for row in rows:
        customer = customer_map.get(row.get("custno"), {})
        employee = employee_map.get(row.get("empno"), {})
        balance = balance_map.get(row["transno"], {})
        records.append({
            "transNo": row["transno"],
            "salesDate": row.get("salesdate"),
            "custNo": row.get("custno"),
            "customerName": customer.get("custname"),
            "empNo": row.get("empno"),
            "employeeName": " ".join(
                item for item in (
                    employee.get("firstname"),
                    employee.get("lastname"),
                ) if item
            ),
            "totalAmount": balance.get("total_amount", "0.00"),
            "totalPaid": balance.get("total_paid", "0.00"),
            "balance": balance.get("balance", "0.00"),
            "paymentStatus": balance.get("status", "unpaid"),
            "isDeleted": row.get("is_deleted") is True,
            "stamp": display_stamp(row.get("stamp")) if is_admin else None,
        })
    search = request.args.get("search", "").strip().casefold()
    if search:
        records = [
            record for record in records
            if any(
                search in str(record.get(key) or "").casefold()
                for key in (
                    "transNo", "salesDate", "custNo", "customerName",
                    "empNo", "employeeName", "paymentStatus",
                )
            )
        ]
    return jsonify(
        records=records,
        counts=counts if is_admin else None,
        is_admin=is_admin,
        actions={
            "sales": {
                action: sales_actions[action]
                for action in ("create", "edit", "delete")
            },
            "details": {
                action: detail_actions[action]
                for action in ("view", "create", "edit", "delete")
            },
            "payments": {
                "create": sales_actions["create"],
                "edit": sales_actions["edit"],
                "delete": sales_actions["delete"],
            },
        },
    )


@app.get("/api/sales/lookups")
def api_sales_lookups():
    _, _, sales_actions, detail_actions, error = get_sales_access()
    if error:
        return error
    if not (
        sales_actions["create"]
        or sales_actions["edit"]
        or detail_actions["create"]
    ):
        return jsonify(error="Sale entry permission is required to load these choices."), 403
    try:
        admin_client = get_admin_client()
        load_people = sales_actions["create"] or sales_actions["edit"]
        load_products = detail_actions["create"]
        customers, employees, products, prices = run_parallel(
            *(active_customer_employee_queries(admin_client) if load_people else (list, list)),
            *(active_product_reference_queries(admin_client) if load_products else (list, list)),
        )
        customer_map = {row["custno"]: row for row in customers}
        employee_map = {row["empno"]: row for row in employees}
        product_map = {row["prodcode"]: row for row in products}
        price_map = {row["prodcode"]: row for row in prices}
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    return jsonify(
        customers=[
            {"custNo": key, "custName": row.get("custname")}
            for key, row in customer_map.items()
        ],
        employees=[
            {
                "empNo": key,
                "name": " ".join(
                    item for item in (
                        row.get("firstname"), row.get("lastname")
                    ) if item
                ),
            }
            for key, row in employee_map.items()
        ],
        products=[
            {
                "prodCode": key,
                "description": row.get("description"),
                "unit": row.get("unit"),
                "currentPrice": price_map.get(key, {}).get("unitprice"),
            }
            for key, row in product_map.items()
        ],
    )


@app.post("/api/sales")
def api_create_sale():
    client, _, _, _, error = get_sales_access(
        "create"
    )
    if error:
        return error
    values, validation_error = sales_header_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        admin_client = get_admin_client()
        reference_error = sale_reference_error(admin_client, values)
        if reference_error:
            return jsonify(error=reference_error), 400
        for _ in range(5):
            existing = (
                client.table("sales")
                .select("transno")
                .order("transno", desc=True)
                .limit(1)
                .execute()
                .data or []
            )
            values["transno"] = next_number(existing, "TR")
            try:
                response = client.table("sales").insert(values).execute()
                row = response.data[0] if response.data else None
                return jsonify(
                    message="Sale created.",
                    transNo=row.get("transno") if row else values["transno"],
                ), 201
            except APIError as error:
                if error.code != "23505":
                    raise
        return jsonify(error="A transaction number could not be reserved. Please retry."), 409
    except ValueError as error:
        return jsonify(error=str(error)), 409
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)


@app.patch("/api/sales/<transno>")
def api_edit_sale(transno):
    client, _, _, _, error = get_sales_access(
        "edit"
    )
    if error:
        return error
    values, validation_error = sales_header_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        admin_client = get_admin_client()
        reference_error = sale_reference_error(admin_client, values)
        if reference_error:
            return jsonify(error=reference_error), 400
        current = (
            client.table("sales_active")
            .select("transno")
            .eq("transno", transno)
            .maybe_single()
            .execute()
        )
        if current.data is None:
            return jsonify(error="Active sale not found."), 404
        updated = (
            client.table("sales")
            .update(values)
            .eq("transno", transno)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not updated.data:
        return jsonify(error="Active sale not found."), 404
    return jsonify(message="Sale updated.")


@app.patch("/api/sales/<transno>/delete")
def api_delete_sale(transno):
    client, _, _, _, error = get_sales_access(
        "delete"
    )
    if error:
        return error
    try:
        response = (
            client.table("sales")
            .update({"is_deleted": True})
            .eq("transno", transno)
            .eq("is_deleted", False)
            .execute()
        )
    except APIError as error:
        if error.code in {"P0001", "23514"}:
            return jsonify(
                error="Delete or deactivate this sale's active lines and payments first."
            ), 409
        return sales_error_response(error)
    except (httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Active sale not found."), 404
    return jsonify(message="Sale moved to Inactive.")


@app.patch("/api/sales/<transno>/restore")
def api_restore_sale(transno):
    client, profile, _, _, error = get_sales_access(
        "delete"
    )
    if error:
        return error
    if profile["role"] not in {"admin", "superadmin"}:
        return jsonify(error="Only administrators can restore inactive sales."), 403
    try:
        response = (
            client.table("sales")
            .update({"is_deleted": False})
            .eq("transno", transno)
            .eq("is_deleted", True)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Inactive sale not found."), 404
    return jsonify(message="Sale restored.")


def get_sale_for_details(client, transno, is_admin, requested_status="active"):
    if requested_status == "inactive" and is_admin:
        query = (
            client.table("sales")
            .select("transno,salesdate,custno,empno,is_deleted,stamp")
            .eq("transno", transno)
            .eq("is_deleted", True)
        )
    else:
        query = (
            client.table("sales_active")
            .select("transno,salesdate,custno,empno,stamp")
            .eq("transno", transno)
        )
    return query.maybe_single().execute().data


@app.get("/api/sales/<transno>")
def api_get_sale(transno):
    client, profile, sales_actions, detail_actions, error = get_sales_access(
        details=True
    )
    if error:
        return error
    is_admin = profile["role"] in {"admin", "superadmin"}
    requested_status = request.args.get("status", "active")
    if requested_status not in {"active", "inactive"}:
        return jsonify(error="Choose Active or Inactive."), 400
    if not is_admin:
        requested_status = "active"
    try:
        admin_client = get_admin_client()
        # The sale header check and the reads that hang off it are
        # independent queries, so they run together; a missing sale still
        # returns 404 before anything else is used.
        (
            sale, active_lines, active_payments, inactive_lines,
            inactive_payments, line_amounts, balance_response, products,
        ) = run_parallel(
            lambda: get_sale_for_details(
                client, transno, is_admin, requested_status
            ),
            query_rows(
                client.table("salesdetail_active")
                .select("transno,prodcode,quantity")
                .eq("transno", transno)
            ),
            query_rows(
                client.table("payment_active")
                .select("orno,paydate,amount,transno")
                .eq("transno", transno)
            ),
            query_rows(
                client.table("salesdetail")
                .select("transno,prodcode,quantity,is_deleted,stamp")
                .eq("transno", transno)
                .eq("is_deleted", True)
            ) if is_admin else list,
            query_rows(
                client.table("payment")
                .select("orno,paydate,amount,transno,is_deleted,stamp")
                .eq("transno", transno)
                .eq("is_deleted", True)
            ) if is_admin else list,
            query_rows(
                admin_client
                .table("v_sale_line_amounts")
                .select("transno,prodcode,quantity,unitprice,line_amount")
                .eq("transno", transno)
            ),
            lambda: (
                admin_client
                .table("v_sale_payment_balance")
                .select("total_amount,total_paid,balance,status")
                .eq("transno", transno)
                .maybe_single()
                .execute()
            ),
            query_rows(
                admin_client.table("product_active")
                .select("prodcode,description,unit")
            ),
        )
        if sale is None:
            return jsonify(error="Sale not found."), 404
        product_map = {row["prodcode"]: row for row in products}
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)

    line_amount_map = {row["prodcode"]: row for row in line_amounts}
    lines = []
    for row in active_lines + inactive_lines:
        amount = line_amount_map.get(row["prodcode"], {})
        product = product_map.get(row["prodcode"], {})
        lines.append({
            "prodCode": row["prodcode"],
            "description": product.get("description"),
            "unit": product.get("unit"),
            "quantity": row.get("quantity"),
            "unitPrice": amount.get("unitprice"),
            "lineAmount": amount.get("line_amount"),
            "isDeleted": row.get("is_deleted") is True,
            "stamp": display_stamp(row.get("stamp")) if is_admin else None,
        })
    payments = [
        {
            "orNo": row["orno"],
            "payDate": row.get("paydate"),
            "amount": row.get("amount"),
            "isDeleted": row.get("is_deleted") is True,
            "stamp": display_stamp(row.get("stamp")) if is_admin else None,
        }
        for row in active_payments + inactive_payments
    ]
    balance = balance_response.data or {
        "total_amount": "0.00",
        "total_paid": "0.00",
        "balance": "0.00",
        "status": "paid",
    }
    return jsonify(
        sale={
            "transNo": sale["transno"],
            "salesDate": sale.get("salesdate"),
            "custNo": sale.get("custno"),
            "empNo": sale.get("empno"),
            "isDeleted": sale.get("is_deleted") is True,
            "stamp": display_stamp(sale.get("stamp")) if is_admin else None,
        },
        totalAmount=balance["total_amount"],
        totalPaid=balance["total_paid"],
        balance=balance["balance"],
        paymentStatus=balance["status"],
        lines=lines,
        payments=payments,
        actions={
            "sales": {
                "edit": sales_actions["edit"],
                "delete": sales_actions["delete"],
            },
            "details": {
                action: detail_actions[action]
                for action in ("create", "edit", "delete")
            },
            "payments": {
                "create": sales_actions["create"],
                "edit": sales_actions["edit"],
                "delete": sales_actions["delete"],
            },
        },
        is_admin=is_admin,
    )


@app.post("/api/sales/<transno>/details")
def api_add_sale_detail(transno):
    client, _, _, _, error = get_sales_access(
        "create", details=True
    )
    if error:
        return error
    payload = get_user_payload()
    if not isinstance(payload, Mapping) or set(payload) != {"prodCode", "quantity"}:
        return jsonify(error="Choose a product and enter a quantity."), 400
    values, validation_error = sales_detail_values(
        {"quantity": payload.get("quantity")}
    )
    if validation_error:
        return jsonify(error=validation_error), 400
    prodcode = payload.get("prodCode")
    if not isinstance(prodcode, str) or not prodcode.strip() or len(prodcode.strip()) > 6:
        return jsonify(error="Choose an active product."), 400
    prodcode = prodcode.strip()
    try:
        sale = (
            client.table("sales_active")
            .select("transno,salesdate")
            .eq("transno", transno)
            .maybe_single()
            .execute()
        )
        if sale.data is None:
            return jsonify(error="Active sale not found."), 404
        admin_client = get_admin_client()
        product = (
            admin_client.table("product_active")
            .select("prodcode")
            .eq("prodcode", prodcode)
            .maybe_single()
            .execute()
        )
        if product.data is None:
            return jsonify(error="Choose an active product."), 400
        price = (
            admin_client.table("pricehist_active")
            .select("unitprice")
            .eq("prodcode", prodcode)
            .lte("effdate", sale.data["salesdate"])
            .order("effdate", desc=True)
            .limit(1)
            .execute()
        )
        if not price.data:
            return jsonify(
                error="This product has no price effective on the sale date."
            ), 400
        response = client.table("salesdetail").insert({
            "transno": transno,
            "prodcode": prodcode,
            **values,
        }).execute()
    except APIError as error:
        if error.code == "23505":
            return jsonify(error="That product is already on this sale."), 409
        return sales_error_response(error)
    except (httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    return jsonify(
        message="Sale detail added.",
        record=response.data[0] if response.data else None,
    ), 201


@app.patch("/api/sales/<transno>/details/<prodcode>")
def api_edit_sale_detail(transno, prodcode):
    client, _, _, _, error = get_sales_access(
        "edit", details=True
    )
    if error:
        return error
    values, validation_error = sales_detail_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        current = (
            client.table("salesdetail_active")
            .select("transno")
            .eq("transno", transno)
            .eq("prodcode", prodcode)
            .maybe_single()
            .execute()
        )
        if current.data is None:
            return jsonify(error="Active sale detail not found."), 404
        response = (
            client.table("salesdetail")
            .update(values)
            .eq("transno", transno)
            .eq("prodcode", prodcode)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Active sale detail not found."), 404
    return jsonify(message="Sale detail updated.")


@app.patch("/api/sales/<transno>/details/<prodcode>/delete")
def api_delete_sale_detail(transno, prodcode):
    client, _, _, _, error = get_sales_access(
        "delete", details=True
    )
    if error:
        return error
    try:
        response = (
            client.table("salesdetail")
            .update({"is_deleted": True})
            .eq("transno", transno)
            .eq("prodcode", prodcode)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Active sale detail not found."), 404
    return jsonify(message="Sale detail moved to Inactive.")


@app.patch("/api/sales/<transno>/details/<prodcode>/restore")
def api_restore_sale_detail(transno, prodcode):
    client, profile, _, _, error = get_sales_access(
        "delete", details=True
    )
    if error:
        return error
    if profile["role"] not in {"admin", "superadmin"}:
        return jsonify(error="Only administrators can restore inactive sale details."), 403
    try:
        response = (
            client.table("salesdetail")
            .update({"is_deleted": False})
            .eq("transno", transno)
            .eq("prodcode", prodcode)
            .eq("is_deleted", True)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Inactive sale detail not found."), 404
    return jsonify(message="Sale detail restored.")


@app.post("/api/sales/<transno>/payments")
def api_add_sale_payment(transno):
    client, _, _, _, error = get_sales_access(
        "create"
    )
    if error:
        return error
    values, validation_error = payment_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        sale = (
            client.table("sales_active")
            .select("transno")
            .eq("transno", transno)
            .maybe_single()
            .execute()
        )
        if sale.data is None:
            return jsonify(error="Active sale not found."), 404
        for _ in range(5):
            existing = (
                client.table("payment")
                .select("orno")
                .order("orno", desc=True)
                .limit(1)
                .execute()
                .data or []
            )
            values["orno"] = next_number(existing, "OR")
            values["transno"] = transno
            try:
                response = client.table("payment").insert(values).execute()
                return jsonify(
                    message="Payment added.",
                    orNo=response.data[0]["orno"] if response.data else values["orno"],
                ), 201
            except APIError as error:
                if error.code != "23505":
                    raise
        return jsonify(error="A receipt number could not be reserved. Please retry."), 409
    except ValueError as error:
        return jsonify(error=str(error)), 409
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)


@app.patch("/api/sales/<transno>/payments/<orno>")
def api_edit_sale_payment(transno, orno):
    client, _, _, _, error = get_sales_access(
        "edit"
    )
    if error:
        return error
    values, validation_error = payment_values(get_user_payload())
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        current = (
            client.table("payment_active")
            .select("orno")
            .eq("orno", orno)
            .eq("transno", transno)
            .maybe_single()
            .execute()
        )
        if current.data is None:
            return jsonify(error="Active payment not found."), 404
        response = (
            client.table("payment")
            .update(values)
            .eq("orno", orno)
            .eq("transno", transno)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Active payment not found."), 404
    return jsonify(message="Payment updated.")


@app.patch("/api/sales/<transno>/payments/<orno>/delete")
def api_delete_sale_payment(transno, orno):
    client, _, _, _, error = get_sales_access(
        "delete"
    )
    if error:
        return error
    try:
        response = (
            client.table("payment")
            .update({"is_deleted": True})
            .eq("orno", orno)
            .eq("transno", transno)
            .eq("is_deleted", False)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Active payment not found."), 404
    return jsonify(message="Payment moved to Inactive.")


@app.patch("/api/sales/<transno>/payments/<orno>/restore")
def api_restore_sale_payment(transno, orno):
    client, profile, _, _, error = get_sales_access(
        "delete"
    )
    if error:
        return error
    if profile["role"] not in {"admin", "superadmin"}:
        return jsonify(error="Only administrators can restore inactive payments."), 403
    try:
        response = (
            client.table("payment")
            .update({"is_deleted": False})
            .eq("orno", orno)
            .eq("transno", transno)
            .eq("is_deleted", True)
            .execute()
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return sales_error_response(error)
    if not response.data:
        return jsonify(error="Inactive payment not found."), 404
    return jsonify(message="Payment restored.")


def parse_report_filters(report, args):
    filters = {}
    if "dates" in report["filters"]:
        from_date = parse_iso_date(args.get("fromDate"))
        to_date = parse_iso_date(args.get("toDate"))
        if from_date is None or to_date is None:
            return None, "Enter valid From and To dates."
        if from_date > to_date:
            return None, "From date must be on or before To date."
        filters["fromDate"] = from_date.isoformat()
        filters["toDate"] = to_date.isoformat()
    if "top_n" in report["filters"]:
        raw_top_n = args.get("topN", "10")
        if not isinstance(raw_top_n, str) or not raw_top_n.isdigit():
            return None, "Top N must be a whole number from 1 to 100."
        top_n = int(raw_top_n)
        if not 1 <= top_n <= 100:
            return None, "Top N must be a whole number from 1 to 100."
        filters["topN"] = top_n
    if "employee" in report["filters"]:
        employee_no = args.get("employeeNo", "").strip()
        if not employee_no or len(employee_no) > 5:
            return None, "Choose an employee."
        filters["employeeNo"] = employee_no
    return filters, None


def report_decimal(value):
    try:
        return Decimal(str(value or "0"))
    except InvalidOperation:
        return Decimal("0")


def report_amount(value):
    return format(report_decimal(value).quantize(Decimal("0.01")), "f")


def report_quantity(value):
    return format(report_decimal(value).quantize(Decimal("0.01")), "f")


def report_sales_in_range(admin_client, filters):
    query = admin_client.table("sales_active").select(
        "transno,salesdate,custno,empno"
    )
    if filters:
        query = query.gte("salesdate", filters["fromDate"]).lte(
            "salesdate", filters["toDate"]
        )
    return query.order("salesdate", desc=True).execute().data or []


def earliest_sale_date():
    """First sale date on record, used as the reports' default "From" date so
    a report never opens on an empty range. None when it cannot be read."""
    try:
        rows = (
            get_admin_client()
            .table("sales_active")
            .select("salesdate")
            .order("salesdate")
            .limit(1)
            .execute()
            .data
            or []
        )
    except (APIError, httpx.HTTPError, RuntimeError):
        # RuntimeError: SUPABASE_SERVICE_ROLE_KEY is not set. The page still
        # loads and the browser falls back to January 1 of this year.
        app.logger.exception("Earliest sale date could not be loaded")
        return None
    return rows[0].get("salesdate") if rows else None


def report_columns_and_rows(admin_client, report, filters):
    report_slug = report["slug"]
    if report_slug in {"top-customers", "top-products"}:
        lookup_query = (
            admin_client.table("customer").select("custno,custname")
            if report_slug == "top-customers"
            else admin_client.table("product").select("prodcode,description,unit")
        )
        sales, lookup_rows = run_parallel(
            lambda: report_sales_in_range(admin_client, filters),
            query_rows(lookup_query),
        )
        sale_map = {row["transno"]: row for row in sales}
        transnos = list(sale_map)
        lines = []
        if transnos:
            lines = (
                admin_client.table("v_sale_line_amounts")
                .select("transno,prodcode,quantity,line_amount")
                .in_("transno", transnos)
                .execute()
                .data or []
            )
        if report_slug == "top-customers":
            customer_map = {row["custno"]: row for row in lookup_rows}
            totals = {}
            for line in lines:
                custno = sale_map[line["transno"]].get("custno")
                if custno:
                    totals[custno] = totals.get(custno, Decimal("0")) + report_decimal(
                        line.get("line_amount")
                    )
            rows = [
                {
                    "custNo": custno,
                    "custName": customer_map.get(custno, {}).get("custname") or "—",
                    "totalSales": report_amount(total),
                }
                for custno, total in totals.items()
            ]
            rows.sort(key=lambda row: (-Decimal(row["totalSales"]), row["custNo"]))
            return [
                {"key": "custNo", "label": "Customer No"},
                {"key": "custName", "label": "Customer"},
                {"key": "totalSales", "label": "Total Sales"},
            ], rows[:filters["topN"]]

        product_map = {row["prodcode"]: row for row in lookup_rows}
        totals = {}
        for line in lines:
            prodcode = line["prodcode"]
            total = totals.setdefault(
                prodcode, {"quantity": Decimal("0"), "amount": Decimal("0")}
            )
            total["quantity"] += report_decimal(line.get("quantity"))
            total["amount"] += report_decimal(line.get("line_amount"))
        rows = [
            {
                "prodCode": prodcode,
                "description": product_map.get(prodcode, {}).get("description") or "—",
                "quantitySold": report_quantity(total["quantity"]),
                "totalSales": report_amount(total["amount"]),
            }
            for prodcode, total in totals.items()
        ]
        rows.sort(
            key=lambda row: (-Decimal(row["totalSales"]), row["prodCode"])
        )
        return [
            {"key": "prodCode", "label": "Product Code"},
            {"key": "description", "label": "Product"},
            {"key": "quantitySold", "label": "Quantity Sold"},
            {"key": "totalSales", "label": "Sales Amount"},
        ], rows[:filters["topN"]]

    if report_slug == "product-master-list":
        products, prices = run_parallel(
            query_rows(
                admin_client.table("product_active")
                .select("prodcode,description,unit")
                .order("description")
            ),
            query_rows(
                admin_client.table("pricehist_current")
                .select("prodcode,effdate,unitprice")
            ),
        )
        price_map = {row["prodcode"]: row for row in prices}
        rows = [
            {
                "prodCode": product["prodcode"],
                "description": product.get("description"),
                "unit": product.get("unit"),
                "currentPrice": report_amount(
                    price_map.get(product["prodcode"], {}).get("unitprice")
                ) if product["prodcode"] in price_map else "—",
                "effectiveDate": price_map.get(product["prodcode"], {}).get("effdate") or "—",
            }
            for product in products
        ]
        return [
            {"key": "prodCode", "label": "Product Code"},
            {"key": "description", "label": "Description"},
            {"key": "unit", "label": "Unit"},
            {"key": "currentPrice", "label": "Current Price"},
            {"key": "effectiveDate", "label": "Effective Date"},
        ], rows

    if report_slug in {"active-employees", "all-employees"}:
        employees, current_rows = run_parallel(
            query_rows(
                admin_client.table("employee_active")
                .select("empno,firstname,lastname,gender,hiredate,sepdate")
                .order("lastname")
                .order("firstname")
            ),
            query_rows(
                admin_client.table("v_employee_current")
                .select("empno,jobcode,jobdesc,deptcode,deptname")
            ),
        )
        current_map = {row["empno"]: row for row in current_rows}
        if report_slug == "active-employees":
            employees = [row for row in employees if row.get("sepdate") is None]
        rows = []
        for employee in employees:
            current = current_map.get(employee["empno"], {})
            rows.append({
                "empNo": employee["empno"],
                "employeeName": " ".join(
                    item for item in (
                        employee.get("firstname"), employee.get("lastname")
                    ) if item
                ),
                "gender": employee.get("gender"),
                "hireDate": employee.get("hiredate"),
                "separationDate": employee.get("sepdate"),
                "jobCode": current.get("jobcode"),
                "jobTitle": current.get("jobdesc"),
                "department": current.get("deptname"),
            })
        columns = [
            {"key": "empNo", "label": "Employee No"},
            {"key": "employeeName", "label": "Employee"},
            {"key": "gender", "label": "Gender"},
            {"key": "hireDate", "label": "Hire Date"},
            {"key": "jobTitle", "label": "Current Job"},
            {"key": "department", "label": "Department"},
        ]
        if report_slug == "all-employees":
            columns.insert(5, {"key": "separationDate", "label": "Separation Date"})
        return columns, rows

    if report_slug == "employee-job-history":
        employee_no = filters["employeeNo"]
        employee_matches, history, jobs, departments = run_parallel(
            query_rows(
                admin_client.table("employee_active")
                .select("empno")
                .eq("empno", employee_no)
            ),
            query_rows(
                admin_client.table("jobhistory_active")
                .select("effdate,jobcode,salary,deptcode")
                .eq("empno", employee_no)
                .order("effdate")
            ),
            query_rows(admin_client.table("job").select("jobcode,jobdesc")),
            query_rows(admin_client.table("department").select("deptcode,deptname")),
        )
        if not employee_matches:
            raise ValueError("Choose an active employee.")
        job_map = {row["jobcode"]: row for row in jobs}
        department_map = {row["deptcode"]: row for row in departments}
        rows = [
            {
                "effectiveDate": row.get("effdate"),
                "jobCode": row.get("jobcode"),
                "jobTitle": job_map.get(row.get("jobcode"), {}).get("jobdesc"),
                "department": department_map.get(row.get("deptcode"), {}).get("deptname"),
                "salary": report_amount(row.get("salary")),
            }
            for row in history
        ]
        return [
            {"key": "effectiveDate", "label": "Effective Date"},
            {"key": "jobCode", "label": "Job Code"},
            {"key": "jobTitle", "label": "Job Title"},
            {"key": "department", "label": "Department"},
            {"key": "salary", "label": "Salary"},
        ], rows

    if report_slug == "top-sales":
        sales, customers, employees = run_parallel(
            lambda: report_sales_in_range(admin_client, filters),
            query_rows(admin_client.table("customer").select("custno,custname")),
            query_rows(admin_client.table("employee").select("empno,firstname,lastname")),
        )
        transnos = [row["transno"] for row in sales]
        totals = []
        if transnos:
            totals = (
                admin_client.table("v_sale_payment_balance")
                .select("transno,total_amount")
                .in_("transno", transnos)
                .execute()
                .data or []
            )
        total_map = {row["transno"]: row["total_amount"] for row in totals}
        customer_map = {row["custno"]: row for row in customers}
        employee_map = {row["empno"]: row for row in employees}
        rows = [
            {
                "transNo": sale["transno"],
                "salesDate": sale.get("salesdate"),
                "customer": customer_map.get(sale.get("custno"), {}).get("custname") or "—",
                "employee": " ".join(
                    item for item in (
                        employee_map.get(sale.get("empno"), {}).get("firstname"),
                        employee_map.get(sale.get("empno"), {}).get("lastname"),
                    ) if item
                ),
                "totalAmount": report_amount(total_map.get(sale["transno"])),
            }
            for sale in sales
        ]
        rows.sort(
            key=lambda row: (-Decimal(row["totalAmount"]), row["salesDate"] or "", row["transNo"])
        )
        return [
            {"key": "transNo", "label": "Transaction No"},
            {"key": "salesDate", "label": "Sale Date"},
            {"key": "customer", "label": "Customer"},
            {"key": "employee", "label": "Employee"},
            {"key": "totalAmount", "label": "Total"},
        ], rows[:filters["topN"]]

    raise ValueError("Report not found.")


@app.get("/reports/<report_slug>")
def report_workspace(report_slug):
    report = next((item for item in REPORTS if item["slug"] == report_slug), None)
    if report is None:
        return redirect("/reports")
    client = get_authenticated_client()
    if client is None:
        return redirect(url_for("login"))
    profile = get_current_profile(client)
    if not profile_is_active(profile):
        session.clear()
        return redirect(url_for("login"))
    if session.get("must_set_password") is True:
        return redirect(url_for("set_password"))
    try:
        permissions = get_permissions_for_user(client, profile)
        granted = report_rights_for_user(client, profile, permissions)
    except (APIError, httpx.HTTPError, KeyError, TypeError):
        app.logger.exception("Report permissions could not be loaded")
        return render_template(
            "module_workspace.html",
            profile=profile,
            module=WORKSPACE_MODULES[-1],
            allowed=False,
            permission_error=True,
            sidebar_modules=[],
        ), 503
    if report["right_code"] not in granted:
        return render_template(
            "module_workspace.html",
            profile=profile,
            module=WORKSPACE_MODULES[-1],
            allowed=False,
            permission_error=False,
            sidebar_modules=module_cards(permissions),
        ), 403
    return render_template(
        "report.html",
        profile=profile,
        module=WORKSPACE_MODULES[-1],
        report=report,
        default_from_date=(
            earliest_sale_date() if "dates" in report["filters"] else None
        ),
        sidebar_modules=module_cards(permissions),
    )


@app.get("/api/reports/employee-job-history/options")
def api_report_employee_options():
    _, _, _, error = report_access("employee-job-history")
    if error:
        return error
    try:
        employees = (
            get_admin_client()
            .table("employee_active")
            .select("empno,firstname,lastname")
            .order("lastname")
            .order("firstname")
            .execute()
            .data or []
        )
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return report_error_response(error)
    return jsonify(employees=[
        {
            "empNo": employee["empno"],
            "name": " ".join(
                item for item in (
                    employee.get("firstname"), employee.get("lastname")
                ) if item
            ),
        }
        for employee in employees
    ])


@app.get("/api/reports/<report_slug>")
def api_run_report(report_slug):
    _, _, report, error = report_access(report_slug)
    if error:
        return error
    filters, validation_error = parse_report_filters(report, request.args)
    if validation_error:
        return jsonify(error=validation_error), 400
    try:
        columns, rows = report_columns_and_rows(
            get_admin_client(), report, filters
        )
    except ValueError as error:
        return jsonify(error=str(error)), 400
    except (APIError, httpx.HTTPError, RuntimeError) as error:
        return report_error_response(error)
    return jsonify(
        report=report["slug"],
        title=report["name"],
        columns=columns,
        rows=rows,
    )


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "").lower() == "true")
