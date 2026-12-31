#!/usr/bin/python3
"""wTerm — a GTK/VTE terminal with per-server session tabs."""

import math
import logging
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import threading
import time
import uuid

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Vte", "2.91")
# Keep GTK's native display backend: forcing XWayland for window placement
# makes text blurry when the compositor scales a low-resolution X11 surface.
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango, Vte

from model import (AliasStore, AppearanceStore, THEMES, INTERFACE_THEMES,
                   bash_ssh_aliases, blend_colors, contrast_ratio, default_appearance,
                   interface_colors, is_dark_color, ssh_command,
                   server_ssh_command, validate_server, legacy_server_profile, terminal_palette)
from model import BACKGROUND_DEFAULTS
from preferences import PreferencesStore, PreferencesDialog, default_preferences, shortcut_key
from background import BackgroundBox, BackgroundRenderer, enabled as background_enabled
import credentials
import diagnostics
from file_browser import FileTransfers

LOG = logging.getLogger("wterm.app")
APP_VERSION = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()
ICONS_DIR = Path(__file__).with_name("icons")
SIDEBAR_RAIL_WIDTH = 0
_ICONS_REGISTERED = False


def register_icons():
    global _ICONS_REGISTERED
    if _ICONS_REGISTERED:
        return
    theme = Gtk.IconTheme.get_default()
    if theme is not None and ICONS_DIR.is_dir():
        theme.prepend_search_path(str(ICONS_DIR))
        _ICONS_REGISTERED = True


def symbolic_icon(name, size=Gtk.IconSize.BUTTON):
    register_icons()
    return Gtk.Image.new_from_icon_name(name, size)


def button(label, callback, tooltip=None, icon_name=None):
    widget = Gtk.Button(label=label) if label else Gtk.Button()
    if icon_name:
        widget.set_image(symbolic_icon(icon_name))
        widget.set_always_show_image(True)
    widget.connect("clicked", callback)
    if tooltip:
        widget.set_tooltip_text(tooltip)
    return widget


def rgba(value):
    color = Gdk.RGBA()
    color.parse(value)
    return color


def apply_appearance(terminal, settings):
    terminal.set_font(Pango.FontDescription(settings["font"]))
    palette = terminal_palette(settings["theme"])
    background = rgba(settings["background"])
    if background_enabled(settings):
        background.alpha = 0
    terminal.set_clear_background(not background_enabled(settings))
    terminal.set_colors(rgba(settings["foreground"]), background,
                        [rgba(value) for value in palette])
    terminal.set_color_cursor(rgba(settings["cursor"]))
    terminal.set_color_cursor_foreground(rgba(settings["background"]))


class InterfaceStyle:
    """Window-scoped GTK colors shared with that window's menus and dialogs."""

    def __init__(self, window):
        self.window = window
        self.css_class = f"wterm-ui-{id(self)}"
        self.provider = Gtk.CssProvider()
        self.screen = window.get_screen()
        Gtk.StyleContext.add_provider_for_screen(
            self.screen, self.provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.attach(window)
        window.connect("destroy", self.dispose)

    def attach(self, widget):
        widget.get_style_context().add_class(self.css_class)

    def dispose(self, *_):
        Gtk.StyleContext.remove_provider_for_screen(self.screen, self.provider)

    def apply(self, settings):
        colors = interface_colors(settings)
        effects = background_enabled(settings)
        if effects:
            self.window.get_style_context().add_class("wterm-backdrop")
        else:
            self.window.get_style_context().remove_class("wterm-backdrop")
        if colors is None and not effects:
            self.provider.load_from_data(b"")
            return
        css = """
            @scope { background-color: @background; color: @foreground; }
            @scope headerbar, @scope .workspace-sidebar, @scope .workspace-status,
            @scope .workspace-tabs, @scope menu, menu@scope {
                background: @surface; color: @foreground; border-color: @border_subtle;
                box-shadow: none;
            }
            @scope label { color: inherit; text-shadow: none; }
            @scope list, @scope viewport, @scope notebook, @scope stack {
                background-color: @background; color: @foreground;
            }
            @scope notebook { border-color: @border_subtle; }
            @scope notebook > header {
                background: @surface; color: @foreground; border-color: @border_subtle;
            }
            @scope notebook > header tab { color: @foreground; }
            @scope notebook > header tab:checked { background: @selection; }
            @scope treeview.view {
                background-color: @background; color: @foreground;
            }
            @scope treeview.view:selected {
                background-color: @selection; color: @foreground;
            }
            @scope progressbar text { color: @foreground; }
            @scope progressbar trough { background: @crust; min-height: 6px; border-radius: 3px; }
            @scope progressbar progress { background: @accent; min-height: 6px; border-radius: 3px; }
            @scope button, @scope entry {
                background: @elevated; color: @foreground; border-color: @border;
                box-shadow: none; text-shadow: none;
            }
            @scope button.flat { background: transparent; border-color: transparent; }
            @scope button:hover, @scope row:hover, @scope menuitem:hover {
                background: @hover; color: @foreground;
            }
            @scope button:checked, @scope button:active, @scope row:selected,
            @scope entry selection {
                background: @selection; color: @foreground;
            }
            @scope button.suggested-action {
                background: @accent; color: @accent_fg; border-color: @accent;
            }
            @scope button.suggested-action:hover {
                background: @accent; color: @accent_fg; opacity: 0.9;
            }
            @scope button.suggested-action:disabled {
                background: @surface; color: alpha(@foreground, 0.45); border-color: @border_subtle;
            }
            @scope button:disabled { color: alpha(@foreground, 0.45); }
            @scope entry:focus { border-color: @accent; }
            @scope combobox button {
                background: @elevated; color: @foreground; border-color: @border;
            }
            @scope combobox window, @scope popover {
                background: @elevated; color: @foreground; border-color: @border;
            }
            @scope scale trough {
                background: @crust; border: 1px solid @border; min-height: 6px; border-radius: 3px;
            }
            @scope scale highlight {
                background: @accent; border-color: @accent; min-height: 6px; border-radius: 3px;
            }
            @scope scale slider {
                background: @foreground; border: 1px solid @border; border-radius: 999px;
                min-width: 14px; min-height: 14px; margin: -5px 0; box-shadow: none;
            }
            @scope scale slider:hover { background: @accent; border-color: @accent; }
            @scope scale:disabled trough, @scope scale:disabled highlight {
                background: alpha(@border, 0.4); border-color: alpha(@border, 0.4);
            }
            @scope scale:disabled slider { background: alpha(@foreground, 0.35); }
            @scope checkbutton check {
                background: @elevated; border: 1px solid @border; border-radius: 3px;
                color: @accent_fg; box-shadow: none;
            }
            @scope checkbutton check:checked {
                background: @accent; border-color: @accent; color: @accent_fg;
            }
            @scope checkbutton:disabled { color: alpha(@foreground, 0.45); }
            @scope checkbutton:disabled check {
                background: alpha(@surface, 0.5); border-color: alpha(@border_subtle, 0.5);
            }
            @scope .settings-nav {
                background: @surface; border-right: 1px solid @border_subtle;
            }
            @scope .settings-nav row {
                padding: 8px 12px; border-radius: 6px; margin: 2px 6px;
                background: transparent;
            }
            @scope .settings-nav row:hover { background: @hover; }
            @scope .settings-nav row:selected {
                background: @selection; color: @foreground;
                box-shadow: inset 3px 0 @accent;
            }
            @scope .dim-label { color: @subtext; }
            @scope .warning-label { color: @accent; font-weight: 600; }
            @scope .theme-picker-frame {
                background: @crust; border: 1px solid @border_subtle; border-radius: 6px;
            }
            @scope .preview-frame {
                background: @crust; border: 1px solid @border; border-radius: 6px;
            }
            @scope .theme-picker-list { background: @crust; }
            @scope .theme-picker-list row { padding: 4px 8px; border-radius: 4px; }
            @scope .theme-picker-list row:selected {
                background: @selection; color: @foreground;
                box-shadow: inset 3px 0 @accent;
            }
            @scope .settings-row {
                background: @elevated; border-color: @border_subtle; border-radius: 8px;
            }
            @scope .settings-row:hover {
                background: @hover; border-color: @border;
            }
            @scope .settings-row-icon {
                background: @surface; border: 1px solid @border_subtle; border-radius: 6px;
                padding: 6px;
            }
            @scope .settings-row-sub { color: @subtext; font-size: 90%; }
            @scope separator, @scope paned > separator { background: @border_subtle; }
            @scope scrollbar { background: @crust; }
            @scope scrollbar slider { background: @border; border-color: @border; border-radius: 4px; }
            @scope scrollbar slider:hover { background: @accent; }
            @scope .session-tab { background: @elevated; border-color: @border_subtle; }
            @scope .session-tab.active {
                background: @selection; border-bottom-color: @accent;
                box-shadow: inset 0 -2px @accent;
            }
            @scope .session-tab-select, @scope .session-tab-close {
                background: none; border: none; box-shadow: none;
            }
            @scope .session-tab-close:hover { background: @hover; }
        """
        if colors is None:
            css = ""
        for key, color in sorted((colors or {}).items(), key=lambda item: -len(item[0])):
            css = css.replace("@" + key, color)
        if effects:
            surface = colors["surface"] if colors else "@theme_bg_color"
            selection = colors["selection"] if colors else "@theme_selected_bg_color"
            opacity = settings.get("background_opacity", 1)
            css += """
                window@scope.wterm-backdrop { background: transparent; }
                @scope.wterm-backdrop list, @scope.wterm-backdrop viewport,
                @scope.wterm-backdrop notebook, @scope.wterm-backdrop stack,
                @scope.wterm-backdrop treeview.view,
                @scope.wterm-backdrop .workspace-sidebar,
                @scope.wterm-backdrop .workspace-status,
                @scope.wterm-backdrop .workspace-tabs { background: transparent; }
                @scope.wterm-backdrop headerbar { background: alpha(SURFACE, OPACITY); }
                @scope.wterm-backdrop .session-tab { background: alpha(SURFACE, 0.35); }
                @scope.wterm-backdrop treeview.view:selected,
                @scope.wterm-backdrop row:selected,
                @scope.wterm-backdrop .session-tab.active { background: alpha(SELECTION, 0.85); }
            """.replace("SURFACE", surface).replace("OPACITY", str(opacity)).replace("SELECTION", selection)
        self.provider.load_from_data(css.replace("@scope", "." + self.css_class).encode())


def _rounded_rect(cr, x, y, width, height, radius):
    radius = min(radius, width / 2, height / 2)
    cr.new_sub_path()
    cr.arc(x + width - radius, y + radius, radius, -math.pi / 2, 0)
    cr.arc(x + width - radius, y + height - radius, radius, 0, math.pi / 2)
    cr.arc(x + radius, y + height - radius, radius, math.pi / 2, math.pi)
    cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
    cr.close_path()


class ThemeSwatch(Gtk.DrawingArea):
    """Mini color-card preview showing background, foreground, and key palette accents."""

    def __init__(self, theme):
        super().__init__()
        self.theme = theme
        self.set_size_request(62, 24)
        self.connect("draw", self.on_draw)

    def on_draw(self, _, cr):
        width, height = self.get_allocated_width(), self.get_allocated_height()
        bg = rgba(self.theme["background"])
        fg = rgba(self.theme["foreground"])
        border = rgba(blend_colors(self.theme["background"], self.theme["foreground"], 0.28))
        _rounded_rect(cr, 0.5, 0.5, width - 1, height - 1, 5)
        Gdk.cairo_set_source_rgba(cr, bg)
        cr.fill_preserve()
        Gdk.cairo_set_source_rgba(cr, border)
        cr.set_line_width(1)
        cr.stroke()
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(10.5)
        Gdk.cairo_set_source_rgba(cr, fg)
        extents = cr.text_extents("Aa")
        cr.move_to(6, (height + extents.height) / 2)
        cr.show_text("Aa")
        palette = self.theme["palette"]
        dots = (palette[1], palette[2], self.theme.get("accent", palette[4]), palette[3])
        start_x = width - 8 - (len(dots) - 1) * 7.5
        for index, color in enumerate(dots):
            cr.arc(start_x + index * 7.5, height / 2, 2.7, 0, 2 * math.pi)
            Gdk.cairo_set_source_rgba(cr, rgba(color))
            cr.fill()
        return False


class InterfaceSwatch(Gtk.DrawingArea):
    """Compact live color indicator for the active interface theme."""

    def __init__(self):
        super().__init__()
        self.colors = None
        self.set_size_request(34, 24)
        self.connect("draw", self.on_draw)

    def update(self, settings):
        self.colors = interface_colors(settings)
        self.queue_draw()

    def on_draw(self, _, cr):
        width, height = self.get_allocated_width(), self.get_allocated_height()
        if self.colors is None:
            ctx = self.get_style_context()
            found_bg, bg = ctx.lookup_color("theme_bg_color")
            found_fg, fg = ctx.lookup_color("theme_fg_color")
            bg = bg if found_bg else rgba("#dddddd")
            fg = fg if found_fg else rgba("#333333")
            accent = fg
            border = rgba("#888888")
        else:
            bg = rgba(self.colors["surface"])
            accent = rgba(self.colors["accent"])
            border = rgba(self.colors["border"])
        _rounded_rect(cr, 0.5, 0.5, width - 1, height - 1, 5)
        Gdk.cairo_set_source_rgba(cr, bg)
        cr.fill_preserve()
        Gdk.cairo_set_source_rgba(cr, border)
        cr.set_line_width(1)
        cr.stroke()
        cr.arc(width / 2, height / 2, 5, 0, 2 * math.pi)
        Gdk.cairo_set_source_rgba(cr, accent)
        cr.fill()
        return False


class ThemePicker(Gtk.Box):
    """Searchable, light/dark-filterable theme selector with color swatches."""

    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, themes):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.themes = themes
        self._active_id = None
        self._filter_mode = "all"
        self._selecting = False
        self._rows = {}

        toolbar = Gtk.Box(spacing=8)
        self.search = Gtk.SearchEntry(placeholder_text="搜索主题…")
        self.search.connect("search-changed", lambda *_: self.listbox.invalidate_filter())
        toolbar.pack_start(self.search, True, True, 0)

        light_count = sum(1 for item in themes.values() if not is_dark_color(item["background"]))
        dark_count = len(themes) - light_count
        filters = Gtk.Box()
        filters.get_style_context().add_class("linked")
        filters.get_style_context().add_class("theme-filter")
        self.filter_buttons = {}
        group = None
        for mode, label in (("all", f"全部 {len(themes)}"),
                            ("light", f"浅色 {light_count}"),
                            ("dark", f"深色 {dark_count}")):
            btn = Gtk.RadioButton.new_with_label_from_widget(group, label)
            btn.set_mode(False)
            if group is None:
                group = btn
                btn.set_active(True)
            btn.connect("toggled", self._on_filter_toggled, mode)
            filters.pack_start(btn, False, False, 0)
            self.filter_buttons[mode] = btn
        toolbar.pack_end(filters, False, False, 0)
        self.pack_start(toolbar, False, False, 0)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.get_style_context().add_class("theme-picker-list")
        self.listbox.set_filter_func(self._filter_row)
        placeholder = Gtk.Label(label="没有匹配的主题", margin=16)
        placeholder.get_style_context().add_class("dim-label")
        placeholder.show()
        self.listbox.set_placeholder(placeholder)
        for key, theme in themes.items():
            row = Gtk.ListBoxRow()
            row.theme_key = key
            row.theme_name = theme["name"]
            row.is_dark = is_dark_color(theme["background"])
            box = Gtk.Box(spacing=10)
            box.set_margin_start(6)
            box.set_margin_end(8)
            box.set_margin_top(3)
            box.set_margin_bottom(3)
            box.pack_start(ThemeSwatch(theme), False, False, 0)
            title = Gtk.Label(label=theme["name"], xalign=0)
            box.pack_start(title, True, True, 0)
            badge = Gtk.Label(label="深色" if row.is_dark else "浅色", xalign=1)
            badge.get_style_context().add_class("dim-label")
            box.pack_end(badge, False, False, 0)
            row.add(box)
            self.listbox.add(row)
            self._rows[key] = row
        self.listbox.connect("row-selected", self._on_row_selected)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(185)
        scroll.set_max_content_height(215)
        scroll.get_style_context().add_class("theme-picker-frame")
        scroll.add(self.listbox)
        self.scroll = scroll
        self.pack_start(scroll, True, True, 0)

    def _on_filter_toggled(self, button, mode):
        if button.get_active():
            self._filter_mode = mode
            self.listbox.invalidate_filter()

    def _filter_row(self, row):
        if self._filter_mode == "light" and row.is_dark:
            return False
        if self._filter_mode == "dark" and not row.is_dark:
            return False
        query = self.search.get_text().strip().lower()
        if query and query not in row.theme_name.lower() and query not in row.theme_key.lower():
            return False
        return True

    def _on_row_selected(self, _, row):
        if self._selecting or row is None:
            return
        if row.theme_key != self._active_id:
            self._active_id = row.theme_key
            self.emit("changed")

    def get_active_id(self):
        return self._active_id

    def get_active_text(self):
        return self.themes[self._active_id]["name"] if self._active_id in self.themes else None

    def set_active_id(self, key):
        row = self._rows.get(key)
        if row is None:
            return False
        changed = key != self._active_id
        self._active_id = key
        self._selecting = True
        try:
            self.listbox.select_row(row)
        finally:
            self._selecting = False
        GLib.idle_add(self._scroll_to_row, row)
        if changed:
            self.emit("changed")
        return True

    def _scroll_to_row(self, row):
        if not row.get_mapped() or not self.scroll.get_mapped():
            return False
        allocation = row.get_allocation()
        vadj = self.scroll.get_vadjustment()
        if allocation.height <= 0:
            return False
        top, bottom = allocation.y, allocation.y + allocation.height
        view_top, view_bottom = vadj.get_value(), vadj.get_value() + vadj.get_page_size()
        if top < view_top:
            vadj.set_value(top)
        elif bottom > view_bottom:
            vadj.set_value(bottom - vadj.get_page_size())
        return False


