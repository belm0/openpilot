import raylib_nb as rl
from openpilot.selfdrive.ui.promaster_welcome import OPT_IN, PANEL, PATH_COLOR, TITLE, TOGGLE, draw_line, set_welcome_seen, welcome_seen
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.widgets.button import SmallCircleIconButton
from openpilot.system.ui.widgets.label import UnifiedLabel
from openpilot.system.ui.widgets.nav_widget import NavWidget

MARGIN = 24
FONT_SIZE = 28
TEXT_COLOR = rl.Color(255, 255, 255, int(255 * 0.9))


class PromasterWelcomePage(NavWidget):
  def __init__(self):
    super().__init__()
    self.seen = welcome_seen()
    # called for the button and swipe away, but not when popped by going onroad
    self.set_back_callback(self._on_seen)

    self._title = UnifiedLabel(TITLE, font_size=30, font_weight=FontWeight.BOLD)
    self._font = gui_app.font(FontWeight.ROMAN)
    self._settings_icon = gui_app.texture("icons_mici/settings.png", 40, 40)  # same as home
    self._continue_btn = SmallCircleIconButton(gui_app.texture("icons_mici/setup/driver_monitoring/dm_check.png", 42, 42))
    self._continue_btn.set_click_callback(self.dismiss)
    self._continue_btn.set_touch_valid_callback(lambda: self.enabled and not self.is_dismissing)

  def _on_seen(self):
    set_welcome_seen()
    self.seen = True

  def _render(self, rect: rl.Rectangle):
    btn = self._continue_btn.rect
    self._title.render(rl.Rectangle(rect.x + MARGIN, rect.y + 28, rect.width - MARGIN * 2, 40))
    x = draw_line([OPT_IN], rect.x + MARGIN, rect.y + 92, self._font, FONT_SIZE, TEXT_COLOR)
    draw_line([self._settings_icon, PANEL], x, rect.y + 92, self._font, FONT_SIZE, PATH_COLOR)
    draw_line([TOGGLE], rect.x + MARGIN, rect.y + 138, self._font, FONT_SIZE, PATH_COLOR)
    self._continue_btn.render(rl.Rectangle(rect.x + rect.width - btn.width - 8, rect.y + rect.height - btn.height - 8, btn.width, btn.height))
