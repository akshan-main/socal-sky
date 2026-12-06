"""Quarterly reporting interface for local and hosted workspaces.

The launcher or cloud runtime supplies the project and working-folder paths. Source
downloads, decisions and generated files are owned by WorkspaceService; this
interface keeps only its current view and prepared download bytes in memory.
"""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

from app_server import MAX_UPLOAD_BYTES, ReportApplication


st.set_page_config(page_title="SKY Quarterly Reports", layout="wide", initial_sidebar_state="expanded")

# Authenticate before constructing a service or displaying any source data.
_CLOUD_ENTRY = bool(globals().get("_SKY_REPORT_CLOUD_ENTRY", False))
_CLOUD_MODE = _CLOUD_ENTRY or os.environ.get("SKY_REPORT_MODE", "local").lower() == "cloud"
_expected_token = os.environ.get("SKY_REPORT_TOKEN", "")
if not _CLOUD_MODE and _expected_token and not secrets.compare_digest(_expected_token, str(st.query_params.get("session", ""))):
    st.title("SKY Quarterly Reports")
    st.info("Open this workspace using the private link from the SKY Reports launcher.")
    st.stop()


STYLE = """
<style>
:root { --sky-navy: #17334b; --sky-blue: #255f8d; }
.stApp { background: #f6f8fa; color: #243642; }
.stAppHeader { background: #f6f8fa; }
.block-container { max-width: 1170px; padding-top: 2.6rem; padding-bottom: 2.5rem; }
h1 { color: #17334b; font-size: 2.35rem !important; font-weight: 650 !important; letter-spacing: -.045em; }
h2 { color: #17334b; font-size: 1.3rem !important; font-weight: 650 !important; letter-spacing: -.02em; margin-top: .1rem; }
h3 { color: #17334b; font-size: 1.02rem !important; font-weight: 600 !important; }
[data-testid="stSidebar"] { background: #edf1f3; border-right: 1px solid #dce3e7; }
[data-testid="stSidebar"] h1 { font-size: 1.45rem !important; letter-spacing: -.03em; }
[data-testid="stVerticalBlockBorderWrapper"] > div { border-radius: 12px; }
[data-testid="stVerticalBlockBorderWrapper"] { background: white; }
[data-testid="stMetric"] { border: 1px solid #e1e7e9; border-radius: 9px; padding: 15px 18px; background: white; }
[data-testid="stMetricValue"] { color: #17334b; font-size: 2.15rem; }
[data-testid="stMetricLabel"] { color: #667984; font-size: .85rem; }
.stApp [data-testid="stMarkdownParagraph"] p { color: #354e5c !important; opacity: 1 !important; }
.stApp [data-testid="stCaptionContainer"],
.stApp [data-testid="stCaptionContainer"] p,
.stApp [data-testid="stCaptionContainer"] [data-testid="stMarkdownParagraph"] p {
  color: #526574 !important; font-size: 14px !important; line-height: 1.6 !important; opacity: 1 !important;
}
.stButton > button, .stDownloadButton > button { border-radius: 6px; min-height: 2.6rem; }
.stButton > button[kind="primary"], .stDownloadButton > button[kind="primary"] { background: #255f8d; border-color: #255f8d; }
.stButton > button:focus-visible, .stDownloadButton > button:focus-visible { outline: 3px solid #d4aa58; outline-offset: 2px; }
[data-testid="stDataFrame"] { border: 1px solid #e0e6e9; border-radius: 7px; overflow: hidden; }
[data-testid="stExpander"] { border-radius: 8px; background: #fff; }
[data-testid="stForm"] { border-color: #dce5ea; border-radius: 9px; }
hr { margin: 1.7rem 0; border-color: #dfe5e8; }
@media (max-width: 700px) { .block-container { padding: 1.5rem 1rem; } h1 { font-size: 1.9rem !important; } }
</style>
"""
st.markdown(STYLE, unsafe_allow_html=True)  # Fixed CSS only; source text is never inserted into HTML.


@st.cache_resource(show_spinner=False)
def local_application(project: str, workspace: str) -> ReportApplication:
    """One lock protects source changes across browser sessions."""
    return ReportApplication(project, workspace)


def application(project: str, workspace: str, *, cloud: bool = False) -> ReportApplication:
    if not cloud:
        return local_application(project, workspace)
    # Cloud applications must not enter the process-wide resource cache. The
    # unique runtime and its application belong to this browser session only.
    scope = (project, workspace)
    saved = st.session_state.get("_sky_reports_cloud_application_v1")
    if not saved or saved["scope"] != scope:
        saved = {"scope": scope, "application": ReportApplication(project, workspace, min_free_bytes=64 * 1024**2)}
        st.session_state["_sky_reports_cloud_application_v1"] = saved
    return saved["application"]


