# SOCAL SKY projects

## Quarterly reporting website

The reporting app turns center activity submissions into editable PowerPoint
reports for East, West, and Canada. Select a quarter, generate the results,
review the activity analysis, and save the PowerPoint. The website also shows
historical attendance, comparisons between centers, and submission coverage.

Deploy `quarterly_reports/cloud_app.py` on Streamlit Community Cloud with Python
3.12. Read the [reporting deployment guide](quarterly_reports/README.md) and
configure the source IDs in Cloud Secrets.

The reporting folder has its own dependencies and tests. It does not install or
run the subtitle models below.

## Subtitle pipeline
Translated timestamped subtitle generation for authorized SOCAL SKY video content.

See [PHASE1.md](PHASE1.md) for the full design spec.

For a Google Colab session with a T4 GPU, run `colab_socal.py`.

## Quick start

```bash
# 1. Install ffmpeg (system dependency)
brew install ffmpeg   # macOS
# apt-get install ffmpeg   # Linux

# 2. Python deps
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. Drop an authorized video into data/input/
cp /path/to/your/video.mp4 data/input/

# 4. Run with the passthrough translator (no model download needed)
python -m src.main data/input/video.mp4 --translator passthrough

# 5. Or run with IndicTrans2 (downloads ~4GB model on first run)
python -m src.main data/input/video.mp4 --translator indictrans2
```

Outputs land in `outputs/<video_id>.{ta,en}.{srt,vtt,txt}`, plus a
`<video_id>.review.csv` (side-by-side Tamil/English with timing + flags) and a
`<video_id>.segments.json` source-of-truth file.

## Translators

- `passthrough` — copies Tamil text into the English column for pipeline smoke
  tests without loading a translation model.
- `indictrans2` — AI4Bharat IndicTrans2 (1B). Local, no API.
- `llm` — placeholder for an OpenAI/Anthropic-compatible API translator.
  Disabled by default to honor the "no API cost" constraint in PHASE1.md.

Add new translators by subclassing `src.translation.base.Translator`.

## Re-running

The pipeline is cached by content hash. Editing the merger or translator and
re-running will only re-do the affected stage. To force a fresh run, delete
the relevant `cache/<audio_hash>/` directory.

## Layout

See [PHASE1.md §Recommended repository structure](PHASE1.md).
