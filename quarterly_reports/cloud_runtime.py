"""Ephemeral, per-browser-session storage for the reporting cloud deployment.

Importing this module performs no filesystem or network work. Anonymous browser
sessions receive separate temporary workspaces. Google document IDs come from
operator configuration; histories and decisions are not durable cloud storage.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time
import weakref


SESSION_STATE_KEY = "_sky_reports_cloud_session_v1"
DEFAULT_IDLE_TTL_SECONDS = 6 * 60 * 60
MAX_IDLE_TTL_SECONDS = 24 * 60 * 60
MARKER_NAME = ".sky-reports-cloud-session.json"
_REGISTRY = weakref.WeakValueDictionary()
_REGISTRY_LOCK = threading.RLock()
_GOOGLE_ID = re.compile(r"[A-Za-z0-9_-]{8,200}\Z")
_SOURCE_FIELDS = ("sheet_id", "reference_presentation_id")
_MAPPING_FIELDS = ("sheet_name", "header_row", "columns", "zone_map", "activity_map", "row_grain", "date_format", "excel_serial_dates", "excel_epoch_1904", "encoding", "delimiter")
_REPORT_FIELDS = ("zones", "activities", "initial_period", "ignore_other_activities", "output_format", "quarter_selection", "duplicate_policy", "missing_counts_policy")


class CloudRuntimeError(ValueError):
    """Temporary cloud storage could not be allocated or safely identified."""


class CloudSetupError(CloudRuntimeError):
    """A deployment administrator must complete the source/template setup."""


def _source_config(source_ids):
    if not isinstance(source_ids, dict) or set(source_ids) != set(_SOURCE_FIELDS):
        raise CloudSetupError("Cloud source setup is incomplete. An administrator must configure SKY_REPORT_SHEET_ID and SKY_REPORT_REFERENCE_ID in Streamlit secrets.")
    result = {}
    for field in _SOURCE_FIELDS:
        value = source_ids.get(field)
        if not isinstance(value, str) or value.upper().startswith("REPLACE_WITH_") or not _GOOGLE_ID.fullmatch(value):
            raise CloudSetupError(f"Cloud source setup is incomplete: configure a valid Google document ID for {field} in administrator secrets. Full URLs and visitor-supplied sources are not accepted.")
        result[field] = value
    return result


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _resource(project, relative, limit):
    candidate = project / relative
    try:
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(project) or not resolved.is_file() or candidate.is_symlink() or resolved.stat().st_size > limit:
            raise CloudSetupError("The deployment's report configuration or template is invalid. Contact the administrator.")
        return resolved.read_bytes()
    except FileNotFoundError as exc:
        raise CloudSetupError("The deployment is missing its report configuration or template. Contact the administrator.") from exc


def _resources(project):
    try:
        settings = json.loads(_resource(project, "project.json", 256 * 1024))
        mapping = json.loads(_resource(project, "mapping.json", 512 * 1024))
    except (UnicodeError, ValueError) as exc:
        if isinstance(exc, CloudRuntimeError):
            raise
        raise CloudSetupError("The deployment's report configuration is unreadable. Contact the administrator.") from exc
    if not isinstance(settings, dict) or not isinstance(mapping, dict) or not isinstance(mapping.get("columns"), dict):
        raise CloudSetupError("The deployment needs a valid, explicit source-column mapping.")
    template = _resource(project, "assets/report-template.pptx", 5 * 1024 * 1024)
    return settings, mapping, template


def _detach_on_ownership_mismatch(temporary):
    # TemporaryDirectory's normal GC cleanup is desirable for a valid session.
    # On a detected directory replacement, detach only that cleanup finalizer
    # so garbage collection cannot delete content whose ownership changed.
    finalizer = getattr(temporary, "_finalizer", None)
    if finalizer is not None:
        finalizer.detach()


class CloudSession:
    """One owned TemporaryDirectory retained by its browser's session state."""

    ephemeral = True
    public_sources_allowed = True

    def __init__(self, project, source_ids, settings, mapping, template, idle_ttl_seconds):
        parent = Path(os.environ.get("TMPDIR") or tempfile.gettempdir()).expanduser().resolve()
        if not parent.is_dir():
            raise CloudRuntimeError("Temporary cloud storage is unavailable. Retry after the application restarts.")
        self._temporary = tempfile.TemporaryDirectory(prefix="sky-reports-cloud-", dir=str(parent))
        self._workspace = Path(self._temporary.name).resolve()
        self._project_dir = self._workspace / "_app"
        self._project_source = project
        self.session_id = secrets.token_urlsafe(24)
        self.token = secrets.token_urlsafe(32)
        self.source_ids_fingerprint = _digest(source_ids)
        self.idle_ttl_seconds = idle_ttl_seconds
        self.last_used_monotonic = time.monotonic()
        self.last_used_at = datetime.now(timezone.utc).isoformat()
        self._closed = False
        info = self._workspace.lstat()
        self._directory_identity = (info.st_dev, info.st_ino)
        self._marker = {"application": "sky-quarterly-reports-cloud", "schema": 1, "session_id": self.session_id, "workspace": str(self._workspace)}
        try:
            (self._workspace / MARKER_NAME).write_text(json.dumps(self._marker) + "\n", encoding="utf-8")
            (self._project_dir / "assets").mkdir(parents=True)
            private_settings = {
                "name": str(settings.get("name", "SKY Quarterly Reports"))[:200],
                "version": str(settings.get("version", "cloud"))[:100],
                "source": {
                    **source_ids,
                    "sheet_url": f"https://docs.google.com/spreadsheets/d/{source_ids['sheet_id']}/edit",
                    "reference_presentation_url": f"https://docs.google.com/presentation/d/{source_ids['reference_presentation_id']}/edit",
                },
                "report": {key: copy.deepcopy(settings.get("report", {})[key]) for key in _REPORT_FIELDS if key in settings.get("report", {})},
                "storage": {"runtime_root": str(self._workspace), "cloud_ephemeral": True},
            }
            private_mapping = {key: copy.deepcopy(mapping[key]) for key in _MAPPING_FIELDS if key in mapping}
            private_mapping["columns"] = {key: value for key, value in mapping["columns"].items() if key in ("date", "zone", "center", "activity", "participants", "sessions")}
            private_mapping["count_overrides"] = []
            (self._project_dir / "project.json").write_text(json.dumps(private_settings, indent=2) + "\n", encoding="utf-8")
            (self._project_dir / "mapping.json").write_text(json.dumps(private_mapping, indent=2) + "\n", encoding="utf-8")
            (self._project_dir / "assets/report-template.pptx").write_bytes(template)
        except BaseException:
            self._temporary.cleanup()
            self._closed = True
            raise
        with _REGISTRY_LOCK:
            _REGISTRY[self.session_id] = self

    @property
    def workspace(self):
        return self._workspace

    @property
    def project_dir(self):
        return self._project_dir

    @property
    def closed(self):
        return self._closed

    def _owned(self):
        try:
            info = self._workspace.lstat()
            marker = self._workspace / MARKER_NAME
            return (stat.S_ISDIR(info.st_mode) and not self._workspace.is_symlink()
                    and (info.st_dev, info.st_ino) == self._directory_identity
                    and marker.is_file() and not marker.is_symlink()
                    and json.loads(marker.read_text(encoding="utf-8")) == self._marker)
        except (OSError, ValueError):
            return False

    def usable(self):
        return not self._closed and self._owned() and self._project_dir.is_dir()

    def touch(self):
        if not self.usable():
            raise CloudRuntimeError("This temporary cloud session expired. Reload the application to start a new session.")
        self.last_used_monotonic = time.monotonic()
        self.last_used_at = datetime.now(timezone.utc).isoformat()

    def expired(self, now=None):
        return self._closed or (time.monotonic() if now is None else now) - self.last_used_monotonic >= self.idle_ttl_seconds

    def close(self):
        if self._closed:
            return
        with _REGISTRY_LOCK:
            _REGISTRY.pop(self.session_id, None)
        self._closed = True
        if not self._workspace.exists():
            self._temporary.cleanup()
            return
        if not self._owned():
            _detach_on_ownership_mismatch(self._temporary)
            raise CloudRuntimeError("Temporary storage ownership changed. The directory was preserved instead of deleted.")
        self._temporary.cleanup()

    def __repr__(self):
        return f"CloudSession(session_id={self.session_id!r}, ephemeral=True, closed={self._closed!r})"