def cloud_secret(name: str) -> str:
    try:
        value = st.secrets.get(name, "")
    except (FileNotFoundError, KeyError):
        value = ""
    # An explicit local-test switch is the only environment fallback. Hosted
    # deployments read administrator-managed Streamlit secrets exclusively.
    if not value and not _CLOUD_ENTRY and os.environ.get("SKY_REPORT_ALLOW_TEST_PASSWORD") == "1" and name == "SKY_REPORT_PASSWORD":
        value = os.environ.get("SKY_REPORT_PASSWORD", "")
    return value if isinstance(value, str) and value.strip() and not value.upper().startswith("REPLACE_WITH_") else ""


def close_cloud_session() -> None:
    try:
        if "_sky_reports_cloud_session_v1" in st.session_state:
            from cloud_runtime import close_session
            close_session(st.session_state)
    finally:
        st.session_state.clear()


def submit_cloud_password() -> None:
    entered = st.session_state.get("_sky_cloud_password", "")
    st.session_state["_sky_cloud_password"] = ""
    expected = cloud_secret("SKY_REPORT_PASSWORD")
    if expected and secrets.compare_digest(str(entered).encode("utf-8"), expected.encode("utf-8")):
        st.session_state["_sky_cloud_authenticated"] = True
        st.session_state["_sky_cloud_auth_fingerprint"] = hashlib.sha256(expected.encode("utf-8")).hexdigest()
        st.session_state.pop("_sky_cloud_auth_error", None)
    else:
        st.session_state["_sky_cloud_authenticated"] = False
        st.session_state.pop("_sky_cloud_auth_fingerprint", None)
        st.session_state["_sky_cloud_auth_error"] = "That password was not recognized. Please check the shared password with your report coordinator."


def require_cloud_access() -> None:
    expected = cloud_secret("SKY_REPORT_PASSWORD")
    fingerprint = hashlib.sha256(expected.encode("utf-8")).hexdigest() if expected else ""
    saved = str(st.session_state.get("_sky_cloud_auth_fingerprint", ""))
    authenticated = bool(expected and st.session_state.get("_sky_cloud_authenticated") and secrets.compare_digest(saved, fingerprint))
    if authenticated:
        return
    if st.session_state.get("_sky_cloud_authenticated") or "_sky_reports_cloud_session_v1" in st.session_state:
        close_cloud_session()
    st.caption("SKY CENTER ACTIVITY REPORTING")
    st.title("Welcome to SKY Reports")
    st.write("Prepare quarterly center reports and download an editable PowerPoint.")
    if not expected:
        st.info("This reporting site is being prepared. Please contact the report coordinator for access.")
        st.stop()
    st.caption("Enter the shared workspace password from your report coordinator. Each browser session has its own temporary files.")
    with st.form("cloud_sign_in", clear_on_submit=True, enter_to_submit=False):
        st.text_input("Workspace password", type="password", key="_sky_cloud_password", autocomplete="current-password")
        st.form_submit_button("Open reporting workspace", type="primary", on_click=submit_cloud_password)
    if st.session_state.get("_sky_cloud_auth_error"):
        st.error(st.session_state["_sky_cloud_auth_error"])
    st.stop()


def reset_cloud_report_view() -> None:
    keep = {"_sky_cloud_authenticated", "_sky_cloud_auth_fingerprint", "_sky_cloud_password", "_sky_reports_cloud_session_v1"}
    for key in list(st.session_state):
        if key not in keep:
            del st.session_state[key]


def today() -> date:
    try:
        return datetime.now(ZoneInfo("America/Los_Angeles")).date()
    except ZoneInfoNotFoundError:
        return date.today()


def latest_completed() -> tuple[int, int]:
    current = today()
    quarter = (current.month - 1) // 3 + 1
    return (current.year - 1, 4) if quarter == 1 else (current.year, quarter - 1)


def period_label(year: int, quarter: int) -> str:
    return f"Q{quarter} {year}"


def period_range(year: int, quarter: int) -> str:
    first_month = (quarter - 1) * 3 + 1
    start = date(year, first_month, 1)
    next_start = date(year + (quarter == 4), first_month + 3 if quarter < 4 else 1, 1)
    from datetime import timedelta
    end = next_start - timedelta(days=1)
    return f"{start.strftime('%B')} 1 – {end.strftime('%B')} {end.day}, {year}"


