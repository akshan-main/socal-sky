"""Standard-library application service for Gopal's local reporting workspace.

Project source/configuration is read from ``project_dir``. Every state change,
source snapshot, decision, analysis, and export is stored under the explicitly
supplied workspace. Nothing is sent by email and no packages are installed.
"""
from __future__ import annotations

import copy
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import threading
import urllib.error
import urllib.request
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import engine

MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
HISTORY_LIMIT = 100
SNAPSHOT_LIMIT = 10


class ServiceError(ValueError):
    """A report operation needs a specific input or storage problem resolved."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _json_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _no_symlinks(path):
    for candidate in (Path(path), *Path(path).parents):
        if candidate.is_symlink():
            raise ServiceError(f"A workspace path is a symlink: {candidate}")


def _inside(path, root):
    try:
        Path(path).relative_to(root)
        return True
    except ValueError:
        return False


def _csv_value(value):
    """Prevent spreadsheet applications from interpreting source text as formulas."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    if value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


class WorkspaceService:
    def __init__(self, project_dir, workspace_dir, source_dir=None):
        self.project_dir = Path(project_dir).expanduser().absolute()
        self.workspace_dir = Path(workspace_dir).expanduser().absolute()
        if ".." in self.workspace_dir.parts:
            raise ServiceError("Workspace must not contain parent path traversal.")
        self.settings = self._read_json(self.project_dir / "project.json", {})
        # The launcher/operator explicitly selected this folder. A copied
        # project may still describe its creator's old Mac mount path; that
        # metadata must not override the recipient's deliberate choice.
        self.storage_root = self.workspace_dir
        self.source_dir = Path(source_dir).expanduser().absolute() if source_dir else self.workspace_dir / "source"
        if ".." in self.source_dir.parts or not _inside(self.source_dir, self.storage_root):
            raise ServiceError("Source cache must stay inside the configured reporting storage.")
        self.service_dir = self.workspace_dir / "service"
        self._lock = threading.RLock()
        if not self.workspace_dir.is_dir() or not self.storage_root.is_dir():
            raise ServiceError("The chosen reporting workspace must already exist on the working drive. Reconnect or select that drive first.")
        _no_symlinks(self.workspace_dir)
        _no_symlinks(self.storage_root)
        self._workspace_device = self.workspace_dir.stat().st_dev
        self._storage_device = self.storage_root.stat().st_dev
        if self._workspace_device != self._storage_device:
            raise ServiceError("The workspace is on a different filesystem from its configured working drive.")
        self.marker_path = self.workspace_dir / ".gopal-reporting-workspace.json"
        _no_symlinks(self.marker_path)
        self._marker = {"schema": 1, "project": "gopal-quarterly-report", "workspace": str(self.workspace_dir)}
        self._initializing = True
        try:
            if self.marker_path.exists():
                if self._read_json(self.marker_path) != self._marker:
                    raise ServiceError("The chosen workspace ownership marker does not match this project and folder.")
            else:
                self._write_json(self.marker_path, self._marker)
        finally:
            self._initializing = False
        self._check_storage()

    @staticmethod
    def _read_json(path, default=None):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return copy.deepcopy(default)
        except (OSError, ValueError) as exc:
            raise ServiceError(f"Cannot read reporting state {Path(path).name}: {exc}") from exc

    def _check_storage(self):
        if not self.storage_root.is_dir() or not self.workspace_dir.is_dir():
            raise ServiceError("The configured reporting drive is unavailable. Reconnect it; internal-disk fallback is disabled.")
        _no_symlinks(self.storage_root)
        _no_symlinks(self.workspace_dir)
        _no_symlinks(self.source_dir)
        _no_symlinks(self.service_dir)
        _no_symlinks(self.marker_path)
        if self.workspace_dir.stat().st_dev != self._workspace_device or self.storage_root.stat().st_dev != self._storage_device:
            raise ServiceError("The working drive changed or disconnected. Reconnect the original reporting drive.")
        if not self._initializing and self._read_json(self.marker_path) != self._marker:
            raise ServiceError("The workspace ownership marker is missing or changed. Reconnect the correct working drive.")

    def _write_bytes(self, path, data, *, immutable=False):
        self._check_storage()
        path = Path(path)
        if not (_inside(path, self.workspace_dir) or _inside(path, self.source_dir)):
            raise ServiceError("A reporting write escaped its workspace.")
        _no_symlinks(path)
        if not all(function in os.supports_dir_fd for function in (os.open, os.mkdir, os.rename, os.unlink)):
            return self._write_bytes_compatible(path, data, immutable=immutable)
        # Anchor mkdir/open/replace to the verified filesystem rather than
        # recursively creating an absolute path that could become unmounted.
        descriptor = os.open(self.storage_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        temporary = path.name + ".part-" + uuid.uuid4().hex
        try:
            if os.fstat(descriptor).st_dev != self._storage_device:
                raise ServiceError("The working drive changed before the write. Reconnect the original drive.")
            for part in path.parent.relative_to(self.storage_root).parts:
                try:
                    os.mkdir(part, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(part, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
                if os.fstat(descriptor).st_dev != self._storage_device:
                    raise ServiceError("A reporting subdirectory is on a different filesystem.")
            if immutable:
                try:
                    existing = os.open(path.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=descriptor)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    with os.fdopen(existing, "rb") as stream:
                        if hashlib.sha256(stream.read()).digest() != hashlib.sha256(data).digest():
                            raise ServiceError("An immutable source snapshot conflicts with existing bytes.")
                    return
            output = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=descriptor)
            with os.fdopen(output, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path.name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        finally:
            try:
                os.unlink(temporary, dir_fd=descriptor)
            except FileNotFoundError:
                pass
            os.close(descriptor)

    def _write_bytes_compatible(self, path, data, *, immutable=False):
        """Windows fallback: never create the selected workspace or its ancestors."""
        current = self.storage_root
        for part in path.parent.relative_to(self.storage_root).parts:
            self._check_storage()
            current = current / part
            if not _inside(current.resolve(), self.storage_root.resolve()):
                raise ServiceError("A reporting directory resolves outside its working drive.")
            _no_symlinks(current)
            if not current.exists():
                current.mkdir()  # parents=False: a missing drive cannot be recreated.
            if current.stat().st_dev != self._storage_device:
                raise ServiceError("A reporting directory is on a different filesystem.")
        self._check_storage()
        if immutable and path.exists():
            if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(data).digest():
                raise ServiceError("An immutable source snapshot conflicts with existing bytes.")
            return
        temporary = path.with_name(path.name + ".part-" + uuid.uuid4().hex)
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            self._check_storage()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def _write_json(self, path, value):
        self._write_bytes(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    def _state(self):
        return self._read_json(self.service_dir / "state.json", {"schema": 1, "source_mode": "google"})

    def _history(self):
        return self._read_json(self.service_dir / "history.json", [])

    def history(self, limit=100):
        with self._lock:
            self._check_storage()
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= HISTORY_LIMIT:
                raise ServiceError(f"History limit must be an integer from 1 to {HISTORY_LIMIT}.")
            return self._history()[-limit:]

    def _record(self, action, **details):
        history = self._history()
        event = {"id": uuid.uuid4().hex, "at": _now(), "action": action, **details}
        history.append(event)
        self._write_json(self.service_dir / "history.json", history[-HISTORY_LIMIT:])
        return event

    def _mapping(self):
        mapping = self._read_json(self.project_dir / "mapping.json")
        if not isinstance(mapping, dict):
            raise ServiceError("The project has no explicit source-column mapping.")
        return mapping

    def _source_path(self, state=None):
        state = state or self._state()
        if state.get("source_mode") == "local_upload":
            path = Path(state.get("upload_path", ""))
            if not path.is_absolute() or not _inside(path, self.source_dir):
                raise ServiceError("The saved uploaded-source path is invalid.")
            return path
        return self.source_dir / "center-activity.xlsx"

    def _mapping_for(self, path):
        mapping = self._mapping()
        if path.suffix.lower() in (".csv", ".tsv"):
            # A CSV has exactly one table. Its actual file name is known; the
            # configured column labels still must match exactly.
            mapping["sheet_name"] = path.name
        return mapping

    def _context(self):
        self._check_storage()
        path = self._source_path()
        mapping = self._mapping_for(path)
        metadata, tables = engine._load(path, mapping)
        names = [table for table in tables if table["name"] == mapping.get("sheet_name")]
        if mapping.get("sheet_name") is None and len(tables) == 1:
            names = tables
        if len(names) != 1:
            raise ServiceError("Select the exact source sheet in mapping.json before reporting.")
        table = names[0]
        header_number = mapping.get("header_row", 1)
        headers = next((row["values"] for row in table["rows"] if row["row_number"] == header_number), None)
        if headers is None:
            raise ServiceError("The configured source header row is missing.")
        indices = {}
        fields = ("date", "zone", "center", "activity", "participants") + (("sessions",) if mapping.get("columns", {}).get("sessions") else ())
        for field in fields:
            matches = [index for index, value in enumerate(headers) if value == mapping.get("columns", {}).get(field)]
            if len(matches) != 1:
                raise ServiceError(f"Source header for {field} must match the configured column exactly once.")
            indices[field] = matches[0]
        return {"path": path, "mapping": mapping, "metadata": metadata, "table": table, "headers": headers, "indices": indices, "header_row": header_number}

    @staticmethod
    def _cell(row, index, *, raw=False):
        values = row["raw_values"] if raw else row["values"]
        return values[index] if index < len(values) else None

    def _identity(self, context, row):
        indices = context["indices"]
        raw_date = self._cell(row, indices["date"])
        try:
            event_date = engine._parse_date(raw_date, context["mapping"]).isoformat()
        except engine.SourceError:
            event_date = str(raw_date) if raw_date is not None else None
        cells = []
        width = max(len(context["headers"]), len(row["values"]))
        for index in range(width):
            header = context["headers"][index] if index < len(context["headers"]) else None
            value = self._cell(row, index)
            if header in (None, "") and value in (None, "", " "):
                continue
            cells.append([header if header not in (None, "") else f"column:{index + 1}", value])
        identity = {"sheet": context["table"]["name"], "row_number": row["row_number"], "center": self._cell(row, indices["center"]), "activity": self._cell(row, indices["activity"]), "date": event_date, "raw_count": self._cell(row, indices["participants"], raw=True), "row_contents_sha256": _json_hash(cells)}
        identity["semantic_id"] = _json_hash(identity)
        return identity

    def _decisions(self):
        value = self._read_json(self.service_dir / "corrections.json", {"schema": 1, "decisions": []})
        if value.get("schema") != 1 or not isinstance(value.get("decisions"), list):
            raise ServiceError("The count-decision file has an unsupported schema.")
        return value["decisions"]

    @staticmethod
    def _active_decisions(decisions):
        active = {}
        for decision in decisions:
            if decision.get("action") == "confirm_count":
                identity = decision["identity"]
                key = (decision["year"], decision["quarter"], identity["sheet"], identity["row_number"])
                active[key] = decision
            elif decision.get("action") == "revoke_count":
                active = {key: value for key, value in active.items() if value["id"] != decision.get("correction_id")}
        return list(active.values())

    def _periods(self, context):
        periods, undated, ignored, effective_rows = {}, [], [], 0
        activity_map = engine._alias_map(context["mapping"].get("activity_map"), engine.ACTIVITIES, "activity_map")
        for row in context["table"]["rows"]:
            if row["row_number"] <= context["header_row"] or not any(engine._present(value) for value in row["values"]):
                continue
            if not any(engine._present(self._cell(row, index)) for index in context["indices"].values()):
                ignored.append(row["row_number"])
                continue
            effective_rows += 1
            raw_activity = self._cell(row, context["indices"]["activity"])
            activity = activity_map.get(engine._key(raw_activity))
            try:
                event_date = engine._parse_date(self._cell(row, context["indices"]["date"]), context["mapping"])
            except engine.SourceError:
                undated.append(row["row_number"])
                continue
            quarter = (event_date.month - 1) // 3 + 1
            key = (event_date.year, quarter)
            record = periods.setdefault(key, {"year": key[0], "quarter": key[1], "row_count": 0, "relevant_rows": 0, "earliest_event_date": event_date.isoformat(), "latest_event_date": event_date.isoformat()})
            record["row_count"] += 1
            record["relevant_rows"] += int(activity is not None)
            record["earliest_event_date"] = min(record["earliest_event_date"], event_date.isoformat())
            record["latest_event_date"] = max(record["latest_event_date"], event_date.isoformat())
        return {"row_count": effective_rows, "periods": sorted(periods.values(), key=lambda item: (item["year"], item["quarter"])), "undated_source_rows": undated, "ignored_non_reporting_rows": ignored}

    def status(self):
        with self._lock:
            result = {"status": "source_required", "project_name": self.settings.get("name", "Quarterly center reports"), "workspace_dir": str(self.workspace_dir), "warnings": []}
            try:
                self._check_storage()
                state = self._state()
                result.update({"source_mode": state.get("source_mode", "google"), "latest_analysis": state.get("latest_analysis"), "last_refresh": state.get("last_refresh"), "history": self._history()[-25:], "decisions": self._decisions()})
                path = self._source_path(state)
                result["sources"] = {"sheet": {"path": str(path), "exists": path.is_file()}, "reference": {"path": str(self.source_dir / "reference.pptx"), "exists": (self.source_dir / "reference.pptx").is_file()}}
                if path.is_file():
                    context = self._context()
                    result.update({"status": "ready", "source": context["metadata"], "source_periods": self._periods(context)})
            except (ServiceError, engine.SourceError, OSError, ValueError) as exc:
                result.update({"status": "storage_unavailable" if not self.storage_root.exists() else "source_required", "message": str(exc)})
            return result

    def inspect_sources(self):
        with self._lock:
            self._check_storage()
            path = self._source_path()
            return engine.inspect_file(path)

    @staticmethod
    def _download(url):
        request = urllib.request.Request(url, headers={"User-Agent": "GopalQuarterlyReport/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=35) as response:
                if "text/html" in response.headers.get("Content-Type", "").lower():
                    return {"status": "access_required", "message": "Google returned a sign-in or permission page."}
                data = response.read(MAX_DOWNLOAD_BYTES + 1)
        except urllib.error.HTTPError as exc:
            return {"status": "access_required" if exc.code in (401, 403, 404) else "failed", "http_status": exc.code, "message": "The linked export could not be downloaded."}
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            return {"status": "failed", "message": str(exc)}
        if len(data) > MAX_DOWNLOAD_BYTES:
            return {"status": "failed", "message": "The export exceeds the 25 MiB download limit."}
        if not data.startswith(b"PK\x03\x04"):
            return {"status": "failed", "message": "The export is not an Office document."}
        return {"status": "downloaded", "data": data, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def _snapshot(self, name, data):
        fingerprint = hashlib.sha256(data).hexdigest()
        path = self.source_dir / "snapshots" / f"{Path(name).stem}-{fingerprint}{Path(name).suffix}"
        existed = path.exists()
        self._write_bytes(path, data, immutable=True)
        manifest_path = self.service_dir / "snapshots.json"
        manifest = self._read_json(manifest_path, {"schema": 1, "snapshots": []})
        if not existed and not any(item["filename"] == path.name for item in manifest["snapshots"]):
            manifest["snapshots"].append({"filename": path.name, "sha256": fingerprint, "created_at": _now(), "bytes": len(data)})
            self._write_json(manifest_path, manifest)
        return path

    def _prune_snapshots(self):
        """Bound only the service's own hash-named cache; preserve decision evidence."""
        manifest_path = self.service_dir / "snapshots.json"
        manifest = self._read_json(manifest_path, {"schema": 1, "snapshots": []})
        entries = manifest.get("snapshots", [])
        protected = {decision.get("original_source_sha256") for decision in self._decisions() if decision.get("action") == "confirm_count"}
        for path in (self.source_dir / "center-activity.xlsx", self.source_dir / "reference.pptx", self._source_path()):
            if path.is_file() and not path.is_symlink():
                protected.add(hashlib.sha256(path.read_bytes()).hexdigest())
        newest = {item["filename"] for item in entries[-SNAPSHOT_LIMIT:]}
        retained, removed, skipped = [], [], []
        for item in entries:
            name = item["filename"]
            if Path(name).name != name or "/" in name or "\\" in name:
                raise ServiceError("A snapshot manifest contains an invalid cache filename.")
            path = self.source_dir / "snapshots" / name
            if name in newest or item["sha256"] in protected:
                retained.append(item)
                continue
            _no_symlinks(path.parent)
            if path.is_symlink():
                retained.append(item)
                skipped.append({"filename": name, "reason": "Cache entry became a symlink; preserved."})
                continue
            if not path.exists():
                continue
            if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                retained.append(item)
                skipped.append({"filename": name, "reason": "Cache entry contents changed; preserved."})
                continue
            self._check_storage()
            path.unlink(missing_ok=True)
            removed.append(item)
        if retained != entries:
            self._write_json(manifest_path, {"schema": 1, "snapshots": retained})
        return {"limit": SNAPSHOT_LIMIT, "retained": len(retained), "removed": len(removed), "removed_bytes": sum(item["bytes"] for item in removed), "protected_decision_snapshots": sum(item["sha256"] in protected for item in retained), "skipped": skipped}

    def refresh_sources(self):
        with self._lock:
            self._check_storage()
            source = self.settings.get("source", {})
            ids = (source.get("sheet_id", ""), source.get("reference_presentation_id", ""))
            if any(not re.fullmatch(r"[A-Za-z0-9_-]+", identifier) for identifier in ids):
                raise ServiceError("The linked Google document IDs are missing or invalid.")
            urls = {"sheet": f"https://docs.google.com/spreadsheets/d/{ids[0]}/export?format=xlsx", "reference": f"https://docs.google.com/presentation/d/{ids[1]}/export/pptx"}
            results = {key: self._download(url) for key, url in urls.items()}
            public = {key: {field: value for field, value in result.items() if field != "data"} for key, result in results.items()}
            if any(result["status"] != "downloaded" for result in results.values()):
                outcome = {"status": "source_access_required", "sources": public, "message": "No source cache was replaced. Previous cached data remains available explicitly."}
                self._record("refresh_failed", sources=public)
                return outcome
            engine._xlsx_tables(results["sheet"]["data"])
            import zipfile
            try:
                with zipfile.ZipFile(io.BytesIO(results["reference"]["data"])) as archive:
                    members = archive.infolist()
                    if "[Content_Types].xml" not in archive.namelist():
                        raise ServiceError("The linked reference export is not a valid Office package.")
                    if len(members) > engine.MAX_ZIP_MEMBERS or sum(item.file_size for item in members) > engine.MAX_EXPANDED_BYTES:
                        raise ServiceError("The reference package exceeds the supported archive limits.")
                    names = set()
                    for member in members:
                        name = member.filename
                        if name in names or name.startswith(("/", "\\")) or ".." in name.split("/") or "\\" in name:
                            raise ServiceError("The reference package contains duplicate or unsafe archive paths.")
                        names.add(name)
                        if member.flag_bits & 1 or member.file_size > engine.MAX_MEMBER_BYTES:
                            raise ServiceError("The reference package contains an encrypted or oversized member.")
                        if member.file_size > 1024 * 1024 and member.file_size > max(1, member.compress_size) * 500:
                            raise ServiceError("The reference package has an excessive expansion ratio.")
            except zipfile.BadZipFile as exc:
                raise ServiceError("The linked reference export is not a valid Office package.") from exc
            for key, name in (("sheet", "center-activity.xlsx"), ("reference", "reference.pptx")):
                destination = self.source_dir / name
                if destination.is_file():
                    self._snapshot(name, destination.read_bytes())
                snapshot = self._snapshot(name, results[key]["data"])
                self._write_bytes(destination, results[key]["data"])
                public[key].update({"path": str(destination), "snapshot_path": str(snapshot)})
            state = self._state()
            state.update({"source_mode": "google", "last_refresh": _now()})
            state.pop("upload_path", None)
            state.pop("latest_analysis", None)
            self._write_json(self.service_dir / "state.json", state)
            self._record("refresh_sources", sources=public)
            retention = self._prune_snapshots()
            return {"status": "refreshed", "sources": public, "source_mode": "google", "source_periods": self._periods(self._context()), "snapshot_cache": retention}

    def import_source(self, data, filename):
        with self._lock:
            self._check_storage()
            if not isinstance(data, bytes) or not data or len(data) > MAX_DOWNLOAD_BYTES:
                raise ServiceError("Upload must contain between 1 byte and 25 MiB.")
            if not isinstance(filename, str) or not filename or len(filename) > 240 or Path(filename).name != filename or any(character in filename for character in ("/", "\\", "\x00")):
                raise ServiceError("Upload filename must be a plain file name without paths.")
            suffix = Path(filename).suffix.lower()
            if suffix not in (".xlsx", ".csv", ".tsv"):
                raise ServiceError("Upload an XLSX, CSV, or TSV export of the original source sheet.")
            if suffix == ".xlsx":
                engine._xlsx_tables(data)
            else:
                try:
                    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter="\t" if suffix == ".tsv" else ",", strict=True)
                    found = False
                    for number, row in enumerate(reader, 1):
                        if number > engine.MAX_ROWS or len(row) > engine.MAX_COLUMNS:
                            raise ServiceError("Uploaded text table exceeds the supported row or column limit.")
                        found = found or any(engine._present(value) for value in row)
                    if not found:
                        raise ServiceError("The uploaded text table contains no nonblank rows.")
                except (UnicodeError, csv.Error) as exc:
                    raise ServiceError("The uploaded text table must be valid UTF-8 CSV or TSV.") from exc
            snapshot = self._snapshot("uploaded-source" + suffix, data)
            destination = self.source_dir / ("uploaded-source" + suffix)
            self._write_bytes(destination, data)
            state = self._state()
            state.update({"source_mode": "local_upload", "upload_path": str(destination), "upload_name": filename, "uploaded_at": _now()})
            state.pop("latest_analysis", None)
            self._write_json(self.service_dir / "state.json", state)
            self._record("import_source", filename=filename, bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), snapshot_path=str(snapshot))
            retention = self._prune_snapshots()
            return {"status": "imported", "source_mode": "local_upload", "filename": filename, "path": str(destination), "sha256": hashlib.sha256(data).hexdigest(), "inventory": engine.inspect_file(destination), "snapshot_cache": retention}

    def _compute(self, year, quarter):
        start, end = engine.quarter_bounds(year, quarter)
        context = self._context()
        mapping = copy.deepcopy(context["mapping"])
        rows = {row["row_number"]: row for row in context["table"]["rows"]}
        active = self._active_decisions(self._decisions())
        decisions, stale = [], []
        for decision in active:
            if (decision["year"], decision["quarter"]) != (year, quarter):
                continue
            original = decision["identity"]
            row = rows.get(original["row_number"])
            current = self._identity(context, row) if row is not None else None
            if not current or current != original:
                stale.append({"decision_id": decision["id"], "source_row": original["row_number"], "sheet": original["sheet"], "message": "A confirmed count belongs to source contents that have changed. Review or revoke that decision before finalizing.", "original_identity": original, "current_identity": current})
                continue
            mapping.setdefault("count_overrides", []).append({"source_sha256": context["metadata"]["sha256"], "sheet": context["table"]["name"], "row_number": current["row_number"], "original_participants": current["raw_count"], "participants": decision["participants"], "reason": decision["reason"]})
            decisions.append({**decision, "status": "applied", "current_source_sha256": context["metadata"]["sha256"]})
        analysis = engine.aggregate_file(context["path"], mapping, year, quarter)
        analyzed_fingerprint = analysis.get("source", {}).get("sha256")
        if analyzed_fingerprint and analyzed_fingerprint != context["metadata"]["sha256"]:
            raise ServiceError("The source changed while analysis was running. Analyze again before making decisions or exporting.")
        analysis.update({"source_mode": self._state().get("source_mode", "google"), "source_periods": self._periods(context), "decisions": decisions, "stale_decisions": stale, "issues": [], "review_items": [], "review": False})
        zones = engine._alias_map(mapping.get("zone_map"), engine.ZONES, "zone_map")
        activities = engine._alias_map(mapping.get("activity_map"), engine.ACTIVITIES, "activity_map")
        for rejected in analysis.get("rejected_rows", []):
            number = rejected["source"]["row_number"]
            row = rows[number]
            identity = self._identity(context, row)
            zone = zones.get(engine._key(self._cell(row, context["indices"]["zone"])))
            activity = activities.get(engine._key(identity["activity"]))
            participant_issue = rejected["reason"].startswith(("Missing participants;", "Invalid participants:"))
            can_confirm = (participant_issue and zone is not None and activity is not None and bool(identity["date"]) and start.isoformat() <= identity["date"] < end.isoformat())
            issue = {"source_row": number, "sheet": context["table"]["name"], "center": identity["center"], "activity": activity or identity["activity"], "zone": zone, "date": identity["date"], "raw_count": identity["raw_count"], "message": rejected["reason"], "can_confirm_count": can_confirm, "semantic_id": identity["semantic_id"]}
            analysis["issues"].append(issue)
            if can_confirm:
                display = "Pending"
                analysis["review_items"].append({"source_row": number, "sheet": context["table"]["name"], "semantic_id": identity["semantic_id"], "center": identity["center"], "zone": zone, "activity": activity, "raw_count": identity["raw_count"], "display_count": display})
        if stale:
            if analysis["status"] == "ready":
                analysis["provisional_center_rows"] = analysis.pop("center_rows")
                analysis["provisional_zone_totals"] = analysis.pop("zone_totals")
                analysis["provisional_totals"] = analysis.pop("totals")
                analysis.update({"center_rows": [], "zone_totals": [], "totals": None})
            analysis["status"] = "blocked"
            for item in stale:
                analysis["blockers"].append({"code": "stale_count_decision", "message": item["message"], "source_row": item["source_row"], "decision_id": item["decision_id"]})
        count_only = (analysis["status"] == "blocked" and not stale and bool(analysis["issues"]) and all(issue["can_confirm_count"] for issue in analysis["issues"]) and len(analysis["issues"]) == len(analysis.get("blockers", [])))
        analysis["review"] = count_only
        analysis["workflow_status"] = "needs_count_review" if count_only else "ready" if analysis["status"] == "ready" else "blocked"
        try:
            today = datetime.now(ZoneInfo("America/Los_Angeles")).date()
        except ZoneInfoNotFoundError:
            # Windows Python may ship without an IANA timezone database. The
            # computer's own local calendar is usable without installing one.
            today = datetime.now().astimezone().date()
        if start <= today < end:
            analysis["warnings"].append(f"Q{quarter} {year} is still in progress as of {today.isoformat()}; this is a partial-quarter report of submitted events.")
            analysis["incomplete_current_quarter"] = True
        else:
            analysis["incomplete_current_quarter"] = False
        if today < start:
            analysis["warnings"].append("The selected quarter has not started yet; any submitted future events remain source submissions, not confirmed completed activity.")
        analysis["generated_at"] = _now()
        return analysis, context

    def _persist_analysis(self, analysis):
        period = analysis["period"]
        destination = self.service_dir / "analyses" / f"{period['year']}-Q{period['quarter']}.json"
        analysis["analysis_path"] = str(destination)
        self._write_json(destination, analysis)
        state = self._state()
        state["latest_analysis"] = {"year": period["year"], "quarter": period["quarter"], "status": analysis["workflow_status"], "path": str(destination), "generated_at": analysis["generated_at"], "source_sha256": analysis.get("source", {}).get("sha256")}
        self._write_json(self.service_dir / "state.json", state)
        self._record("analyze", period=period, status=analysis["workflow_status"], counts=analysis.get("counts"), source_sha256=analysis.get("source", {}).get("sha256"))
        return analysis

    def analyze(self, year, quarter):
        with self._lock:
            analysis, _ = self._compute(year, quarter)
            return self._persist_analysis(analysis)

    def get_analysis(self, year, quarter):
        # Recompute cheaply so a changed source or stale correction cannot be
        # hidden by an older cached analysis.
        return self.analyze(year, quarter)

    def confirm_count(self, year, quarter, row_number, participants, reason, *, expected_semantic_id=None):
        with self._lock:
            self._check_storage()
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
                raise ServiceError("Explain the confirmed participant count in 1–2000 characters.")
            participants = engine._count(participants, "confirmed participants")
            analysis, context = self._compute(year, quarter)
            if isinstance(row_number, bool) or not isinstance(row_number, int):
                raise ServiceError("Choose the integer source row shown in the review item.")
            issue = next((item for item in analysis["issues"] if item["source_row"] == row_number), None)
            if issue is None or not issue["can_confirm_count"]:
                raise ServiceError("That source row does not currently have an eligible participant-count issue.")
            if expected_semantic_id is not None and expected_semantic_id != issue["semantic_id"]:
                raise ServiceError("The source row changed while the decision was open. Reload its current values before confirming.")
            row = next(row for row in context["table"]["rows"] if row["row_number"] == row_number)
            decision = {"id": uuid.uuid4().hex, "action": "confirm_count", "confirmed_at": _now(), "year": year, "quarter": quarter, "identity": self._identity(context, row), "participants": participants, "reason": reason.strip(), "original_source_sha256": context["metadata"]["sha256"]}
            decisions = self._decisions()
            decisions.append(decision)
            self._write_json(self.service_dir / "corrections.json", {"schema": 1, "decisions": decisions})
            self._record("confirm_count", decision_id=decision["id"], year=year, quarter=quarter, source_row=row_number, participants=participants, reason=reason.strip())
            updated, _ = self._compute(year, quarter)
            return self._persist_analysis(updated)

    def revoke_count(self, correction_id, reason):
        with self._lock:
            self._check_storage()
            if not isinstance(reason, str) or not reason.strip():
                raise ServiceError("Explain why this count decision is being removed.")
            decisions = self._decisions()
            original = next((item for item in self._active_decisions(decisions) if item["id"] == correction_id), None)
            if original is None:
                raise ServiceError("That count decision is not active.")
            decisions.append({"id": uuid.uuid4().hex, "action": "revoke_count", "correction_id": correction_id, "at": _now(), "reason": reason.strip()})
            self._write_json(self.service_dir / "corrections.json", {"schema": 1, "decisions": decisions})
            self._record("revoke_count", correction_id=correction_id, reason=reason.strip())
            updated, _ = self._compute(original["year"], original["quarter"])
            return self._persist_analysis(updated)

    def export_csv(self, year, quarter, kind="centers"):
        with self._lock:
            if kind not in ("centers", "rows"):
                raise ServiceError("CSV export kind must be centers or rows.")
            analysis = self.analyze(year, quarter)
            provisional = analysis["status"] != "ready"
            partial = analysis.get("incomplete_current_quarter") is True
            row_status = "provisional_known_rows_only" if provisional else "ready"
            if partial:
                row_status = "provisional_known_rows_only_partial_quarter" if provisional else "partial_quarter"
            export_status = analysis["workflow_status"] if provisional or not partial else "partial_quarter"
            columns = ["zone", "center", "activity", "participants", "sessions"] if kind == "centers" else ["date", "zone", "center", "activity", "raw_activity", "participants", "sessions", "source_row", "count_reason"]
            rows = analysis.get("provisional_center_rows", []) if provisional and kind == "centers" else analysis.get("center_rows", []) if kind == "centers" else analysis.get("included_rows", [])
            stream = io.StringIO(newline="")
            writer = csv.writer(stream)
            writer.writerow(["report_status", *columns])
            for row in rows:
                prepared = {**row, "source_row": row.get("source", {}).get("row_number"), "count_reason": row.get("count_override", {}).get("reason", "")}
                writer.writerow([row_status, *[_csv_value(prepared.get(column)) for column in columns]])
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            filename = f"{kind}-{year}-Q{quarter}{'-provisional' if provisional else ''}{'-partial-quarter' if partial else ''}-{stamp}-{uuid.uuid4().hex[:12]}.csv"
            data = ("\ufeff" + stream.getvalue()).encode("utf-8")
            path = self.service_dir / "exports" / filename
            self._write_bytes(path, data, immutable=True)
            event = self.record_export(path, year, quarter, kind, export_status)
            warning = "Contains known valid rows only; unresolved source rows are not included." if provisional else None
            if partial:
                warning = ((warning + " ") if warning else "") + "This is a partial-quarter export of submitted events so far."
            return {"status": "exported", "workflow_status": export_status, "path": str(path), "filename": filename, "bytes": len(data), "kind": kind, "provisional": provisional, "partial_quarter": partial, "report_status": row_status, "unresolved_issues": len(analysis["issues"]), "history_event": event, "warning": warning}

    def record_export(self, path, year, quarter, kind, status):
        """Audit an existing owned export once, including its immutable byte hash."""
        with self._lock:
            self._check_storage()
            engine.quarter_bounds(year, quarter)
            path = Path(path).expanduser().absolute()
            if ".." in path.parts or not _inside(path, self.workspace_dir):
                raise ServiceError("Only exports inside the selected reporting workspace may be recorded.")
            _no_symlinks(path)
            if not path.is_file() or path.stat().st_dev != self._workspace_device or not _inside(path.resolve(), self.workspace_dir.resolve()):
                raise ServiceError("The export file is missing or is not an owned working-drive file.")
            if not isinstance(kind, str) or not kind.strip() or not isinstance(status, str) or not status.strip():
                raise ServiceError("Export kind and status must be identified.")
            fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
            previous = next((item for item in reversed(self._history()) if item.get("action") == "export" and item.get("path") == str(path) and item.get("sha256") == fingerprint), None)
            if previous:
                return previous
            return self._record("export", year=year, quarter=quarter, kind=kind.strip(), status=status.strip(), path=str(path), filename=path.name, bytes=path.stat().st_size, sha256=fingerprint)
