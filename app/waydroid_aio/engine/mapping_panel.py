"""Input-device tabs and the dedicated editing header for the embedded window."""

from gettext import gettext as _

from gi.repository import Adw, GObject, Gtk, Pango

from waydroid_aio.engine.emulator_preferences import (
    add_hint_opacity,
    add_switch_row,
)
from waydroid_aio.engine.mapping_profiles import ProfileLibrary
from waydroid_aio.ui.a11y import set_accessible_label


class MappingPanel:
    def __init__(self, window, button):
        self.window = window
        self.button = button
        self.popover = button.get_popover()
        root = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )
        root.set_size_request(295, -1)
        self.popover.set_child(root)
        self.tabs = None
        if len(ProfileLibrary.INPUTS) > 1:
            labels = (_("Keyboard and mouse"), _("Gamepad"))
            if hasattr(Adw, "ToggleGroup"):
                self.tabs = Adw.ToggleGroup(homogeneous=True)
                for kind, label in zip(ProfileLibrary.INPUTS, labels, strict=False):
                    self.tabs.add(Adw.Toggle(name=kind, label=label))
                self.tabs.connect(
                    "notify::active-name",
                    lambda tabs, _: self.select(tabs.get_active_name()),
                )
                root.append(self.tabs)
            else:
                self.tabs = Adw.ViewStack()
                for kind, label in zip(ProfileLibrary.INPUTS, labels, strict=False):
                    self.tabs.add_titled(Gtk.Box(), kind, label)
                root.append(Adw.ViewSwitcher(stack=self.tabs, policy=Adw.ViewSwitcherPolicy.WIDE))
                root.append(self.tabs)
                self.tabs.connect(
                    "notify::visible-child-name",
                    lambda tabs, _: self.select(tabs.get_visible_child_name()),
                )
        self.pages = Gtk.Stack(vhomogeneous=False)
        root.append(self.pages)
        self.empty = Adw.StatusPage(icon_name="document-new-symbolic")
        self.empty.add_css_class("compact")
        empty_actions = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            halign=Gtk.Align.CENTER,
        )
        create = Gtk.Button(label=_("New profile"), halign=Gtk.Align.CENTER)
        create.add_css_class("suggested-action")
        create.connect("clicked", lambda *_: self.act(lambda: window.edit_profile(new=True)))
        empty_actions.append(create)

        empty_secondary = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6, halign=Gtk.Align.CENTER
        )
        import_btn = Gtk.Button(label=_("Import layout…"))
        import_btn.connect("clicked", lambda *_: self.act(self._open_import))
        empty_secondary.append(import_btn)
        manage_btn = Gtk.Button(label=_("Manage profiles"))
        manage_btn.connect("clicked", lambda *_: self.act(window.open_profiles))
        empty_secondary.append(manage_btn)
        empty_actions.append(empty_secondary)

        self.empty.set_child(empty_actions)
        self.pages.add_named(self.empty, "empty")

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.pages.add_named(body, "profiles")
        self.choices = Gtk.DropDown()
        self.choice_handler = self.choices.connect("notify::selected", self._choose)
        body.append(self.choices)
        buttons = Gtk.Box(homogeneous=True, spacing=6)
        for name, callback in [
            (_("New profile"), lambda: window.edit_profile(new=True)),
            (_("Edit controls"), window.edit_profile),
            (_("Manage profiles"), window.open_profiles),
        ]:
            action = Gtk.Button(label=name)
            action.connect("clicked", lambda _, f=callback: self.act(f))
            buttons.append(action)
        body.append(buttons)
        hint_group = Adw.PreferencesGroup()
        body.append(hint_group)
        self.hints = add_switch_row(hint_group, _("Show control hints (F12)"))
        self.hint_handler = self.hints.connect(
            "notify::active", lambda *_: window.toggle_all_widgets_transparency()
        )
        opacity = add_hint_opacity(hint_group, _("Opacity"), window.preferences)
        self.hints.bind_property("active", opacity, "sensitive", GObject.BindingFlags.SYNC_CREATE)
        self.popover.connect("show", lambda *_: self.refresh())

    def act(self, callback):
        self.button.popdown()
        callback()

    def select(self, kind):
        if kind and kind != self.window.profiles.kind:
            self.window.select_input(kind)
        if hasattr(self, "pages"):
            self.refresh()

    def _choose(self, combo, _prop):
        index = combo.get_selected()
        if index < len(self.entries):
            try:
                self.window.profiles.apply(self.entries[index][0])
            except (ValueError, OSError) as error:
                self.window.show_notification(str(error))
                self.refresh()

    def _open_import(self):
        self.window.open_profiles()
        dialog = getattr(self.window, "profile_dialog", None)
        if dialog is not None and hasattr(dialog, "import_layout"):
            dialog.import_layout()

    def refresh(self):
        workspace = self.window.profiles
        kind = workspace.kind
        if isinstance(self.tabs, Adw.ViewStack):
            self.tabs.set_visible_child_name(kind)
        elif self.tabs is not None:
            self.tabs.set_active_name(kind)
        library = workspace.library()
        self.entries = library.entries()
        if kind == "gamepad":
            self.empty.set_title(_("No gamepad profiles"))
            gamepad = getattr(self.window, "gamepad", None)
            if gamepad is None or getattr(gamepad, "monitor", None) is None:
                self.empty.set_description(
                    _("Gamepad support unavailable (libmanette 0.2 required).")
                )
            elif gamepad.devices:
                names = ", ".join(p.name for p in gamepad.devices.values())
                self.empty.set_description(_("Connected: {names}").format(names=names))
            else:
                self.empty.set_description(
                    _("No gamepad connected. Plug in a controller to map inputs.")
                )
        else:
            self.empty.set_title(_("No keyboard and mouse profiles"))
            self.empty.set_description(
                _("Create a new Input Profile or import an existing layout.")
            )
        self.pages.set_visible_child_name("profiles" if self.entries else "empty")
        with self.choices.handler_block(self.choice_handler):
            self.choices.set_model(Gtk.StringList.new([name for _, name, _ in self.entries]))
            active = library.active()
            self.choices.set_selected(
                next(
                    (i for i, e in enumerate(self.entries) if e[0] == active),
                    Gtk.INVALID_LIST_POSITION,
                )
            )
        with self.hints.handler_block(self.hint_handler):
            self.hints.set_active(not self.window.widget_transparency_controller.is_transparent)


