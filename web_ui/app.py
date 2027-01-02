"""
web_ui/app.py - Flask web interface for sf_object_sync.

Routes:
  GET  /                   - Upload / configuration form
  POST /process            - Handle file upload and start sync
  GET  /status/<run_id>    - Poll sync progress (JSON)
  GET  /download_template  - Serve sample input file
  GET  /results/<run_id>   - Show formatted results page
"""

from __future__ import annotations

import os
import secrets
import sys
import threading
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

# ── Path bootstrap so we can import src.* regardless of CWD ──────────────────
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(_ROOT, ".env"))
except ImportError:
    pass

# Imports below must follow the sys.path / dotenv bootstrap so that the
# 'src' package can be located when this file is run as a script.
from src.auth_handler import AuthError, build_sf_client  # noqa: E402
from src.sf_client import SFClient, SFClientError  # noqa: E402
from src.sync_engine import sync_objects  # noqa: E402

# ── App setup ─────────────────────────────────────────────────────────────────

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", os.urandom(24).hex())
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_UPLOAD_BYTES", 10 * 1024 * 1024))


@app.after_request
def add_security_headers(response):
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


# Optional shared-secret gate. Off by default (local single-user tool); set
# WEB_UI_TOKEN to require it on every request when binding beyond localhost.
# ADR-0003 (movement-tool): credentials are accepted through headers only.
@app.before_request
def _require_token():
    expected = os.getenv("WEB_UI_TOKEN")
    if not expected:
        return None
    supplied = request.headers.get("X-Auth-Token", "")
    if not secrets.compare_digest(supplied, expected):
        return "Unauthorized", 401
    return None


def _csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


app.jinja_env.globals["csrf_token"] = _csrf_token
# Browsers share cookies across ports on the same host.
app.config.update(
    SESSION_COOKIE_NAME="sf_object_sync_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
)


@app.before_request
def _protect_mutations():
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    origin = request.headers.get("Origin")
    expected = urlsplit(request.host_url)
    supplied = urlsplit(origin or "")
    if origin and (supplied.scheme, supplied.netloc) != (
        expected.scheme,
        expected.netloc,
    ):
        abort(403, "Cross-origin requests are not allowed")
    # Explicit header authentication also supports non-browser API clients.
    if os.getenv("WEB_UI_TOKEN"):
        return None
    token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(token, session.get("csrf_token", "")):
        abort(403, "CSRF token missing or invalid")
    return None


@app.errorhandler(RequestEntityTooLarge)
def handle_oversized_upload(_exc):
    return render_template(
        "index.html",
        error="Uploaded file is too large. Maximum size is 10 MB by default; set MAX_UPLOAD_BYTES to change it.",
    ), 413


UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "uploads")
OUTPUT_DIR = os.path.abspath(os.path.join(_ROOT, "output"))
SAMPLE_FILE = os.path.join(_ROOT, "sample_data", "foundation_objects_template.xlsx")
ALLOWED_EXTENSIONS = {"xlsx", "csv"}

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# In-memory run registry: run_id → {"status": ..., "progress": ..., "result": ...}
_RUNS: dict[str, Any] = {}
_RUNS_LOCK = threading.Lock()


