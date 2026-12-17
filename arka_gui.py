#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native Linux GTK4 + libadwaita GUI for Rexus Arka II (RX-107)."""

import argparse
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

import arka_ctl

DEFAULT_DPI_STAGES = list(arka_ctl.DEFAULT_DPI_STAGES)
DEFAULT_ACTIVE_DPI_STAGE = arka_ctl.DEFAULT_ACTIVE_DPI_STAGE
DEFAULT_LED = {
    "mode": arka_ctl.DEFAULT_LED_MODE,
    "color": list(arka_ctl.DEFAULT_LED_RGB),
    "brightness": arka_ctl.DEFAULT_LED_BRIGHTNESS,
    "speed": arka_ctl.DEFAULT_LED_SPEED,
}
LED_MODE_KEYS = ["off", "steady", "breathing", "neon", "wave", "reactive", "marquee", "rainbow"]
POLL_RATE_VALUES = [125, 250, 500, 1000]
QUICK_COLORS = [
    ("Red", (255, 0, 0)),
    ("Cyan", (0, 229, 255)),
    ("Green", (0, 230, 118)),
    ("Purple", (170, 0, 255)),
    ("Orange", (255, 145, 0)),
    ("White", (255, 255, 255)),
]


class ConfigStore:
    """Persist per-profile DPI, LED, and polling rate settings locally."""

    def __init__(self, path=None):
        if path is None:
            path = Path.home() / ".config" / "rexus-arka-ii" / "settings.json"
        self.path = Path(path)
        self.data = self._default_data()
        self.load()

    @staticmethod
    def _default_profile():
        return {
            "dpi_stages": list(DEFAULT_DPI_STAGES),
            "active_dpi_stage": DEFAULT_ACTIVE_DPI_STAGE,
            "led": copy.deepcopy(DEFAULT_LED),
        }

    @classmethod
    def _default_data(cls):
        return {
            "active_profile": 0,
            "poll_rate": 1000,
            "profiles": {str(i): cls._default_profile() for i in range(5)},
        }

    def load(self):
        defaults = self._default_data()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                self.data = defaults
                return
        except (OSError, json.JSONDecodeError):
            self.data = defaults
            return

        active = raw.get("active_profile", 0)
        defaults["active_profile"] = active if isinstance(active, int) and 0 <= active <= 4 else 0

        poll_rate = raw.get("poll_rate", 1000)
        defaults["poll_rate"] = poll_rate if poll_rate in POLL_RATE_VALUES else 1000

        raw_profiles = raw.get("profiles", {})
        if isinstance(raw_profiles, dict):
            for i in range(5):
                key = str(i)
                prof = raw_profiles.get(key)
                if not isinstance(prof, dict):
                    continue
                stages = prof.get("dpi_stages")
                if isinstance(stages, list) and len(stages) == 6 and all(
                    isinstance(v, int) and arka_ctl.DPI_MIN <= v <= arka_ctl.DPI_MAX for v in stages
                ):
                    defaults["profiles"][key]["dpi_stages"] = [arka_ctl.snap_dpi(v) for v in stages]
                active_stage = prof.get("active_dpi_stage")
                if isinstance(active_stage, int) and 0 <= active_stage <= 5:
                    defaults["profiles"][key]["active_dpi_stage"] = active_stage
                led = prof.get("led")
                if isinstance(led, dict):
                    mode = led.get("mode")
                    color = led.get("color")
                    brightness = led.get("brightness")
                    speed = led.get("speed")
                    if mode in LED_MODE_KEYS:
                        defaults["profiles"][key]["led"]["mode"] = mode
                    if isinstance(color, list) and len(color) == 3 and all(
                        isinstance(c, int) and 0 <= c <= 255 for c in color
                    ):
                        defaults["profiles"][key]["led"]["color"] = list(color)
                    if isinstance(brightness, int) and 0 <= brightness <= 4:
                        defaults["profiles"][key]["led"]["brightness"] = brightness
                    if isinstance(speed, int) and 1 <= speed <= 8:
                        defaults["profiles"][key]["led"]["speed"] = speed

        self.data = defaults

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(self.path)

    def get_profile(self, index):
        return self.data["profiles"][str(index)]


