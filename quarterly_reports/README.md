# SKY quarterly reports

Prepare an editable quarterly PowerPoint from the center activity sheet.
The interface has three steps: load the sheet, review attendance, and download
the report. It includes East, West, and Canada, with Foundation, Initiations,
and Introspection 1, 2, and 3. Other topics are excluded.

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

In **Advanced settings > Secrets**, enter the three settings from
[the secrets example](.streamlit/secrets.example.toml), replacing the placeholders.
The sheet ID is the part between `/d/` and `/edit` in the activity-sheet URL.
The reference ID is the corresponding part of the presentation URL. Use a
strong shared workspace password and give it privately to report coordinators.
The app stays closed until a password and valid source IDs are configured.

Select **Deploy**. Gopal can then open the app URL, enter the shared password,
refresh the sheet or upload its original export, and prepare a report.
He does not need to install Python on his computer to use the hosted page.

Google documents must permit downloading from the server. If refresh cannot
access them, upload an XLSX, CSV, or TSV export with the original headers.
Use the original Excel export when possible so dates remain intact.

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
Signing out, an expired session, or a server restart can remove them. Download
reports and supporting files before leaving. This edition does not promise
persistent team-wide storage or a shared approval history.

Google IDs and passwords are configured through Cloud Secrets. Real source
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
generation, authentication, and cloud session isolation.