def _settings_row_button(icon_name, title, subtitle, callback):
    widget = Gtk.Button()
    widget.get_style_context().add_class("settings-row")
    row = Gtk.Box(spacing=12)
    row.set_margin_start(4)
    row.set_margin_end(6)
    row.set_margin_top(4)
    row.set_margin_bottom(4)
    icon_box = Gtk.Box()
    icon_box.set_valign(Gtk.Align.CENTER)
    icon_box.get_style_context().add_class("settings-row-icon")
    icon_box.pack_start(symbolic_icon(icon_name, Gtk.IconSize.BUTTON), False, False, 0)
    labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    heading = Gtk.Label(xalign=0)
    heading.set_markup(f"<b>{GLib.markup_escape_text(title)}</b>")
    sub = subtitle if isinstance(subtitle, Gtk.Label) else Gtk.Label(label=subtitle, xalign=0)
    sub.get_style_context().add_class("settings-row-sub")
    sub.set_ellipsize(Pango.EllipsizeMode.END)
    labels.pack_start(heading, False, False, 0)
    labels.pack_start(sub, False, False, 0)
    chevron = symbolic_icon("wterm-chevron-right-symbolic", Gtk.IconSize.MENU)
    chevron.get_style_context().add_class("dim-label")
    row.pack_start(icon_box, False, False, 0)
    row.pack_start(labels, True, True, 0)
    row.pack_end(chevron, False, False, 0)
    widget.add(row)
    widget.connect("clicked", lambda *_: callback())
    return widget