class MappingEditorBar:
    def __init__(self, window):
        self.widget = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        self.window = window
        self.widget.add_css_class("flat")
        if hasattr(self.widget, "set_show_title"):
            self.widget.set_show_title(False)
        else:
            self.widget.set_title_widget(Gtk.Box())
        actions = Gtk.Box(spacing=4)
        self.widget.pack_end(actions)
        self.title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.widget.pack_start(self.title)

        self._conflict_list = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            margin_top=8,
            margin_bottom=8,
            margin_start=10,
            margin_end=10,
        )
        self._conflict_popover = Gtk.Popover()
        self._conflict_popover.set_child(self._conflict_list)
        self.conflict_btn = Gtk.MenuButton(
            icon_name="dialog-warning-symbolic",
            tooltip_text=_("View Duplicate Key Bindings"),
            popover=self._conflict_popover,
            visible=False,
        )
        self.conflict_btn.add_css_class("warning")
        set_accessible_label(self.conflict_btn, _("View Duplicate Key Bindings"))
        actions.append(self.conflict_btn)

        self.tools = []
        self.undo_btn = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text=_("Undo (Ctrl+Z)"))
        self.undo_btn.add_css_class("flat")
        set_accessible_label(self.undo_btn, _("Undo"))
        self.undo_btn.connect("clicked", lambda *_: window.undo_profile_edit())
        actions.append(self.undo_btn)

        self.redo_btn = Gtk.Button(
            icon_name="edit-redo-symbolic", tooltip_text=_("Redo (Ctrl+Shift+Z)")
        )
        self.redo_btn.add_css_class("flat")
        set_accessible_label(self.redo_btn, _("Redo"))
        self.redo_btn.connect("clicked", lambda *_: window.redo_profile_edit())
        actions.append(self.redo_btn)

        self.clear_btn: Gtk.Button | None = None
        for key, label, icon, callback in [
            ("add", _("Add Control"), "list-add-symbolic", self.add_control),
            ("tutorial", _("Tutorial"), "help-browser-symbolic", self.tutorial),
            ("rename", _("Rename"), "document-edit-symbolic", self.rename),
            ("clear", _("Clear"), "edit-clear-all-symbolic", self.clear),
        ]:
            button = Gtk.Button(tooltip_text=label)
            button.add_css_class("flat")
            set_accessible_label(button, label)
            content = Gtk.Box(spacing=4)
            content.append(Gtk.Image(icon_name=icon))
            text = Gtk.Label(label=label)
            content.append(text)
            button.set_child(content)
            self.tools.append(text)
            button.connect("clicked", lambda _, f=callback: f())
            if key == "clear":
                self.clear_btn = button
            actions.append(button)
        cancel = Gtk.Button(label=_("Cancel"))
        cancel.connect("clicked", lambda *_: window.request_cancel_profile())
        actions.append(cancel)
        self.save = Gtk.Button(label=_("Save"))
        self.save.add_css_class("suggested-action")
        self.save.connect("clicked", lambda *_: self.request_save())
        actions.append(self.save)

    def add_control(self) -> None:
        """Open the widget creation menu centered on the mapping canvas."""
        menu_mgr = getattr(self.window, "menu_manager", None)
        factory = getattr(self.window, "widget_factory", None)
        if menu_mgr is None or factory is None:
            return
        w, h = self.window.screen_geometry.get_host_resolution()
        cx = max(24, int(w // 2))
        cy = max(24, int(h // 2))
        menu_mgr.show_widget_creation_menu(cx, cy, factory)

    def request_save(self, *, on_saved=None) -> None:
        """Save the active profile edit with unified duplicate-key confirmation."""
        dupes = self.window.key_mapping_manager.find_duplicates()
        if not dupes:
            if self.window.finish_profile(True) and callable(on_saved):
                on_saved()
            return
        keys_str = ", ".join(str(k) for k in dupes)
        dialog = Adw.AlertDialog(
            heading=_("Save Profile with Duplicate Keys?"),
            body=_(
                "The following key(s) are assigned to multiple controls: {keys}. "
                "Both controls will trigger simultaneously."
            ).format(keys=keys_str),
        )
        dialog.add_response("cancel", _("Review Bindings"))
        dialog.add_response("save", _("Save Anyway"))
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_resp(_d, r: str) -> None:
            if r == "save" and self.window.finish_profile(True) and callable(on_saved):
                on_saved()

        dialog.connect("response", _on_resp)
        dialog.present(self.window)

    def _focus_conflicting_widget(self, target_ids: list[int]) -> None:
        from waydroid_aio.engine import widget_capabilities as capabilities

        widgets_by_id = {id(w): w for w in self.window.workspace_manager.iter_widgets()}
        targets = [widgets_by_id[tid] for tid in target_ids if tid in widgets_by_id]
        if not targets:
            return
        current = getattr(self.window.workspace_manager, "selected_widget", None)
        if current in targets and len(targets) > 1:
            next_widget = targets[(targets.index(current) + 1) % len(targets)]
        else:
            next_widget = targets[0]
        self.window.workspace_manager.clear_all_selections(exclude_widget=next_widget)
        capabilities.set_selected(next_widget, True)
        self.window.workspace_manager.selected_widget = next_widget
        if hasattr(next_widget, "grab_focus"):
            next_widget.grab_focus()
        self._conflict_popover.popdown()

    def _rebuild_conflict_popover(self, dupes, widget_names: dict[int, str] | None = None) -> None:
        while child := self._conflict_list.get_first_child():
            self._conflict_list.remove(child)
        header = Gtk.Label(label=_("Duplicate Key Bindings"), xalign=0)
        header.add_css_class("heading")
        self._conflict_list.append(header)
        names_by_id = widget_names or {
            id(w): getattr(w, "WIDGET_NAME", type(w).__name__)
            for w in self.window.workspace_manager.iter_widgets()
        }
        for combo, subs in dupes.items():
            names = ", ".join(names_by_id.get(s.target_id, s.target_name) for s in subs)
            target_ids = [s.target_id for s in subs]
            row_btn = Gtk.Button(
                tooltip_text=_("Click to select conflicting control"),
            )
            row_btn.add_css_class("flat")
            lbl = Gtk.Label(
                label=f"{combo}: {names} ({len(subs)})",
                xalign=0,
                wrap=True,
                max_width_chars=42,
            )
            lbl.add_css_class("caption")
            row_btn.set_child(lbl)
            row_btn.connect(
                "clicked", lambda _b, tids=target_ids: self._focus_conflicting_widget(tids)
            )
            self._conflict_list.append(row_btn)

    def sync(self):
        edit = self.window.profiles.edit
        if edit:
            dupes = self.window.key_mapping_manager.find_duplicates()
            dup_ids = {sub.target_id for subs in dupes.values() for sub in subs}
            widget_names: dict[int, str] = {}
            widgets = list(self.window.workspace_manager.iter_widgets())
            for widget in widgets:
                wid = id(widget)
                widget_names[wid] = getattr(widget, "WIDGET_NAME", type(widget).__name__)
                if wid in dup_ids:
                    widget.add_css_class("warning")
                else:
                    widget.remove_css_class("warning")
            if dupes:
                self.title.set_text(
                    _("Editing · %s (%d duplicate key(s))") % (edit.name, len(dupes))
                )
                self._rebuild_conflict_popover(dupes, widget_names=widget_names)
                self.conflict_btn.set_visible(True)
            else:
                self.title.set_text(_("Editing profile · %s") % edit.name)
                self.conflict_btn.set_visible(False)
            if self.clear_btn is not None:
                self.clear_btn.set_sensitive(bool(widgets))
            self.save.set_sensitive(self.window.profiles.dirty())
            self.undo_btn.set_sensitive(self.window.profiles.can_undo())
            self.redo_btn.set_sensitive(self.window.profiles.can_redo())

    def compact(self, value):
        for label in self.tools:
            label.set_visible(not value)

    def rename(self):
        from waydroid_aio.engine.mapping_profiles_dialog import (
            ask_profile_text,
        )

        workspace = self.window.profiles
        edit = workspace.edit

        def update(name):
            if workspace.edit is edit and name != edit.name:
                workspace.push_undo_snapshot()
                edit.name = name
                self.sync()

        ask_profile_text(self.window, _("Rename profile"), edit.name, update)

    def clear(self):
        if not list(self.window.workspace_manager.iter_widgets()):
            return
        dialog = Adw.AlertDialog(
            heading=_("Clear All Controls?"),
            body=_("Remove all placed controls from this Input Profile? You can undo this action."),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("clear", _("Clear All"))
        dialog.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_resp(_d, resp: str) -> None:
            if resp == "clear":
                self.window.profiles.push_undo_snapshot()
                self.window.on_clear_widgets(None)
                self.sync()

        dialog.connect("response", _on_resp)
        dialog.present(self.window)

    def tutorial(self):
        from waydroid_aio.engine.emulator_preferences import (
            EmulatorPreferences,
        )

        sheet = EmulatorPreferences(self.window, _("Tutorial"), height=330)
        group = Adw.PreferencesGroup()
        sheet.page.add(group)
        for title, tip in [
            (_("Add control"), _("Right-click the Android image to place a control.")),
            (
                _("Edit controls"),
                _(
                    "Click a key label and press the input to bind. Drag the control to move it. Open its settings to adjust it."
                ),
            ),
            (
                _("Save profile"),
                _("Save applies this profile. Cancel restores your previous controls."),
            ),
        ]:
            group.add(Adw.ActionRow(title=title, subtitle=tip))
        sheet.present()