def friendly_error(error: Exception) -> str:
    message = str(error)
    if "header" in message.lower() or "mapping.json" in message.lower() or "configured source sheet" in message.lower():
        return "This file does not match the original activity sheet. Choose an unmodified Excel export of that sheet, or refresh the linked sheet."
    if "utf-8" in message.lower():
        return "This text file could not be read. Please use an Excel (.xlsx) export of the original activity sheet."
    if "date" in message.lower() and ("parse" in message.lower() or "format" in message.lower()):
        return "Some event dates could not be read. An Excel (.xlsx) export of the original sheet usually preserves the dates correctly."
    if isinstance(error, (ValueError, OSError)) and message:
        return message
    return "This operation could not finish. Check the working drive and source file, then try again."


def show_error(error: Exception) -> None:
    message = friendly_error(error)
    st.error(message)
    if str(error) and message != str(error):
        with st.expander("More detail"):
            st.text(str(error))


def invalidate_analysis(*, clear_count_inputs: bool = True) -> None:
    st.session_state.pop("report_audit", None)
    st.session_state.pop("analysis_signature", None)
    st.session_state["prepared_downloads"] = {}
    if clear_count_inputs:
        for key in list(st.session_state):
            if key.startswith(("count_value_", "count_reason_")):
                del st.session_state[key]


def flash(message: str, kind: str = "success") -> None:
    st.session_state["report_flash"] = (kind, message)


def source_signature(status: dict) -> str:
    source = status.get("source") or {}
    value = {"source": source.get("sha256"), "path": source.get("path"), "mode": status.get("source_mode"), "decisions": status.get("decisions", [])}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def read_status(app: ReportApplication) -> dict:
    with app.lock:
        result = app.status()
    st.session_state["workspace_status"] = result
    return result


def remember_analysis(app: ReportApplication, audit: dict) -> None:
    status = read_status(app)
    st.session_state["report_audit"] = audit
    st.session_state["analysis_signature"] = source_signature(status)
    st.session_state["prepared_downloads"] = {}


def report_ready(audit: dict | None) -> bool:
    return bool(audit and audit.get("status") == "ready" and not audit.get("blockers") and not audit.get("duplicates"))


def review_export_allowed(audit: dict | None) -> bool:
    return bool(audit and audit.get("review") is True and not audit.get("duplicates") and not audit.get("stale_decisions"))


def review_items(audit: dict | None) -> list[dict]:
    return list((audit or {}).get("review_items") or [])


def rows_for(audit: dict, key: str) -> list[dict]:
    return audit.get(key) or audit.get("provisional_" + key) or []


def totals_for(audit: dict) -> dict:
    return audit.get("totals") or audit.get("provisional_totals") or {}


def zone_name(value: str | None) -> str:
    return str(value or "").lower().removesuffix(" zone").strip()


def entry_count(row: dict) -> int:
    sources = row.get("source_rows")
    return len(sources) if isinstance(sources, list) else int(sources if isinstance(sources, int) else row.get("sessions", 0))


def zone_table(audit: dict) -> list[dict]:
    known_rows, pending = rows_for(audit, "zone_totals"), review_items(audit)
    zones = ["East", "West", "Canada"]
    for row in known_rows + pending:
        name = row.get("zone")
        if name and zone_name(name) not in {zone_name(item) for item in zones}:
            zones.append(str(name))
    result = []
    for name in zones:
        rows = [row for row in known_rows if zone_name(row.get("zone")) == zone_name(name)]
        unclear = [row for row in pending if zone_name(row.get("zone")) == zone_name(name)]
        attendance = sum(int(row.get("participants", 0)) for row in rows)
        result.append({"Zone": name, "Activity entries": sum(entry_count(row) for row in rows) + len(unclear), "Known attendance": attendance, "Report total": "Pending confirmation" if unclear else str(attendance) if report_ready(audit) or review_export_allowed(audit) else "Pending review"})
    totals = totals_for(audit)
    result.append({"Zone": "All zones", "Activity entries": len(audit.get("included_rows", [])) + len(pending), "Known attendance": totals.get("participants", 0), "Report total": str(totals.get("participants", 0)) if report_ready(audit) else "Pending"})
    return result


def center_table(audit: dict) -> list[dict]:
    pending = review_items(audit)
    grouped = {}
    for row in rows_for(audit, "center_rows"):
        key = (row.get("center"), row.get("zone"), row.get("activity"))
        grouped[key] = {"Center": str(row.get("center") or "—"), "Zone": str(row.get("zone") or "—"), "Program": str(row.get("activity") or "—"), "Activity entries": entry_count(row), "Known attendance": row.get("participants", 0), "Status": "Included"}
    for item in pending:
        key = (item.get("center"), item.get("zone"), item.get("activity"))
        row = grouped.setdefault(key, {"Center": str(item.get("center") or "—"), "Zone": str(item.get("zone") or "—"), "Program": str(item.get("activity") or "—"), "Activity entries": 0, "Known attendance": 0, "Status": "Count pending"})
        row["Activity entries"] += 1
        row["Status"] = "Count pending"
    return sorted(grouped.values(), key=lambda row: (row["Zone"], row["Center"], row["Program"]))