def cleanup_expired_sessions(*, now=None):
    """Clean only sessions created by this process; never scan a shared tmp tree."""
    instant = time.monotonic() if now is None else now
    with _REGISTRY_LOCK:
        expired = [session for session in list(_REGISTRY.values()) if session.expired(instant)]
    removed = 0
    for session in expired:
        try:
            session.close()
            removed += 1
        except CloudRuntimeError:
            # A replaced directory is deliberately not adopted or removed.
            pass
    return removed


def close_session(session_state):
    """Remove this browser's temporary workspace during a session reset."""
    session = session_state.pop(SESSION_STATE_KEY, None)
    if isinstance(session, CloudSession):
        session.close()


def prepare_session(project_dir, session_state, source_ids, *, idle_ttl_seconds=DEFAULT_IDLE_TTL_SECONDS):
    """Return this anonymous browser session's isolated ephemeral workspace.

    ``source_ids`` must come from operator-configured Streamlit secrets, never
    from visitor widgets or arbitrary URLs. Only fixed Google host URLs are
    constructed in the per-session runtime configuration.
    """
    source_ids = _source_config(source_ids)  # Validate before allocating anything.
    if isinstance(idle_ttl_seconds, bool) or not isinstance(idle_ttl_seconds, (int, float)) or not math.isfinite(idle_ttl_seconds) or not 1 <= idle_ttl_seconds <= MAX_IDLE_TTL_SECONDS:
        raise CloudSetupError("The cloud session idle limit must be between 1 second and 24 hours.")
    project = Path(project_dir).expanduser().resolve()
    fingerprint = _digest(source_ids)
    cleanup_expired_sessions()
    existing = session_state.get(SESSION_STATE_KEY)
    if isinstance(existing, CloudSession):
        if existing.usable() and not existing.expired() and existing._project_source == project and existing.source_ids_fingerprint == fingerprint:
            existing.idle_ttl_seconds = idle_ttl_seconds
            existing.touch()
            return existing
        close_session(session_state)
    settings, mapping, template = _resources(project)
    session = CloudSession(project, source_ids, settings, mapping, template, idle_ttl_seconds)
    session_state[SESSION_STATE_KEY] = session
    return session
