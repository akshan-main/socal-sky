"""Reporting application service and optional private local HTTP interface."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import socketserver
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import zipfile
import uuid

APP_VERSION = "0.6.0"
MAX_JSON_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
STATIC_FILES = {"/":"index.html", "/index.html":"index.html", "/app.js":"app.js", "/styles.css":"styles.css"}


def reporting_period(data):
    year, quarter = data.get("year"), data.get("quarter")
    if isinstance(year, bool) or not isinstance(year, int) or not 2000 <= year <= 2100:
        raise ValueError("Choose a reporting year between 2000 and 2100.")
    if isinstance(quarter, bool) or quarter not in (1, 2, 3, 4):
        raise ValueError("Choose Q1, Q2, Q3, or Q4.")
    return year, quarter


def reference_period(path):
    if not Path(path).is_file():
        return None
    from engine import _safe_xml
    with zipfile.ZipFile(path) as archive:
        xml = _safe_xml(archive.read("ppt/slides/slide1.xml"))
    text = " ".join(n.text or "" for n in xml.iter() if n.tag.endswith("}t"))
    match = re.search(r"\bQ([1-4])[-\s]+(20\d{2})\b", text)
    return (int(match.group(2)), int(match.group(1))) if match else None


class ReportApplication:
    def __init__(self, project_dir, workspace_dir, *, service=None, token=None, min_free_bytes=8 * 1024**3):
        if isinstance(min_free_bytes, bool) or not isinstance(min_free_bytes, int) or min_free_bytes < 0:
            raise ValueError("The minimum free-space threshold must be a nonnegative byte count.")
        self.min_free_bytes = min_free_bytes
        self.project = Path(project_dir).resolve()
        self.workspace = Path(workspace_dir).resolve()
        self.workspace_device = self.workspace.stat().st_dev
        if service is None:
            from service import WorkspaceService
            service = WorkspaceService(self.project, self.workspace)
        self.service = service
        self.token = token or secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.files = {}

    def ensure_workspace(self):
        if not self.workspace.is_dir() or self.workspace.is_symlink() or self.workspace.stat().st_dev != self.workspace_device:
            raise ValueError("The working drive is unavailable. Reconnect it and restart SKY Reports.")

    def status(self):
        self.ensure_workspace()
        result = self.service.status()
        result.update({"app_version":APP_VERSION, "workspace":str(self.workspace)})
        return result

    def register_file(self, path, *, status="ready"):
        path = Path(path).resolve()
        if not path.is_file() or not path.is_relative_to(self.workspace):
            raise ValueError("The requested export is not an owned workspace file.")
        identifier = secrets.token_urlsafe(18)
        if len(self.files) >= 256:
            self.files.pop(next(iter(self.files)))
        self.files[identifier] = path
        return {"file_id":identifier,"name":path.name,"status":status,"bytes":path.stat().st_size}

    def export(self, data):
        self.ensure_workspace()
        year, quarter = reporting_period(data)
        kind = data.get("type", "pptx")
        audit = self.service.analyze(year, quarter)
        partial = audit.get("incomplete_current_quarter") is True
        period_suffix = "-partial-quarter" if partial else ""
        workflow_status = audit.get("workflow_status", audit["status"])
        if partial and workflow_status == "ready":
            workflow_status = "partial_quarter"
        exports = self.workspace / "service" / "exports"
        exports.mkdir(parents=True, exist_ok=True)
        run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]

        def finished(path, status):
            if hasattr(self.service, "record_export"):
                self.service.record_export(path, year=year, quarter=quarter, kind=kind, status=status)
            return self.register_file(path, status=status)

        if kind in ("centers_csv", "rows_csv"):
            result = self.service.export_csv(year, quarter, kind="centers" if kind == "centers_csv" else "rows")
            return self.register_file(result["path"], status="needs_count_review" if result.get("provisional") else "partial_quarter" if partial else "ready")
        if kind == "audit_json":
            destination = exports / f"source-audit-{year}-Q{quarter}{period_suffix}-{run_id}.json"
            destination.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return finished(destination, workflow_status)
        if kind == "comparison_txt":
            from reconciliation import reconcile, format_reconciliation_text
            reference = Path(getattr(self.service, "source_dir", self.workspace / "source")) / "reference.pptx"
            selected = reference_period(reference)
            if selected != (year, quarter):
                label = f"Q{selected[1]} {selected[0]}" if selected else "an unspecified period"
                content = (
                    f"Reference comparison for Q{quarter} {year}\n\n"
                    f"The reference presentation describes {label}. Its counts are not comparable to the selected quarter. "
                    "The report uses the selected quarter's submitted entries. The reference supplies the visual format only.\n"
                )
            else:
                mapping = json.loads((self.project / "mapping.json").read_text(encoding="utf-8"))
                content = format_reconciliation_text(reconcile(reference, audit, mapping))
            destination = exports / f"reference-comparison-{year}-Q{quarter}-{run_id}.txt"
            destination.write_text(content, encoding="utf-8")
            return finished(destination, "review")
        if kind != "pptx":
            raise ValueError("Choose PowerPoint, center CSV, event CSV, source audit, or reference comparison.")
        if min(shutil.disk_usage(Path.home()).free, shutil.disk_usage(self.workspace).free) < self.min_free_bytes:
            raise ValueError("PowerPoint export is paused because available working space is low. Download existing reports or free space, then try again.")
        if audit.get("duplicates"):
            raise ValueError("Possible duplicate entries need review before PowerPoint export. The source audit includes their row numbers.")
        review = audit.get("review") is True
        if audit.get("status") != "ready" and not review:
            messages = [item.get("message", "Source validation failed") for item in audit.get("blockers", [])]
            raise ValueError("Resolve the source issues first: " + "; ".join(messages[:3]))
        from portable_pptx import render_report
        template = self.project / "assets" / "report-template.pptx"
        if not template.is_file():
            raise ValueError("The report template is missing from this copy of the application.")
        suffix = "-review" if review else ""
        destination = exports / f"center-activity-report-{year}-Q{quarter}{period_suffix}{suffix}-{run_id}.pptx"
        result = render_report(audit, template, destination)
        return finished(result["path"], "needs_count_review" if review else "partial_quarter" if partial else "ready")


def create_server(application, *, port=0):
    class LocalServer(ThreadingHTTPServer):
        def server_bind(self):
            # A private loopback tool needs no reverse DNS lookup at launch.
            socketserver.TCPServer.server_bind(self)
            self.server_name = "localhost"
            self.server_port = self.server_address[1]

    class Handler(BaseHTTPRequestHandler):
        server_version = "SKYReports"
        sys_version = ""

        def log_message(self, *_):
            # No bearer token, source values, or private file paths in HTTP logs.
            pass

        def common_headers(self):
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")

        def send_json(self, value, status=200):
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.common_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def valid_host(self):
            port_number = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{port_number}", f"localhost:{port_number}")

        def authenticated(self, *, query_token=False):
            supplied = self.headers.get("Authorization", "")
            if supplied.startswith("Bearer "):
                supplied = supplied[7:]
            elif query_token:
                supplied = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("token", [""])[0]
            else:
                supplied = ""
            return bool(supplied) and secrets.compare_digest(supplied, application.token)

        def route_error(self, exc):
            if isinstance(exc, (ValueError, KeyError, TypeError)):
                self.send_json({"error":str(exc)}, 400)
            else:
                self.send_json({"error":"The operation could not finish. Check the selected working folder and source file, then try again."}, 500)

        def do_GET(self):
            if not self.valid_host():
                self.send_json({"error":"This application is available only on this computer."}, 403)
                return
            route = urllib.parse.urlsplit(self.path).path
            if route in STATIC_FILES:
                if route in ("/", "/index.html") and not self.authenticated(query_token=True):
                    self.send_json({"error":"Open the private link printed by the launcher."}, 401)
                    return
                path = application.project / "web" / STATIC_FILES[route]
                if not path.is_file():
                    self.send_json({"error":"Application page is missing."}, 404)
                    return
                body = path.read_bytes()
                self.send_response(200)
                self.common_headers()
                self.send_header("Content-Type", (mimetypes.guess_type(path.name)[0] or "application/octet-stream") + ("; charset=utf-8" if path.suffix in (".html", ".js", ".css") else ""))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not route.startswith("/api/") or not self.authenticated():
                self.send_json({"error":"Private session required."}, 401)
                return
            try:
                with application.lock:
                    application.ensure_workspace()
                    if route == "/api/status":
                        self.send_json(application.status())
                    elif route == "/api/history":
                        self.send_json({"runs":application.service.history()})
                    elif route.startswith("/api/files/"):
                        identifier = route.rsplit("/", 1)[-1]
                        path = application.files.get(identifier)
                        if path is None or not path.is_file() or not path.resolve().is_relative_to(application.workspace):
                            self.send_json({"error":"This download expired. Export it again."}, 404)
                            return
                        self.send_response(200)
                        self.common_headers()
                        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
                        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(path.name))
                        self.send_header("Content-Length", str(path.stat().st_size))
                        self.end_headers()
                        with path.open("rb") as handle:
                            while chunk := handle.read(65536):
                                self.wfile.write(chunk)
                    else:
                        self.send_json({"error":"Unknown operation."}, 404)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.route_error(exc)

        def do_POST(self):
            if not self.valid_host() or not self.authenticated():
                self.send_json({"error":"Private session required."}, 403)
                return
            origin = self.headers.get("Origin")
            port_number = self.server.server_address[1]
            if origin not in (None, f"http://127.0.0.1:{port_number}", f"http://localhost:{port_number}"):
                self.send_json({"error":"Requests from another website are not accepted."}, 403)
                return
            route, query = urllib.parse.urlsplit(self.path).path, urllib.parse.urlsplit(self.path).query
            try:
                length = int(self.headers.get("Content-Length", "0"))
                limit = MAX_UPLOAD_BYTES if route == "/api/upload" else MAX_JSON_BYTES
                if length < 1 or length > limit:
                    self.send_json({"error":"The file or request is too large."}, 413)
                    return
                payload = self.rfile.read(length)
                if len(payload) != length:
                    raise ValueError("The upload was interrupted. Please choose the file again.")
                if route == "/api/upload":
                    filename = urllib.parse.parse_qs(query).get("name", [""])[0]
                    with application.lock:
                        application.ensure_workspace()
                        self.send_json(application.service.import_source(payload, filename))
                    return
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("This operation requires a JSON request.")
                data = json.loads(payload)
                if not isinstance(data, dict):
                    raise ValueError("Invalid request.")
                with application.lock:
                    application.ensure_workspace()
                    if route == "/api/refresh":
                        self.send_json(application.service.refresh_sources())
                    elif route == "/api/analyze":
                        self.send_json(application.service.analyze(*reporting_period(data)))
                    elif route == "/api/count":
                        year, quarter = reporting_period(data)
                        row, participants = data.get("row_number"), data.get("participants")
                        if isinstance(row, bool) or not isinstance(row, int) or row < 2:
                            raise ValueError("Choose a source row from the review list.")
                        if isinstance(participants, bool) or not isinstance(participants, int) or participants < 0:
                            raise ValueError("Enter a nonnegative whole participant count.")
                        reason = data.get("reason")
                        if not isinstance(reason, str) or not reason.strip():
                            raise ValueError("Explain the count interpretation before confirming it.")
                        self.send_json(application.service.confirm_count(year, quarter, row, participants, reason, expected_semantic_id=data.get("expected_semantic_id")))
                    elif route == "/api/export":
                        self.send_json(application.export(data))
                    elif route == "/api/shutdown":
                        self.send_json({"status":"stopping"})
                        threading.Thread(target=self.server.shutdown, daemon=True).start()
                    else:
                        self.send_json({"error":"Unknown operation."}, 404)
            except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
                self.route_error(exc)

    server = LocalServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server