def owned_file(app: ReportApplication, path: Path) -> bytes:
    app.ensure_workspace()
    resolved = path.resolve()
    if not resolved.is_relative_to(app.workspace) or not resolved.is_file():
        raise ValueError("This saved report is no longer available. Create it again from the current source.")
    if resolved.stat().st_size > 30 * 1024 * 1024:
        raise ValueError("This file is too large for a browser download. Use the saved copy in the working folder.")
    return resolved.read_bytes()


def prepare_download(app: ReportApplication, year: int, quarter: int, kind: str) -> None:
    previous = st.session_state.get("report_audit")
    with app.lock:
        status = app.status()
        if st.session_state.get("analysis_signature") != source_signature(status):
            latest = app.service.analyze(year, quarter)
            remember_analysis(app, latest)
            flash("The source or a saved confirmation changed. Review the updated counts before preparing a download.", "warning")
            st.rerun()
        result = app.export({"year": year, "quarter": quarter, "type": kind})
        path = app.files.get(result["file_id"])
        if path is None:
            raise ValueError("The report was created, but its download is unavailable. Try preparing it again.")
        data = owned_file(app, path)
        current = app.status()
    st.session_state["workspace_status"] = current
    st.session_state.setdefault("prepared_downloads", {})[kind] = {"data": data, "name": result["name"], "status": result.get("status"), "source_signature": source_signature(current)}
    if previous is not None:
        st.session_state["report_audit"] = previous


def download_widget(kind: str, label: str, *, primary: bool = False, key_suffix: str = "") -> None:
    saved = st.session_state.get("prepared_downloads", {}).get(kind)
    if saved:
        mime = mimetypes.guess_type(saved["name"])[0] or "application/octet-stream"
        st.download_button(label, data=saved["data"], file_name=saved["name"], mime=mime, key=f"download_{kind}{key_suffix}", type="primary" if primary else "secondary", on_click="ignore", width="stretch")


def display_summary(audit: dict) -> None:
    ready, review = report_ready(audit), review_export_allowed(audit)
    pending = review_items(audit)
    if ready:
        if audit.get("incomplete_current_quarter"):
            st.success("Ready as a partial-quarter report. Submitted attendance totals reconcile across the centers and zones.")
        else:
            st.success("Ready to report. Attendance totals reconcile across the centers and zones.")
    elif review:
        noun = "entry needs" if len(pending) == 1 else "entries need"
        st.warning(f"{len(pending)} attendance {noun} confirmation. You can still download a review report with affected totals marked pending.")
    else:
        st.error("Some source items need attention. Final totals and the PowerPoint remain unavailable until they are resolved.")
    total = totals_for(audit)
    eligible = len(audit.get("included_rows", [])) + len(pending)
    centers = {(row.get("zone"), row.get("center")) for row in audit.get("included_rows", []) + pending if row.get("center")}
    col1, col2, col3 = st.columns(3)
    col1.metric("Total attendance" if ready else "Known attendance", f"{total.get('participants', 0):,}" if total else "—")
    col2.metric("Activity entries", f"{eligible:,}")
    col3.metric("Centers", f"{len(centers):,}")
    if pending:
        st.caption(f"Activity entries include {len(pending)} awaiting an attendance confirmation.")
    st.caption("Attendance instances, not unique people. Known attendance excludes entries awaiting confirmation. Zero does not establish that no other activity took place.")
    st.subheader("Zone totals")
    st.dataframe(zone_table(audit), hide_index=True, width="stretch")
    with st.expander("See the center and program breakdown"):
        detail = center_table(audit)
        if detail:
            st.dataframe(detail, hide_index=True, width="stretch")
        else:
            st.info("No eligible activities were found in the selected quarter.")
    count_rows = {item.get("source_row") for item in pending}
    other_issues = [item for item in audit.get("blockers", []) if item.get("source_row", item.get("source", {}).get("row_number")) not in count_rows]
    if audit.get("duplicates"):
        st.error("Possible duplicate activities need review. The full audit lists their source rows; no duplicate is removed automatically.")
    for item in other_issues[:8]:
        row = item.get("source_row", item.get("source", {}).get("row_number"))
        prefix = f"Source row {row}: " if row is not None else ""
        st.warning(prefix + str(item.get("message") or "This source item needs review."))
    if len(other_issues) > 8:
        st.caption("Additional source items are listed in the full audit download.")