class ArkaWindow(Adw.ApplicationWindow):
    """Main application window for Rexus Arka II (RX-107)."""

    def __init__(self, app, device_override=None, dry_run=False):
        super().__init__(application=app, title="Rexus Arka II (RX-107)")
        self.set_default_size(760, 620)
        self.device_override = device_override
        self.dry_run = dry_run
        self.config = ConfigStore()
        self.hid_lock = threading.Lock()
        self.dev_path = None
        self.dev_info = None
        self._poll_timer_id = None
        self._listener_stop = threading.Event()
        self._listener_thread = None
        self._listener_dev = None
        self._loading_ui = False

        self._install_css()
        self._build_ui()
        self.connect("close-request", self._on_close_request)

        self._load_profile_into_ui(self.config.data["active_profile"])
        self._refresh_device_and_battery()
        self._start_battery_timer()

    def _install_css(self):
        css = b"""
        .battery-pill {
            padding: 4px 10px;
            border-radius: 999px;
            background: alpha(currentColor, 0.10);
            font-weight: 600;
            font-size: 0.9em;
        }
        .swatch-btn {
            min-width: 26px;
            min-height: 26px;
            padding: 0;
            border-radius: 999px;
            border: 1px solid alpha(currentColor, 0.25);
        }
        .dpi-dot {
            min-width: 14px;
            min-height: 14px;
            border-radius: 999px;
            border: 1px solid alpha(currentColor, 0.35);
        }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _build_ui(self):
        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self.toast_overlay.set_child(toolbar_view)

        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        self.udev_banner = Adw.Banner(
            title="Permission required to access mouse (/dev/hidraw*)",
            button_label="Install udev Rule",
        )
        self.udev_banner.set_revealed(False)
        self.udev_banner.connect("button-clicked", self._on_install_udev_rule)
        toolbar_view.add_top_bar(self.udev_banner)

        profile_model = Gtk.StringList.new([f"Profile {i + 1}" for i in range(5)])
        self.profile_dropdown = Gtk.DropDown(model=profile_model)
        self.profile_dropdown.set_selected(self.config.data["active_profile"])
        self.profile_dropdown.connect("notify::selected", self._on_profile_changed)
        header.pack_start(self.profile_dropdown)

        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.view_stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        self.battery_pill = Gtk.Label(label="--%")
        self.battery_pill.add_css_class("battery-pill")
        header.pack_end(self.battery_pill)

        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.set_tooltip_text("Refresh device and battery")
        refresh_btn.connect("clicked", lambda *_: self._refresh_device_and_battery())
        header.pack_end(refresh_btn)

        toolbar_view.set_content(self.view_stack)

        self._build_overview_page()
        self._build_dpi_page()
        self._build_led_page()

    def _build_overview_page(self):
        page = Adw.PreferencesPage()
        self.view_stack.add_titled_with_icon(page, "overview", "Overview", "input-mouse-symbolic")

        mouse_img_path = (
            Path(__file__).resolve().parent / "assets" / "mouse.png"
        )
        if mouse_img_path.is_file():
            hero_group = Adw.PreferencesGroup()
            hero_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
            hero_box.set_margin_top(8)
            hero_box.set_margin_bottom(8)
            hero_box.set_margin_start(12)
            hero_box.set_margin_end(12)

            picture = Gtk.Picture.new_for_filename(str(mouse_img_path))
            picture.set_can_shrink(True)
            picture.set_size_request(120, 120)
            hero_box.append(picture)

            title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            title_box.set_valign(Gtk.Align.CENTER)
            title_lbl = Gtk.Label(label="Rexus Arka II (RX-107)", xalign=0)
            title_lbl.add_css_class("title-2")
            self.hero_subtitle = Gtk.Label(label="Scanning device...", xalign=0)
            self.hero_subtitle.add_css_class("dim-label")
            title_box.append(title_lbl)
            title_box.append(self.hero_subtitle)
            hero_box.append(title_box)

            hero_group.add(hero_box)
            page.add(hero_group)
        else:
            self.hero_subtitle = None

        bat_group = Adw.PreferencesGroup(title="Battery")
        self.bat_row = Adw.ActionRow(title="Battery Status", subtitle="Waiting for query...")
        self.bat_progress = Gtk.ProgressBar()
        self.bat_progress.set_valign(Gtk.Align.CENTER)
        self.bat_progress.set_size_request(140, -1)
        self.bat_row.add_suffix(self.bat_progress)
        bat_group.add(self.bat_row)

        self.auto_refresh_row = Adw.SwitchRow(
            title="Auto-refresh Battery",
            subtitle="Poll battery status every 10 seconds",
        )
        self.auto_refresh_row.set_active(True)
        self.auto_refresh_row.connect("notify::active", self._on_auto_refresh_toggled)
        bat_group.add(self.auto_refresh_row)
        page.add(bat_group)

        poll_group = Adw.PreferencesGroup(title="Polling Rate")
        poll_row = Adw.ActionRow(
            title="USB Report Rate",
            subtitle="Higher rates reduce input latency",
        )
        poll_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        poll_box.add_css_class("linked")
        poll_box.set_valign(Gtk.Align.CENTER)

        self.poll_buttons = {}
        first_btn = None
        for rate in POLL_RATE_VALUES:
            btn = Gtk.ToggleButton(label=f"{rate} Hz")
            if first_btn is None:
                first_btn = btn
            else:
                btn.set_group(first_btn)
            btn.connect("toggled", self._on_poll_rate_toggled, rate)
            poll_box.append(btn)
            self.poll_buttons[rate] = btn

        poll_row.add_suffix(poll_box)
        poll_group.add(poll_row)
        page.add(poll_group)

        info_group = Adw.PreferencesGroup(title="Device Info")
        self.info_path_row = Adw.ActionRow(title="Device Path", subtitle="Not found")
        self.info_desc_row = Adw.ActionRow(title="Description", subtitle="-")
        self.info_driver_row = Adw.ActionRow(title="Driver", subtitle="-")
        self.info_rw_row = Adw.ActionRow(title="R/W Access", subtitle="-")
        for row in (
            self.info_path_row,
            self.info_desc_row,
            self.info_driver_row,
            self.info_rw_row,
        ):
            info_group.add(row)
        page.add(info_group)

    def _build_dpi_page(self):
        page = Adw.PreferencesPage()
        self.view_stack.add_titled_with_icon(page, "dpi", "DPI", "view-grid-symbolic")

        group = Adw.PreferencesGroup(
            title="DPI Stages (100 – 10,000 DPI)",
            description="Sensor 33252 (100-DPI steps up to 5,000; 200-DPI steps up to 10,000). Indicator colors are fixed in firmware.",
        )
        self.dpi_adjustments = []
        self.dpi_active_buttons = []
        first_stage_btn = None
        for idx in range(6):
            color_name, (cr, cg, cb) = arka_ctl.DPI_INDICATOR_COLORS[idx]
            row = Adw.ActionRow(title=f"Stage {idx + 1}", subtitle=f"Indicator: {color_name}")

            dot = Gtk.Box()
            dot.add_css_class("dpi-dot")
            dot.set_valign(Gtk.Align.CENTER)
            dot.set_tooltip_text(f"Firmware DPI {idx + 1} indicator: {color_name}")
            dot_css = Gtk.CssProvider()
            dot_css.load_from_data(f"box {{ background: rgb({cr}, {cg}, {cb}); }}".encode())
            dot.get_style_context().add_provider(dot_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            row.add_prefix(dot)

            active_btn = Gtk.ToggleButton(label="Active")
            active_btn.set_valign(Gtk.Align.CENTER)
            active_btn.set_tooltip_text(f"Set Stage {idx + 1} ({color_name}) as active DPI")
            if first_stage_btn is None:
                first_stage_btn = active_btn
            else:
                active_btn.set_group(first_stage_btn)
            active_btn.connect("toggled", self._on_active_stage_toggled, idx)
            self.dpi_active_buttons.append(active_btn)

            adj = Gtk.Adjustment(
                value=DEFAULT_DPI_STAGES[idx],
                lower=arka_ctl.DPI_MIN,
                upper=arka_ctl.DPI_MAX,
                step_increment=100,
                page_increment=400,
            )
            scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
            scale.set_digits(0)
            scale.set_draw_value(False)
            scale.set_hexpand(True)
            scale.set_size_request(200, -1)
            scale.set_valign(Gtk.Align.CENTER)

            spin = Gtk.SpinButton(adjustment=adj, climb_rate=100, digits=0)
            spin.set_width_chars(6)
            spin.set_valign(Gtk.Align.CENTER)

            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            box.append(active_btn)
            box.append(scale)
            box.append(spin)
            row.add_suffix(box)
            group.add(row)
            self.dpi_adjustments.append(adj)

        page.add(group)

        btn_group = Adw.PreferencesGroup()
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_box.set_halign(Gtk.Align.END)

        reset_btn = Gtk.Button(label="Reset Defaults")
        reset_btn.connect("clicked", self._on_reset_dpi)
        btn_box.append(reset_btn)

        apply_btn = Gtk.Button(label="Apply DPI")
        apply_btn.add_css_class("suggested-action")
        apply_btn.connect("clicked", self._on_apply_dpi)
        btn_box.append(apply_btn)

        btn_group.add(btn_box)
        page.add(btn_group)

    def _build_led_page(self):
        page = Adw.PreferencesPage()
        self.view_stack.add_titled_with_icon(page, "led", "LED", "preferences-color-symbolic")

        group = Adw.PreferencesGroup(title="LED Lighting")

        mode_names = [m.capitalize() for m in LED_MODE_KEYS]
        self.led_mode_row = Adw.ComboRow(title="Effect Mode")
        self.led_mode_row.set_model(Gtk.StringList.new(mode_names))
        self.led_mode_row.connect("notify::selected", self._on_led_mode_changed)
        group.add(self.led_mode_row)

        self.led_color_row = Adw.ActionRow(title="Color")
        color_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        color_box.set_valign(Gtk.Align.CENTER)

        for name, (r, g, b) in QUICK_COLORS:
            btn = Gtk.Button()
            btn.set_tooltip_text(name)
            btn.add_css_class("swatch-btn")
            css_p = Gtk.CssProvider()
            css_p.load_from_data(f"button {{ background: rgb({r}, {g}, {b}); }}".encode())
            btn.get_style_context().add_provider(css_p, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            btn.connect("clicked", self._on_quick_color_clicked, (r, g, b))
            color_box.append(btn)

        self.color_dialog = Gtk.ColorDialog(with_alpha=False)
        self.color_btn = Gtk.ColorDialogButton(dialog=self.color_dialog)
        color_box.append(self.color_btn)
        self.led_color_row.add_suffix(color_box)
        group.add(self.led_color_row)

        self.led_brightness_row = Adw.ActionRow(title="Brightness (0 – 4)")
        self.brightness_adj = Gtk.Adjustment(value=3, lower=0, upper=4, step_increment=1, page_increment=1)
        bright_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.brightness_adj)
        bright_scale.set_digits(0)
        bright_scale.set_draw_value(True)
        bright_scale.set_size_request(220, -1)
        bright_scale.set_valign(Gtk.Align.CENTER)
        self.led_brightness_row.add_suffix(bright_scale)
        group.add(self.led_brightness_row)

        self.led_speed_row = Adw.ActionRow(title="Effect Speed (1 – 8)")
        self.speed_adj = Gtk.Adjustment(value=4, lower=1, upper=8, step_increment=1, page_increment=1)
        speed_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.speed_adj)
        speed_scale.set_digits(0)
        speed_scale.set_draw_value(True)
        speed_scale.set_size_request(220, -1)
        speed_scale.set_valign(Gtk.Align.CENTER)
        self.led_speed_row.add_suffix(speed_scale)
        group.add(self.led_speed_row)

        page.add(group)

        btn_group = Adw.PreferencesGroup()
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_box.set_halign(Gtk.Align.END)

        apply_led_btn = Gtk.Button(label="Apply LED")
        apply_led_btn.add_css_class("suggested-action")
        apply_led_btn.connect("clicked", self._on_apply_led)
        btn_box.append(apply_led_btn)

        btn_group.add(btn_box)
        page.add(btn_group)

    def _show_toast(self, message):
        self.toast_overlay.add_toast(Adw.Toast.new(message))

    def _load_profile_into_ui(self, profile_idx):
        self._loading_ui = True
        try:
            prof = self.config.get_profile(profile_idx)
            for adj, val in zip(self.dpi_adjustments, prof["dpi_stages"]):
                adj.set_value(val)
            active_stage = prof.get("active_dpi_stage", DEFAULT_ACTIVE_DPI_STAGE)
            if 0 <= active_stage < len(self.dpi_active_buttons):
                self.dpi_active_buttons[active_stage].set_active(True)

            led = prof["led"]
            mode_idx = LED_MODE_KEYS.index(led["mode"]) if led["mode"] in LED_MODE_KEYS else 2
            self.led_mode_row.set_selected(mode_idx)
            r, g, b = led["color"]
            rgba = Gdk.RGBA()
            rgba.red = r / 255.0
            rgba.green = g / 255.0
            rgba.blue = b / 255.0
            rgba.alpha = 1.0
            self.color_btn.set_rgba(rgba)
            self.brightness_adj.set_value(led["brightness"])
            self.speed_adj.set_value(led["speed"])

            poll_rate = self.config.data["poll_rate"]
            if poll_rate in self.poll_buttons:
                self.poll_buttons[poll_rate].set_active(True)
        finally:
            self._loading_ui = False
        self._update_led_sensitivity()

    def _update_led_sensitivity(self):
        idx = self.led_mode_row.get_selected()
        mode = LED_MODE_KEYS[idx] if 0 <= idx < len(LED_MODE_KEYS) else "steady"
        is_off = mode == "off"
        is_steady = mode == "steady"
        self.led_color_row.set_sensitive(not is_off)
        self.led_brightness_row.set_sensitive(not is_off)
        self.led_speed_row.set_sensitive(not is_off and not is_steady)

    def _on_profile_changed(self, dropdown, _pspec):
        if self._loading_ui:
            return
        idx = int(dropdown.get_selected())
        self.config.data["active_profile"] = idx
        self.config.save()
        self._load_profile_into_ui(idx)

    def _on_led_mode_changed(self, _row, _pspec):
        self._update_led_sensitivity()

    def _on_quick_color_clicked(self, _btn, rgb):
        rgba = Gdk.RGBA()
        rgba.red, rgba.green, rgba.blue, rgba.alpha = rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0, 1.0
        self.color_btn.set_rgba(rgba)

    def _on_reset_dpi(self, _btn):
        for adj, val in zip(self.dpi_adjustments, DEFAULT_DPI_STAGES):
            adj.set_value(val)
        self.dpi_active_buttons[DEFAULT_ACTIVE_DPI_STAGE].set_active(True)

    def _on_active_stage_toggled(self, btn, idx):
        if self._loading_ui or not btn.get_active():
            return
        profile = self.config.data["active_profile"]
        self.config.get_profile(profile)["active_dpi_stage"] = idx
        self.config.save()
        # Debounce: rapid clicks send only one sync with the last chosen stage.
        if getattr(self, "_active_sync_source", None):
            GLib.source_remove(self._active_sync_source)
        self._active_sync_source = GLib.timeout_add(250, self._flush_active_stage, profile, idx)

    def _flush_active_stage(self, profile, idx):
        self._active_sync_source = None
        self._send_async(self._build_current_sync_packets(profile), f"Active DPI set to stage {idx + 1}")
        return GLib.SOURCE_REMOVE

    def _build_current_sync_packets(self, profile):
        prof = self.config.get_profile(profile)
        led = prof["led"]
        return arka_ctl.build_full_sync_packets(
            dpi_values=prof["dpi_stages"],
            active_dpi_stage=prof.get("active_dpi_stage", DEFAULT_ACTIVE_DPI_STAGE),
            poll_rate_hz=self.config.data["poll_rate"],
            led_mode=led["mode"],
            led_rgb=tuple(led["color"]),
            led_brightness=led["brightness"],
            led_speed=led["speed"],
            active_profile=profile,
        )

    def _on_apply_dpi(self, _btn):
        profile = self.config.data["active_profile"]
        values = [arka_ctl.snap_dpi(adj.get_value()) for adj in self.dpi_adjustments]
        for adj, val in zip(self.dpi_adjustments, values):
            adj.set_value(val)
        self.config.get_profile(profile)["dpi_stages"] = values
        self.config.save()
        pkts = self._build_current_sync_packets(profile)
        self._send_async(pkts, f"Applied DPI stages for Profile {profile + 1}")

    def _on_apply_led(self, _btn):
        profile = self.config.data["active_profile"]
        mode = LED_MODE_KEYS[self.led_mode_row.get_selected()]
        rgba = self.color_btn.get_rgba()
        rgb = (
            max(0, min(255, round(rgba.red * 255))),
            max(0, min(255, round(rgba.green * 255))),
            max(0, min(255, round(rgba.blue * 255))),
        )
        brightness = int(round(self.brightness_adj.get_value()))
        speed = int(round(self.speed_adj.get_value()))
        self.config.get_profile(profile)["led"] = {
            "mode": mode,
            "color": list(rgb),
            "brightness": brightness,
            "speed": speed,
        }
        self.config.save()
        pkts = self._build_current_sync_packets(profile)
        self._send_async(pkts, f"Applied LED ({mode}) for Profile {profile + 1}")

    def _on_poll_rate_toggled(self, btn, rate):
        if self._loading_ui or not btn.get_active():
            return
        self.config.data["poll_rate"] = rate
        self.config.save()
        active_profile = self.config.data["active_profile"]
        pkts = self._build_current_sync_packets(active_profile)
        self._send_async(pkts, f"Polling rate set to {rate} Hz")

    def _send_async(self, packets, success_msg):
        if self.dry_run:
            for pkt in packets:
                print("DRY-RUN TX:", pkt.hex(" "))
            self._show_toast(f"[Dry-run] {success_msg}")
            return

        if not self.dev_path:
            self._show_toast("Mouse not connected")
            return

        dev_path = self.dev_path

        def worker():
            try:
                with self.hid_lock:
                    arka_ctl.send_packets(dev_path, packets)
            except PermissionError:
                GLib.idle_add(self._show_toast, "Permission denied. Install 70-rexus-arka-ii.rules.")
            except TimeoutError:
                GLib.idle_add(self._show_toast, "Mouse did not respond (sleeping?)")
            except OSError as exc:
                GLib.idle_add(self._show_toast, f"HID write error: {exc}")
            else:
                GLib.idle_add(self._show_toast, success_msg)

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_device_and_battery(self):
        if self.device_override:
            self.dev_path = self.device_override
            self.dev_info = {
                "path": self.device_override,
                "description": "Custom hidraw device",
                "driver": "-",
                "hid_name": "-",
            }
        else:
            self.dev_path, self.dev_info = arka_ctl.find_hidraw_device()

        if not self.dev_path:
            self.udev_banner.set_revealed(False)
            self.info_path_row.set_subtitle("Not found")
            self.info_desc_row.set_subtitle("-")
            self.info_driver_row.set_subtitle("-")
            self.info_rw_row.set_subtitle("-")
            self.battery_pill.set_text("--%")
            self.bat_row.set_subtitle("Device not detected")
            self.bat_progress.set_fraction(0.0)
            if self.hero_subtitle:
                self.hero_subtitle.set_text("Disconnected")
            return

        rw_ok = os.access(self.dev_path, os.R_OK | os.W_OK)
        self.udev_banner.set_revealed(not rw_ok)
        self.info_path_row.set_subtitle(self.dev_path)
        self.info_desc_row.set_subtitle(self.dev_info.get("description", "-"))
        self.info_driver_row.set_subtitle(self.dev_info.get("driver", "-"))
        self.info_rw_row.set_subtitle(
            "Yes" if rw_ok else "No (install 70-rexus-arka-ii.rules)"
        )
        if self.hero_subtitle:
            self.hero_subtitle.set_text(
                f"Connected • {self.dev_path}" if rw_ok else f"No R/W permission • {self.dev_path}"
            )

        if not rw_ok:
            self.battery_pill.set_text("No Perm")
            self.bat_row.set_subtitle("No R/W permission (update 70-rexus-arka-ii.rules)")
            self.bat_progress.set_fraction(0.0)
            return

        self._ensure_status_listener(self.dev_path)
        dev_path = self.dev_path

        def worker():
            try:
                with self.hid_lock:
                    info = arka_ctl.query_battery(dev_path)
            except PermissionError:
                GLib.idle_add(self._apply_battery_ui, None, "Permission denied")
            except OSError as exc:
                GLib.idle_add(self._apply_battery_ui, None, str(exc))
            else:
                GLib.idle_add(self._apply_battery_ui, info, None)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_battery_ui(self, info, error_msg):
        if error_msg:
            self.battery_pill.set_text("Err")
            self.bat_row.set_subtitle(f"Error: {error_msg}")
            self.bat_progress.set_fraction(0.0)
            return False

        if info is None or info.get("sleeping"):
            self.battery_pill.set_text("Sleep")
            self.bat_row.set_subtitle("Sleeping or no response")
            self.bat_progress.set_fraction(0.0)
            return False

        pct = info["percentage"]
        mv = info["voltage_mv"]
        chg = " • Charging" if info["charging"] else ""
        self.battery_pill.set_text(f"{pct}%{'⚡' if info['charging'] else ''}")
        self.bat_row.set_subtitle(f"{pct}% ({mv / 1000:.2f} V){chg}")
        self.bat_progress.set_fraction(max(0.0, min(1.0, pct / 100.0)))
        return False

    def _start_battery_timer(self):
        if self._poll_timer_id is None:
            self._poll_timer_id = GLib.timeout_add_seconds(10, self._on_battery_timer)

    def _stop_battery_timer(self):
        if self._poll_timer_id is not None:
            GLib.source_remove(self._poll_timer_id)
            self._poll_timer_id = None

    def _on_battery_timer(self):
        if self.auto_refresh_row.get_active():
            self._refresh_device_and_battery()
        return True

    def _on_auto_refresh_toggled(self, switch_row, _pspec):
        if switch_row.get_active():
            self._start_battery_timer()
        else:
            self._stop_battery_timer()

    def _ensure_status_listener(self, dev_path):
        if self._listener_thread and self._listener_thread.is_alive() and self._listener_dev == dev_path:
            return
        self._stop_status_listener()
        self._listener_stop = threading.Event()
        self._listener_dev = dev_path

        def runner():
            try:
                arka_ctl.listen_status_events(
                    dev_path,
                    lambda ev: GLib.idle_add(self._on_status_event, ev),
                    stop_event=self._listener_stop,
                )
            except OSError:
                pass

        self._listener_thread = threading.Thread(target=runner, daemon=True)
        self._listener_thread.start()

    def _stop_status_listener(self):
        self._listener_stop.set()
        self._listener_thread = None
        self._listener_dev = None

    def _on_status_event(self, ev):
        """Sync UI active stage/profile/mode from passive 0x49 mouse button event."""
        self._loading_ui = True
        try:
            prof_idx = ev["profile"]
            if 0 <= prof_idx <= 4 and prof_idx != self.config.data["active_profile"]:
                self.config.data["active_profile"] = prof_idx
                self.profile_dropdown.set_selected(prof_idx)
            active_prof = self.config.get_profile(self.config.data["active_profile"])
            stage = ev["dpi_stage"]
            if 0 <= stage < len(self.dpi_active_buttons):
                active_prof["active_dpi_stage"] = stage
                self.dpi_active_buttons[stage].set_active(True)
            if ev["poll_rate_hz"] in self.poll_buttons:
                self.config.data["poll_rate"] = ev["poll_rate_hz"]
                self.poll_buttons[ev["poll_rate_hz"]].set_active(True)
            if ev["led_mode"] in LED_MODE_KEYS:
                active_prof["led"]["mode"] = ev["led_mode"]
                self.led_mode_row.set_selected(LED_MODE_KEYS.index(ev["led_mode"]))
        finally:
            self._loading_ui = False
        self._update_led_sensitivity()
        self.config.save()
        return False

    def _on_install_udev_rule(self, _banner):
        rules_src = Path(__file__).resolve().parent / "70-rexus-arka-ii.rules"
        if not rules_src.is_file():
            self._show_toast("70-rexus-arka-ii.rules not found next to arka_gui.py")
            return
        if not shutil.which("pkexec"):
            self._show_toast("pkexec not found; install 70-rexus-arka-ii.rules manually with sudo")
            return

        self.udev_banner.set_sensitive(False)

        def worker():
            cmd = [
                "pkexec",
                "sh",
                "-c",
                (
                    'install -m 0644 "$1" /etc/udev/rules.d/70-rexus-arka-ii.rules && '
                    "udevadm control --reload-rules && "
                    "udevadm trigger --subsystem-match=hidraw && "
                    "udevadm settle --timeout=3"
                ),
                "sh",
                str(rules_src),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            except OSError as exc:
                GLib.idle_add(self._on_udev_install_done, False, f"Failed to run pkexec: {exc}")
                return

            if proc.returncode == 0:
                GLib.idle_add(self._on_udev_install_done, True, "udev rule installed")
            elif proc.returncode in (126, 127):
                GLib.idle_add(
                    self._on_udev_install_done,
                    False,
                    "Authentication cancelled (ensure a Polkit agent is running)",
                )
            else:
                err = (proc.stderr or proc.stdout).strip().splitlines()
                detail = err[-1] if err else f"exit code {proc.returncode}"
                GLib.idle_add(self._on_udev_install_done, False, f"Install failed: {detail}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_udev_install_done(self, ok, msg):
        self.udev_banner.set_sensitive(True)
        self._show_toast(msg)
        if ok:
            self._refresh_device_and_battery()
        return False

    def _on_close_request(self, _win):
        self._stop_battery_timer()
        self._stop_status_listener()
        return False


class ArkaApplication(Adw.Application):
    """GTK4/libadwaita application wrapper."""

    def __init__(self, device_override=None, dry_run=False):
        super().__init__(
            application_id="id.rexus.arka_ii.Control",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self.device_override = device_override
        self.dry_run = dry_run

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = ArkaWindow(self, device_override=self.device_override, dry_run=self.dry_run)
        win.present()


def main():
    parser = argparse.ArgumentParser(description="Rexus Arka II (RX-107) Linux GUI")
    parser.add_argument("--device", help="Explicit hidraw device path (e.g. /dev/hidraw0)")
    parser.add_argument("--dry-run", action="store_true", help="Log packets instead of writing to hidraw")
    args = parser.parse_args()

    app = ArkaApplication(device_override=args.device, dry_run=args.dry_run)
    return app.run(None)


if __name__ == "__main__":
    raise SystemExit(main())
