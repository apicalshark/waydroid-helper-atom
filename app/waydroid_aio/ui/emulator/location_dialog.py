"""Pure-Libadwaita Virtual Location picker dialog (with optional Shumate map)."""

from __future__ import annotations

import asyncio
import json
import urllib.parse
import urllib.request
from dataclasses import replace
from gettext import gettext as _
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from waydroid_aio.engine.emulator_location import Place, coordinate_pair
from waydroid_aio.engine.emulator_preferences import add_spin
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.dialogs import present_toast

try:
    gi.require_version("Shumate", "1.0")
    from gi.repository import Shumate
except (ImportError, ValueError):
    Shumate = None  # type: ignore[assignment]

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

_AGENT = "Waydroid-AIO (https://github.com/waydroid-aio/waydroid-aio)"


def _urllib_search(query: str) -> dict:
    url = "https://photon.komoot.io/api/?" + urllib.parse.urlencode({"q": query, "limit": 6})
    req = urllib.request.Request(url, headers={"User-Agent": _AGENT})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def search_places(query: str) -> list[Place]:
    if httpx is not None:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": _AGENT}) as client:
            response = await client.get(
                "https://photon.komoot.io/api/", params={"q": query, "limit": 6}
            )
            response.raise_for_status()
            payload = response.json()
    else:
        payload = await asyncio.to_thread(_urllib_search, query)

    results: list[Place] = []
    for feature in payload.get("features", []):
        if feature.get("geometry", {}).get("type") != "Point":
            continue
        lon, lat = feature["geometry"]["coordinates"]
        info = feature.get("properties", {})
        name = ", ".join(
            dict.fromkeys(
                info[key] for key in ("name", "city", "state", "country") if info.get(key)
            )
        )
        results.append(Place(name, lat, lon))
    return results


def validate_coordinates(latitude: float, longitude: float) -> tuple[float, float]:
    """Validate WGS84 latitude [-90, 90] and longitude [-180, 180]."""
    if not (-90.0 <= latitude <= 90.0):
        raise ValueError(_("Latitude must be between -90 and 90 degrees."))
    if not (-180.0 <= longitude <= 180.0):
        raise ValueError(_("Longitude must be between -180 and 180 degrees."))
    return latitude, longitude