def display_count_review(app: ReportApplication, audit: dict, year: int, quarter: int) -> None:
    items = review_items(audit)
    if not items:
        return
    st.subheader("Confirm unclear attendance")
    st.caption("Check with the center lead first. A confirmation changes the local report only; the original sheet stays unchanged.")
    for item in items:
        identifier = str(item.get("semantic_id") or "")
        row = item.get("source_row")
        with st.form(f"count_form_{identifier or row}", enter_to_submit=False):
            st.text(f"{item.get('center') or 'Center not specified'} · {item.get('zone') or 'Zone not specified'}")
            st.caption(f"{item.get('activity') or 'Activity'} · {item.get('sheet') or 'Source'} · row {row}")
            st.caption("Original attendance entry")
            st.text(str(item.get("raw_count") if item.get("raw_count") is not None else "Blank"))
            left, right = st.columns([1, 2])
            count = left.number_input("Confirmed attendance", min_value=0, max_value=1_000_000_000, value=None, step=1, placeholder="Enter a confirmed count", key=f"count_value_{identifier or row}")
            reason = right.text_input("Reason for confirmation", placeholder="For example, who confirmed it and what the count includes", max_chars=2000, key=f"count_reason_{identifier or row}")
            submitted = st.form_submit_button("Save confirmed count", type="primary", disabled=not identifier)
            if not identifier:
                st.info("Analyze the source again before confirming this entry.")
            if submitted:
                if count is None:
                    st.error("Enter the confirmed whole-number attendance. No count has been selected for you.")
                elif not reason.strip():
                    st.error("Add a reason explaining how this attendance was confirmed.")
                else:
                    try:
                        with st.spinner("Saving the confirmation and checking totals…"):
                            with app.lock:
                                updated = app.service.confirm_count(year, quarter, int(row), int(count), reason.strip(), expected_semantic_id=identifier)
                            remember_analysis(app, updated)
                        flash("Count confirmation saved. The original sheet was not changed.")
                        st.rerun()
                    except Exception as error:
                        show_error(error)


def display_saved_confirmations(app: ReportApplication, audit: dict) -> None:
    applied, stale = audit.get("decisions", []), audit.get("stale_decisions", [])
    if not applied and not stale:
        return
    with st.expander("Saved count confirmations"):
        st.caption("A confirmation can be removed if it was entered in error or the original source changed. The reason is retained with the report history.")
        entries = [(entry, False) for entry in applied] + [(entry, True) for entry in stale]
        for entry, is_stale in entries:
            identity = entry.get("original_identity", {}) if is_stale else entry.get("identity", {})
            decision_id = str(entry.get("decision_id") if is_stale else entry.get("id"))
            with st.form(f"undo_{decision_id}", enter_to_submit=False):
                st.text(f"{identity.get('center') or 'Center'} · row {identity.get('row_number', entry.get('source_row', '—'))}")
                if is_stale:
                    st.warning("The source changed after this confirmation. Remove it, then review the current entry.")
                else:
                    st.text(f"Confirmed attendance: {entry.get('participants', '—')}")
                    st.text(str(entry.get("reason") or ""))
                reason = st.text_input("Reason for removing this confirmation", max_chars=2000, key=f"undo_reason_{decision_id}")
                submitted = st.form_submit_button("Remove confirmation")
                if submitted:
                    if not reason.strip():
                        st.error("Explain why this confirmation should be removed.")
                    else:
                        try:
                            with st.spinner("Removing the confirmation…"):
                                with app.lock:
                                    updated = app.service.revoke_count(decision_id, reason.strip())
                                remember_analysis(app, updated)
                            flash("Confirmation removed. Review the current source entry before finalizing.")
                            st.rerun()
                        except Exception as error:
                            show_error(error)