def _allowed(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _normalise_odata_url(raw_url: str) -> str:
    """Accept either tenant host or full OData v2 URL."""
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.lower().endswith("/odata/v2"):
        return url
    return f"{url}/odata/v2"


def _probe_connection(client: SFClient) -> tuple[bool, str]:
    """Check credentials by reading a tiny page from a common foundation object."""
    url = f"{client.base_url}/FOCompany"
    response = client._request_with_retry(
        "GET",
        url,
        params={"$top": "1", "$format": "json"},
    )
    if response.status_code == 200:
        return True, "Connection successful"
    return False, f"HTTP {response.status_code}"


def _test_one_connection(env_name: str, auth_method: str, data: dict[str, Any]) -> dict[str, Any]:
    prefix = "source" if env_name == "source" else "target"
    label = "Source" if env_name == "source" else "Target"
    base_url = _normalise_odata_url(data.get(f"{prefix}_url") or "")
    if not base_url:
        return {"ok": False, "message": f"{label} OData URL is required."}

    client = None
    try:
        if auth_method == "basic":
            username = (data.get(f"{prefix}_user") or "").strip()
            password = (data.get(f"{prefix}_password") or "").strip()
            if not username or not password:
                return {"ok": False, "message": f"{label} username and password are required."}
            client = SFClient(base_url, username, password, timeout_sec=15)
        else:
            auth_config = {
                "client_id": (data.get(f"{prefix}_client_id") or "").strip(),
                "client_secret": (data.get(f"{prefix}_client_secret") or "").strip(),
                "token_url": (data.get(f"{prefix}_token_url") or "").strip(),
                "company_id": (data.get(f"{prefix}_company_id") or "").strip(),
                "cert_path": (data.get(f"{prefix}_cert_path") or "").strip(),
                "key_path": (data.get(f"{prefix}_key_path") or "").strip(),
            }
            client = build_sf_client(
                env_name,
                base_url,
                auth_method=auth_method,
                auth_config=auth_config,
                timeout_sec=15,
            )

        ok, message = _probe_connection(client)
        return {"ok": ok, "message": message}
    except (AuthError, SFClientError) as exc:
        return {"ok": False, "message": str(exc)}
    except Exception as exc:
        return {"ok": False, "message": f"Connection test failed: {exc}"}
    finally:
        if client is not None:
            client.close()


# ── Routes ────────────────────────────────────────────────────────────────────


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/test_connection", methods=["POST"])
def test_connection():
    data = request.get_json(silent=True) or {}
    auth_method = (data.get("auth_method") or "basic").strip().lower()
    if auth_method not in {"basic", "oauth", "certificate"}:
        return jsonify({"ok": False, "error": "Unsupported authentication method."}), 400

    source = _test_one_connection("source", auth_method, data)
    target = _test_one_connection("target", auth_method, data)
    return jsonify(
        {
            "ok": source["ok"] and target["ok"],
            "source": source,
            "target": target,
        }
    )


@app.route("/process", methods=["POST"])
def process():
    # ── Validate upload ───────────────────────────────────────────────────────
    if "input_file" not in request.files or request.files["input_file"].filename == "":
        return render_template("index.html", error="No file selected."), 400

    f = request.files["input_file"]
    if not _allowed(f.filename):
        return render_template("index.html", error="Invalid file type. Upload .xlsx or .csv."), 400

    filename = secure_filename(f.filename)
    run_id = uuid.uuid4().hex
    save_path = os.path.join(UPLOAD_FOLDER, f"{run_id}_{filename}")
    f.save(save_path)

    # ── Read form fields ──────────────────────────────────────────────────────
    auth_method = request.form.get("auth_method", "basic")
    # Checkbox is absent from form data when unchecked - treat presence as True
    dry_run = "dry_run" in request.form or request.form.get("confirm_write") != "yes"
    print(f"Dry Run Mode: {dry_run}")

    source_url = request.form.get("source_url", "").strip()
    source_user = request.form.get("source_user", "").strip()
    source_pass = request.form.get("source_password", "").strip()
    target_url = request.form.get("target_url", "").strip()
    target_user = request.form.get("target_user", "").strip()
    target_pass = request.form.get("target_password", "").strip()

    # OAuth 2.0 fields
    source_client_id = request.form.get("source_client_id", "").strip()
    source_client_secret = request.form.get("source_client_secret", "").strip()
    source_token_url = request.form.get("source_token_url", "").strip()
    target_client_id = request.form.get("target_client_id", "").strip()
    target_client_secret = request.form.get("target_client_secret", "").strip()
    target_token_url = request.form.get("target_token_url", "").strip()

    # Certificate fields
    source_cert_path = request.form.get("source_cert_path", "").strip()
    source_key_path = request.form.get("source_key_path", "").strip()
    source_company_id = request.form.get("source_company_id", "").strip()
    target_cert_path = request.form.get("target_cert_path", "").strip()
    target_key_path = request.form.get("target_key_path", "").strip()
    target_company_id = request.form.get("target_company_id", "").strip()

    # Fall back to env vars when form fields are blank
    source_url = source_url or os.getenv("SF_SOURCE_URL", "")
    source_user = source_user or os.getenv("SF_SOURCE_USER", os.getenv("SF_SOURCE_USERNAME", ""))
    source_pass = source_pass or os.getenv("SF_SOURCE_PASSWORD", "")
    target_url = target_url or os.getenv("SF_TARGET_URL", "")
    target_user = target_user or os.getenv("SF_TARGET_USER", os.getenv("SF_TARGET_USERNAME", ""))
    target_pass = target_pass or os.getenv("SF_TARGET_PASSWORD", "")

    if not source_url or not target_url:
        return render_template("index.html", error="Source and Target URLs are required."), 400

    source_url = _normalise_odata_url(source_url)
    target_url = _normalise_odata_url(target_url)

    source_config = {
        "base_url": source_url,
        "username": source_user,
        "password": source_pass,
        "auth_method": auth_method,
        "auth_config": {
            "client_id": source_client_id,
            "client_secret": source_client_secret,
            "token_url": source_token_url,
            "company_id": source_company_id,
            "cert_path": source_cert_path,
            "key_path": source_key_path,
        },
    }
    target_config = {
        "base_url": target_url,
        "username": target_user,
        "password": target_pass,
        "auth_method": auth_method,
        "auth_config": {
            "client_id": target_client_id,
            "client_secret": target_client_secret,
            "token_url": target_token_url,
            "company_id": target_company_id,
            "cert_path": target_cert_path,
            "key_path": target_key_path,
        },
    }

    # ── Register run and kick off background thread ───────────────────────────
    with _RUNS_LOCK:
        _RUNS[run_id] = {
            "status": "running",
            "phase": "init",
            "message": "Starting…",
            "percent": 0,
            "started_at": datetime.now(UTC).isoformat(),
            "result": None,
        }

    def _run():
        def _progress(phase: str, msg: str, pct: int) -> None:
            with _RUNS_LOCK:
                _RUNS[run_id].update({"phase": phase, "message": msg, "percent": pct})

        try:
            result = sync_objects(
                source_config=source_config,
                target_config=target_config,
                input_file_path=save_path,
                dry_run=dry_run,
                output_dir=OUTPUT_DIR,
                progress_callback=_progress,
            )
            status = "done"
            message = "Sync complete."
        except Exception as exc:  # pragma: no cover - defensive thread guard
            from sapsf_shared import logging_config

            detail = getattr(logging_config, "redact", str)(str(exc))
            app.logger.error("Sync failed: %s", type(exc).__name__)
            result = {"error": detail, "logs": [f"Fatal error: {detail}"]}
            status = "failed"
            message = "Sync failed. Review the error details."

        with _RUNS_LOCK:
            _RUNS[run_id]["status"] = status
            _RUNS[run_id]["phase"] = status
            _RUNS[run_id]["message"] = message
            _RUNS[run_id]["percent"] = 100
            _RUNS[run_id]["result"] = result
            _RUNS[run_id]["completed_at"] = datetime.now(UTC).isoformat()

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    return redirect(url_for("status_page", run_id=run_id))


@app.route("/status/<run_id>")
def status_page(run_id: str):
    """Polling page - auto-redirects to results when done."""
    with _RUNS_LOCK:
        run = _RUNS.get(run_id)
    if run is None:
        return render_template("index.html", error=f"Unknown run ID: {run_id}"), 404
    if run["status"] in {"done", "failed"}:
        return redirect(url_for("results_page", run_id=run_id))
    return render_template("status.html", run_id=run_id, run=run)


@app.route("/api/status/<run_id>")
def api_status(run_id: str):
    """JSON endpoint for polling from JavaScript."""
    with _RUNS_LOCK:
        run = _RUNS.get(run_id)
    if run is None:
        return jsonify({"error": "Unknown run ID"}), 404
    return jsonify(
        {
            "status": run["status"],
            "phase": run.get("phase", ""),
            "message": run.get("message", ""),
            "percent": run.get("percent", 0),
        }
    )


@app.route("/results/<run_id>")
def results_page(run_id: str):
    """Display sync results."""
    with _RUNS_LOCK:
        run = _RUNS.get(run_id)
    if run is None:
        return render_template("index.html", error=f"Unknown run ID: {run_id}"), 404
    if run["status"] not in {"done", "failed"}:
        return redirect(url_for("status_page", run_id=run_id))
    return render_template("results.html", run_id=run_id, run=run, result=run["result"])


@app.route("/download_template")
def download_template():
    """Serve the sample input xlsx."""
    if not os.path.isfile(SAMPLE_FILE):
        return "Sample template not found. Run: python sample_data/generate_template.py", 404
    return send_file(
        SAMPLE_FILE, as_attachment=True, download_name="foundation_objects_template.xlsx"
    )


@app.route("/download_report/<run_id>")
def download_report(run_id: str):
    """Download the Excel report for a completed run."""
    with _RUNS_LOCK:
        run = _RUNS.get(run_id)
    if run is None or run["status"] != "done":
        return "Run not found or not complete", 404
    report_path = (run.get("result") or {}).get("report_path")
    if not report_path or not os.path.isfile(report_path):
        return "Report not available", 404
    return send_file(report_path, as_attachment=True, download_name=os.path.basename(report_path))


# ── Status page template (inline to keep file count low) ─────────────────────
# (We create a proper status.html below)

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    debug = os.getenv("FLASK_DEBUG", "false").lower() in ("true", "1")
    # Bind to loopback by default; this UI handles tenant credentials and has
    # no auth unless WEB_UI_TOKEN is set. Override HOST explicitly to expose it.
    host = os.getenv("HOST", "127.0.0.1")
    print(f"sf_object_sync web UI starting on http://{host}:{port}")
    app.run(host=host, port=port, debug=debug)
