"""open-fp on the UNO Q (§9.1): MCU frames -> pipeline -> web UI on :7000. Glue only."""
from pathlib import Path

from arduino.app_bricks.web_ui import WebUI
from arduino.app_utils import App, Bridge

from open_fp.app import Core
from open_fp.board import BoardLink, seed_config
from open_fp.web import register

# Inside the app container the app folder is /app; tools/deploy.sh never touches app/data.
DATA_DIR = Path(__file__).resolve().parent.parent / "data"

seed_config(DATA_DIR)
core = Core(DATA_DIR)
ui = WebUI()                      # serves ../assets on 0.0.0.0:7000 (VERIFIED.md #4)
register(ui, core)
link = BoardLink(core, ui, Bridge)
ui.expose_api("POST", "/api/mcu/reconfigure", link.reconfigure)
link.attach()
print(f"open-fp: data in {DATA_DIR}, UI on :7000")

App.run(user_loop=link.step)