def display_downloads(app: ReportApplication, audit: dict | None, year: int, quarter: int) -> None:
    st.header("3. Download your report")
    if not audit:
        st.caption("Your PowerPoint and supporting files will appear after the quarter has been analyzed.")
        st.button("Prepare PowerPoint", disabled=True, type="primary", key="prepare_disabled")
        return
    ready, review = report_ready(audit), review_export_allowed(audit)
    partial = ready and bool(audit.get("incomplete_current_quarter"))
    if ready or review:
        if review:
            st.caption("The review PowerPoint shows unclear attendance and affected totals as pending. It is not a final report.")
        elif partial:
            st.caption("Partial-quarter report: submitted activities so far, with reconciled attendance. It does not represent a completed quarter.")
        else:
            st.caption("Editable PowerPoint with the quarterly summary and center details.")
        saved = st.session_state.get("prepared_downloads", {}).get("pptx")
        label = "Download review PowerPoint" if review else "Download partial-quarter PowerPoint" if partial else "Download PowerPoint"
        prepare_label = "Prepare review PowerPoint" if review else "Prepare partial-quarter PowerPoint" if partial else "Prepare PowerPoint"
        if not saved:
            if st.button(prepare_label, type="primary", key="prepare_pptx", width="stretch"):
                try:
                    with st.spinner("Preparing your PowerPoint…"):
                        prepare_download(app, year, quarter, "pptx")
                    flash("Your partial-quarter PowerPoint is ready. Use the download button to save it." if partial else "Your PowerPoint is ready. Use the download button to save it.")
                    st.rerun()
                except Exception as error:
                    show_error(error)
        download_widget("pptx", label, primary=True)
    else:
        st.info("Resolve the source issues above before preparing a PowerPoint. You can download the full audit below.")
    with st.expander("Supporting files"):
        st.caption("Optional: center totals, included activity entries, the full source audit and a comparison with the reference presentation.")
        if not ready:
            st.caption("CSV files contain known valid entries only while any attendance or source issue remains unresolved. Their filenames and report-status column identify them as provisional.")
        options = [("centers_csv", "Center totals (CSV)"), ("rows_csv", "Included activities (CSV)"), ("audit_json", "Full source audit (JSON)"), ("comparison_txt", "Reference comparison (TXT)")]
        for kind, label in options:
            left, right = st.columns([3, 2])
            left.text(label)
            cached = st.session_state.get("prepared_downloads", {}).get(kind)
            if cached:
                with right:
                    download_widget(kind, "Download", key_suffix="_support")
            elif right.button("Prepare file", key=f"prepare_{kind}", width="stretch", disabled=kind != "audit_json" and not (ready or review)):
                try:
                    with st.spinner("Preparing the supporting file…"):
                        prepare_download(app, year, quarter, kind)
                    st.rerun()
                except Exception as error:
                    show_error(error)
    if _CLOUD_MODE:
        st.caption("Downloads use your browser’s usual download location. Copies in this online workspace are temporary; download the files you need before leaving.")
    else:
        st.caption("Downloads use your browser’s usual download location. A saved copy also remains in the reporting workspace.")


def display_history(app: ReportApplication) -> None:
    with st.expander("Work in this session" if _CLOUD_MODE else "Recent work and saved reports"):
        try:
            with app.lock:
                history = app.service.history()
        except Exception as error:
            show_error(error)
            return
        if not history:
            st.caption("No reports have been created in this workspace yet.")
            return
        labels = {"analyze": "Quarter analyzed", "refresh_sources": "Linked sources refreshed", "refresh_failed": "Refresh needs attention", "import_source": "Source file loaded", "confirm_count": "Count confirmed", "revoke_count": "Confirmation removed", "export": "File prepared", "export_csv": "CSV prepared", "export_pptx": "PowerPoint prepared", "export_report": "Report prepared", "export_audit_json": "Audit prepared", "export_comparison_txt": "Comparison prepared"}
        summary = []
        for entry in reversed(history[-15:]):
            period = entry.get("period") or entry
            selected = period_label(period["year"], period["quarter"]) if period.get("year") and period.get("quarter") else "—"
            raw_status = str(entry.get("status") or "")
            status = "Review needed" if "review" in raw_status or "blocked" in raw_status else "Ready" if raw_status == "ready" else raw_status.replace("_", " ") or "Saved"
            timestamp = str(entry.get("at") or entry.get("created_at") or "")
            try:
                parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                timestamp = parsed.astimezone().strftime("%b %d, %Y · %I:%M %p")
            except ValueError:
                pass
            summary.append({"When": timestamp, "Action": labels.get(entry.get("action"), str(entry.get("action") or "Saved work").replace("_", " ")), "Quarter": selected, "Status": status})
        st.dataframe(summary, hide_index=True, width="stretch")
        files = []
        seen = set()
        for entry in reversed(history):
            raw_path = entry.get("path")
            if not raw_path or raw_path in seen:
                continue
            path = Path(raw_path)
            if not path.is_absolute() or path.suffix.lower() not in (".pptx", ".csv", ".json", ".txt"):
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(app.workspace) or not resolved.is_file():
                continue
            seen.add(raw_path)
            files.append(path)
        if files:
            chosen = st.selectbox("Previously saved file", options=[str(path) for path in files[:20]], format_func=lambda value: Path(value).name, key="history_file_choice")
            if st.button("Open saved download", key="load_history_file"):
                try:
                    with app.lock:
                        content = owned_file(app, Path(chosen))
                    st.session_state["saved_history_download"] = {"path": chosen, "data": content, "name": Path(chosen).name}
                except Exception as error:
                    show_error(error)
            saved = st.session_state.get("saved_history_download")
            if saved and saved.get("path") == chosen:
                st.download_button("Download saved file", data=saved["data"], file_name=saved["name"], mime=mimetypes.guess_type(saved["name"])[0] or "application/octet-stream", on_click="ignore", key="history_download")


