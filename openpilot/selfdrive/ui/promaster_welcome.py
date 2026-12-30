import raylib_nb as rl
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import FONT_SCALE
from openpilot.system.ui.lib.text_measure import measure_text_cached

# Increment to show the welcome page again on every device
WELCOME_VERSION = "1"

TITLE = "help improve the ProMaster fork!"
OPT_IN = "opt-in at"
PANEL = "> Developer >"
TOGGLE = "ProMaster community upload"
PATH_COLOR = rl.Color(255, 179, 71, 255)


def welcome_seen() -> bool:
  return ui_state.params.get("PromasterWelcomeVersion") == WELCOME_VERSION


def set_welcome_seen():
  ui_state.params.put("PromasterWelcomeVersion", WELCOME_VERSION, block=True)


def line_width(items: list[str | rl.Texture], font: rl.Font, font_size: int) -> float:
  space = measure_text_cached(font, " ", font_size).x
  return sum(measure_text_cached(font, i, font_size).x if isinstance(i, str) else i.width for i in items) + space * (len(items) - 1)


def draw_line(items: list[str | rl.Texture], x: float, y: float, font: rl.Font, font_size: int, color: rl.Color) -> float:
  """Draws text and icons left to right, with icons centered on the text. Returns x for the next item."""
  space = measure_text_cached(font, " ", font_size).x
  for item in items:
    if isinstance(item, str):
      rl.draw_text_ex(font, item, rl.Vector2(x, y), font_size, 0, color)
      x += measure_text_cached(font, item, font_size).x + space
    else:
      rl.draw_texture_ex(item, rl.Vector2(x, y + (font_size * FONT_SCALE - item.height) / 2), 0.0, 1.0, color)
      x += item.width + space
  return x