class VirtualLocationWindow(Adw.Dialog):
    """Pure-Libadwaita Adw.Dialog for setting or clearing virtual GPS coordinates."""

    def __init__(self, parent: Gtk.Window, service) -> None:
        super().__init__(
            title=_("Virtual Location"),
            content_width=760,
            content_height=540,
        )
        self._parent = parent
        self.service = service
        self.selection: Place | None = None
        self.search_task: asyncio.Task | None = None
        self.busy = False
        self.closed = False
        self.map: Any = None
        self.marker: Any = None
        self.press: tuple[float, float] | None = None

        self.connect("closed", self._dismissed)

        self.toasts = Adw.ToastOverlay()
        self.set_child(self.toasts)
        view = Adw.ToolbarView()
        self.toasts.set_child(view)

        header = Adw.HeaderBar()
        view.add_top_bar(header)

        self.search = Gtk.SearchEntry(
            placeholder_text=_("Search places or enter latitude, longitude"),
            width_chars=32,
            hexpand=True,
        )
        self.search.connect("activate", self._search)
        self.search.connect("changed", self._cancel_search)
        header.set_title_widget(self.search)

        self.results = Gtk.Popover(autohide=True)
        self.results.set_parent(self.search)

        self.history_popover = Gtk.Popover()
        history_button = Gtk.MenuButton(
            icon_name="document-open-recent-symbolic",
            tooltip_text=_("Location History"),
            popover=self.history_popover,
        )
        set_accessible_label(history_button, _("Location History"))
        header.pack_end(history_button)
        self.history_popover.connect("show", self._show_history)

        self.favorites_popover = Gtk.Popover()
        favorites_button = Gtk.MenuButton(
            icon_name="starred-symbolic",
            tooltip_text=_("Favorite Locations"),
            popover=self.favorites_popover,
        )
        set_accessible_label(favorites_button, _("Favorite Locations"))
        header.pack_end(favorites_button)
        self.favorites_popover.connect("show", self._show_favorites)

        self.route_popover = Gtk.Popover()
        self._build_route_popover()
        route_button = Gtk.MenuButton(
            icon_name="media-playlist-repeat-symbolic",
            tooltip_text=_("GPX / KML Route Playback"),
            popover=self.route_popover,
        )
        set_accessible_label(route_button, _("GPX or KML Route Playback"))
        header.pack_end(route_button)

        loc_actions = Gio.SimpleActionGroup()
        clear_act = Gio.SimpleAction.new("clear", None)
        clear_act.connect("activate", lambda *_: self._change(False))
        loc_actions.add_action(clear_act)
        self._clear_action = clear_act
        save_fav_act = Gio.SimpleAction.new("save-favorite", None)
        save_fav_act.connect("activate", lambda *_: self._save_current_favorite())
        loc_actions.add_action(save_fav_act)
        self._save_fav_action = save_fav_act
        self.insert_action_group("location", loc_actions)
        loc_menu = Gio.Menu()
        loc_menu.append(_("Save Current Location to Favorites"), "location.save-favorite")
        loc_menu.append(_("Clear Virtual Location"), "location.clear")
        loc_more = Gtk.MenuButton(
            icon_name="view-more-symbolic",
            tooltip_text=_("Location Actions"),
            menu_model=loc_menu,
        )
        set_accessible_label(loc_more, _("Location Actions"))
        header.pack_end(loc_more)

        self.loading = Adw.Spinner(visible=False)
        if Shumate is not None:
            view.set_content(self._build_map_widget())
        else:
            view.set_content(self._build_coordinate_fallback())

        footer = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        self.summary = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        footer.append(self.loading)
        footer.append(self.summary)

        details = Gtk.Popover()
        group = Adw.PreferencesGroup()
        group.set_size_request(280, -1)
        self.alt = add_spin(group, _("Altitude (m)"), 0, -12000, 100000, 1, 1)
        self.speed = add_spin(group, _("Speed (m/s)"), 0, 0, 10000, 0.1, 2)
        self.bearing = add_spin(group, _("Bearing (°)"), 0, 0, 359.99, 1, 2)
        details.set_child(group)
        gps_details_btn = Gtk.MenuButton(
            icon_name="preferences-system-symbolic",
            tooltip_text=_("GPS Details"),
            popover=details,
        )
        set_accessible_label(gps_details_btn, _("GPS Details"))
        footer.append(gps_details_btn)

        self.clear_button = Gtk.Button(label=_("Clear Virtual Location"))
        self.clear_button.connect("clicked", lambda *_: self._change(False))
        footer.append(self.clear_button)

        self.apply_button = Gtk.Button(label=_("_Set Location"), use_underline=True)
        self.apply_button.add_css_class("suggested-action")
        self.apply_button.connect("clicked", lambda *_: self._change(True))
        footer.append(self.apply_button)

        view.add_bottom_bar(footer)
        self.set_default_widget(self.apply_button)
        if service.history:
            self._select(service.history[0], center=True)
        self._sync()

    def _build_map_widget(self) -> Gtk.Widget:
        assert Shumate is not None
        Shumate.set_user_agent(_AGENT)
        self.map = Shumate.SimpleMap.new()
        registry = Shumate.MapSourceRegistry.new_with_defaults()
        self.map.set_map_source(registry.get_by_id(Shumate.MAP_SOURCE_OSM_MAPNIK))
        self.map.set_show_zoom_buttons(True)

        map_widget = self.map.get_map()
        map_widget.connect("notify::state", self._map_state)
        if hasattr(self.map, "get_base_map_layer"):
            layer = self.map.get_base_map_layer()
            if GObject.signal_lookup("map-loaded", layer):
                layer.connect("map-loaded", self._map_loaded)

        viewport = self.map.get_viewport()
        viewport.set_zoom_level(2)
        map_widget.center_on(20, 0)

        self.layer = Shumate.MarkerLayer.new(viewport)
        self.map.add_overlay_layer(self.layer)
        self.marker = Shumate.Marker.new()
        pin = Gtk.Button(icon_name="mark-location-symbolic", can_target=False, focusable=False)
        set_accessible_label(pin, _("Selected Location Pin"))
        pin.add_css_class("suggested-action")
        pin.add_css_class("circular")
        self.marker.set_child(pin)
        self.marker.set_visible(False)
        self.layer.add_marker(self.marker)

        click = Gtk.GestureClick(button=1, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._press)
        click.connect("stopped", self._discard_press)
        click.connect("released", self._map_click)
        map_widget.add_controller(click)
        return self.map

    def _build_coordinate_fallback(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Manual Coordinates"),
            description=_(
                "Interactive map is unavailable. Enter latitude and longitude coordinates "
                "or search above."
            ),
        )
        self._lat_row = Adw.EntryRow(title=_("Latitude (-90 to 90)"))
        self._lon_row = Adw.EntryRow(title=_("Longitude (-180 to 180)"))
        self._apply_manual_btn = Gtk.Button(label=_("Preview Coordinates"), halign=Gtk.Align.END)
        self._apply_manual_btn.set_sensitive(False)
        self._apply_manual_btn.connect("clicked", self._on_manual_apply)
        self._lat_row.connect("changed", self._on_manual_coords_changed)
        self._lon_row.connect("changed", self._on_manual_coords_changed)
        group.add(self._lat_row)
        group.add(self._lon_row)
        group.add(self._apply_manual_btn)
        page.add(group)
        return page

    def _on_manual_coords_changed(self, *_args) -> None:
        lat_raw = self._lat_row.get_text().strip()
        lon_raw = self._lon_row.get_text().strip()
        lat_ok = False
        lon_ok = False
        if lat_raw:
            try:
                lat_val = float(lat_raw)
                lat_ok = -90.0 <= lat_val <= 90.0
            except ValueError:
                lat_ok = False
        if lon_raw:
            try:
                lon_val = float(lon_raw)
                lon_ok = -180.0 <= lon_val <= 180.0
            except ValueError:
                lon_ok = False
        if lat_raw and not lat_ok:
            self._lat_row.add_css_class("error")
        else:
            self._lat_row.remove_css_class("error")
        if lon_raw and not lon_ok:
            self._lon_row.add_css_class("error")
        else:
            self._lon_row.remove_css_class("error")
        self._apply_manual_btn.set_sensitive(lat_ok and lon_ok)

    def _on_manual_apply(self, _btn: Gtk.Button) -> None:
        try:
            lat = float(self._lat_row.get_text().strip())
            lon = float(self._lon_row.get_text().strip())
            validate_coordinates(lat, lon)
            self._select(Place("", lat, lon), center=False)
        except ValueError as err:
            self._toast(str(err))

    def _dismissed(self, *_) -> None:
        if self.closed:
            return
        self.closed = True
        self._cancel_search()
        if self.service.route_player._on_progress == self._on_route_progress:
            self.service.route_player._on_progress = None
        if self.service.route_player._on_error == self._on_route_error:
            self.service.route_player._on_error = None
        if self.service.route_player._on_state_changed == self._on_route_state_changed:
            self.service.route_player._on_state_changed = None
        self.results.unparent()

    def _cancel_search(self, *_) -> None:
        if self.search_task:
            self.search_task.cancel()
            self.search_task = None
        self.results.popdown()

    def _search(self, *_) -> None:
        self._cancel_search()
        query = self.search.get_text().strip()
        if not query:
            return
        try:
            coordinates = coordinate_pair(query)
        except ValueError as error:
            self._toast(str(error))
            return
        if coordinates:
            self._select(coordinates, center=True)
            return
        self.search_task = asyncio.create_task(self._find(query))

    async def _find(self, query: str) -> None:
        try:
            places = await search_places(query)
        except Exception:
            self._toast(_("Place search is unavailable. You can still enter coordinates."))
            return
        if self.search.get_text().strip() == query:
            self._choices(self.results, places, _("No places found"))
            self.results.popup()

    def _show_history(self, _popover: Gtk.Popover) -> None:
        self._choices(self.history_popover, self.service.history, _("No recent locations"))

    def _save_current_favorite(self, name: str | None = None) -> bool:
        """Save the currently selected location to favorites; returns True if saved."""
        if self.selection is None:
            self._toast(_("Select a location on the map first."))
            return False
        label = (name or "").strip() or self.selection.name or self._coordinates(self.selection)
        self.service.add_favorite(replace(self.selection, name=label))
        self._toast(_("Saved favorite '{name}'").format(name=label))
        return True

    def _show_favorites(self, _popover: Gtk.Popover) -> None:
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )
        box.set_size_request(280, -1)

        save_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        name_entry = Gtk.Entry(
            placeholder_text=_("Favorite name…"),
            hexpand=True,
        )
        if self.selection and self.selection.name:
            name_entry.set_text(self.selection.name)
        save_btn = Gtk.Button(label=_("Save"))
        save_btn.add_css_class("suggested-action")
        save_btn.set_sensitive(self.selection is not None)

        def _on_save_fav(*_a) -> None:
            if self._save_current_favorite(name_entry.get_text()):
                self._show_favorites(self.favorites_popover)

        save_btn.connect("clicked", _on_save_fav)
        name_entry.connect("activate", _on_save_fav)
        save_row.append(name_entry)
        save_row.append(save_btn)
        box.append(save_row)

        favs = self.service.favorites
        if not favs:
            empty_lbl = Gtk.Label(label=_("No saved favorites yet."), margin_top=6, margin_bottom=6)
            empty_lbl.add_css_class("dimmed")
            box.append(empty_lbl)
        else:
            for fav in favs:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                lbl = Gtk.Label(
                    label=fav.name or self._coordinates(fav),
                    xalign=0,
                    hexpand=True,
                    max_width_chars=28,
                    ellipsize=Pango.EllipsizeMode.END,
                )
                pick_btn = Gtk.Button(child=lbl, hexpand=True)
                pick_btn.add_css_class("flat")

                def _on_pick_fav(_btn: Gtk.Button, p: Place = fav) -> None:
                    self._select(p, center=True)
                    self.favorites_popover.popdown()

                pick_btn.connect("clicked", _on_pick_fav)
                del_btn = Gtk.Button(
                    icon_name="user-trash-symbolic",
                    tooltip_text=_("Remove Favorite"),
                )
                set_accessible_label(del_btn, _("Remove Favorite"))
                del_btn.add_css_class("flat")

                def _on_del_fav(_btn: Gtk.Button, n: str = fav.name) -> None:
                    self.service.remove_favorite(n)
                    self._show_favorites(self.favorites_popover)

                del_btn.connect("clicked", _on_del_fav)
                row.append(pick_btn)
                row.append(del_btn)
                box.append(row)

        scroll = Gtk.ScrolledWindow(
            max_content_height=320,
            propagate_natural_height=True,
            propagate_natural_width=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        scroll.set_child(box)
        self.favorites_popover.set_child(scroll)

    def _build_route_popover(self) -> None:
        group = Adw.PreferencesGroup(title=_("GPX / KML Route Playback"))
        group.set_size_request(300, -1)

        load_row = Adw.ActionRow(
            title=_("Route File"),
            subtitle=_("No route loaded"),
        )
        self._route_file_row = load_row
        load_btn = Gtk.Button(label=_("Load…"), valign=Gtk.Align.CENTER)
        load_btn.connect("clicked", lambda *_: self._pick_route_file())
        load_row.add_suffix(load_btn)
        group.add(load_row)

        self._route_speed_row = add_spin(group, _("Speed (m/s)"), 5.0, 0.5, 200.0, 0.5, 1)
        self._route_loop_row = Adw.SwitchRow(title=_("Loop Route"), active=False)
        group.add(self._route_loop_row)

        ctrl_row = Adw.ActionRow(title=_("Playback"), subtitle=_("Idle"))
        self._route_status_row = ctrl_row
        self._route_play_btn = Gtk.Button(label=_("Play Route"), valign=Gtk.Align.CENTER)
        self._route_play_btn.add_css_class("suggested-action")
        self._route_play_btn.set_sensitive(False)
        self._route_play_btn.connect("clicked", self._on_toggle_route_playback)
        ctrl_row.add_suffix(self._route_play_btn)
        group.add(ctrl_row)

        self.route_popover.set_child(group)
        self.route_popover.connect("show", self._hydrate_route_popover)
        self.service.route_player._on_progress = self._on_route_progress
        self.service.route_player._on_error = self._on_route_error
        self.service.route_player._on_state_changed = self._on_route_state_changed
        self._hydrate_route_popover()

    def _hydrate_route_popover(self, *_args) -> None:
        from waydroid_aio.core.location_store import RoutePlaybackStatus

        player = self.service.route_player
        total = len(player.waypoints)
        if total > 0:
            name = player.route_name or _("Loaded route")
            self._route_file_row.set_subtitle(
                _("{name} ({n} waypoints)").format(name=name, n=total)
            )
            self._route_play_btn.set_sensitive(True)
        else:
            self._route_file_row.set_subtitle(_("No route loaded"))
            self._route_play_btn.set_sensitive(False)
        self._route_speed_row.set_value(player.speed_mps)
        self._route_loop_row.set_active(bool(player.loop))
        if player.is_playing:
            self._route_play_btn.set_label(_("Stop Route"))
            self._route_status_row.set_subtitle(
                _("Waypoint {cur} / {tot}").format(cur=max(1, player.current_index), tot=total)
            )
        elif player.state.status == RoutePlaybackStatus.ERROR:
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Error"))
        elif player.state.status == RoutePlaybackStatus.STOPPED:
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Stopped"))
        else:
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Idle"))

    def _on_route_state_changed(self, state) -> None:
        from waydroid_aio.core.location_store import RoutePlaybackStatus

        if self.closed:
            return
        if state.status == RoutePlaybackStatus.PLAYING:
            self._route_play_btn.set_label(_("Stop Route"))
            if state.current_index > 0:
                self._route_status_row.set_subtitle(
                    _("Waypoint {cur} / {tot}").format(cur=state.current_index, tot=state.total)
                )
            else:
                self._route_status_row.set_subtitle(_("Playing…"))
            if state.place is not None:
                self._select(
                    Place(
                        state.place.name,
                        state.place.latitude,
                        state.place.longitude,
                        state.place.altitude,
                        state.place.speed,
                        state.place.bearing,
                    ),
                    center=False,
                )
            else:
                self._sync()
        elif state.status == RoutePlaybackStatus.ERROR:
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Error"))
            self._sync()
        elif state.status == RoutePlaybackStatus.STOPPED:
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Stopped"))
            self._sync()
        else:
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Idle"))
            self._sync()

    def _on_route_error(self, exc: Exception) -> None:
        if self.closed:
            return
        self._route_play_btn.set_label(_("Play Route"))
        self._route_status_row.set_subtitle(_("Error"))
        self._toast(str(exc))

    def _pick_route_file(self) -> None:
        dialog = Gtk.FileDialog(title=_("Load GPX or KML Route"))
        filt = Gtk.FileFilter()
        filt.set_name(_("GPS Routes (*.gpx, *.kml)"))
        filt.add_pattern("*.gpx")
        filt.add_pattern("*.kml")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filt)
        dialog.set_filters(filters)
        dialog.set_default_filter(filt)

        def _on_picked(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.open_finish(res)
                if not gfile or not gfile.get_path():
                    return
                path = Path(gfile.get_path())
            except GLib.Error:
                return
            try:
                pts = self.service.route_player.load_file(path)
            except (ValueError, OSError) as err:
                self._toast(str(err))
                return
            self._route_file_row.set_subtitle(
                _("{name} ({n} waypoints)").format(name=path.name, n=len(pts))
            )
            self._route_play_btn.set_sensitive(True)
            self._select(
                Place(path.stem, pts[0].latitude, pts[0].longitude, pts[0].altitude), center=True
            )
            self._toast(_("Loaded {n} waypoints from {name}").format(n=len(pts), name=path.name))

        dialog.open(self._parent, None, _on_picked)

    def _on_toggle_route_playback(self, _btn: Gtk.Button) -> None:
        player = self.service.route_player
        if player.is_playing:
            player.stop()
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Stopped"))
            return
        try:
            player.start(
                speed_mps=self._route_speed_row.get_value(),
                loop=self._route_loop_row.get_active(),
            )
            self._route_play_btn.set_label(_("Stop Route"))
            self._route_status_row.set_subtitle(_("Playing…"))
        except ValueError as err:
            self._toast(str(err))

    def _on_route_progress(self, current: int, total: int, playing: bool) -> None:
        if self.closed:
            return
        if playing:
            self._route_play_btn.set_label(_("Stop Route"))
            self._route_status_row.set_subtitle(
                _("Waypoint {cur} / {tot}").format(cur=current, tot=total)
            )
        else:
            self._route_play_btn.set_label(_("Play Route"))
            self._route_status_row.set_subtitle(_("Idle"))

    def _choices(self, popover: Gtk.Popover, places: list[Place], empty: str) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        if not places:
            box.append(Gtk.Label(label=empty, margin_top=8, margin_bottom=8))
        for place in places:
            text = place.name or self._coordinates(place)
            label = Gtk.Label(
                label=text, xalign=0, max_width_chars=42, ellipsize=Pango.EllipsizeMode.END
            )
            button = Gtk.Button(child=label, tooltip_text=text)
            button.add_css_class("flat")

            def _on_pick_place(_btn: Gtk.Button, p: Place = place) -> None:
                self._select(p, center=True)
                popover.popdown()

            button.connect("clicked", _on_pick_place)
            box.append(button)
        scroll = Gtk.ScrolledWindow(
            max_content_height=290,
            propagate_natural_height=True,
            propagate_natural_width=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        scroll.set_child(box)
        popover.set_child(scroll)

    def _map_state(self, map_widget, _property) -> None:
        if Shumate is None:
            return
        loading = map_widget.get_state() == Shumate.State.LOADING
        self.loading.set_visible(loading)

    def _map_loaded(self, layer, errors) -> None:
        if errors and not self.closed:
            if hasattr(layer, "retry_failed"):
                present_toast(
                    self.toasts,
                    _("Some map tiles could not be loaded."),
                    action_label=_("Retry"),
                    on_action=layer.retry_failed,
                )
            else:
                present_toast(self.toasts, _("Some map tiles could not be loaded."))

    def _press(self, _gesture, count, x, y) -> None:
        self.press = (x, y) if count == 1 else None

    def _discard_press(self, *_) -> None:
        self.press = None

    def _map_click(self, gesture, count, x, y) -> None:
        if (
            self.map is not None
            and self.press is not None
            and count == 1
            and not gesture.get_widget().drag_check_threshold(
                int(self.press[0]), int(self.press[1]), int(x), int(y)
            )
        ):
            lat, lon = self.map.get_viewport().widget_coords_to_location(self.map.get_map(), x, y)
            self._select(Place("", lat, lon), center=False)
        self.press = None

    @staticmethod
    def _coordinates(place: Place) -> str:
        return f"{place.latitude:.6f}, {place.longitude:.6f}"

    def _select(self, place: Place, *, center: bool) -> None:
        self.selection = place
        if self.marker is not None and self.map is not None:
            self.marker.set_location(place.latitude, place.longitude)
            self.marker.set_visible(True)
            if center:
                self.map.get_viewport().set_zoom_level(13)
                self.map.get_map().center_on(place.latitude, place.longitude)
        elif hasattr(self, "_lat_row") and hasattr(self, "_lon_row"):
            self._lat_row.set_text(f"{place.latitude:.6f}")
            self._lon_row.set_text(f"{place.longitude:.6f}")
        for spin, number in zip(
            (self.alt, self.speed, self.bearing), place.coordinates[2:], strict=False
        ):
            spin.set_value(number)
        self._sync()

    def _sync(self) -> None:
        place = self.selection
        summary = self._coordinates(place) if place else _("Select a point on the map")
        if (
            place
            and self.service.enabled
            and self.service.history
            and place == self.service.history[0]
        ):
            summary = _("Current location · %s") % summary
        self.summary.set_label(summary)
        self.summary.set_tooltip_text(place.name if place and place.name else summary)
        self.apply_button.set_sensitive(place is not None and not self.busy)
        self.clear_button.set_sensitive(self.service.enabled and not self.busy)
        self._clear_action.set_enabled(self.service.enabled and not self.busy)
        self._save_fav_action.set_enabled(place is not None and not self.busy)

    def _toast(self, text: str) -> None:
        if not self.closed:
            present_toast(self.toasts, text)

    def _change(self, enable: bool) -> None:
        if self.busy:
            return
        place = self.selection
        if enable and place is not None:
            try:
                validate_coordinates(place.latitude, place.longitude)
            except ValueError as err:
                self._toast(str(err))
                return
            place = replace(
                place,
                altitude=self.alt.get_value(),
                speed=self.speed.get_value(),
                bearing=self.bearing.get_value(),
            )
        self.busy = True
        self._sync()
        asyncio.create_task(self._save(place if enable else None))

    async def _save(self, place: Place | None) -> None:
        try:
            if place is None:
                await self.service.clear()
                self._toast(_("Virtual location cleared"))
            else:
                await self.service.set(place)
                if self.selection and self.selection.coordinates[:2] == place.coordinates[:2]:
                    self.selection = place
                self._toast(_("Virtual location set"))
        except Exception as error:
            self._toast(str(error))
        finally:
            self.busy = False
            self._sync()
