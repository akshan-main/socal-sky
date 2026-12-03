"""Community Cloud entry point for the quarterly reporting app only."""
from pathlib import Path
import runpy
import sys

sys.dont_write_bytecode = True
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) in sys.path:
    sys.path.remove(str(APP_DIR))
sys.path.insert(0, str(APP_DIR))

runpy.run_path(
    str(APP_DIR / "streamlit_app.py"),
    run_name="__main__",
    init_globals={"_SKY_REPORT_CLOUD_ENTRY": True},
)
