"""Persistent preferences and real VTE search/keyboard behavior (xvfb-run)."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from model import AliasStore
from preferences import PreferencesStore, SHORTCUTS, default_preferences, shortcut_key
from test_workbench import pump_until


class PreferencesStoreTests(unittest.TestCase):
    def test_defaults_roundtrip_and_partial_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PreferencesStore(Path(directory) / "terminal.json")
            self.assertEqual(store.load()["scrollback_lines"], 9999)
            self.assertFalse(store.path.exists())
            settings = store.save({"scrollback_lines": 1234, "shortcuts": {"search": "F6", "copy": ""}})
            self.assertEqual(store.load(), settings)
            self.assertEqual(settings["shortcuts"]["copy"], "")
            self.assertEqual(set(settings["shortcuts"]), set(SHORTCUTS))

    def test_invalid_values_and_conflicts_preserve_file(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PreferencesStore(Path(directory) / "terminal.json")
            store.save(default_preferences())
            before = store.path.read_bytes()
            for value in (-1, True, 1.5, "9999", 1000001):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    store.save({"scrollback_lines": value})
            for shortcuts in ({"search": "x"}, {"search": "<Shift>x"}, {"search": "Escape"},
                              {"search": "NotAKey"}, {"search": []}, {"unknown": "F7"},
                              {"search": "<Control><Shift>c"}, {"search": "<Control>plus"}):
                with self.subTest(shortcuts=shortcuts), self.assertRaises(ValueError):
                    store.save({"shortcuts": shortcuts})
            self.assertEqual(store.path.read_bytes(), before)

    def test_legacy_session_bindings_are_retired_without_resetting_other_preferences(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PreferencesStore(Path(directory) / "terminal.json")
            original = json.dumps({"scrollback_lines": 4321, "shortcuts": {
                "new_session": "F6", "close_session": "<Control><Shift>w",
                "search": "F6", "paste": ""}})
            store.path.write_text(original)
            loaded = store.load()
            self.assertEqual(loaded["scrollback_lines"], 4321)
            self.assertEqual(loaded["shortcuts"]["search"], "F6")
            self.assertEqual(loaded["shortcuts"]["paste"], "")
            self.assertNotIn("new_session", loaded["shortcuts"])
            self.assertNotIn("close_session", loaded["shortcuts"])
            self.assertEqual(store.path.read_text(), original)
            store.save(loaded)
            self.assertEqual(json.loads(store.path.read_text()), loaded)
            self.assertEqual(store.load(), loaded)

    def test_corrupt_file_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PreferencesStore(Path(directory) / "terminal.json")
            store.path.write_text("{broken")
            with self.assertRaises(ValueError):
                store.load()
            self.assertEqual(store.path.read_text(), "{broken")


class TerminalPreferencesTests(unittest.TestCase):
    def setUp(self):
        from app import Window
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = AliasStore(Path(self.directory.name) / "servers.json")
        self.store.save(["other"])
        self.window = Window(store=self.store, command_factory=lambda _: ["/bin/cat"])
        self.window.confirm = lambda *_: True
        self.addCleanup(self.close_window)
        self.window.server_list.select_row(self.window.rows[""])
        pump_until(lambda: self.window.current_session().alive)
        self.terminal = self.window.current_session().terminal

    def close_window(self):
        from app import Gtk
        self.window.close_window()
        self.window.destroy()
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def feed(self, terminal, text):
        from app import Vte
        terminal.feed(text.encode())
        marker = text.splitlines()[-1]
        pump_until(lambda: marker in terminal.get_text_format(Vte.Format.TEXT))

    def selected(self, terminal=None):
        from app import Vte
        return (terminal or self.terminal).get_text_selected(Vte.Format.TEXT) or ""

    def search(self, text, ignore_case=True):
        search = self.window.current_session().search_bar
        search.open()
        search.ignore_case.set_active(ignore_case)
        search.entry.set_text(text)
        search.find()

    def event(self, key, mods=0):
        from app import Gdk
        return SimpleNamespace(keyval=Gdk.keyval_from_name(key), state=Gdk.ModifierType(mods))

    def test_search_literal_case_unicode_navigation_and_clear(self):
        self.feed(self.terminal, "Alpha\r\nalpha\r\nALPHA\r\na.b [x] 中文\r\nSEARCH-READY\r\n")
        self.search("alpha")
        self.assertEqual(self.selected().lower(), "alpha")
        self.window.current_session().search_bar.find()
        self.assertEqual(self.selected(), "alpha")
        self.window.current_session().search_bar.find(True)
        self.assertEqual(self.selected(), "Alpha")
        self.window.current_session().search_bar.ignore_case.set_active(False)
        self.assertEqual(self.selected(), "alpha")
        self.search("a.b [x] 中文", False)
        self.assertEqual(self.selected(), "a.b [x] 中文")
        self.window.current_session().search_bar.find(True)
        self.assertEqual(self.selected(), "a.b [x] 中文")
        self.window.current_session().search_bar.find()
        self.assertEqual(self.selected(), "a.b [x] 中文")
        self.search("DOES-NOT-EXIST")
        self.assertEqual(self.window.current_session().search_bar.result.get_text(), "未找到")
        self.assertFalse(self.terminal.get_has_selection())
        self.search("Alpha", False)
        self.assertTrue(self.terminal.get_has_selection())
        self.search("")
        self.assertFalse(self.terminal.get_has_selection())
        self.search("Alpha", False)
        self.window.current_session().search_bar.close()
        self.assertFalse(self.window.current_session().search_bar.get_visible())
        self.assertFalse(self.terminal.get_has_selection())
        self.assertIsNone(self.terminal.search_get_regex())

    def test_search_history_and_session_switch(self):
        first = self.window.current_session()
        self.feed(self.terminal, "HISTORY-NEEDLE\r\n" + "history filler\r\n" * 150 + "HISTORY-READY\r\n")
        self.search("HISTORY-NEEDLE")
        self.assertEqual(self.selected(), "HISTORY-NEEDLE")
        second = self.window.new_session()
        pump_until(lambda: second.alive)
        self.assertFalse(second.search_bar.get_visible())
        self.assertEqual(second.search_bar.entry.get_text(), "")
        self.feed(second.terminal, "SECOND-ONLY\r\nSECOND-READY\r\n")
        self.search("SECOND-ONLY")
        self.assertEqual(self.selected(second.terminal), "SECOND-ONLY")
        self.window.groups[""].set_current_page(0)
        self.assertTrue(first.search_bar.get_visible())
        self.assertEqual(first.search_bar.entry.get_text(), "HISTORY-NEEDLE")
        first.search_bar.find()
        self.assertEqual(self.selected(), "HISTORY-NEEDLE")
        self.window.server_list.select_row(self.window.rows["other"])
        pump_until(lambda: self.window.current_session().alive)
        self.assertFalse(self.window.current_session().search_bar.get_visible())
        self.window.close_session(self.window.current_session())
        self.assertIsNone(self.window.current_session())
        self.assertFalse(self.window.search_button.get_sensitive())

    def test_scrollback_applies_to_all_sessions_and_new_windows_with_bell_off(self):
        from app import Gtk, Window, AppearanceDialog
        self.assertEqual(self.terminal.get_scrollback_lines(), 9999)
        self.assertFalse(self.terminal.get_audible_bell())
        self.window.server_list.select_row(self.window.rows["other"])
        pump_until(lambda: self.window.current_session().alive)
        remote = self.window.current_session()
        dialog = self.window.show_terminal_settings()
        dialog.scrollback.set_value(1234)
        dialog.response(Gtk.ResponseType.OK)
        self.assertEqual(self.terminal.get_scrollback_lines(), 1234)
        self.assertEqual(remote.terminal.get_scrollback_lines(), 1234)
        fresh = self.window.new_session()
        pump_until(lambda: fresh.alive)
        self.assertEqual(fresh.terminal.get_scrollback_lines(), 1234)
        self.assertFalse(fresh.terminal.get_audible_bell())
        other = Window(store=self.store, command_factory=lambda _: ["/bin/cat"])
        try:
            self.assertEqual(other.preferences["scrollback_lines"], 1234)
            preview = AppearanceDialog(other)
            self.assertFalse(preview.preview.get_audible_bell())
            preview.destroy()
        finally:
            other.close_window()
            other.destroy()

    def test_saved_preferences_refresh_open_settings_and_shortcut_hints(self):
        from app import Gtk, Window
        window = self.window
        appearance = window.show_appearance()
        self.assertIn("9999 行", appearance.scrollback_summary.get_text())
        dialog = window.show_terminal_settings()
        dialog.scrollback.set_value(2345)
        dialog.response(Gtk.ResponseType.CANCEL)
        self.assertIn("9999 行", appearance.scrollback_summary.get_text())
        dialog = window.show_terminal_settings()
        dialog.scrollback.set_value(2345)
        dialog.response(Gtk.ResponseType.OK)
        self.assertIn("2345 行", appearance.scrollback_summary.get_text())
        window.set_preferences(window.preferences_store.save(
            {"scrollback_lines": 2345, "shortcuts": {"search": "F9"}}))
        other = Window(store=self.store, command_factory=lambda _: ["/bin/cat"])
        try:
            for candidate in (window, other):
                self.assertEqual(candidate.add_button.get_tooltip_text(), "新会话")
                self.assertEqual(candidate.search_button.get_tooltip_text(), "搜索终端输出 · F9")
            window.set_preferences(window.preferences_store.save({"shortcuts": {"search": ""}}))
            self.assertEqual(window.search_button.get_tooltip_text(), "搜索终端输出")
        finally:
            other.destroy()

    def test_child_dialogs_return_to_settings_and_preserve_unsaved_edits(self):
        from app import Gtk, GLib
        window = self.window
        settings = window.show_appearance()
        parents = []

        def dismiss():
            for dialog in Gtk.Window.list_toplevels():
                if isinstance(dialog, Gtk.MessageDialog) and dialog.get_visible():
                    parents.append(dialog.get_transient_for())
                    dialog.response(Gtk.ResponseType.OK)
            return False

        GLib.idle_add(dismiss)
        window.show_diagnostics()
        self.assertEqual(parents, [settings])
        window.show_about()
        self.assertIs(window.about_dialog.get_transient_for(), settings)
        window.about_dialog.destroy()
        preferences = window.show_terminal_settings()
        self.assertIs(preferences.get_transient_for(), settings)
        preferences.scrollback.set_value(4321)
        settings.destroy()
        self.assertIs(window.preferences_dialog, preferences)
        self.assertIs(preferences.get_transient_for(), window)
        self.assertEqual(preferences.scrollback.get_value_as_int(), 4321)
        preferences.response(Gtk.ResponseType.OK)
        self.assertEqual(self.terminal.get_scrollback_lines(), 4321)

    def test_toolbar_clicks_preserve_terminal_focus(self):
        self.window.present()
        self.terminal.grab_focus()
        pump_until(self.terminal.has_focus)
        for toggle in (self.window.sidebar_toggle, self.window.files_toggle):
            self.assertFalse(toggle.get_focus_on_click())
            for _ in range(2):
                toggle.clicked()
                self.assertTrue(self.terminal.has_focus())
        self.assertFalse(self.window.settings_button.get_focus_on_click())

    def test_reducing_scrollback_discards_old_history(self):
        from app import Gtk
        self.feed(self.terminal, "OLD-NEEDLE\r\n" + "filler\r\n" * 150 + "RECENT-READY\r\n")
        self.search("OLD-NEEDLE")
        self.assertEqual(self.selected(), "OLD-NEEDLE")
        dialog = self.window.show_terminal_settings()
        dialog.scrollback.set_value(0)
        dialog.response(Gtk.ResponseType.OK)
        self.search("OLD-NEEDLE")
        self.assertEqual(self.window.current_session().search_bar.result.get_text(), "未找到")

    def test_keyboard_event_opens_search_and_zoom_aliases(self):
        from app import Gdk, Gtk
        window = self.window
        window.present()
        self.terminal.grab_focus()
        pump_until(lambda: self.terminal.has_focus())
        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        event.window = window.get_window()
        event.send_event = True
        event.time = Gdk.CURRENT_TIME
        event.keyval = Gdk.KEY_F6
        event.state = Gdk.ModifierType(0)
        keymap = Gdk.Keymap.get_for_display(window.get_display())
        success, entries = keymap.get_entries_for_keyval(event.keyval)
        self.assertTrue(success)
        event.hardware_keycode = entries[0].keycode
        event.group = entries[0].group
        event.set_device(window.get_display().get_default_seat().get_keyboard())
        window.set_preferences(window.preferences_store.save({"shortcuts": {"search": "F6"}}))
        Gtk.main_do_event(event)
        self.assertTrue(window.current_session().search_bar.get_visible())
        window.current_session().search_bar.entry.emit("stop-search")
        self.assertFalse(window.current_session().search_bar.get_visible())
        ctrl = Gdk.ModifierType.CONTROL_MASK
        self.assertTrue(window.key_pressed(window, self.event("plus", ctrl | Gdk.ModifierType.SHIFT_MASK)))
        self.assertAlmostEqual(self.terminal.get_font_scale(), 1.1)
        self.assertTrue(window.key_pressed(window, self.event("equal", ctrl)))
        self.assertAlmostEqual(self.terminal.get_font_scale(), 1.2)

    def test_preferences_cancel_defaults_conflicts_and_save_failure(self):
        from app import Gtk, Gdk
        dialog = self.window.show_shortcuts()
        self.assertIs(self.window.show_terminal_settings(), dialog)
        self.assertEqual(self.window.preferences["scrollback_lines"], 9999)
        dialog.scrollback.set_value(99)
        dialog.response(Gtk.ResponseType.CANCEL)
        self.assertEqual(self.terminal.get_scrollback_lines(), 9999)
        self.assertFalse(self.window.preferences_store.path.exists())
        dialog = self.window.show_shortcuts()
        search_row = str(list(SHORTCUTS).index("search"))
        old = tuple(dialog.bindings[search_row][2:4])
        dialog.edited(dialog.accel, search_row, Gdk.KEY_c,
                      Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK, 0)
        self.assertIn("冲突", dialog.error.get_text())
        self.assertEqual(tuple(dialog.bindings[search_row][2:4]), old)
        dialog.cleared(dialog.accel, search_row)
        self.assertEqual(dialog.values()["shortcuts"]["search"], "")
        dialog.response(Gtk.ResponseType.REJECT)
        self.assertEqual(shortcut_key(*Gtk.accelerator_parse(dialog.values()["shortcuts"]["search"])),
                         shortcut_key(*Gtk.accelerator_parse(SHORTCUTS["search"][1])))
        dialog.scrollback.set_value(99)
        with patch.object(self.window.preferences_store, "save", side_effect=OSError("read only")):
            dialog.response(Gtk.ResponseType.OK)
        self.assertIn("保存失败", dialog.error.get_text())
        self.assertEqual(self.terminal.get_scrollback_lines(), 9999)
        self.assertIs(self.window.preferences_dialog, dialog)

    def test_paste_uses_existing_shortcut_and_leaves_ctrl_v_to_terminal(self):
        from app import Gdk, Vte
        ctrl = Gdk.ModifierType.CONTROL_MASK
        shift = Gdk.ModifierType.SHIFT_MASK
        terminal = self.terminal
        terminal.grab_focus()
        pump_until(terminal.has_focus)
        clipboard = terminal.get_clipboard(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text("EXPLICIT_PASTE", -1)
        self.assertFalse(self.window.key_pressed(self.window, self.event("v", ctrl)))
        for key in (Gdk.KEY_Insert, Gdk.KEY_KP_Insert):
            event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
            event.keyval = key
            event.state = shift
            self.assertTrue(terminal.emit("key-press-event", event))
        self.assertTrue(self.window.key_pressed(self.window, self.event("V", ctrl | shift)))
        pump_until(lambda: "EXPLICIT_PASTE" in terminal.get_text_format(Vte.Format.TEXT))
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT).count("EXPLICIT_PASTE"), 1)
        self.window.set_preferences(self.window.preferences_store.save({"shortcuts": {"paste": "F8"}}))
        with patch.object(terminal, "paste_clipboard") as paste:
            self.assertFalse(self.window.key_pressed(self.window, self.event("V", ctrl | shift)))
            self.assertTrue(self.window.key_pressed(self.window, self.event("F8")))
            paste.assert_called_once_with()

    def test_custom_shortcuts_dispatch_disable_and_preserve_entry_editing(self):
        from app import Gdk, Gtk
        dialog = self.window.show_shortcuts()
        index = str(list(SHORTCUTS).index("search"))
        dialog.edited(dialog.accel, index, Gdk.KEY_F6, Gdk.ModifierType(0), 0)
        dialog.response(Gtk.ResponseType.OK)
        ctrlshift = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        self.assertFalse(self.window.key_pressed(self.window, self.event("f", ctrlshift)))
        self.assertTrue(self.window.key_pressed(self.window, self.event("F6")))
        self.assertTrue(self.window.current_session().search_bar.get_visible())
        self.window.current_session().search_bar.entry.grab_focus()
        with patch.object(self.terminal, "paste_clipboard") as paste:
            self.assertFalse(self.window.key_pressed(self.window, self.event("v", ctrlshift)))
            paste.assert_not_called()
        settings = self.window.preferences_store.save({"shortcuts": {"search": ""}})
        self.window.set_preferences(settings)
        self.assertFalse(self.window.key_pressed(self.window, self.event("F6")))
        self.assertFalse(self.window.key_pressed(self.window, self.event("c", Gdk.ModifierType.CONTROL_MASK)))
        self.assertFalse(self.window.key_pressed(self.window, self.event("1", Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SHIFT_MASK)))
        self.assertFalse(self.window.key_pressed(self.window, self.event("x")))

    def test_server_management_is_not_in_shortcut_settings(self):
        from app import Gtk
        window = self.window
        menu = window.server_context_menu("other")
        try:
            controls = [window.add_server_button, *menu.get_children()]
            names = {widget.get_label() for widget in controls}
            self.assertTrue({"添加服务器", "编辑服务器", "移除服务器", "复制服务器", "浏览服务器文件"} <= names)
            self.assertFalse(any(widget.list_accel_closures() for widget in controls))
            dialog = window.show_shortcuts()
            self.assertTrue(names.isdisjoint(row[1] for row in dialog.bindings))
            self.assertFalse(any("server" in row[0] for row in dialog.bindings))
            dialog.response(Gtk.ResponseType.CANCEL)
        finally:
            menu.destroy()

    def test_session_actions_do_not_intercept_default_or_previously_customized_keys(self):
        from app import Gdk, Gtk
        window = self.window
        group = window.groups[""]
        first = window.current_session()
        ctrlshift = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        for bindings in ({}, {"new_session": "F7", "close_session": "F8"}):
            window.set_preferences(window.preferences_store.validate({"shortcuts": bindings}))
            dialog = window.show_shortcuts()
            self.assertFalse({"new_session", "close_session"} & {row[0] for row in dialog.bindings})
            dialog.response(Gtk.ResponseType.REJECT)
            self.assertFalse({"new_session", "close_session"} & {row[0] for row in dialog.bindings})
            dialog.response(Gtk.ResponseType.OK)
            for event in (self.event("t", ctrlshift), self.event("w", ctrlshift),
                          self.event("F7"), self.event("F8")):
                self.assertFalse(window.key_pressed(window, event))
            self.assertEqual(group.get_children(), [first])
            self.assertTrue(first.alive)
        # Users can now assign the freed keys to an unrelated action.
        remapped = window.preferences_store.validate({"shortcuts": {"search": "<Control><Shift>t"}})
        window.set_preferences(remapped)
        self.assertTrue(window.key_pressed(window, self.event("t", ctrlshift)))
        self.assertTrue(first.search_bar.get_visible())
        self.assertEqual(group.get_children(), [first])


if __name__ == "__main__":
    unittest.main()
