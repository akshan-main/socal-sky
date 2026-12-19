# SKY quarterly reports

Select a quarter and choose **Generate quarterly report**. The app reads the
linked activity sheet, calculates the quarter's results, and prepares an editable
PowerPoint. Review the results, then choose **Save PowerPoint**.

The analysis covers East, West, and Canada, with Foundation, Initiations,
and Introspection 1, 2, and 3. It shows zone and program totals, center
breakdowns, source coverage, and entries that need review. Other topics are
excluded. Written highlights summarize the selected source entries and their
review status.

After generating a quarter, open the historical views to explore up to eight
quarters from the same activity sheet. The trend shows reported attendance
alongside coverage. The center comparison shows attendance and activity entries
side by side. Changes use consecutive quarters with comparable records. A
decrease describes attendance reported by that center during those periods.

For a submission check, enter the centers expected to report for the selected
quarter. A dated activity entered for the center counts as a submission even
when its program falls outside the attendance report. Without an expected list,
earlier submissions can identify centers to follow up with. Historical views
appear in the website. The editable PowerPoint covers the selected quarter.
All figures are calculated in Python from the spreadsheet using the reporting
rules. The reporting app runs with Streamlit and requires no model or AI account.

Counts represent submitted attendance instances, not unique people. An unclear
count stays pending until someone confirms it with a reason. Current-quarter
PowerPoint and CSV exports are explicitly marked partial. The original Google
documents remain unchanged.

## Deploy to Streamlit Community Cloud

Use these settings:

| Setting | Value |
| --- | --- |
| Repository | `akshan-main/socal-sky` |
| Branch | `main` |
| Main file path | `quarterly_reports/cloud_app.py` |
| Python | `3.12` |

In **Advanced settings > Secrets**, enter the two settings from
[the secrets example](.streamlit/secrets.example.toml), replacing the placeholders.
The sheet ID is the part between `/d/` and `/edit` in the activity-sheet URL.
The reference ID is the corresponding part of the presentation URL. Configure
both source IDs to connect the reporting workspace to those documents.

Select **Deploy**. Open the app URL, select the reporting quarter, and choose
**Generate quarterly report**. The hosted app requires no local Python installation.

Google documents must permit downloading from the server. If the linked sheet
cannot be read, open **Use a spreadsheet file instead** and load an XLSX, CSV,
or TSV export with the original headers. Excel exports preserve dates most reliably.
A failed refresh does not silently use an older copy; using saved data requires
an explicit choice. An uploaded file remains the active source until changed.

## Only this reporting interface runs

The entry point imports reporting modules from this folder. Its adjacent
`requirements.txt` contains Streamlit only; it does not install or import the
subtitle pipeline's Whisper, Torch, Transformers, or translation backends.
No repository file browser, subtitle page, or automatic `pages/` directory is
included. The old subtitle project remains a separate part of this repository.

Community Cloud checks out the repository, including its other source files;
this is application and dependency isolation rather than a partial Git checkout.
See Streamlit's [file organization](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/file-organization)
and [dependency selection](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/app-dependencies).

## Hosted files are temporary

Each browser session gets its own workspace, source copies, confirmations,
history, and prepared files. They are not shared with another browser session.
Starting a new session, an expired session, or a server restart can remove them. Download
reports and supporting files before leaving. This edition does not promise
persistent team-wide storage or a shared approval history.

Linked source IDs are configured through Cloud Secrets. Real source
workbooks, source responses, generated reports, email metadata, local drive
paths, and credentials are excluded from this application directory. The
PowerPoint asset contains the approved editable formatting with example data
removed. Tests use synthetic records.

## Run locally for development

From the repository root, using an isolated environment:

```sh
python -m pip install -r quarterly_reports/requirements.txt
python -m streamlit run quarterly_reports/cloud_app.py
```

Put development secrets in the root `.streamlit/secrets.toml`, which is ignored
by Git. Keep environments, test fixtures, and caches outside the source tree.

Run reporting tests without collecting the subtitle project's tests:

```sh
cd quarterly_reports
python -B -m unittest discover -s tests
```

The GitHub workflow uses Python 3.12 and this reporting-only command. It checks
source normalization, review decisions, immutable exports, editable PowerPoint
generation, direct access, and cloud session isolation.