class AppearanceDialog(Gtk.Dialog):
    def __init__(self, window):
        super().__init__(title="偏好设置", modal=False, use_header_bar=False)
        self.owner = window
        window.appearance_dialog = self
        self.set_application(window.get_application())
        self.set_type_hint(Gdk.WindowTypeHint.NORMAL)
        self.set_skip_taskbar_hint(False)
        self.set_icon(window.get_icon())
        header = Gtk.HeaderBar(title="偏好设置", show_close_button=True)
        header.set_decoration_layout(":minimize,maximize,close")
        self.set_titlebar(header)
        self.owner_destroy_handler = window.connect("destroy", lambda *_: self.destroy())
        window.interface_style.attach(self)
        self.connect("destroy", self.on_destroy)
        self.loading = True
        self._blur_timer = None
        self._last_blur_dispatch = 0.0
        self.set_default_size(840, 740)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.add_buttons("恢复默认", Gtk.ResponseType.REJECT,
                         "取消", Gtk.ResponseType.CANCEL, "保存并应用", Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)
        ok_button = self.get_widget_for_response(Gtk.ResponseType.OK)
        if ok_button is not None:
            ok_button.get_style_context().add_class("suggested-action")
        reset_button = self.get_widget_for_response(Gtk.ResponseType.REJECT)
        if reset_button is not None and isinstance(self.get_action_area(), Gtk.ButtonBox):
            self.get_action_area().set_child_secondary(reset_button, True)
        content = self.get_content_area()
        content.set_border_width(14)
        content.set_spacing(10)

        # Text page
        self.font = Gtk.FontButton(title="选择终端字体和字号", show_size=True, show_style=True)
        self.font.set_hexpand(True)
        self.font.set_preview_text("终端字体预览  AaBb 0123456789  ~/workspace $")
        text_grid = Gtk.Grid(column_spacing=16, row_spacing=12, margin=12)
        text_grid.attach(Gtk.Label(label="字体与字号", xalign=0), 0, 0, 1, 1)
        text_grid.attach(self.font, 1, 0, 1, 1)
        text_hint = Gtk.Label(label="仅在修改字体后保存时，会将各会话的临时缩放重置为 100%。",
                              xalign=0, wrap=True)
        text_hint.get_style_context().add_class("dim-label")
        text_grid.attach(text_hint, 0, 1, 2, 1)

        # Colors page
        colors_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=12)
        theme_label = Gtk.Label(xalign=0)
        theme_label.set_markup("<b>终端配色</b>")
        colors_page.pack_start(theme_label, False, False, 0)
        self.theme = ThemePicker(THEMES)
        colors_page.pack_start(self.theme, True, True, 0)

        interface_row = Gtk.Box(spacing=10)
        interface_row.pack_start(Gtk.Label(label="界面主题", xalign=0), False, False, 0)
        self.interface_theme = Gtk.ComboBoxText()
        for key, name in INTERFACE_THEMES.items():
            self.interface_theme.append(key, name)
        self.interface_swatch = InterfaceSwatch()
        interface_row.pack_start(self.interface_theme, True, True, 0)
        interface_row.pack_end(self.interface_swatch, False, False, 0)
        colors_page.pack_start(interface_row, False, False, 0)

        custom_row = Gtk.Box(spacing=12)
        self.colors = {}
        for key, label in (("foreground", "文字颜色"), ("background", "背景颜色"), ("cursor", "光标颜色")):
            pair = Gtk.Box(spacing=6)
            control = Gtk.ColorButton(title=label, use_alpha=False)
            self.colors[key] = control
            pair.pack_start(Gtk.Label(label=label, xalign=0), False, False, 0)
            pair.pack_start(control, False, False, 0)
            control.connect("color-set", self.update_preview)
            custom_row.pack_start(pair, False, False, 0)
        self.reset_colors_button = button("还原主题默认色", self.reset_theme_colors,
                                          "仅恢复当前所选主题的文字、背景和光标颜色")
        custom_row.pack_end(self.reset_colors_button, False, False, 0)
        colors_page.pack_start(custom_row, False, False, 0)

        self.contrast_warning = Gtk.Label(xalign=0, wrap=True)
        self.contrast_warning.get_style_context().add_class("warning-label")
        self.contrast_warning.set_no_show_all(True)
        colors_page.pack_start(self.contrast_warning, False, False, 0)

        colors_hint = Gtk.Label(
            label="界面主题控制标题栏、侧栏、标签和底栏；自定义文字/背景色仅作用于终端内容区。",
            xalign=0, wrap=True)
        colors_hint.get_style_context().add_class("dim-label")
        colors_page.pack_start(colors_hint, False, False, 0)

        # Background page
        self.background_image = ""
        background_grid = Gtk.Grid(column_spacing=16, row_spacing=12, margin=12)
        self.image_button = button("选择图片…", self.choose_background)
        self.image_button.set_hexpand(True)
        self.image_button.get_child().set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.image_button.get_child().set_max_width_chars(30)
        self.clear_image_button = button("清除", lambda *_: self.set_background_image(""))
        image_row = Gtk.Box(spacing=6)
        image_row.pack_start(self.image_button, True, True, 0)
        image_row.pack_end(self.clear_image_button, False, False, 0)
        background_grid.attach(Gtk.Label(label="背景图片", xalign=0), 0, 0, 1, 1)
        background_grid.attach(image_row, 1, 0, 1, 1)
        self.effects = {}
        for row, (key, label, minimum, maximum) in enumerate((
                ("background_opacity", "背景不透明度（%）", 15, 100),
                ("background_image_opacity", "图片强度（%）", 0, 100),
                ("background_blur", "图片毛玻璃（0 为关闭）", 0, 40)), 1):
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, minimum, maximum, 1)
            scale.set_digits(0)
            scale.set_hexpand(True)
            scale.set_size_request(260, -1)
            self.effects[key] = scale
            background_grid.attach(Gtk.Label(label=label, xalign=0), 0, row, 1, 1)
            background_grid.attach(scale, 1, row, 1, 1)
            if key == "background_blur":
                scale.connect("value-changed", self.on_blur_changed)
            else:
                scale.connect("value-changed", self.update_preview)
        self.background_on_terminal = Gtk.CheckButton(label="背景图片同时应用到终端")
        self.background_on_terminal.connect("toggled", self.update_preview)
        bg_options_row = Gtk.Box(spacing=12)
        bg_options_row.pack_start(self.background_on_terminal, False, False, 0)
        self.reset_background_button = button("重置背景效果", self.reset_background_effects,
                                              "仅清除背景图片并恢复默认不透明度与模糊度")
        bg_options_row.pack_end(self.reset_background_button, False, False, 0)
        background_grid.attach(bg_options_row, 1, 4, 1, 1)
        bg_hint = Gtk.Label(
            label="100% 为不透明；毛玻璃仅模糊背景图片，文字保持清晰，不会模糊桌面后方的窗口。",
            xalign=0, wrap=True)
        bg_hint.get_style_context().add_class("dim-label")
        background_grid.attach(bg_hint, 0, 5, 2, 1)

        # General page
        self.settings_stack = Gtk.Stack()
        self.settings_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        general = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
        general_title = Gtk.Label(xalign=0)
        general_title.set_markup("<b>wTerm · 终端偏好设置</b>")
        general_sub = Gtk.Label(label="管理终端滚动缓冲区、快捷键与诊断日志", xalign=0)
        general_sub.get_style_context().add_class("dim-label")
        general.pack_start(general_title, False, False, 0)
        general.pack_start(general_sub, False, False, 0)
        self.scrollback_summary = Gtk.Label(xalign=0)
        self.refresh_scrollback()
        for icon_name, title, subtitle, callback in (
                ("wterm-scroll-symbolic", "终端滚动", self.scrollback_summary, window.show_terminal_settings),
                ("wterm-keyboard-symbolic", "快捷键", "自定义查找、字体缩放与标签切换快捷键", window.show_shortcuts),
                ("wterm-file-text-symbolic", "诊断日志", "查看日志位置、进程 PID 与调试选项", window.show_diagnostics),
                ("wterm-info-symbolic", "关于 wTerm", f"查看当前版本 v{APP_VERSION} 与开源许可", window.show_about)):
            general.pack_start(_settings_row_button(icon_name, title, subtitle, callback), False, False, 0)

        nav_pages = (
            ("general", "常规", "wterm-sliders-symbolic", general),
            ("text", "文字", "wterm-type-symbolic", text_grid),
            ("colors", "颜色", "wterm-palette-symbolic", colors_page),
            ("background", "背景", "wterm-image-symbolic", background_grid),
        )
        self.settings_sidebar = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.settings_sidebar.get_style_context().add_class("settings-nav")
        self.settings_sidebar.set_size_request(132, -1)
        self._nav_rows = {}
        for name, title, icon_name, page in nav_pages:
            self.settings_stack.add_titled(page, name, title)
            row = Gtk.ListBoxRow()
            row.page_name = name
            item = Gtk.Box(spacing=8)
            item.pack_start(symbolic_icon(icon_name, Gtk.IconSize.MENU), False, False, 0)
            item.pack_start(Gtk.Label(label=title, xalign=0), True, True, 0)
            row.add(item)
            self.settings_sidebar.add(row)
            self._nav_rows[name] = row
        self.settings_sidebar.connect("row-selected", self._on_nav_selected)
        self.settings_stack.connect("notify::visible-child-name", self._sync_nav_selection)
        self.settings_sidebar.select_row(self._nav_rows["general"])
        settings_scroll = Gtk.ScrolledWindow()
        settings_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        settings_scroll.set_min_content_height(375)
        settings_scroll.add(self.settings_stack)
        settings_body = Gtk.Box(spacing=12)
        settings_body.pack_start(self.settings_sidebar, False, False, 0)
        settings_body.pack_start(settings_scroll, True, True, 0)
        content.pack_start(settings_body, True, True, 0)

        # Preview area
        preview_header = Gtk.Box(spacing=8)
        preview_title = Gtk.Label(xalign=0)
        preview_title.set_markup("<b>实时预览</b>")
        self.preview_summary = Gtk.Label(xalign=1)
        self.preview_summary.get_style_context().add_class("dim-label")
        preview_header.pack_start(preview_title, False, False, 0)
        preview_header.pack_end(self.preview_summary, False, False, 0)
        content.pack_start(preview_header, False, False, 0)

        self.preview = Vte.Terminal()
        self.preview.set_audible_bell(False)
        self.preview.set_size(52, 5)
        self.preview.set_size_request(-1, 155)
        self.preview.set_input_enabled(False)
        self.preview.set_cursor_blink_mode(Vte.CursorBlinkMode.OFF)
        self.preview.feed(("终端预览  AaBb 0123456789   \x1b[90m# comment\x1b[0m\r\n"
                           "\x1b[32muser@workbench\x1b[0m:~$ ls\r\n"
                           "\x1b[34mworkspace/\x1b[0m  \x1b[33mnotes.txt\x1b[0m  "
                           "\x1b[31merror\x1b[0m  \x1b[35mconst\x1b[0m  \x1b[36m@tag\x1b[0m\r\n"
                           + "".join(f"\x1b[{40 + i}m  " for i in range(8)) + "\x1b[0m "
                           + "".join(f"\x1b[{100 + i}m  " for i in range(8)) + "\x1b[0m\r\n$ ").encode())
        self.preview_background = BackgroundBox(window.background_renderer, window.appearance, terminal=True)
        self.preview_background.get_style_context().add_class("preview-frame")
        self.preview_background.pack_start(self.preview, True, True, 0)
        content.pack_start(self.preview_background, False, False, 0)
        self.error = Gtk.Label(xalign=0, wrap=True)
        content.pack_start(self.error, False, False, 0)
        self.theme.connect("changed", self.theme_changed)
        self.interface_theme.connect("changed", self.update_preview)
        self.font.connect("font-set", self.update_preview)
        self.set_values(window.appearance)
        self.connect("response", self.respond)
        self.show_all()

    def refresh_scrollback(self):
        lines = self.owner.preferences["scrollback_lines"]
        self.scrollback_summary.set_text(f"设置滚动缓冲区行数（当前 {lines} 行）")

    def _on_nav_selected(self, _, row):
        if row is not None and self.settings_stack.get_visible_child_name() != row.page_name:
            self.settings_stack.set_visible_child_name(row.page_name)

    def _sync_nav_selection(self, *_):
        name = self.settings_stack.get_visible_child_name()
        row = self._nav_rows.get(name)
        if row is not None and self.settings_sidebar.get_selected_row() is not row:
            self.settings_sidebar.select_row(row)

    def _cancel_blur_timer(self):
        if self._blur_timer is not None:
            GLib.source_remove(self._blur_timer)
            self._blur_timer = None

    def on_blur_changed(self, *_):
        if self.loading:
            return
        now = time.monotonic()
        if self._blur_timer is None and now - self._last_blur_dispatch >= 0.12:
            self._last_blur_dispatch = now
            self.update_preview()
            return
        self._cancel_blur_timer()
        self._blur_timer = GLib.timeout_add(100, self._flush_blur_preview)

    def _flush_blur_preview(self):
        self._blur_timer = None
        self._last_blur_dispatch = time.monotonic()
        self.update_preview()
        return False

    def sync_image_controls(self):
        has_image = bool(self.background_image)
        self.clear_image_button.set_sensitive(has_image)
        self.effects["background_image_opacity"].set_sensitive(has_image)
        self.effects["background_blur"].set_sensitive(has_image)
        self.background_on_terminal.set_sensitive(has_image)

    def reset_theme_colors(self, *_):
        theme = THEMES[self.theme.get_active_id()]
        self.loading = True
        for key, control in self.colors.items():
            control.set_rgba(rgba(theme[key]))
        self.loading = False
        self.update_preview()

    def reset_background_effects(self, *_):
        self._cancel_blur_timer()
        self.loading = True
        self.background_image = ""
        self.image_button.set_label("选择图片…")
        self.image_button.set_tooltip_text("选择 PNG、JPEG 或 WebP 图片")
        for key, scale in self.effects.items():
            scale.set_value(BACKGROUND_DEFAULTS[key] * (1 if key == "background_blur" else 100))
        self.background_on_terminal.set_active(BACKGROUND_DEFAULTS["background_on_terminal"])
        self.sync_image_controls()
        self.loading = False
        self.update_preview()

    def on_destroy(self, *_):
        self._cancel_blur_timer()
        if self.owner.appearance_dialog is self:
            self.owner.appearance_dialog = None
        # Keep unsaved keyboard/scrollback edits alive if the settings page closes first.
        preferences = self.owner.preferences_dialog
        if preferences is not None and preferences.get_transient_for() is self:
            preferences.set_transient_for(self.owner)
        self.owner.disconnect(self.owner_destroy_handler)
        if getattr(self, "image_dialog", None):
            self.image_dialog.destroy()
        self.owner.preview_background(self.owner.appearance)

    def set_values(self, settings):
        self._cancel_blur_timer()
        self.loading = True
        self.font.set_font(settings["font"])
        self.interface_theme.set_active_id(settings.get("interface_theme", "follow-terminal"))
        self.theme.set_active_id(settings["theme"])
        for key, control in self.colors.items():
            control.set_rgba(rgba(settings[key]))
        self.background_image = settings.get("background_image", "")
        self.image_button.set_label(Path(self.background_image).name if self.background_image else "选择图片…")
        self.image_button.set_tooltip_text(self.background_image or "选择 PNG、JPEG 或 WebP 图片")
        for key, scale in self.effects.items():
            scale.set_value(settings.get(key, BACKGROUND_DEFAULTS[key]) * (1 if key == "background_blur" else 100))
        self.background_on_terminal.set_active(settings.get("background_on_terminal", False))
        self.sync_image_controls()
        self.loading = False
        self.update_preview()

    def values(self):
        settings = {"font": self.font.get_font(), "theme": self.theme.get_active_id(),
                    "interface_theme": self.interface_theme.get_active_id()}
        for key, control in self.colors.items():
            color = control.get_rgba()
            settings[key] = "#{:02x}{:02x}{:02x}".format(
                *[round(channel * 255) for channel in (color.red, color.green, color.blue)])
        settings.update(background_image=self.background_image,
                        background_on_terminal=self.background_on_terminal.get_active())
        for key, scale in self.effects.items():
            settings[key] = scale.get_value() / (1 if key == "background_blur" else 100)
        return settings

    def choose_background(self, *_):
        if getattr(self, "image_dialog", None):
            self.image_dialog.present()
            return
        dialog = Gtk.FileChooserDialog(title="选择背景图片", action=Gtk.FileChooserAction.OPEN,
                                       use_header_bar=False)
        dialog.set_application(self.owner.get_application())
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "选择", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        file_filter = Gtk.FileFilter()
        file_filter.set_name("图片（PNG / JPEG / WebP）")
        for mime in ("image/png", "image/jpeg", "image/webp"):
            file_filter.add_mime_type(mime)
        dialog.add_filter(file_filter)
        if self.background_image:
            dialog.set_filename(self.background_image)
        self.image_dialog = dialog
        def response(chooser, answer):
            path = chooser.get_filename() if answer == Gtk.ResponseType.OK else None
            chooser.destroy()
            if path:
                self.set_background_image(path)
        dialog.connect("response", response)
        dialog.connect("destroy", lambda *_: setattr(self, "image_dialog", None))
        dialog.show_all()

    def set_background_image(self, path):
        self._cancel_blur_timer()
        self.background_image = path
        self.image_button.set_label(Path(path).name if path else "选择图片…")
        self.image_button.set_tooltip_text(path or "选择 PNG、JPEG 或 WebP 图片")
        self.sync_image_controls()
        # Explicitly selecting the same path can mean the file was repaired or replaced.
        self.update_preview(reload_image=True)

    def theme_changed(self, *_):
        if self.loading:
            return
        theme = THEMES[self.theme.get_active_id()]
        self.loading = True
        for key, control in self.colors.items():
            control.set_rgba(rgba(theme[key]))
        self.loading = False
        self.update_preview()

    def update_preview(self, *_, reload_image=False):
        if self.loading:
            return
        settings = self.values()
        apply_appearance(self.preview, settings)
        self.preview_background.update(settings)
        self.interface_swatch.update(settings)
        theme_name = THEMES[settings["theme"]]["name"]
        self.preview_summary.set_text(f"{theme_name} · {settings['font']}")
        ratio = contrast_ratio(settings["foreground"], settings["background"])
        if ratio < 4.5:
            self.contrast_warning.set_text(
                f"当前文字与背景对比度较低（{ratio:.1f}:1），建议调整颜色以提高可读性。")
            self.contrast_warning.show()
        else:
            self.contrast_warning.hide()
        self.owner.preview_background(settings, reload_image=reload_image)
        self.background_status()

    def background_status(self):
        renderer = self.owner.background_renderer
        self.error.set_text("正在处理背景图片…" if renderer.loading else renderer.error)
        self.set_response_sensitive(Gtk.ResponseType.OK, not renderer.loading and not renderer.error)

    def respond(self, _, response):
        if response == Gtk.ResponseType.REJECT:
            self.set_values(default_appearance())
        elif response == Gtk.ResponseType.OK:
            if self._blur_timer is not None:
                self._cancel_blur_timer()
                self.update_preview()
            if self.owner.background_renderer.loading or self.owner.background_renderer.error:
                self.background_status()
                return
            if self.owner.appearance_error:
                self.error.set_text("请先修复外观配置并重启，避免覆盖原有设置。\n" +
                                    self.owner.appearance_error)
                return
            settings = self.values()
            try:
                self.owner.appearance_store.save(settings)
            except (OSError, ValueError) as error:
                self.error.set_text("保存失败：" + str(error))
                return
            self.owner.set_appearance(settings)
            self.destroy()
        else:
            self.destroy()


