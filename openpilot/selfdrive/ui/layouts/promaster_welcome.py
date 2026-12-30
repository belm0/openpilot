import raylib_nb as rl
from openpilot.selfdrive.ui.promaster_welcome import OPT_IN, PANEL, PATH_COLOR, TITLE, TOGGLE, draw_line, line_width, set_welcome_seen, welcome_seen
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import FontWeight, TextAlignment, TextAlignmentVertical, gui_app
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.button import Button, ButtonStyle
from openpilot.system.ui.widgets.label import Label

MARGIN = 165
BUTTON_MARGIN = 45
BUTTON_HEIGHT = 160
FONT_SIZE = 68


class PromasterWelcomePage(Widget):
  def __init__(self):
    super().__init__()
    self.seen = welcome_seen()

    self._title = Label(TITLE, font_size=100, font_weight=FontWeight.BOLD, text_alignment=TextAlignment.CENTER,
                        text_alignment_vertical=TextAlignmentVertical.TOP)
    self._font = gui_app.font(FontWeight.MEDIUM)
    self._settings_icon = gui_app.texture("images/button_settings.png", 200, 117)  # same as the sidebar
    self._continue_btn = Button("Continue", button_style=ButtonStyle.PRIMARY, click_callback=self._on_continue)

  def _on_continue(self):
    set_welcome_seen()
    self.seen = True
    gui_app.pop_widget()

  def _update_state(self):
    super()._update_state()
    # never cover the driving view, the main layout shows this again when offroad
    if ui_state.started:
      gui_app.pop_widget()

  def _render(self, rect: rl.Rectangle):
    rl.draw_rectangle_rec(rect, rl.BLACK)
    self._title.render(rl.Rectangle(rect.x + MARGIN, rect.y + 165, rect.width - MARGIN * 2, 120))
    path = [self._settings_icon, PANEL, TOGGLE]
    for items, y, color in (([OPT_IN], 360, rl.WHITE), (path, 530, PATH_COLOR)):
      x = rect.x + (rect.width - line_width(items, self._font, FONT_SIZE)) / 2
      draw_line(items, x, rect.y + y, self._font, FONT_SIZE, color)
    self._continue_btn.render(rl.Rectangle(rect.x + BUTTON_MARGIN, rect.y + rect.height - BUTTON_HEIGHT - BUTTON_MARGIN,
                                           rect.width - BUTTON_MARGIN * 2, BUTTON_HEIGHT))