def main() -> None:
    bundled_project = Path(__file__).resolve().parent
    project = bundled_project if globals().get("_SKY_REPORT_CLOUD_ENTRY") else Path(os.environ.get("SKY_REPORT_PROJECT", str(bundled_project))).absolute()
    if _CLOUD_MODE:
        require_cloud_access()
        source_ids = {"sheet_id": cloud_secret("SKY_REPORT_SHEET_ID").strip(), "reference_presentation_id": cloud_secret("SKY_REPORT_REFERENCE_ID").strip()}
        if not all(source_ids.values()):
            close_cloud_session()
            st.title("SKY Quarterly Reports")
            st.info("The reporting sources have not been connected yet. Please contact your report coordinator.")
            st.stop()
        try:
            from cloud_runtime import prepare_session
            cloud_session = prepare_session(project, st.session_state, source_ids=source_ids)
            if st.session_state.get("_sky_cloud_session_id") != cloud_session.session_id:
                reset_cloud_report_view()
                st.session_state["_sky_cloud_session_id"] = cloud_session.session_id
            project = Path(cloud_session.project_dir)
            workspace_text = str(cloud_session.workspace)
        except Exception:
            st.title("SKY Quarterly Reports")
            st.info("Your private reporting session could not be opened. Please try again or contact your report coordinator.")
            st.stop()
    else:
        workspace_text = os.environ.get("SKY_REPORT_WORKSPACE", "")
    if not workspace_text:
        st.title("SKY Quarterly Reports")
        st.info("Start this workspace using the SKY Reports launcher and choose its working folder first.")
        st.stop()
    try:
        app = application(str(project), str(Path(workspace_text).absolute()), cloud=_CLOUD_MODE)
        # Status is read-only. It detects source/decision changes in another
        # window without refreshing the network source or creating an analysis.
        status = read_status(app)
    except Exception as error:
        st.title("SKY Quarterly Reports")
        show_error(error)
        st.stop()
    if st.session_state.get("report_audit") and st.session_state.get("analysis_signature") != source_signature(status):
        invalidate_analysis()
        flash("The source or a saved confirmation changed. Analyze the quarter again before downloading a report.", "warning")
    default_year, default_quarter = latest_completed()
    st.session_state.setdefault("report_year", default_year)
    st.session_state.setdefault("report_quarter", default_quarter)
    with st.sidebar:
        st.title("SKY Reports")
        st.caption("Quarterly center activity")
        st.divider()
        st.subheader("Reporting period")
        st.number_input("Year", min_value=2000, max_value=2100, step=1, key="report_year", on_change=invalidate_analysis)
        st.selectbox("Quarter", options=[1, 2, 3, 4], format_func=lambda quarter: {1: "Q1 · January–March", 2: "Q2 · April–June", 3: "Q3 · July–September", 4: "Q4 · October–December"}[quarter], key="report_quarter", on_change=invalidate_analysis)
        year, quarter = int(st.session_state["report_year"]), int(st.session_state["report_quarter"])
        st.caption(period_range(year, quarter))
        st.divider()
        st.subheader("Source")
        source = status.get("source") or {}
        source_available = status.get("status") == "ready"
        source_mode = status.get("source_mode", "google")
        st.caption("Uploaded activity file" if source_mode == "local_upload" else "Linked activity sheet")
        if source_available:
            st.text(Path(source.get("path") or "Activity sheet").name)
            if status.get("last_refresh") and source_mode != "local_upload":
                st.caption("Last refresh: " + str(status["last_refresh"])[:16].replace("T", " ") + " UTC")
        else:
            st.caption("Load a source to begin.")
        with st.expander("Files and privacy"):
            if _CLOUD_MODE:
                st.caption("Original Google documents stay unchanged. Your uploads, confirmations and history are separate from other browser sessions.")
                st.caption("Session files are temporary and may be cleared after inactivity, when the session ends, or when the app restarts. Download the files you need before leaving.")
            else:
                st.caption("Original Google documents stay unchanged. Source copies, confirmations and saved reports remain in the selected working folder.")
                st.text(str(app.workspace))
                st.caption("Keep the connected working drive available while using this workspace.")
        if _CLOUD_MODE:
            st.button("Sign out", key="cloud_sign_out", on_click=close_cloud_session)
        st.divider()
        st.caption("Foundation, Initiations and Introspection 1, 2 and 3 are included. Other topics are excluded.")
    st.caption("CENTER ACTIVITY REPORTING")
    st.title("Quarterly reports")
    st.write("Load your activity data, check the attendance, and download a PowerPoint.")
    if _CLOUD_MODE:
        st.caption("Private temporary session. Your uploads and confirmations are not shared with other sessions. Download needed reports before leaving.")
    st.caption(f"{period_label(year, quarter)} · {period_range(year, quarter)}")
    current = today()
    current_quarter = (current.month - 1) // 3 + 1
    if (year, quarter) == (current.year, current_quarter):
        st.warning("This quarter is still in progress. Its report will be partial.")
    elif (year, quarter) > (current.year, current_quarter):
        st.warning("This quarter has not started. Future submissions do not establish completed activity.")
    message = st.session_state.pop("report_flash", None)
    if message:
        getattr(st, message[0])(message[1])
    with st.container(border=True):
        st.header("1. Load your activity data")
        st.caption("Refresh the linked activity sheet, or load an Excel export of the original sheet.")
        left, right = st.columns([2, 3])
        if left.button("Refresh linked sheet", type="primary", width="stretch", key="refresh_source"):
            invalidate_analysis()
            try:
                with st.spinner("Getting the latest submitted activities…"):
                    with app.lock:
                        result = app.service.refresh_sources()
                    read_status(app)
                if result.get("status") != "refreshed":
                    st.session_state["refresh_failed"] = True
                    st.session_state["saved_source_accepted"] = False
                    flash("The linked files could not be refreshed. Upload a current export, or explicitly choose the saved source below.", "warning")
                else:
                    st.session_state["refresh_failed"] = False
                    st.session_state["saved_source_accepted"] = True
                    flash("The linked sources are refreshed. Analyze the selected quarter to review its attendance.")
                st.rerun()
            except Exception as error:
                st.session_state["refresh_failed"] = True
                st.session_state["saved_source_accepted"] = False
                show_error(error)
        if source_available:
            right.caption("A saved source is available. Refresh it above to include the latest changes, or analyze the saved copy.")
        else:
            right.caption("The report uses event dates to select this quarter, not submission dates.")
        with st.expander("Use an Excel or CSV file instead"):
            uploaded = st.file_uploader("Choose the original activity-sheet export", type=["xlsx", "csv", "tsv"], accept_multiple_files=False, key="source_upload", help="Excel (.xlsx) is recommended because it preserves source dates. Maximum 25 MiB.")
            if st.button("Load this file", disabled=uploaded is None, key="import_source"):
                invalidate_analysis()
                try:
                    if uploaded is None:
                        raise ValueError("Choose an activity file first.")
                    if uploaded.size > MAX_UPLOAD_BYTES:
                        raise ValueError("Choose a file no larger than 25 MiB.")
                    with st.spinner("Reading the activity file…"):
                        with app.lock:
                            app.service.import_source(uploaded.getvalue(), uploaded.name)
                        fresh_status = read_status(app)
                    st.session_state["refresh_failed"] = False
                    st.session_state["saved_source_accepted"] = True
                    if fresh_status.get("status") != "ready":
                        flash("The file was loaded, but its columns or dates need attention. Use an unmodified Excel export of the original activity sheet.", "warning")
                    else:
                        flash("Your file is loaded. Analyze the selected quarter to review its attendance.")
                    st.rerun()
                except Exception as error:
                    show_error(error)
        failed_refresh = st.session_state.get("refresh_failed", False)
        if failed_refresh:
            st.warning("The latest refresh did not succeed. A saved copy must be chosen explicitly before it can be analyzed.")
            if source_available and st.button("Use the existing saved source", key="accept_saved_source"):
                st.session_state["saved_source_accepted"] = True
                flash("The next analysis will use the existing saved source, not a successful new refresh.", "info")
                st.rerun()
        if not source_available and status.get("message"):
            st.warning(friendly_error(ValueError(str(status["message"]))))
        analyze_allowed = source_available and (not failed_refresh or st.session_state.get("saved_source_accepted", False))
        if st.button("Analyze this quarter", disabled=not analyze_allowed, key="analyze_quarter", width="stretch"):
            invalidate_analysis()
            try:
                with st.spinner("Checking the quarter and reconciling attendance…"):
                    with app.lock:
                        audit = app.service.analyze(year, quarter)
                    remember_analysis(app, audit)
            except Exception as error:
                show_error(error)
    st.divider()
    st.header("2. Review the attendance")
    audit = st.session_state.get("report_audit")
    if audit:
        display_summary(audit)
        display_count_review(app, audit, year, quarter)
        display_saved_confirmations(app, audit)
    else:
        st.info("Load a source and analyze the selected quarter. Your attendance summary and any unclear counts will appear here.")
    st.divider()
    display_downloads(app, audit, year, quarter)
    st.divider()
    display_history(app)
    st.caption("Figures represent submitted attendance instances, not unique people or a complete count of all organizational activity.")


main()