def resolve_legacy_server(alias, callback):
    """Share the non-blocking SSH configuration lookup between editing and copying."""
    def resolve():
        try:
            profile = legacy_server_profile(alias)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            profile = None
        GLib.idle_add(callback, profile)

    threading.Thread(target=resolve, daemon=True).start()


class ServerDialog(Gtk.Dialog):
    def __init__(self, owner, server_id=None):
        title = "编辑服务器" if server_id else "添加服务器"
        super().__init__(title=title, modal=False)
        self.server_id = server_id
        self.original_profile = dict(owner.profiles.get(server_id, {}))
        self.loading = False
        self.owner, self.busy, self.closed = owner, False, False
        self.set_application(owner.get_application())
        self.set_type_hint(Gdk.WindowTypeHint.NORMAL)
        self.set_skip_taskbar_hint(False)
        self.set_icon(owner.get_icon())
        header = Gtk.HeaderBar(title=title, show_close_button=True)
        header.set_decoration_layout(":minimize,maximize,close")
        self.set_titlebar(header)
        self.owner_destroy_handler = owner.connect("destroy", lambda *_: self.destroy())
        owner.interface_style.attach(self)
        self.add_buttons("取消", Gtk.ResponseType.CANCEL, "保存", Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)
        content = self.get_content_area()
        content.set_border_width(20)
        content.set_spacing(12)
        self.grid = Gtk.Grid(column_spacing=16, row_spacing=12)
        content.add(self.grid)
        self.name = Gtk.Entry(placeholder_text="例如：开发服务器（留空使用 IP）", activates_default=True)
        self.host = Gtk.Entry(placeholder_text="IPv4 或 IPv6 地址", activates_default=True)
        self.username = Gtk.Entry(placeholder_text="服务器登录用户名", activates_default=True)
        self.password = Gtk.Entry(visibility=False, placeholder_text="留空使用 SSH 密钥", activates_default=True)
        self.port = Gtk.SpinButton.new_with_range(1, 65535, 1)
        self.port.set_numeric(True)
        self.port.set_value(22)
        try:
            users = {item["user"] for item in bash_ssh_aliases().values() if item["user"]}
        except (OSError, UnicodeError):
            users = set()
        if len(users) == 1:
            self.username.set_text(users.pop())
        for index, (label, widget) in enumerate([
                ("显示别名", self.name), ("IP 地址", self.host), ("用户名", self.username),
                ("密码", self.password), ("端口", self.port)]):
            self.grid.attach(Gtk.Label(label=label, xalign=0), 0, index, 1, 1)
            widget.set_hexpand(True)
            self.grid.attach(widget, 1, index, 1, 1)
        self.clear_password = Gtk.CheckButton(label="清除已保存密码（使用密钥登录）")
        self.clear_password.connect("toggled", lambda toggle:
                                    self.password.set_sensitive(not toggle.get_active()))
        self.grid.attach(self.clear_password, 1, 5, 1, 1)
        hint = ("密码留空保留原密码；勾选上方选项可清除。\n"
                "连接信息在新会话或重新连接时生效，现有连接继续运行。" if server_id else
                "密码保存在系统钥匙环；留空可使用已有免密登录。")
        content.add(Gtk.Label(label="别名显示在左侧服务器栏和窗口标题。\n" + hint, xalign=0))
        self.error_label = Gtk.Label(xalign=0, wrap=True, max_width_chars=52)
        content.add(self.error_label)
        self.connect("response", self.respond)
        self.connect("delete-event", lambda *_: self.busy)
        self.connect("destroy", self.on_destroy)
        self.show_all()
        self.clear_password.set_visible(bool(self.original_profile.get("password_saved")))
        if server_id:
            self.password.set_placeholder_text("留空保留原密码")
            if self.original_profile:
                self.fill_profile(self.original_profile)
            else:
                self.name.set_text(server_id)
                self.host.set_text(server_id)
                self.loading = True
                self.grid.set_sensitive(False)
                self.set_response_sensitive(Gtk.ResponseType.OK, False)
                self.error_label.set_text("正在读取原 SSH 配置…")

                resolve_legacy_server(server_id, self.legacy_loaded)

    def fill_profile(self, profile):
        self.name.set_text(profile["name"])
        self.host.set_text(profile["host"])
        self.username.set_text(profile["username"])
        self.port.set_value(profile["port"])

    def legacy_loaded(self, profile):
        if not self.closed:
            self.loading = False
            if profile:
                self.fill_profile(profile)
            self.error_label.set_text("" if profile else "无法读取原 SSH 配置，请手动填写连接信息。")
            self.grid.set_sensitive(True)
            self.set_response_sensitive(Gtk.ResponseType.OK, True)
        return False

    def on_destroy(self, *_):
        self.closed = True
        if self.server_id:
            self.owner.server_editors.pop(self.server_id, None)
        elif self.owner.server_dialog is self:
            self.owner.server_dialog = None
        self.owner.disconnect(self.owner_destroy_handler)

    def check_current(self, profile):
        if self.server_id and self.server_id not in self.owner.aliases:
            raise ValueError("服务器已被移除，请关闭此编辑窗口。")
        if any(self.owner.display_name(alias) == profile["name"]
               for alias in self.owner.aliases if alias != self.server_id):
            raise ValueError("该显示别名已存在，请使用不同的名字。")

    def respond(self, _, response):
        if self.busy:
            return
        if response != Gtk.ResponseType.OK:
            self.destroy()
            return
        if self.loading:
            return
        host = self.host.get_text().strip()
        password = "" if self.clear_password.get_active() else self.password.get_text()
        keep_password = (self.original_profile.get("password_saved", False)
                         and not self.clear_password.get_active())
        try:
            profile = validate_server({"name": self.name.get_text().strip() or host, "host": host,
                                       "username": self.username.get_text().strip(),
                                       "port": self.port.get_value_as_int(),
                                       "password_saved": bool(password) or keep_password})
            if any(char in password for char in "\r\n\0"):
                raise ValueError("密码不能包含换行或空字符。")
            self.check_current(profile)
            if self.owner.load_error:
                raise ValueError("请先修复现有服务器配置并重新启动，避免覆盖原有数据。")
        except ValueError as error:
            self.error_label.set_text(str(error))
            return
        server_id = self.server_id or "server-" + uuid.uuid4().hex
        if self.server_id and password:
            # Stage a new secret; never overwrite the old one before JSON commits.
            profile["credential_id"] = "password-" + uuid.uuid4().hex
        elif keep_password and "credential_id" in self.original_profile:
            profile["credential_id"] = self.original_profile["credential_id"]
        self.busy = True
        self.save_application = self.owner.get_application()
        if self.save_application:
            self.save_application.hold()
        self.grid.set_sensitive(False)
        self.set_response_sensitive(Gtk.ResponseType.OK, False)
        self.set_response_sensitive(Gtk.ResponseType.CANCEL, False)
        self.error_label.set_text("正在保存…如系统提示，请解锁钥匙环。")

        def work():
            error = None
            try:
                if password:
                    credentials.save_password(profile.get("credential_id", server_id), profile["name"], password)
            except Exception:
                error = "保存失败，请检查系统钥匙环是否可用、已解锁。"
            GLib.idle_add(self.finished, server_id, profile, error, bool(password) and error is None)

        threading.Thread(target=work, daemon=True).start()

    def finished(self, server_id, profile, error, secret_saved):
        committed = False
        old_profile = self.owner.profiles.get(server_id, {})
        if not self.closed and error is None:
            # Merge on the UI thread: other independent forms may have saved.
            aliases = self.owner.aliases if self.server_id else self.owner.aliases + [server_id]
            profiles = dict(self.owner.profiles, **{server_id: profile})
            try:
                self.check_current(profile)
                self.owner.store.save(aliases, profiles)
            except ValueError as failure:
                error = str(failure)
            except OSError:
                error = "保存失败，请检查配置目录是否可写。"
            else:
                committed = True
                self.owner.aliases, self.owner.profiles = aliases, profiles
                if self.server_id:
                    self.owner.server_updated(server_id)
                else:
                    self.owner.add_row(server_id)
        cleanup = None
        new_key = profile.get("credential_id", server_id)
        old_key = old_profile.get("credential_id", server_id)
        if secret_saved and not committed:
            cleanup = new_key
        elif committed and old_profile.get("password_saved") and (
                not profile["password_saved"] or old_key != new_key):
            cleanup = old_key
        if committed:
            self.password.set_text("")
            self.destroy()
        if cleanup:
            def clear_secret():
                message = error
                try:
                    credentials.delete_password(cleanup)
                except Exception:
                    message = (message + "\n" if message else "") + (
                        "钥匙环中的旧/未使用密码未能清除，可在“密码和密钥”中移除 wTerm · " +
                        old_profile.get("name", profile["name"]) + " 对应条目。")
                GLib.idle_add(self.finish_save, message, committed)
            threading.Thread(target=clear_secret, daemon=True).start()
        else:
            self.finish_save(error, committed)
        return False

    def finish_save(self, error, committed=False):
        self.busy = False
        if not self.closed and error:
            self.error_label.set_text(error)
            self.grid.set_sensitive(True)
            self.set_response_sensitive(Gtk.ResponseType.OK, True)
            self.set_response_sensitive(Gtk.ResponseType.CANCEL, True)
        if self.save_application:
            self.save_application.release()
        if committed and error and not self.owner.closed:
            self.owner.info("服务器已保存，密码清理未完成", error)
        return False


class TerminalSearch(Gtk.Box):
    def __init__(self, terminal):
        super().__init__(spacing=6, margin=6)
        self.terminal = terminal
        self.pattern = None
        self.set_no_show_all(True)
        self.entry = Gtk.SearchEntry(placeholder_text="搜索当前终端（含滚动历史）")
        self.pack_start(self.entry, True, True, 0)
        self.ignore_case = Gtk.CheckButton(label="忽略大小写", active=True)
        self.pack_start(self.ignore_case, False, False, 0)
        self.pack_start(button("↑", lambda _: self.find(True), "上一处 · Shift+Enter"), False, False, 0)
        self.pack_start(button("↓", lambda _: self.find(), "下一处 · Enter"), False, False, 0)
        self.result = Gtk.Label()
        self.pack_start(self.result, False, False, 0)
        self.pack_start(button("×", lambda _: self.close(), "关闭搜索 · Esc"), False, False, 0)
        self.entry.connect("search-changed", lambda _: self.find() if self.get_visible() else None)
        self.ignore_case.connect("toggled", lambda _: self.find())
        self.entry.connect("key-press-event", self.key_pressed)
        self.entry.connect("stop-search", lambda _: self.close())
        for child in self.get_children():
            child.show_all()

    def open(self):
        self.show()
        self.entry.grab_focus()
        self.entry.select_region(0, -1)
        if self.pattern is None:
            self.find()

    def close(self):
        self.hide()
        self.terminal.search_set_regex(None, 0)
        self.terminal.unselect_all()
        self.pattern = None
        self.result.set_text("")
        self.terminal.grab_focus()

    def key_pressed(self, _, event):
        if event.keyval == Gdk.KEY_Escape:
            self.close()
        elif event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.find(bool(event.state & Gdk.ModifierType.SHIFT_MASK))
        else:
            return False
        return True

    def find(self, backwards=False):
        text = self.entry.get_text()
        if not text:
            self.terminal.search_set_regex(None, 0)
            self.terminal.unselect_all()
            self.pattern = None
            self.result.set_text("")
            return
        pattern = (text, self.ignore_case.get_active())
        if pattern != self.pattern:
            literal = text.replace("\\E", "\\E\\\\E\\Q")
            expression = "(*UTF)(*UCP)" + ("(?i)" if pattern[1] else "") + "\\Q" + literal + "\\E"
            # VTE requires PCRE2_MULTILINE; quote input to search literal text.
            regex = Vte.Regex.new_for_search(expression, -1, 0x00000400)
            self.terminal.search_set_regex(regex, 0)
            self.terminal.search_set_wrap_around(True)
            self.pattern = pattern
        find = self.terminal.search_find_previous if backwards else self.terminal.search_find_next
        # At the wrap boundary VTE can clear the selection before starting over.
        found = find() or find()
        self.result.set_text("已高亮匹配" if found else "未找到")


class Session(Gtk.Box):
    # Let VTE map the pointer to its own grid, including scrollback and wide glyphs.
    NONSPACE = Vte.Regex.new_for_match(r"(*UTF)(*UCP)\S+", -1, 0x00000400)

    def __init__(self, window, alias, number, argv):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window, self.alias, self.number, self.argv = window, alias, number, argv
        self.alive = False
        self.pending = False
        self.closed = False
        self.pid = None
        # Mouse clicks: a drag that selects copies; a plain click pastes unless a
        # second click (double-click selection) follows within the double-click time.
        self.click = None
        self.paste_timer = None
        # number is a stable drag identity; tab_title follows the page position.
        self.tab_title = f"[{number}]"
        self.tab_suffix = ""
        self.activity_title = ""
        self.tab_label = Gtk.Label(label=self.tab_title)
        self.tab_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.tab_label.set_xalign(0)
        # Keep the natural label width small; the row supplies its fixed width.
        self.tab_label.set_width_chars(1)
        self.tab_label.set_max_width_chars(1)
        self.tab_label.set_tooltip_text(self.tab_title)
        self.terminal = Vte.Terminal()
        # VTE 0.76+ can keep complete rows against the bottom edge even when
        # a maximized/Wayland window leaves a fraction of a character cell.
        if hasattr(self.terminal, "set_yalign"):
            self.terminal.set_yalign(Vte.Align.END)
        self.terminal.set_scrollback_lines(window.preferences["scrollback_lines"])
        self.terminal.set_audible_bell(False)
        self.terminal.set_scroll_on_keystroke(True)
        self.terminal.set_scroll_on_output(False)
        self.terminal.set_mouse_autohide(True)
        apply_appearance(self.terminal, window.appearance)
        self.terminal.set_hexpand(True)
        self.terminal.set_vexpand(True)
        self.search_bar = TerminalSearch(self.terminal)
        self.pack_start(self.search_bar, False, False, 0)
        settings = dict(window.appearance, **window.background_settings)
        self.background = BackgroundBox(window.background_renderer, settings, terminal=True,
                                        anchor=window.background_layout,
                                        orientation=Gtk.Orientation.HORIZONTAL)
        body = self.background
        apply_appearance(self.terminal, settings)
        body.pack_start(self.terminal, True, True, 0)
        body.pack_start(Gtk.Scrollbar(orientation=Gtk.Orientation.VERTICAL,
                                     adjustment=self.terminal.get_vadjustment()), False, False, 0)
        self.pack_start(body, True, True, 0)
        self.status_detail = "正在启动…"
        self.terminal.connect("child-exited", self.exited)
        self.terminal.connect("window-title-changed", self.title_changed)
        self.terminal.connect("button-press-event", self.context_menu)
        self.terminal.connect("button-press-event", self.pressed)
        self.terminal.connect("button-release-event", self.released)
        self.terminal.connect("focus-out-event", self.cancel_paste)
        self.terminal.connect("unmap", self.cancel_paste)
        self.show_all()
        self.start()

    @property
    def active(self):
        return self.alive or self.pending

    def set_tab_position(self, position):
        self.tab_title = f"[{position}]"
        self.refresh_tab_label()

    def refresh_tab_label(self):
        activity = self.activity_title or Path(self.argv[0]).name
        # A directory/file named codex is not a reported Codex application title.
        codex = self.active and re.search(r"(?<![\w/.-])codex(?![\w/.-])",
                                         activity, re.IGNORECASE)
        marker = " [CODEX]" if codex else ""
        title = f"{self.tab_title}{marker} {activity}{self.tab_suffix}"
        self.tab_label.set_text(title)
        self.tab_label.set_tooltip_text(title)

    def start(self):
        if self.closed or self.active:
            return
        self.pending = True
        self.pid = None
        self.cancel = Gio.Cancellable()
        self.status_detail = "正在启动 " + self.window.display_name(self.alias) + "…"
        self.activity_title = ""
        self.tab_suffix = ""
        self.refresh_tab_label()
        self.window.render_status()
        env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
        env.update(credentials.ssh_environment(self.alias, self.window.profiles.get(self.alias)))
        try:
            self.terminal.spawn_async(
                Vte.PtyFlags.DEFAULT, str(Path.home()), self.argv,
                [f"{key}={value}" for key, value in env.items()],
                GLib.SpawnFlags.DEFAULT, None, None, -1, self.cancel, self.spawned, None)
        except GLib.Error as error:
            self.spawned(self.terminal, -1, error, None)

    def spawned(self, terminal, pid, error, *_):
        self.pending = False
        if self.closed:
            return
        if error:
            self.status_detail = "启动失败：" + error.message
            self.tab_suffix = " · 失败"
            self.refresh_tab_label()
        else:
            self.pid = pid
            self.alive = True
            self.status_detail = self.window.display_name(self.alias) + " · 会话运行中"
            terminal.grab_focus()
        self.window.render_status()

    def exited(self, terminal, status):
        self.cancel_paste()
        self.alive = self.pending = False
        self.pid = None
        if self.closed:
            return
        code = os.waitstatus_to_exitcode(status)
        self.status_detail = f"会话已结束 · 退出码 {code} · 输出已保留"
        self.tab_suffix = " · 已结束"
        self.refresh_tab_label()
        self.window.render_status()

    def title_changed(self, terminal):
        # Titles may contain newlines; tabs and their tooltips remain one line.
        self.activity_title = " ".join((terminal.get_window_title() or "").split())
        self.refresh_tab_label()

    def context_menu(self, terminal, event):
        if event.button != 3:
            return False
        self.cancel_paste()
        menu = Gtk.Menu()
        self.window.interface_style.attach(menu)
        for name, action in [("复制", lambda _: terminal.copy_clipboard_format(Vte.Format.TEXT)),
                             ("粘贴", lambda _: terminal.paste_clipboard()),
                             ("全选", lambda _: terminal.select_all())]:
            item = Gtk.MenuItem(label=name)
            item.connect("activate", action)
            menu.append(item)
        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    def pressed(self, terminal, event):
        self.cancel_paste()
        if (event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS
                and Gtk.get_event_widget(event) is terminal
                and not terminal.event_check_regex_simple(event, [self.NONSPACE], 0)):
            self.click = (event.x, event.y)
        return False

    def released(self, terminal, event):
        # Runs after VTE's own release handler, so an empty click has no selection.
        if event.button != 1:
            return False
        if terminal.get_has_selection():
            terminal.copy_clipboard_format(Vte.Format.TEXT)
        elif (self.click and Gtk.get_event_widget(event) is terminal
              and all(abs(a - b) <= 4 for a, b in zip((event.x, event.y), self.click))
              and not terminal.event_check_regex_simple(event, [self.NONSPACE], 0)):
            # Defer the paste: the release of a double-click's first click must not paste.
            delay = Gtk.Settings.get_default().get_property("gtk-double-click-time")
            self.paste_timer = GLib.timeout_add(delay, self.click_paste)
        self.click = None
        return False

    def click_paste(self):
        self.paste_timer = None
        if (not self.closed and self.alive and self.window.current_session() is self
                and self.terminal.has_focus() and not self.terminal.get_has_selection()):
            self.terminal.paste_clipboard()
        return GLib.SOURCE_REMOVE

    def cancel_paste(self, *_):
        self.click = None
        if self.paste_timer is not None:
            GLib.source_remove(self.paste_timer)
            self.paste_timer = None

    def dispose(self):
        self.closed = True
        self.cancel_paste()
        self.cancel.cancel()
        # Destroying the terminal releases its PTY and hangs up the child.
        self.destroy()


class SessionTab(Gtk.Box):
    """A fixed logical width, independent of the terminal title's length."""

    WIDTH = 240

    def do_get_preferred_width(self):
        return self.WIDTH, self.WIDTH


class SessionNotebook(Gtk.Notebook):
    """Native session pages with a scrollable tab strip."""

    def __init__(self):
        super().__init__(show_tabs=False, show_border=False)
        self.tabs = {}
        self.tab_css = Gtk.CssProvider()
        self.tab_css.load_from_data(b"""
            .session-tab {
                border: 1px solid alpha(@theme_fg_color, 0.18);
                border-radius: 5px 5px 0 0;
                background-color: alpha(@theme_fg_color, 0.04);
            }
            .session-tab.active {
                background-color: @theme_base_color;
                border-bottom-color: @theme_selected_bg_color;
                box-shadow: inset 0 -2px @theme_selected_bg_color;
            }
            .session-tab-select, .session-tab-close {
                background: none;
                border: none;
                box-shadow: none;
            }
            .session-tab-close {
                min-width: 24px;
                min-height: 24px;
                padding: 0;
            }
            .session-tab-close:hover {
                background-color: alpha(@theme_fg_color, 0.12);
            }
            .session-tab-new {
                min-width: 32px;
                min-height: 28px;
                padding: 0;
                font-size: 140%;
                font-weight: bold;
            }
        """)
        self.panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bar = Gtk.Box(spacing=3)
        bar.get_style_context().add_class("workspace-tabs")
        self.tab_strip = Gtk.Box(spacing=3)
        self.tab_strip.get_style_context().add_class("workspace-tabs")
        self.tab_scroll = Gtk.ScrolledWindow()
        self.tab_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        # Fit the tabs until they overflow. Only the tabs scroll, never the + button.
        self.tab_scroll.set_propagate_natural_width(True)
        self.tab_scroll.add(self.tab_strip)
        bar.pack_start(self.tab_scroll, False, True, 0)
        self.add_button = Gtk.Button(label="+")
        self.add_button.set_tooltip_text("新会话")
        self.add_button.set_focus_on_click(False)
        self.add_button.get_accessible().set_name("新建会话标签")
        style = self.add_button.get_style_context()
        style.add_class("session-tab-new")
        style.add_provider(self.tab_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        bar.pack_start(self.add_button, False, False, 0)
        self.panel.pack_start(bar, False, False, 0)
        self.panel.pack_start(self, True, True, 0)
        self.drag_target = Gtk.TargetEntry.new(
            f"application/x-wterm-tab-{id(self)}", Gtk.TargetFlags.SAME_APP, 0)
        self.connect("switch-page", self.page_selected)
        self.connect("page-removed", self.page_removed)
        self.connect("page-reordered", self.page_reordered)
        self.tab_strip.connect("size-allocate", lambda *_: self.reveal_current())
        self.tab_scroll.get_hadjustment().connect("changed", lambda *_: self.reveal_current())

    def add_tab(self, session, close_session):
        row = SessionTab()
        row.set_size_request(SessionTab.WIDTH, -1)
        select = Gtk.ToggleButton()
        select.set_relief(Gtk.ReliefStyle.NONE)
        select.set_focus_on_click(False)
        select.add(session.tab_label)
        select.connect("clicked", self.select_clicked, session)
        close = button("×", lambda _: close_session(session), "关闭会话")
        close.get_accessible().set_name("关闭会话")
        close.set_relief(Gtk.ReliefStyle.NONE)
        close.set_focus_on_click(False)
        close.set_margin_start(4)
        close.set_margin_end(5)
        close.set_margin_top(4)
        close.set_margin_bottom(4)
        for widget, css_class in ((row, "session-tab"), (select, "session-tab-select"),
                                  (close, "session-tab-close")):
            style = widget.get_style_context()
            style.add_class(css_class)
            style.add_provider(self.tab_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        row.pack_start(select, True, True, 0)
        row.pack_end(close, False, False, 0)
        self.tabs[session] = (row, select)
        self.tab_strip.pack_start(row, False, False, 0)
        self.tab_scroll.show()
        select.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, [self.drag_target], Gdk.DragAction.MOVE)
        select.drag_dest_set(Gtk.DestDefaults.ALL, [self.drag_target], Gdk.DragAction.MOVE)
        select.connect("drag-data-get", lambda widget, context, data, info, timestamp:
                       data.set(data.get_target(), 8, str(session.number).encode()))
        select.connect("drag-data-received", self.tab_dropped, session)
        row.show_all()
        self.renumber_tabs()
        self.sync_selection(self.get_nth_page(self.get_current_page()))

    def select_session(self, session):
        self.set_current_page(self.page_num(session))
        self.sync_selection(session)
        session.terminal.grab_focus()

    def sync_selection(self, current):
        for session, (row, select) in self.tabs.items():
            active = session is current
            style = row.get_style_context()
            if active:
                style.add_class("active")
            else:
                style.remove_class("active")
            # set_active emits clicked, so block our selection handler while syncing.
            if select.get_active() != active:
                select.handler_block_by_func(self.select_clicked)
                select.set_active(active)
                select.handler_unblock_by_func(self.select_clicked)

    def select_clicked(self, widget, session):
        self.select_session(session)

    def page_selected(self, notebook, page, index):
        self.sync_selection(page)
        GLib.idle_add(self.reveal_current)
        GLib.idle_add(page.terminal.grab_focus)

    def reveal_current(self):
        current = self.get_nth_page(self.get_current_page())
        if current not in self.tabs:
            return False
        row = self.tabs[current][0]
        x, _ = row.translate_coordinates(self.tab_strip, 0, 0)
        end = x + row.get_allocated_width()
        self.tab_scroll.get_hadjustment().clamp_page(x, end)
        return False

    def page_removed(self, notebook, session, index):
        row, select = self.tabs.pop(session)
        row.destroy()
        if not self.tabs:
            self.tab_scroll.hide()
        self.renumber_tabs()

    def renumber_tabs(self):
        for index in range(self.get_n_pages()):
            self.get_nth_page(index).set_tab_position(index + 1)

    def page_reordered(self, notebook, session, index):
        self.tab_strip.reorder_child(self.tabs[session][0], index)
        self.renumber_tabs()
        self.reveal_current()

    def tab_dropped(self, widget, context, x, y, data, info, timestamp, target):
        number = bytes(data.get_data()).decode("ascii")
        source = next((session for session in self.tabs if str(session.number) == number), None)
        if source is not None:
            self.reorder_child(source, self.page_num(target))
        Gtk.drag_finish(context, source is not None, False, timestamp)


class Window(Gtk.ApplicationWindow):
    def __init__(self, application=None, store=None, command_factory=None):
        super().__init__(application=application, title="wTerm")
        visual = self.get_screen().get_rgba_visual()
        if visual:
            self.set_visual(visual)
        self.set_default_size(1120, 720)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_wmclass("wterm", "wTerm")
        self.set_icon_from_file(str(Path(__file__).with_name("workbench.svg")))
        self.store = store or AliasStore()
        self.server_dialog = None
        self.server_editors = {}
        self.appearance_dialog = None
        self.about_dialog = None
        self.preferences_dialog = None
        self.preferences_store = PreferencesStore(self.store.path.with_name("terminal.json"))
        self.preferences_error = None
        try:
            self.preferences = self.preferences_store.load()
        except (OSError, ValueError) as error:
            self.preferences = default_preferences()
            self.preferences_error = str(error)
        self.appearance_store = AppearanceStore(self.store.path.with_name("appearance.json"))
        self.appearance_error = None
        try:
            self.appearance = self.appearance_store.load()
        except (OSError, ValueError) as error:
            self.appearance = default_appearance()
            self.appearance_error = str(error)
        self.interface_style = InterfaceStyle(self)
        self.interface_style.apply(self.appearance)
        self.background_renderer = BackgroundRenderer()
        self.background_settings = {key: self.appearance[key] for key in BACKGROUND_DEFAULTS}
        self.background_renderer.changed = self.background_changed
        self.connect("destroy", lambda *_: self.background_renderer.close())
        self.command_factory = command_factory or self.default_command
        self.groups, self.rows, self.counters = {}, {}, {}
        self.current = None
        self.closed = False
        self.load_error = None
        try:
            self.aliases = self.store.load()
        except (OSError, ValueError) as error:
            self.aliases = []
            self.load_error = str(error)
        self.profiles = dict(self.store.profiles)
        header = Gtk.HeaderBar(title="wTerm")
        self.header = header
        header.set_show_close_button(True)
        self.sidebar_toggle = Gtk.ToggleButton(active=True)
        self.sidebar_toggle.set_focus_on_click(False)
        self.sidebar_toggle.set_image(symbolic_icon("wterm-sidebar-symbolic"))
        self.sidebar_toggle.set_tooltip_text("收起服务器栏")
        self.sidebar_toggle.get_accessible().set_name("展开或收起服务器栏")
        header.pack_start(self.sidebar_toggle)
        self.add_button = button("新会话", lambda _: self.new_session(), "新会话",
                                 icon_name="wterm-plus-symbolic")
        self.add_button.set_focus_on_click(False)
        self.add_button.get_accessible().set_name("新会话")
        self.add_button.set_sensitive(False)
        header.pack_start(self.add_button)
        self.settings_button = button("设置", lambda _: self.show_appearance(), "偏好设置",
                                      icon_name="wterm-settings-symbolic")
        self.settings_button.set_focus_on_click(False)
        header.pack_end(self.settings_button)
        self.files_toggle = Gtk.ToggleButton()
        self.files_toggle.set_focus_on_click(False)
        self.files_toggle.set_image(symbolic_icon("wterm-folder-symbolic"))
        self.files_toggle.set_always_show_image(True)
        self.files_toggle.get_accessible().set_name("展开或收起文件栏")
        self.files_toggle.set_tooltip_text("展开文件栏（SFTP）")
        header.pack_end(self.files_toggle)
        self.search_button = button("", lambda _: self.show_terminal_search(),
                                    icon_name="wterm-search-symbolic")
        self.search_button.get_accessible().set_name("搜索终端输出")
        self.search_button.set_sensitive(False)
        self.refresh_search_hint()
        header.pack_end(self.search_button)
        self.set_titlebar(header)
        pane = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        # Keep the resize hit area out of the terminal's first character cell.
        pane.set_wide_handle(True)
        self.pane = pane
        self.sidebar_width = 220
        pane.set_position(220)
        layout = BackgroundBox(self.background_renderer, self.appearance, orientation=Gtk.Orientation.VERTICAL)
        self.background_layout = layout
        self.add(layout)
        layout.pack_start(pane, True, True, 0)
        self.status_bar = Gtk.Box(spacing=8, margin=6)
        self.status_bar.get_style_context().add_class("workspace-status")
        connection = Gtk.Box(spacing=4)
        self.connection_label = Gtk.Label(label="未选择服务器", xalign=0)
        self.connection_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.connection_label.set_max_width_chars(24)
        connection.pack_start(self.connection_label, False, False, 0)
        self.reconnect = button("重新连接", lambda _: self.reconnect_current())
        self.reconnect.set_relief(Gtk.ReliefStyle.NONE)
        self.reconnect.set_no_show_all(True)
        connection.pack_start(self.reconnect, False, False, 0)
        self.status_bar.pack_start(connection, False, False, 0)
        layout.pack_end(self.status_bar, False, False, 0)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=10)
        self.sidebar = side
        self.server_dock = self.make_sidebar_dock()
        side.get_style_context().add_class("workspace-sidebar")
        side.set_size_request(170, -1)
        self.search = Gtk.SearchEntry(placeholder_text="搜索别名或 IP")
        self.search.connect("search-changed", lambda _: self.server_list.invalidate_filter())
        side.pack_start(self.search, False, False, 0)
        self.server_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.server_drag_target = Gtk.TargetEntry.new(
            f"application/x-wterm-server-{id(self)}", Gtk.TargetFlags.SAME_APP, 0)
        self.server_drag_alias = ""
        # ListBox receives pointer presses on its windowless rows.
        self.server_list.drag_source_set(
            Gdk.ModifierType.BUTTON1_MASK, [self.server_drag_target], Gdk.DragAction.MOVE)
        self.server_list.connect("button-press-event", self.server_drag_pressed)
        self.server_list.connect("drag-begin", self.server_drag_begin)
        self.server_list.connect("drag-data-get", lambda widget, context, data, info, timestamp:
                                 data.set(data.get_target(), 8, self.server_drag_alias.encode("ascii")))
        self.server_drag_css = Gtk.CssProvider()
        self.server_drag_css.load_from_data(b"""
            .server-drop-before { box-shadow: inset 0 2px @theme_selected_bg_color; }
            .server-drop-after { box-shadow: inset 0 -2px @theme_selected_bg_color; }
        """)
        self.server_list.set_filter_func(lambda row: not row.alias or
                                        self.search.get_text().lower() in
                                        (self.display_name(row.alias) + " " +
                                         self.profiles.get(row.alias, {}).get("host", "")).lower())
        self.server_list.connect("row-selected", self.selected)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self.server_list)
        side.pack_start(scroll, True, True, 0)
        self.add_server_button = button("添加服务器", lambda _: self.add_dialog(), "新增服务器")
        side.pack_end(self.add_server_button, False, False, 0)
        self.server_dock.pack_start(side, True, True, 0)
        pane.pack1(self.server_dock, False, False)
        self.stack = Gtk.Stack()
        welcome = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        welcome.set_valign(Gtk.Align.CENTER)
        welcome.set_halign(Gtk.Align.CENTER)
        welcome.pack_start(Gtk.Image.new_from_pixbuf(
            self.get_icon().scale_simple(64, 64, GdkPixbuf.InterpType.BILINEAR)), False, False, 0)
        welcome.pack_start(Gtk.Label(label="你的服务器，一个工作台"), False, False, 0)
        welcome.pack_start(Gtk.Label(label="点击左侧“添加服务器”新增服务器。\n"
                                    "选择服务器后，点击标签旁的 ＋ 新建会话。\n"
                                    "切换服务器会保留当前连接。", justify=Gtk.Justification.CENTER), False, False, 0)
        self.stack.add_named(welcome, "welcome")
        self.files = FileTransfers(self)
        self.file_dock = self.make_sidebar_dock()
        self.file_dock.pack_start(self.files.panel, True, True, 0)
        self.file_pane = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.file_pane.set_wide_handle(True)
        self.file_pane.pack1(self.stack, True, False)
        self.file_pane.pack2(self.file_dock, False, False)
        pane.pack2(self.file_pane, True, False)
        self.files.bind_pane()
        pane.connect("notify::position", self.sidebar_position_changed)
        self.add_row("")
        for alias in self.aliases:
            self.add_row(alias)
        self.connect("key-press-event", self.key_pressed)
        self.connect("delete-event", self.close_window)
        self.files.panel.hide()
        self.files.panel.set_no_show_all(True)
        # Initialize children while keeping the dock itself hidden.
        for child in self.files.panel.get_children():
            child.show_all()
        self.show_all()
        self.file_dock.hide()
        self.file_dock.set_no_show_all(True)
        self.server_dock.set_no_show_all(True)
        self.background_renderer.request(self.appearance)
        self.files_toggle.connect("toggled", self.files.toggle)
        side.set_no_show_all(True)
        self.sidebar_toggle.connect("toggled", self.toggle_sidebar)
        self.server_list.unselect_all()
        self.stack.set_visible_child_name("welcome")
        self.connect("destroy", self.on_destroy)
        if self.load_error:
            GLib.idle_add(self.info, "读取配置失败", self.load_error)
        if self.appearance_error:
            GLib.idle_add(self.info, "读取外观配置失败", self.appearance_error)
        if self.preferences_error:
            GLib.idle_add(self.info, "读取终端配置失败", self.preferences_error)

    def toggle_sidebar(self, toggle):
        visible = toggle.get_active()
        if not visible:
            self.sidebar_width = self.pane.get_position()
        self.sidebar.set_visible(visible)
        self.server_dock.set_visible(visible)
        if visible:
            self.pane.set_position(self.sidebar_width)
        else:
            self.pane.set_position(SIDEBAR_RAIL_WIDTH)
        toggle.set_tooltip_text("收起服务器栏" if visible else "展开服务器栏")

    def make_sidebar_dock(self):
        dock = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        dock.set_size_request(SIDEBAR_RAIL_WIDTH, -1)
        dock.get_style_context().add_class("workspace-sidebar")
        return dock

    def sidebar_position_changed(self, pane, _property):
        if not self.sidebar_toggle.get_active() and pane.get_position() != SIDEBAR_RAIL_WIDTH:
            pane.set_position(SIDEBAR_RAIL_WIDTH)

    def on_destroy(self, *_):
        self.closed = True

    def current_session(self):
        notebook = self.groups.get(self.current)
        return notebook.get_nth_page(notebook.get_current_page()) if notebook else None

    def render_status(self, session=None):
        session = session or self.current_session()
        self.add_button.set_sensitive(self.current is not None)
        self.search_button.set_sensitive(session is not None)
        server = self.display_name(self.current)
        if session is None:
            text = "未选择服务器" if self.current is None else server + " · 无会话"
            detail = None
        else:
            state = "正在连接…" if session.pending else "在线" if session.alive else ""
            text = server + " · " + state
            detail = session.status_detail
        self.connection_label.set_text(text)
        self.connection_label.set_tooltip_text(detail or text)
        self.reconnect.set_label("重新连接" if self.current else "重新打开")
        self.reconnect.set_tooltip_text(detail)
        self.reconnect.set_visible(session is not None and not session.active)

    def reconnect_current(self):
        session = self.current_session()
        if session is not None:
            session.start()

    def session_switched(self, notebook, page, index, alias):
        if alias == self.current:
            self.render_status(page)

    def show_shortcuts(self):
        return self.show_terminal_settings(1)

    def show_terminal_settings(self, page=0):
        if self.preferences_dialog is None:
            self.preferences_dialog = PreferencesDialog(self)
        self.preferences_dialog.set_transient_for(self.appearance_dialog or self)
        self.preferences_dialog.notebook.set_current_page(page)
        self.preferences_dialog.present()
        return self.preferences_dialog

    def refresh_search_hint(self):
        binding = self.preferences["shortcuts"]["search"]
        title = self.search_button.get_accessible().get_name()
        if binding:
            title += " · " + Gtk.accelerator_get_label(*Gtk.accelerator_parse(binding))
        self.search_button.set_tooltip_text(title)

    def set_preferences(self, settings):
        self.preferences = settings
        self.refresh_search_hint()
        if self.appearance_dialog is not None:
            self.appearance_dialog.refresh_scrollback()
        for group in self.groups.values():
            for session in group.get_children():
                session.terminal.set_scrollback_lines(settings["scrollback_lines"])

    def show_about(self):
        if self.about_dialog is None:
            dialog = Gtk.AboutDialog(title="关于 wTerm", program_name="wTerm",
                                     version=APP_VERSION, logo=self.get_icon(),
                                     comments="支持本地终端、分组 SSH 会话和 SFTP 文件传输（Python / GTK3）",
                                     website="https://github.com/EchoWangHF/wterm",
                                     transient_for=self.appearance_dialog or self,
                                     modal=False, destroy_with_parent=True)
            self.interface_style.attach(dialog)
            dialog.connect("response", lambda widget, *_: widget.destroy())
            dialog.connect("destroy", lambda *_: setattr(self, "about_dialog", None))
            self.about_dialog = dialog
        self.about_dialog.present()

    def show_diagnostics(self):
        path = diagnostics.get_log_path()
        self.info("诊断日志", (f"日志文件：{path}\n崩溃／手动线程栈：{path.parent / 'crash.log'}\n"
                              f"当前进程 PID：{os.getpid()}\n\n"
                              "默认记录窗口、文件任务和异常；界面超过 10 秒无心跳会自动记录线程栈。\n"
                              "主日志最多保留 4 份，每份约 2 MiB。\n"
                              "不记录密码、终端正文或传输文件内容。\n"
                              "详细日志可在启动前设置 WTERM_LOG_LEVEL=DEBUG。"
                              if path else "诊断日志尚未初始化，请从 wterm 启动器重新启动应用。"),
                  parent=self.appearance_dialog)

    def set_appearance(self, settings):
        LOG.info("Appearance applied theme=%s interface=%s", settings["theme"],
                 settings.get("interface_theme", "terminal"))
        previous_font = self.appearance.get("font")
        self.appearance = settings.copy()
        self.preview_background(settings)
        font_changed = settings["font"] != previous_font
        for group in self.groups.values():
            for session in group.get_children():
                apply_appearance(session.terminal, settings)
                if font_changed:
                    session.terminal.set_font_scale(1.0)

    def background_changed(self):
        if self.appearance_dialog:
            self.appearance_dialog.background_status()

    def preview_background(self, settings, *, reload_image=False):
        self.interface_style.apply(settings)
        self.background_settings = {key: settings.get(key, default)
                                    for key, default in BACKGROUND_DEFAULTS.items()}
        self.background_layout.update(settings)
        self.background_renderer.request(settings, reload_image=reload_image)
        # Live-preview terminal colors and background effects together with the
        # chrome while keeping the saved font so PTY grid dimensions do not jump.
        terminal_settings = dict(settings, font=self.appearance["font"])
        for group in self.groups.values():
            for session in group.get_children():
                session.background.update(terminal_settings)
                apply_appearance(session.terminal, terminal_settings)

    def display_name(self, alias):
        return self.profiles[alias]["name"] if alias in self.profiles else alias or "本地终端"

    def default_command(self, alias):
        if alias in self.profiles:
            return server_ssh_command(self.profiles[alias])
        return ssh_command(alias) if alias else [pwd.getpwuid(os.getuid()).pw_shell or "/bin/bash", "-l"]

    def info(self, title, message, parent=None):
        dialog = Gtk.MessageDialog(transient_for=parent or self, modal=True, message_type=Gtk.MessageType.INFO,
                                   buttons=Gtk.ButtonsType.OK, text=title)
        dialog.format_secondary_text(message)
        self.interface_style.attach(dialog)
        dialog.run()
        dialog.destroy()
        return False

    def confirm(self, title, message):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text=title)
        dialog.format_secondary_text(message)
        self.interface_style.attach(dialog)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "关闭", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        answer = dialog.run() == Gtk.ResponseType.OK
        dialog.destroy()
        return answer

    def persist(self, aliases):
        if self.load_error:
            self.info("配置不可写入", "请先修复现有配置并重新启动，避免覆盖原有数据。\n" + self.load_error)
            return False
        try:
            self.store.save(aliases)
        except OSError as error:
            self.info("保存失败", str(error))
            return False
        self.aliases = aliases
        self.profiles = dict(self.store.profiles)
        return True

    def add_row(self, alias):
        row = Gtk.ListBoxRow()
        row.alias = alias
        label = Gtk.Label(label=self.display_name(alias), xalign=0, margin=12)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        row.add(label)
        self.update_row(row)
        if alias:
            row.get_style_context().add_provider(
                self.server_drag_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            row.drag_dest_set(Gtk.DestDefaults.ALL, [self.server_drag_target], Gdk.DragAction.MOVE)
            row.connect("drag-motion", self.server_drag_motion)
            row.connect("drag-leave", self.clear_server_drop)
            row.connect("drag-data-received", self.server_dropped)
        self.rows[alias] = row
        self.server_list.add(row)
        row.show_all()

    def update_row(self, row):
        alias = row.alias
        row.get_child().set_text(self.display_name(alias))
        profile = self.profiles.get(alias)
        row.set_tooltip_text((f'{profile["username"]}@{profile["host"]} · 端口 {profile["port"]}')
                             if profile else "ssh " + alias if alias else "本地登录 shell")
        if alias:
            row.set_tooltip_text(row.get_tooltip_text() + "\n拖动可调整服务器顺序；右键管理服务器")

    def server_updated(self, alias):
        if self.files.panel.endpoint and self.files.panel.endpoint.server_id == alias:
            self.files.select_server(alias)
        self.update_row(self.rows[alias])
        self.server_list.invalidate_filter()
        # A running process keeps its connection; the next restart uses new argv.
        if alias in self.groups:
            for session in self.groups[alias].get_children():
                session.argv = self.command_factory(alias)
        self.update_server_title()
        self.render_status()

    def server_context_menu(self, alias):
        menu = Gtk.Menu()
        item = Gtk.MenuItem(label="编辑服务器")
        item.connect("activate", lambda *_: self.edit_dialog(alias))
        menu.append(item)
        remove = Gtk.MenuItem(label="移除服务器")
        remove.connect("activate", lambda *_: self.remove_alias(alias))
        menu.append(remove)
        duplicate = Gtk.MenuItem(label="复制服务器")
        duplicate.connect("activate", lambda *_: self.duplicate_alias(alias))
        menu.append(duplicate)
        files = Gtk.MenuItem(label="浏览服务器文件")
        files.connect("activate", lambda *_: self.files.show_server(alias))
        menu.append(files)
        menu.attach_to_widget(self.server_list, None)
        self.interface_style.attach(menu)
        menu.connect("selection-done", lambda *_: menu.destroy())
        menu.show_all()
        return menu

    def server_drag_pressed(self, widget, event):
        row = self.server_list.get_row_at_y(int(event.y))
        if event.button == 3 and row and row.alias:
            self.server_context_menu(row.alias).popup_at_pointer(event)
            return True
        if event.button == 1:
            self.server_drag_alias = row.alias if row else ""
        return False

    def server_drag_begin(self, widget, context):
        if not self.server_drag_alias:
            # GTK still initializes the drag after this signal returns; cancelling
            # synchronously destroys source state that initialization still uses.
            GLib.idle_add(Gtk.drag_cancel, context)

    def clear_server_drop(self, row, *_):
        style = row.get_style_context()
        style.remove_class("server-drop-before")
        style.remove_class("server-drop-after")

    def server_drag_motion(self, row, context, x, y, timestamp):
        self.clear_server_drop(row)
        row.get_style_context().add_class(
            "server-drop-before" if y < row.get_allocated_height() / 2 else "server-drop-after")
        return False

    def server_dropped(self, row, context, x, y, data, info, timestamp):
        self.clear_server_drop(row)
        source = bytes(data.get_data()).decode("ascii")
        success = self.reorder_server(source, row.alias, y >= row.get_allocated_height() / 2)
        Gtk.drag_finish(context, success, False, timestamp)

    def reorder_server(self, source, target, after):
        if source not in self.aliases or target not in self.aliases:
            return False
        if source == target:
            return True
        aliases = self.aliases.copy()
        aliases.remove(source)
        index = aliases.index(target) + int(after)
        aliases.insert(index, source)
        if aliases == self.aliases:
            return True
        if not self.persist(aliases):
            return False
        # Move only the sidebar row. Blocking selection callbacks prevents GTK
        # from opening another connection while the selected row is reinserted.
        selected = self.server_list.get_selected_row()
        row = self.rows[source]
        self.server_list.handler_block_by_func(self.selected)
        try:
            # GTK retains the row's selected flag after removal, so clear it
            # first to let select_row restore the list's selected-row pointer.
            self.server_list.unselect_row(row)
            self.server_list.remove(row)
            self.server_list.insert(row, index + 1)  # Local terminal stays first.
            row.show_all()
            self.server_list.select_row(selected)
        finally:
            self.server_list.handler_unblock_by_func(self.selected)
        return True

    def add_dialog(self):
        if self.server_dialog is None:
            self.server_dialog = ServerDialog(self)
        self.server_dialog.present()
        return self.server_dialog

    def show_appearance(self):
        if self.appearance_dialog is None:
            self.appearance_dialog = AppearanceDialog(self)
        self.appearance_dialog.present()
        return self.appearance_dialog

    def edit_dialog(self, alias):
        if alias not in self.aliases:
            return None
        if alias not in self.server_editors:
            self.server_editors[alias] = ServerDialog(self, alias)
        self.server_editors[alias].present()
        return self.server_editors[alias]

    def selected(self, widget, row):
        if row is None:
            return
        self.current = row.alias
        self.files.select_server(row.alias)
        self.update_server_title()
        if row.alias not in self.groups:
            notebook = SessionNotebook()
            notebook.add_button.connect("clicked", lambda _: self.new_session())
            notebook.connect_after("switch-page", self.session_switched, row.alias)
            notebook.connect_after("page-removed", lambda *_: self.render_status())
            self.groups[row.alias] = notebook
            self.counters[row.alias] = 0
            self.stack.add_named(notebook.panel, "server:" + row.alias)
            notebook.panel.show_all()
        notebook = self.groups[row.alias]
        self.stack.set_visible_child(notebook.panel)
        if notebook.get_n_pages() == 0:
            self.new_session()
        else:
            notebook.get_nth_page(notebook.get_current_page()).terminal.grab_focus()
        self.render_status()

    def new_session(self):
        if self.current is None:
            return
        alias = self.current
        self.counters[alias] += 1
        session = Session(self, alias, self.counters[alias], self.command_factory(alias))
        notebook = self.groups[alias]
        index = notebook.append_page(session, None)
        notebook.add_tab(session, self.close_session)
        notebook.set_current_page(index)
        self.render_status()
        session.terminal.grab_focus()
        return session

    def update_server_title(self):
        title = "wTerm" if self.current is None else self.display_name(self.current)
        self.header.set_title(title)
        self.set_title(title)

    def close_session(self, session):
        if session.active and not self.confirm("关闭会话？", "此会话仍在运行。关闭会终止连接及终端内的前台任务。"):
            return
        session.dispose()

    def remove_alias(self, alias=None):
        alias = alias if alias is not None else self.current
        if not alias or alias not in self.aliases:
            return
        if self.files.manager.active(alias):
            self.info("文件传输尚未结束", "请先在传输队列取消或等待此服务器的任务，再移除服务器。")
            return
        notebook = self.groups.get(alias)
        sessions = notebook.get_children() if notebook else []
        if any(session.active for session in sessions) and not self.confirm(
                "移除服务器并关闭会话？", f"{self.display_name(alias)} 的所有活动会话都会关闭。"):
            return
        profile = self.profiles.get(alias)
        if not self.persist([item for item in self.aliases if item != alias]):
            return
        self.files.server_removed(alias)
        if profile and profile.get("password_saved"):
            def clear_secret():
                try:
                    credentials.delete_password(profile.get("credential_id", alias))
                except Exception:
                    if not self.closed:
                        GLib.idle_add(self.info, "钥匙环条目未移除",
                                      "请在系统“密码和密钥”中移除 wTerm · " + profile["name"] + "。")
            threading.Thread(target=clear_secret, daemon=True).start()
        removing_current = alias == self.current
        if removing_current:
            # Deselect first so GTK does not select and connect a neighbour.
            self.server_list.unselect_all()
            self.current = None
            self.files.select_server(None)
        elif self.files.panel.endpoint and self.files.panel.endpoint.server_id == alias:
            self.files.select_server(self.current)
        self.rows.pop(alias).destroy()
        if notebook:
            for session in sessions:
                session.dispose()
            notebook.panel.destroy()
            del self.groups[alias]
        if removing_current:
            self.stack.set_visible_child_name("welcome")
        self.update_server_title()
        self.render_status()

    def duplicate_alias(self, alias=None):
        alias = alias if alias is not None else self.current
        if not alias or alias not in self.aliases:
            return
        if self.load_error:
            self.info("配置不可写入", "请先修复现有配置并重新启动，避免覆盖原有数据。\n" + self.load_error)
            return
        if alias in self.profiles:
            self.save_duplicate(alias, self.profiles[alias])
        else:
            resolve_legacy_server(alias, lambda profile: self.save_duplicate(alias, profile))

    def save_duplicate(self, alias, profile):
        if self.closed or alias not in self.aliases:
            return
        # The legacy entry may have been edited while ssh -G was running.
        profile = self.profiles.get(alias, profile)
        original_name = self.display_name(alias)
        existing_names = {self.display_name(item) for item in self.aliases}
        for index in range(1, len(existing_names) + 2):
            suffix = " 副本" if index == 1 else f" 副本 {index}"
            name = original_name[:80 - len(suffix)].rstrip() + suffix
            if name not in existing_names:
                break
        if alias not in self.profiles:
            # A legacy SSH alias can resolve to a DNS name instead of a numeric IP.
            try:
                validate_server(dict(profile or {}, name=name))
            except ValueError:
                dialog = ServerDialog(self)
                dialog.fill_profile(dict(profile or {"host": alias, "username": "", "port": 22},
                                         name=name))
                dialog.error_label.set_text("无法自动复制原 SSH 配置，请补全 IP 和登录信息后保存。")
                dialog.present()
                return
        new_id = "server-" + uuid.uuid4().hex
        new_profile = dict(profile, name=name, password_saved=False)
        new_profile.pop("credential_id", None)
        password_copied = False
        if profile.get("password_saved"):
            try:
                password = credentials.lookup_password(profile.get("credential_id", alias), name=profile["name"])
            except Exception:
                password = None
            if password is not None:
                try:
                    credentials.save_password(new_id, name, password)
                    password_copied = True
                except Exception:
                    password_copied = False
        if password_copied:
            new_profile["password_saved"] = True
            new_profile["credential_id"] = new_id
        aliases = self.aliases + [new_id]
        profiles = dict(self.profiles, **{new_id: new_profile})
        try:
            self.store.save(aliases, profiles)
        except (OSError, ValueError) as error:
            if password_copied:
                def clear_copy():
                    try:
                        credentials.delete_password(new_id)
                    except Exception:
                        pass
                threading.Thread(target=clear_copy, daemon=True).start()
            self.info("保存失败", str(error))
            return
        self.aliases = aliases
        self.profiles = dict(self.store.profiles)
        self.add_row(new_id)
        if profile.get("password_saved") and not password_copied:
            self.info("密码未复制", "服务器已复制，但未能读取原密码。\n"
                      "新条目请使用密钥登录，或右键点击该服务器选择“编辑服务器”重新设置密码。")

    def close_window(self, *_):
        sessions = [session for group in self.groups.values() for session in group.get_children()]
        count = sum(session.active for session in sessions)
        transfers = len(self.files.manager.active())
        if (count or transfers) and not self.confirm(
                "关闭 wTerm？", f"还有 {count} 个活动会话、{transfers} 个文件任务。\n"
                "关闭将终止会话并取消文件任务；选择取消可继续等待。"):
            return True
        self.files.close()
        for session in sessions:
            session.dispose()
        return False

    def show_terminal_search(self):
        session = self.current_session()
        if session is not None:
            session.search_bar.open()

    def key_pressed(self, widget, event):
        pressed = shortcut_key(event.keyval, event.state)
        action = next((name for name, binding in self.preferences["shortcuts"].items()
                       if binding and shortcut_key(*Gtk.accelerator_parse(binding)) == pressed), None)
        if action is None:
            return False
        notebook = self.groups.get(self.current)
        session = notebook.get_nth_page(notebook.get_current_page()) if notebook else None
        if action == "search":
            self.show_terminal_search()
            return True
        if session is None:
            return False
        # Text fields keep their own editing shortcuts; never paste into a
        # terminal hidden behind the search entry or SFTP path entry.
        if action in ("copy", "paste", "zoom_in", "zoom_out", "zoom_reset"):
            focus = self.get_focus()
            if isinstance(focus, (Gtk.Editable, Gtk.TextView)):
                return False
        if action in ("copy", "paste"):
            if action == "copy":
                session.terminal.copy_clipboard_format(Vte.Format.TEXT)
            else:
                session.terminal.paste_clipboard()
            return True
        if action.startswith("tab_"):
            index = int(action[4:]) - 1
            if index < notebook.get_n_pages():
                notebook.set_current_page(index)
            return True
        if action in ("previous_tab", "next_tab"):
            delta = 1 if action == "next_tab" else -1
            notebook.set_current_page((notebook.get_current_page() + delta) % notebook.get_n_pages())
            return True
        if action in ("zoom_in", "zoom_out", "zoom_reset"):
            scale = session.terminal.get_font_scale()
            scale = 1.0 if action == "zoom_reset" else max(0.5, min(2.5, scale + (-0.1 if action == "zoom_out" else 0.1)))
            session.terminal.set_font_scale(scale)
            return True
        return False


class Application(Gtk.Application):
    def __init__(self):
        GLib.set_prgname("wterm")
        GLib.set_application_name("wTerm")
        super().__init__(application_id="local.wterm.App", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.watchdog = None
        self.heartbeat_timer = None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        try:
            diagnostics.setup_logging()
        except OSError as error:
            print(f"wTerm: diagnostic log unavailable ({type(error).__name__})", file=sys.stderr)
        else:
            diagnostics.capture_toolkit_warnings()
            self.watchdog = diagnostics.start_mainloop_watchdog()
            self.heartbeat_timer = GLib.timeout_add_seconds(1, self.watchdog.mark_heartbeat)
            LOG.info("Application started pid=%s Python=%s GTK=%s.%s display=%s", os.getpid(),
                     sys.version.split()[0], Gtk.get_major_version(), Gtk.get_minor_version(),
                     Gdk.Display.get_default().__class__.__name__)
            LOG.info("Application source=%s", __file__)

    def do_shutdown(self):
        if self.heartbeat_timer is not None:
            GLib.source_remove(self.heartbeat_timer)
        if self.watchdog is not None:
            self.watchdog.stop()
        LOG.info("Application stopped")
        Gtk.Application.do_shutdown(self)

    def do_activate(self):
        window = self.get_active_window()
        if window is None:
            window = Window(self)
        window.present()


def check_dependencies():
    """Report a missing cairo binding up front instead of drawing a blank workspace."""
    try:
        gi.require_foreign("cairo")
    except ImportError:
        LOG.error("python3-gi-cairo is not installed")
        dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.OK,
                                   text="wTerm 无法启动：缺少 python3-gi-cairo")
        dialog.format_secondary_text("请先安装运行依赖后重新启动：\n\nsudo apt install python3-gi-cairo python3-paramiko")
        dialog.run()
        dialog.destroy()
        return False
    return True


if __name__ == "__main__":
    if not check_dependencies():
        sys.exit(1)
    sys.exit(Application().run(sys.argv))
