"""
Creality Cloud panel for KlipperScreen.

Lets you browse your Creality Cloud gcode library and the public model
library, then send a selected gcode directly to the connected printer.

Views (managed as a Gtk.Stack):
  home         → landing page, two big buttons
  my_files     → paginated list of your cloud gcodes   (print-capable)
  categories   → model library category grid           (browse only)
  models       → model thumbnail grid for a category
  model_detail → files inside a selected model group
"""

import json
import logging
import os
import queue
import shutil
import subprocess
import tempfile
import threading

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GdkPixbuf, GLib, Gtk, Pango

import requests

from ks_includes.screen_panel import ScreenPanel
from ks_includes.creality_cloud_api import CrealityCloudAPI

logger = logging.getLogger("creality_cloud")

THUMB_SIZE_LIST  = 72   # px – gcode list row thumbnail
THUMB_SIZE_GRID  = 96   # px – model grid card thumbnail (2 per row, ~4 visible)
PAGE_SIZE        = 20

SLICER_PROFILE_DIR = os.path.expanduser(
    "~/creality-klipper-plugin/slicer-profiles"
)

# Printer profiles are auto-discovered at runtime from SLICER_PROFILE_DIR

SLICEABLE_EXTS = {".stl", ".3mf", ".obj"}

THUMB_WORKERS = 4   # max concurrent thumbnail downloads

# ── Material profiles ──────────────────────────────────────────────────────
_PLUGIN_DIR    = os.path.expanduser("~/creality-klipper-plugin")
MATERIALS_FILE = os.path.join(_PLUGIN_DIR, "material_profiles.json")

DEFAULT_MATERIALS = {
    "PLA":  {"nozzle": 200, "first_nozzle": 205, "bed":  60, "first_bed":  60, "fan": 100, "fan_skip": 3},
    "ABS":  {"nozzle": 240, "first_nozzle": 245, "bed": 100, "first_bed": 105, "fan":  20, "fan_skip": 5},
    "PETG": {"nozzle": 235, "first_nozzle": 240, "bed":  85, "first_bed":  90, "fan":  50, "fan_skip": 3},
    "ASA":  {"nozzle": 245, "first_nozzle": 250, "bed": 100, "first_bed": 105, "fan":  15, "fan_skip": 5},
    "TPU":  {"nozzle": 230, "first_nozzle": 235, "bed":  45, "first_bed":  45, "fan":  30, "fan_skip": 2},
}

# (key, display label, unit, min, max, step)
MATERIAL_PARAMS = [
    ("nozzle",      "Nozzle temp",       "°C", 150, 300, 5),
    ("first_nozzle","1st layer nozzle",  "°C", 150, 300, 5),
    ("bed",         "Bed temp",          "°C",   0, 130, 5),
    ("first_bed",   "1st layer bed",     "°C",   0, 130, 5),
    ("fan",         "Fan speed",          "%",   0, 100, 5),
    ("fan_skip",    "Fan off layers",      "",   0,  10, 1),
]


class Panel(ScreenPanel):

    def __init__(self, screen, title):
        title = title or "Creality Cloud"
        super().__init__(screen, title)

        self._api = CrealityCloudAPI()

        # Thumbnail download queue — each worker keeps its own session
        # so CDN TCP/TLS connections are reused between downloads
        self._thumb_queue = queue.Queue()
        for _ in range(THUMB_WORKERS):
            session = requests.Session()
            t = threading.Thread(target=self._thumb_worker,
                                 args=(session,), daemon=True)
            t.start()

        # View state
        self._view_history   = []
        self._current_view   = "home"

        # Dialog reference (kept so printer-button callback can close it)
        self._print_dialog   = None

        # My-files pagination
        self._files_page     = 1
        self._files_total    = 0
        self._files_list     = []   # accumulated rows

        # Model-library state
        self._cat_cursor     = ""   # cursor for current category
        self._cat_id         = None
        self._cat_has_more   = False
        self._models_list    = []   # accumulated model cards
        self._current_model  = None # {"id","groupName",...}

        # Slice settings state
        self._slice_file_info    = None
        self._slice_layer_height = 0.2
        self._slice_infill       = 20
        self._slice_supports     = False
        self._slice_material     = "PLA"
        self._slice_printer_name = None
        self._slice_printer_cfg  = None
        self._slice_lh_btns      = {}
        self._slice_inf_btns     = {}
        self._slice_mat_btns     = {}
        self._slice_printer_btns = {}

        # Material profiles
        self._materials    = self._load_materials()
        self._mat_current  = "PLA"
        self._mat_btns     = {}
        self._mat_labels   = {}

        # Build all views and put them in a stack
        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.NONE)

        self._stack.add_named(self._build_home_view(),         "home")
        self._stack.add_named(self._build_files_view(),        "my_files")
        self._stack.add_named(self._build_categories_view(),   "categories")
        self._stack.add_named(self._build_models_view(),       "models")
        self._stack.add_named(self._build_model_detail_view(), "model_detail")
        self._stack.add_named(self._build_materials_view(),    "materials")
        self._slice_settings_built = False
        self._stack.add_named(self._build_slice_progress_view(), "slice_progress")

        self._stack.set_visible_child_name("home")
        self.content.add(self._stack)

    # ═════════════════════════════════════════════════════════════════════════
    # View builders
    # ═════════════════════════════════════════════════════════════════════════

    def _build_home_view(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                      spacing=10, margin=20, hexpand=True, vexpand=True)

        # Auth status label
        self._home_status = Gtk.Label(halign=Gtk.Align.CENTER, wrap=True)
        self._home_status.set_markup(
            "<span foreground='gray'>Checking Creality Cloud…</span>"
        )
        box.pack_start(self._home_status, False, False, 0)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                          spacing=10, hexpand=True, vexpand=True,
                          halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)

        btn_files = self._gtk.Button("cc_gcodes", "My Cloud\nGcodes", "color1",
                                     scale=3, position=Gtk.PositionType.TOP, lines=2)
        btn_files.connect("clicked", self._on_my_files_clicked)

        btn_browse = self._gtk.Button("cc_library", "Browse\nLibrary", "color2",
                                      scale=3, position=Gtk.PositionType.TOP, lines=2)
        btn_browse.connect("clicked", self._on_browse_clicked)

        btn_box.pack_start(btn_files,  True, True, 0)
        btn_box.pack_start(btn_browse, True, True, 0)
        box.pack_start(btn_box, True, True, 0)

        # Small Materials settings button at the bottom
        btn_mat = self._gtk.Button("settings", "Material Profiles", "color3",
                                   scale=self.bts * 0.8,
                                   position=Gtk.PositionType.LEFT, lines=1)
        btn_mat.connect("clicked", lambda w: self._show_view("materials"))
        box.pack_start(btn_mat, False, False, 0)

        return box

    # ── Material profiles view ─────────────────────────────────────────────

    def _build_materials_view(self):
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        tb = Gtk.Box(spacing=4, margin_start=4, margin_end=4,
                     margin_top=3, margin_bottom=3)
        btn_back = Gtk.Button(label="\u25c0  Back", can_focus=False,
                              hexpand=False, vexpand=False)
        btn_back.get_style_context().add_class("color3")
        btn_back.connect("clicked", lambda w: self._show_view("home"))
        btn_back.connect("clicked", self._screen.screensaver.reset_timeout)
        lbl = Gtk.Label(label="Material Profiles", xalign=0,
                        hexpand=True, margin_start=8)
        tb.pack_start(btn_back, False, False, 0)
        tb.pack_start(lbl, True, True, 0)
        header.pack_start(tb, False, False, 0)
        header.pack_start(Gtk.Separator(), False, False, 0)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                         hexpand=True, vexpand=True)

        # Material selector row
        mat_row = Gtk.Box(spacing=4, margin=6, hexpand=True)
        for mat in DEFAULT_MATERIALS:
            b = self._gtk.Button(None, mat, "color2", scale=self.bts, lines=1)
            b.connect("clicked", self._on_mat_selected, mat)
            mat_row.pack_start(b, True, True, 0)
            self._mat_btns[mat] = b
        bottom.pack_start(mat_row, False, False, 0)
        bottom.pack_start(Gtk.Separator(), False, False, 0)

        # Parameter grid
        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        grid = Gtk.Grid(column_spacing=8, row_spacing=10,
                        margin=10, hexpand=True)
        scroll.add(grid)
        for i, (key, label, unit, vmin, vmax, step) in enumerate(MATERIAL_PARAMS):
            grid.attach(Gtk.Label(label=f"{label}:", xalign=0, hexpand=True),
                        0, i, 1, 1)
            minus = Gtk.Button(label="−", can_focus=False, vexpand=False)
            minus.set_size_request(40, -1)
            minus.connect("clicked", self._on_mat_param, key, -step, vmin, vmax)
            val_lbl = Gtk.Label(label="—", width_chars=7, xalign=0.5)
            plus = Gtk.Button(label="+", can_focus=False, vexpand=False)
            plus.set_size_request(40, -1)
            plus.connect("clicked", self._on_mat_param, key, step, vmin, vmax)
            ctrl = Gtk.Box(spacing=4, halign=Gtk.Align.END)
            ctrl.pack_start(minus,   False, False, 0)
            ctrl.pack_start(val_lbl, False, False, 0)
            ctrl.pack_start(plus,    False, False, 0)
            grid.attach(ctrl, 1, i, 1, 1)
            self._mat_labels[key] = (val_lbl, unit)
        bottom.pack_start(scroll, True, True, 0)

        bottom.pack_start(Gtk.Separator(), False, False, 0)
        save_btn = self._gtk.Button(None, "Save Profile", "color1",
                                    scale=self.bts, lines=1)
        save_btn.set_margin_start(10)
        save_btn.set_margin_end(10)
        save_btn.set_margin_top(4)
        save_btn.set_margin_bottom(6)
        save_btn.connect("clicked", self._on_mat_save)
        bottom.pack_start(save_btn, False, False, 0)

        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL,
                          hexpand=True, vexpand=True)
        paned.pack1(header, False, False)
        paned.pack2(bottom,  True,  True)
        paned.set_position(max(40, int(self._gtk.content_height * 0.15)))

        self._refresh_mat_display()
        return paned

    def _load_materials(self):
        if os.path.exists(MATERIALS_FILE):
            try:
                with open(MATERIALS_FILE) as f:
                    data = json.load(f)
                # Merge with defaults so new keys survive upgrades
                for mat, defaults in DEFAULT_MATERIALS.items():
                    if mat not in data:
                        data[mat] = dict(defaults)
                    else:
                        for k, v in defaults.items():
                            data[mat].setdefault(k, v)
                return data
            except Exception as e:
                logger.warning(f"Could not load material profiles: {e}")
        return {m: dict(v) for m, v in DEFAULT_MATERIALS.items()}

    def _save_materials(self):
        os.makedirs(_PLUGIN_DIR, exist_ok=True)
        with open(MATERIALS_FILE, "w") as f:
            json.dump(self._materials, f, indent=2)

    def _on_mat_selected(self, widget, mat):
        self._mat_current = mat
        self._refresh_mat_display()

    def _refresh_mat_display(self):
        profile = self._materials[self._mat_current]
        for key, (lbl, unit) in self._mat_labels.items():
            lbl.set_text(f"{profile.get(key, 0)}{unit}")
        for mat, btn in self._mat_btns.items():
            ctx = btn.get_style_context()
            ctx.remove_class("color1")
            ctx.remove_class("color2")
            ctx.add_class("color1" if mat == self._mat_current else "color2")

    def _on_mat_param(self, widget, key, delta, vmin, vmax):
        p = self._materials[self._mat_current]
        p[key] = max(vmin, min(vmax, p.get(key, 0) + delta))
        lbl, unit = self._mat_labels[key]
        lbl.set_text(f"{p[key]}{unit}")

    def _on_mat_save(self, widget):
        self._save_materials()
        self._screen.show_popup_message("Material profile saved!")

    def _build_filament_ini(self, material, tmp_dir):
        """Generate a PrusaSlicer filament .ini from the stored material profile."""
        p = self._materials.get(material, DEFAULT_MATERIALS["PLA"])
        fan = p.get("fan", 100)
        lines = [
            f"filament_type = {material}",
            "filament_colour = #FF8000",
            "filament_diameter = 1.75",
            "filament_density = 1.24",
            "filament_cost = 20",
            f"temperature = {p.get('nozzle', 200)}",
            f"first_layer_temperature = {p.get('first_nozzle', 205)}",
            f"bed_temperature = {p.get('bed', 60)}",
            f"first_layer_bed_temperature = {p.get('first_bed', 60)}",
            f"fan_always_on = {1 if fan > 0 else 0}",
            "cooling = 1",
            f"min_fan_speed = {fan}",
            f"max_fan_speed = {fan}",
            "bridge_fan_speed = 100",
            f"disable_fan_first_layers = {p.get('fan_skip', 3)}",
            "fan_below_layer_time = 60",
            "slowdown_below_layer_time = 10",
            "min_print_speed = 10",
            'start_filament_gcode = "; Filament gcode\\n"',
            'end_filament_gcode = "; Filament end gcode\\n"',
            'filament_notes = ""',
            f"filament_settings_id = {material}",
            "filament_vendor = Generic",
        ]
        path = os.path.join(tmp_dir, f"filament_{material.lower()}.ini")
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        return path

    # ── My Cloud Files ────────────────────────────────────────────────────────

    def _build_files_view(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        hexpand=True, vexpand=True)

        # Toolbar
        tb = Gtk.Box(spacing=5, margin=5)
        btn_back = self._gtk.Button("back", "Back", "color3",
                                    scale=self.bts, position=Gtk.PositionType.LEFT, lines=1)
        btn_back.connect("clicked", lambda w: self._go_back())
        btn_refresh = self._gtk.Button("refresh", style="color4", scale=self.bts)
        btn_refresh.connect("clicked", self._refresh_files)
        tb.pack_start(btn_back,    False, False, 0)
        tb.pack_start(Gtk.Label(label="My Cloud Gcodes", xalign=0,
                                hexpand=True, margin_start=5), True, True, 0)
        tb.pack_start(btn_refresh, False, False, 0)
        outer.pack_start(tb, False, False, 0)

        outer.pack_start(Gtk.Separator(), False, False, 0)

        # Scrollable file list
        self._files_listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._files_listbox.set_header_func(self._listbox_header)

        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._files_listbox)
        outer.pack_start(scroll, True, True, 0)

        # "Load more" / status row at bottom
        self._files_footer = Gtk.Box(halign=Gtk.Align.CENTER, margin=5)
        self._files_load_more = self._gtk.Button(None, "Load More", "color2",
                                                  scale=self.bts, lines=1)
        self._files_load_more.connect("clicked", self._load_more_files)
        self._files_load_more.set_no_show_all(True)
        self._files_footer.add(self._files_load_more)

        self._files_spinner = Gtk.Spinner(width_request=40, height_request=40,
                                          no_show_all=True)
        self._files_footer.add(self._files_spinner)
        outer.pack_start(self._files_footer, False, False, 0)

        return outer

    # ── Category grid ─────────────────────────────────────────────────────────

    def _build_categories_view(self):
        # ── Header ──────────────────────────────────────────────────────────
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)

        tb = Gtk.Box(spacing=4, margin_start=4, margin_end=4,
                     margin_top=3, margin_bottom=3)
        btn_back = Gtk.Button(label="\u25c0  Back", can_focus=False,
                              hexpand=False, vexpand=False)
        btn_back.get_style_context().add_class("color3")
        btn_back.connect("clicked", lambda w: self._go_back())
        btn_back.connect("clicked", self._screen.screensaver.reset_timeout)
        lbl = Gtk.Label(label="Browse Model Library", xalign=0,
                        hexpand=True, margin_start=8)
        tb.pack_start(btn_back, False, False, 0)
        tb.pack_start(lbl, True, True, 0)
        header.pack_start(tb, False, False, 0)
        header.pack_start(Gtk.Separator(), False, False, 0)

        # ── Category grid ────────────────────────────────────────────────────
        self._cat_flowbox = Gtk.FlowBox(
            max_children_per_line=3,
            min_children_per_line=2,
            selection_mode=Gtk.SelectionMode.NONE,
            row_spacing=4, column_spacing=4,
            margin=5, homogeneous=True,
            hexpand=True, vexpand=True,
        )

        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._cat_flowbox)

        self._cat_spinner = Gtk.Spinner(width_request=40, height_request=40,
                                        halign=Gtk.Align.CENTER,
                                        valign=Gtk.Align.CENTER,
                                        no_show_all=True)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                         hexpand=True, vexpand=True)
        bottom.pack_start(scroll, True, True, 0)
        bottom.pack_start(self._cat_spinner, False, False, 5)

        # Paned gives a guaranteed split — header ~20%, categories ~80%
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL,
                          hexpand=True, vexpand=True)
        paned.pack1(header, False, False)
        paned.pack2(bottom,  True,  True)
        paned.set_position(max(40, int(self._gtk.content_height * 0.20)))

        return paned

    # ── Model grid ────────────────────────────────────────────────────────────

    def _build_models_view(self):
        # ── Header (plain Gtk.Button avoids vexpand=True from _gtk.Button) ──
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)

        tb = Gtk.Box(spacing=4, margin_start=4, margin_end=4,
                     margin_top=3, margin_bottom=3)

        btn_back = Gtk.Button(label="\u25c0  Back", can_focus=False,
                              hexpand=False, vexpand=False)
        btn_back.get_style_context().add_class("color3")
        btn_back.connect("clicked", lambda w: self._go_back())
        btn_back.connect("clicked", self._screen.screensaver.reset_timeout)

        self._models_title_lbl = Gtk.Label(label="Models", xalign=0,
                                           hexpand=True, margin_start=8)
        tb.pack_start(btn_back, False, False, 0)
        tb.pack_start(self._models_title_lbl, True, True, 0)
        header.pack_start(tb, False, False, 0)
        header.pack_start(Gtk.Separator(), False, False, 0)

        # ── Scrollable model grid ───────────────────────────────────────────
        self._models_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                    spacing=2, hexpand=True)

        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._models_vbox)

        # Paned gives a guaranteed split — header ~20% of content, grid ~80%
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL,
                          hexpand=True, vexpand=True)
        paned.pack1(header, False, False)
        paned.pack2(scroll,  True,  True)
        paned.set_position(max(40, int(self._gtk.content_height * 0.15)))

        return paned

    # ── Slice settings ────────────────────────────────────────────────────────

    def _build_slice_settings_view(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        hexpand=True, vexpand=True)

        # Toolbar
        tb = Gtk.Box(spacing=5, margin=5)
        btn_back = self._gtk.Button("back", "Back", "color3",
                                    scale=self.bts,
                                    position=Gtk.PositionType.LEFT, lines=1)
        btn_back.connect("clicked", lambda w: self._go_back())
        self._slice_title_lbl = Gtk.Label(label="Slice & Print", xalign=0,
                                           hexpand=True, margin_start=5,
                                           ellipsize=Pango.EllipsizeMode.END)
        tb.pack_start(btn_back, False, False, 0)
        tb.pack_start(self._slice_title_lbl, True, True, 0)
        outer.pack_start(tb, False, False, 0)
        outer.pack_start(Gtk.Separator(), False, False, 0)

        # Settings grid in a scrollable area
        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        grid = Gtk.Grid(column_spacing=6, row_spacing=8,
                        margin=10, hexpand=True)
        scroll.add(grid)
        outer.pack_start(scroll, True, True, 0)

        # ── Layer Height ──
        grid.attach(Gtk.Label(label="Layer height:", xalign=0), 0, 0, 1, 1)
        lh_box = Gtk.Box(spacing=4)
        for lh in (0.1, 0.2, 0.3):
            lbl = f"{lh:.1f} mm"
            b = self._gtk.Button(None, lbl, "color2" if lh != 0.2 else "color1",
                                 scale=self.bts, lines=1)
            b.connect("clicked", self._on_slice_lh, lh)
            lh_box.pack_start(b, True, True, 0)
            self._slice_lh_btns[lh] = b
        grid.attach(lh_box, 1, 0, 1, 1)

        # ── Infill ──
        grid.attach(Gtk.Label(label="Infill:", xalign=0), 0, 1, 1, 1)
        inf_box = Gtk.Box(spacing=4)
        for pct in (10, 20, 40):
            lbl = f"{pct}%"
            b = self._gtk.Button(None, lbl, "color1" if pct == 20 else "color2",
                                 scale=self.bts, lines=1)
            b.connect("clicked", self._on_slice_infill, pct)
            inf_box.pack_start(b, True, True, 0)
            self._slice_inf_btns[pct] = b
        grid.attach(inf_box, 1, 1, 1, 1)

        # ── Supports ──
        grid.attach(Gtk.Label(label="Supports:", xalign=0), 0, 2, 1, 1)
        sup_box = Gtk.Box(spacing=4)
        self._slice_sup_off_btn = self._gtk.Button(None, "Off", "color1",
                                                    scale=self.bts, lines=1)
        self._slice_sup_on_btn  = self._gtk.Button(None, "On",  "color2",
                                                    scale=self.bts, lines=1)
        self._slice_sup_off_btn.connect("clicked", self._on_slice_supports, False)
        self._slice_sup_on_btn.connect("clicked",  self._on_slice_supports, True)
        sup_box.pack_start(self._slice_sup_off_btn, True, True, 0)
        sup_box.pack_start(self._slice_sup_on_btn,  True, True, 0)
        grid.attach(sup_box, 1, 2, 1, 1)

        # ── Material ──
        grid.attach(Gtk.Label(label="Material:", xalign=0), 0, 3, 1, 1)
        mat_box = Gtk.Box(spacing=4)
        for mat in DEFAULT_MATERIALS:
            b = self._gtk.Button(None, mat,
                                 "color1" if mat == self._slice_material else "color2",
                                 scale=self.bts, lines=1)
            b.connect("clicked", self._on_slice_material, mat)
            mat_box.pack_start(b, True, True, 0)
            self._slice_mat_btns[mat] = b
        grid.attach(mat_box, 1, 3, 1, 1)

        # ── Printer ──
        grid.attach(Gtk.Label(label="Printer:", xalign=0), 0, 4, 1, 1)
        self._slice_printer_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=4)
        grid.attach(self._slice_printer_box, 1, 4, 1, 1)

        outer.pack_start(Gtk.Separator(), False, False, 0)

        # ── Start button ──
        self._slice_start_btn = self._gtk.Button(
            "resume", "Slice & Print", "color1",
            scale=self.bts, position=Gtk.PositionType.LEFT, lines=1)
        self._slice_start_btn.connect("clicked", self._on_start_slice)
        self._slice_start_btn.set_sensitive(False)   # enabled after printer selected

        # Status label shown during slicing
        self._slice_status_lbl = Gtk.Label(label="", halign=Gtk.Align.CENTER,
                                           wrap=True, no_show_all=True)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                         spacing=4, margin=8)
        bottom.pack_start(self._slice_status_lbl, False, False, 0)
        bottom.pack_start(self._slice_start_btn,  False, False, 0)
        outer.pack_start(bottom, False, False, 0)

        return outer

    # ── Slice progress ────────────────────────────────────────────────────────

    def _build_slice_progress_view(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        hexpand=True, vexpand=True,
                        halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                        spacing=16, margin=20)

        self._progress_spinner = Gtk.Spinner(width_request=64, height_request=64,
                                             halign=Gtk.Align.CENTER)

        self._progress_step_lbl = Gtk.Label(halign=Gtk.Align.CENTER)
        self._progress_step_lbl.set_markup("<b>Preparing…</b>")

        self._progress_detail_lbl = Gtk.Label(halign=Gtk.Align.CENTER,
                                               wrap=True, justify=Gtk.Justification.CENTER)
        self._progress_detail_lbl.set_markup(
            "<span foreground='gray'>Please wait</span>"
        )

        outer.pack_start(self._progress_spinner,    False, False, 0)
        outer.pack_start(self._progress_step_lbl,   False, False, 0)
        outer.pack_start(self._progress_detail_lbl, False, False, 0)
        return outer

    def _set_progress(self, step, detail=""):
        """Update the progress view labels. Call from any thread via GLib.idle_add."""
        self._progress_step_lbl.set_markup(f"<b>{GLib.markup_escape_text(step)}</b>")
        self._progress_detail_lbl.set_markup(
            f"<span foreground='gray'>{GLib.markup_escape_text(detail)}</span>"
        )

    # ── Model detail ──────────────────────────────────────────────────────────

    def _build_model_detail_view(self):
        # ── Header ──────────────────────────────────────────────────────────
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)

        tb = Gtk.Box(spacing=4, margin_start=4, margin_end=4,
                     margin_top=3, margin_bottom=3)
        btn_back = Gtk.Button(label="\u25c0  Back", can_focus=False,
                              hexpand=False, vexpand=False)
        btn_back.get_style_context().add_class("color3")
        btn_back.connect("clicked", lambda w: self._go_back())
        btn_back.connect("clicked", self._screen.screensaver.reset_timeout)
        self._detail_title_lbl = Gtk.Label(label="Model Files", xalign=0,
                                           hexpand=True, margin_start=8,
                                           ellipsize=Pango.EllipsizeMode.END)
        tb.pack_start(btn_back, False, False, 0)
        tb.pack_start(self._detail_title_lbl, True, True, 0)
        header.pack_start(tb, False, False, 0)
        header.pack_start(Gtk.Separator(), False, False, 0)

        # ── File list ────────────────────────────────────────────────────────
        # Loading overlay — visible while fetching, hidden when files arrive
        self._detail_loading_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
            hexpand=True, vexpand=True, no_show_all=True,
        )
        self._detail_spinner = Gtk.Spinner(width_request=48, height_request=48,
                                           halign=Gtk.Align.CENTER)
        self._detail_loading_lbl = Gtk.Label(label="Loading model files…",
                                              halign=Gtk.Align.CENTER)
        self._detail_loading_box.pack_start(self._detail_spinner, False, False, 0)
        self._detail_loading_box.pack_start(self._detail_loading_lbl, False, False, 0)

        self._detail_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                    spacing=2, hexpand=True)

        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._detail_vbox)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                         hexpand=True, vexpand=True)
        bottom.pack_start(self._detail_loading_box, True, True, 0)
        bottom.pack_start(scroll, True, True, 0)

        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL,
                          hexpand=True, vexpand=True)
        paned.pack1(header, False, False)
        paned.pack2(bottom,  True,  True)
        paned.set_position(max(40, int(self._gtk.content_height * 0.15)))

        return paned

    # ═════════════════════════════════════════════════════════════════════════
    # Navigation
    # ═════════════════════════════════════════════════════════════════════════

    def _show_view(self, name):
        self._view_history.append(self._current_view)
        self._current_view = name
        self._stack.set_visible_child_name(name)

    def _go_back(self):
        if self._view_history:
            prev = self._view_history.pop()
            self._current_view = prev
            self._stack.set_visible_child_name(prev)

    def back(self):
        """Called by KlipperScreen when the hardware/software Back is pressed."""
        if len(self._view_history) > 0:
            self._go_back()
            return True
        return False

    def activate(self):
        """Called every time this panel becomes the active panel."""
        self._update_home_status()

    # ═════════════════════════════════════════════════════════════════════════
    # Home view logic
    # ═════════════════════════════════════════════════════════════════════════

    def _update_home_status(self):
        if self._api.is_authenticated():
            self._home_status.set_markup(
                "<span foreground='#44cc44'>Connected to Creality Cloud</span>"
            )
        else:
            self._home_status.set_markup(
                "<span foreground='#cccc44'>Not logged in — will authenticate on first use</span>"
            )

    def _on_my_files_clicked(self, widget):
        self._show_view("my_files")
        self._refresh_files()

    def _on_browse_clicked(self, widget):
        self._show_view("categories")
        self._load_categories()

    # ═════════════════════════════════════════════════════════════════════════
    # My Cloud Files
    # ═════════════════════════════════════════════════════════════════════════

    def _refresh_files(self, widget=None):
        self._files_page  = 1
        self._files_total = 0
        self._files_list  = []
        for row in self._files_listbox.get_children():
            self._files_listbox.remove(row)
        self._files_load_more.hide()
        self._files_spinner.show()
        self._files_spinner.start()
        threading.Thread(target=self._fetch_files, daemon=True).start()

    def _fetch_files(self):
        try:
            result = self._api.list_my_gcodes(page=self._files_page,
                                               page_size=PAGE_SIZE)
            GLib.idle_add(self._on_files_loaded, result, None)
        except Exception as e:
            GLib.idle_add(self._on_files_loaded, None, str(e))

    def _on_files_loaded(self, result, error):
        self._files_spinner.stop()
        self._files_spinner.hide()
        if error:
            self._screen.show_popup_message(f"Creality Cloud: {error}")
            self._update_home_status()
            return
        items = result.get("list", [])
        self._files_total = result.get("count", 0)
        self._files_list.extend(items)
        for item in items:
            self._files_listbox.add(self._make_file_row(item))
        self._files_listbox.show_all()

        loaded = len(self._files_list)
        if loaded < self._files_total:
            self._files_load_more.show()
        else:
            self._files_load_more.hide()
        self._update_home_status()

    def _load_more_files(self, widget=None):
        self._files_page += 1
        self._files_load_more.hide()
        self._files_spinner.show()
        self._files_spinner.start()
        threading.Thread(target=self._fetch_files, daemon=True).start()

    def _make_file_row(self, item):
        """Build one ListBoxRow for a cloud gcode file."""
        row = Gtk.ListBoxRow()
        box = Gtk.Box(spacing=8, margin=6)

        # Thumbnail
        thumb_img = Gtk.Image()
        thumb_img.set_size_request(THUMB_SIZE_LIST, THUMB_SIZE_LIST)
        thumb_url = item.get("thumbnail", "")
        if thumb_url:
            self._load_thumb_async(thumb_url, thumb_img, THUMB_SIZE_LIST)
        box.pack_start(thumb_img, False, False, 0)

        # Name + size
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       valign=Gtk.Align.CENTER, hexpand=True)
        name_lbl = Gtk.Label(xalign=0, wrap=False,
                             ellipsize=Pango.EllipsizeMode.MIDDLE)
        name_lbl.set_markup(f"<b>{GLib.markup_escape_text(item.get('name',''))}</b>")
        size_lbl = Gtk.Label(xalign=0)
        size_lbl.set_markup(
            f"<small>{self.format_size(item.get('size', 0))}</small>"
        )
        info.pack_start(name_lbl, False, False, 0)
        info.pack_start(size_lbl, False, False, 0)
        box.pack_start(info, True, True, 0)

        # Print button
        btn_print = self._gtk.Button("printer", "Print", "color1",
                                     scale=self.bts, position=Gtk.PositionType.LEFT, lines=1)
        btn_print.get_style_context().add_class("buttons_slim")
        btn_print.connect("clicked", self._on_print_gcode,
                          item.get("name", "cloud_file.gcode"),
                          item.get("downloadLink", ""))
        box.pack_start(btn_print, False, False, 0)

        row.add(box)
        return row

    # ═════════════════════════════════════════════════════════════════════════
    # Category / model library
    # ═════════════════════════════════════════════════════════════════════════

    def _load_categories(self):
        for child in self._cat_flowbox.get_children():
            self._cat_flowbox.remove(child)
        self._cat_spinner.show()
        self._cat_spinner.start()
        threading.Thread(target=self._fetch_categories, daemon=True).start()

    def _fetch_categories(self):
        try:
            cats = self._api.get_categories()
            GLib.idle_add(self._on_categories_loaded, cats, None)
        except Exception as e:
            GLib.idle_add(self._on_categories_loaded, None, str(e))

    def _on_categories_loaded(self, cats, error):
        self._cat_spinner.stop()
        self._cat_spinner.hide()
        if error:
            self._screen.show_popup_message(f"Creality Cloud: {error}")
            return
        for cat in cats:
            btn = self._gtk.Button("settings", cat.get("name", "?"),
                                   "color2", scale=self.bts * 0.8,
                                   position=Gtk.PositionType.TOP, lines=2)
            btn.connect("clicked", self._on_category_clicked, cat)
            self._cat_flowbox.add(btn)
        self._cat_flowbox.show_all()

    def _on_category_clicked(self, widget, cat):
        self._cat_id       = cat["id"]
        self._cat_cursor   = ""
        self._cat_has_more = False
        self._models_list  = []
        self._models_load_more_row = None
        self._models_spinner_row   = None
        self._models_title_lbl.set_text(f"Models  ›  {cat.get('name', '')}")
        for row in self._models_vbox.get_children():
            self._models_vbox.remove(row)
        self._show_view("models")
        self._fetch_models()

    def _fetch_models(self):
        # Show a spinner row immediately so the user sees activity
        spinner_row = self._make_models_spinner_row()
        self._models_vbox.pack_start(spinner_row, False, False, 0)
        self._models_vbox.show_all()
        cat_id = self._cat_id
        cursor = self._cat_cursor
        threading.Thread(
            target=lambda: self._do_fetch_models(cat_id, cursor),
            daemon=True,
        ).start()

    def _do_fetch_models(self, cat_id, cursor):
        try:
            result = self._api.list_category(cat_id, cursor=cursor, limit=PAGE_SIZE)
            GLib.idle_add(self._on_models_loaded, result, None)
        except Exception as e:
            GLib.idle_add(self._on_models_loaded, None, str(e))

    def _on_models_loaded(self, result, error):
        # Remove the spinner row if present
        self._remove_models_sentinel()

        if error:
            self._screen.show_popup_message(f"Creality Cloud: {error}")
            return
        items = result.get("list", [])
        self._cat_cursor   = result.get("nextCursor", "")
        self._cat_has_more = bool(self._cat_cursor)
        self._models_list.extend(items)

        # Add items in pairs — 2 cards per row
        for i in range(0, len(items), 2):
            pair = items[i:i+2]
            self._models_vbox.pack_start(self._make_model_row(pair), False, False, 0)

        # Add Load More button at the bottom if more pages exist
        if self._cat_has_more:
            self._models_vbox.pack_start(self._make_load_more_row(), False, False, 0)

        self._models_vbox.show_all()

    def _make_load_more_row(self):
        """A full-width 'Load More' button row."""
        btn = self._gtk.Button("refresh", "Load More", "color2",
                               scale=self.bts,
                               position=Gtk.PositionType.LEFT, lines=1)
        btn.set_hexpand(True)
        btn.connect("clicked", self._load_more_models)
        self._models_load_more_row = btn
        return btn

    def _make_models_spinner_row(self):
        """A centred spinner shown while loading models."""
        box = Gtk.Box(halign=Gtk.Align.CENTER, margin=8)
        spinner = Gtk.Spinner(width_request=40, height_request=40)
        spinner.start()
        box.add(spinner)
        self._models_spinner_row = box
        return box

    def _remove_models_sentinel(self):
        """Remove load-more or spinner widget if it's in the vbox."""
        for attr in ("_models_load_more_row", "_models_spinner_row"):
            widget = getattr(self, attr, None)
            if widget and widget.get_parent() is not None:
                self._models_vbox.remove(widget)
            setattr(self, attr, None)

    def _load_more_models(self, widget=None):
        # Replace the Load More button with a spinner
        self._remove_models_sentinel()
        self._models_vbox.pack_start(self._make_models_spinner_row(), False, False, 0)
        self._models_vbox.show_all()
        self._fetch_models()

    def _make_model_card(self, model):
        """Single compact card widget (EventBox wrapping thumbnail + name)."""
        thumb_img = Gtk.Image()
        thumb_img.set_size_request(THUMB_SIZE_GRID, THUMB_SIZE_GRID)
        covers = model.get("covers", [])
        if covers and covers[0].get("url"):
            self._load_thumb_async(covers[0]["url"], thumb_img, THUMB_SIZE_GRID)

        name_lbl = Gtk.Label(justify=Gtk.Justification.CENTER,
                              wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                              lines=2, ellipsize=Pango.EllipsizeMode.END,
                              max_width_chars=12)
        name_lbl.set_markup(
            f"<span size='small'>{GLib.markup_escape_text(model.get('groupName', ''))}</span>"
        )

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                      spacing=2, margin=4, hexpand=True,
                      halign=Gtk.Align.CENTER)
        box.pack_start(thumb_img, False, False, 0)
        box.pack_start(name_lbl,  False, False, 0)

        evbox = Gtk.EventBox(hexpand=True)
        evbox.set_visible_window(False)
        evbox.add(box)
        evbox.connect("button-press-event", self._on_model_clicked, model)
        return evbox

    def _make_model_row(self, models):
        """HBox containing 1 or 2 model cards side by side."""
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                       spacing=4, margin=4, hexpand=True)
        for model in models:
            hbox.pack_start(self._make_model_card(model), True, True, 0)
        # Pad with empty space if only 1 card in last row
        if len(models) == 1:
            hbox.pack_start(Gtk.Box(hexpand=True), True, True, 0)
        return hbox

    def _on_model_clicked(self, widget, event_or_none, model):
        self._current_model = model
        self._detail_title_lbl.set_text(model.get("groupName", "Model Files"))
        for row in self._detail_vbox.get_children():
            self._detail_vbox.remove(row)
        self._detail_loading_box.show()
        self._detail_spinner.start()
        self._show_view("model_detail")
        threading.Thread(
            target=lambda: self._fetch_model_files(model["id"]),
            daemon=True,
        ).start()

    def _fetch_model_files(self, model_id):
        try:
            files = self._api.get_model_files(model_id)
            GLib.idle_add(self._on_model_files_loaded, files, None)
        except Exception as e:
            GLib.idle_add(self._on_model_files_loaded, None, str(e))

    def _on_model_files_loaded(self, files, error):
        self._detail_spinner.stop()
        self._detail_loading_box.hide()
        if files:
            for f in files:
                logger.info(f"Model file: fileName={f.get('fileName')!r} size={f.get('fileSize')} cover={bool(f.get('coverUrl'))}")
        if error:
            self._screen.show_popup_message(f"Creality Cloud: {error}")
            return
        if not files:
            self._detail_vbox.pack_start(
                Gtk.Label(label="No files found.", margin=10), False, False, 0)
            self._detail_vbox.show_all()
            return
        for f in files:
            self._detail_vbox.pack_start(self._make_detail_row(f), False, False, 0)
        self._detail_vbox.show_all()

    def _make_detail_row(self, f):
        """Build a row widget for a model file. Printable if .gcode."""
        row = Gtk.Box(hexpand=True)
        box = Gtk.Box(spacing=8, margin=6)

        # Thumbnail / file icon
        thumb_img = Gtk.Image()
        thumb_img.set_size_request(THUMB_SIZE_LIST, THUMB_SIZE_LIST)
        cover = f.get("coverUrl", "")
        if cover:
            self._load_thumb_async(cover, thumb_img, THUMB_SIZE_LIST)
        box.pack_start(thumb_img, False, False, 0)

        # Filename + size
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       valign=Gtk.Align.CENTER, hexpand=True)
        fname = f.get("fileName", "")
        name_lbl = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        name_lbl.set_markup(f"<b>{GLib.markup_escape_text(fname)}</b>")
        size_lbl = Gtk.Label(xalign=0)
        size_lbl.set_markup(
            f"<small>{self.format_size(f.get('fileSize', 0))}</small>"
        )
        info.pack_start(name_lbl, False, False, 0)
        info.pack_start(size_lbl, False, False, 0)
        box.pack_start(info, True, True, 0)

        # Action button — Print for gcode, Slice & Print for STL/3MF/OBJ/no-ext
        ext = os.path.splitext(fname.lower())[1]
        # Creality Cloud often omits the extension — treat no-ext files as STL
        if ext == ".gcode":
            btn_print = self._gtk.Button("printer", "Print", "color1",
                                         scale=self.bts,
                                         position=Gtk.PositionType.LEFT, lines=1)
            btn_print.get_style_context().add_class("buttons_slim")
            btn_print.connect("clicked", self._on_print_model_file, f, btn_print)
            box.pack_start(btn_print, False, False, 0)
        elif ext in SLICEABLE_EXTS or ext == "":
            # No extension → assume STL; pass assumed filename with .stl appended
            file_info = dict(f)
            if ext == "":
                file_info["fileName"] = fname + ".stl"
            btn_slice = self._gtk.Button("extruder", "Slice &\nPrint", "color2",
                                          scale=self.bts,
                                          position=Gtk.PositionType.LEFT, lines=2)
            btn_slice.get_style_context().add_class("buttons_slim")
            btn_slice.connect("clicked", self._on_slice_model_file, file_info, btn_slice)
            box.pack_start(btn_slice, False, False, 0)
        else:
            type_lbl = Gtk.Label(valign=Gtk.Align.CENTER)
            type_lbl.set_markup(f"<small><i>{ext[1:].upper()}</i></small>")
            box.pack_start(type_lbl, False, False, 4)

        row.pack_start(box, True, True, 0)
        return row

    # ═════════════════════════════════════════════════════════════════════════
    # Print flow
    # ═════════════════════════════════════════════════════════════════════════

    def _on_print_gcode(self, widget, filename, download_url):
        """Called from My Cloud Files — URL is directly in the gcode record."""
        if not download_url:
            self._screen.show_popup_message("No download URL for this file.")
            return
        self._confirm_print(filename, download_url)

    def _on_print_model_file(self, widget, file_info, btn):
        """Called from model detail — need to fetch the signed download URL first."""
        self._gtk.Button_busy(btn, True)
        file_id  = file_info.get("id", "")
        filename = file_info.get("fileName", "cloud_file.gcode")
        def fetch():
            try:
                url = self._api.get_model_file_download_url(file_id)
                GLib.idle_add(lambda: (self._gtk.Button_busy(btn, False),
                                       self._confirm_print(filename, url)))
            except Exception as e:
                GLib.idle_add(lambda: (self._gtk.Button_busy(btn, False),
                                       self._screen.show_popup_message(f"Download URL error: {e}")))
        threading.Thread(target=fetch, daemon=True).start()

    def _confirm_print(self, filename, download_url):
        """Show printer-selection dialog, then proceed to print on chosen printer."""
        printers = self._config.get_printers()

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=8)

        lbl = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, margin_bottom=4)
        lbl.set_markup(
            f"Send to which printer?\n"
            f"<small>{GLib.markup_escape_text(filename)}</small>"
        )
        content.pack_start(lbl, False, False, 0)

        for printer_dict in printers:
            name = list(printer_dict)[0]
            cfg  = printer_dict[name]
            btn  = self._gtk.Button("printer", name, "color1",
                                    scale=self.bts,
                                    position=Gtk.PositionType.LEFT, lines=1)
            btn.connect("clicked", self._on_printer_selected,
                        name, cfg, filename, download_url)
            content.pack_start(btn, False, False, 0)

        cancel_buttons = [
            {"name": "Cancel", "response": Gtk.ResponseType.CANCEL,
             "style": "dialog-error"},
        ]
        self._print_dialog = self._gtk.Dialog(
            title="Print to Printer",
            buttons=cancel_buttons,
            content=content,
            callback=lambda d, r: self._gtk.remove_dialog(d),
        )

    def _on_printer_selected(self, widget, printer_name, printer_cfg,
                              filename, download_url):
        """User tapped a printer — close dialog and start the print job."""
        self._gtk.remove_dialog(self._print_dialog)
        self._print_dialog = None
        self._screen.show_popup_message(f"Downloading for {printer_name}…")
        threading.Thread(
            target=self._download_and_print,
            args=(filename, download_url, printer_name, printer_cfg),
            daemon=True,
        ).start()

    # ── Slice & Print flow ────────────────────────────────────────────────────

    def _on_slice_model_file(self, widget, file_info, btn):
        """Open slice-settings view for an STL/3MF file."""
        self._gtk.Button_busy(btn, True)

        # Build the slice_settings view lazily on first use — MUST happen first
        if not self._slice_settings_built:
            self._stack.add_named(self._build_slice_settings_view(), "slice_settings")
            self._stack.show_all()
            self._slice_settings_built = True

        self._slice_file_info    = file_info
        self._slice_layer_height = 0.2
        self._slice_infill       = 20
        self._slice_supports     = False
        self._slice_printer_name = None
        self._slice_printer_cfg  = None

        fname = file_info.get("fileName", "model.stl")
        self._slice_title_lbl.set_text(f"Slice: {fname}")

        # Reset button styles
        self._refresh_slice_lh_buttons()
        self._refresh_slice_inf_buttons()
        self._refresh_slice_sup_buttons()

        # Populate printer buttons
        for child in self._slice_printer_box.get_children():
            self._slice_printer_box.remove(child)
        self._slice_printer_btns = {}
        for printer_dict in self._config.get_printers():
            name = list(printer_dict)[0]
            cfg  = printer_dict[name]
            b = self._gtk.Button("printer", name, "color2",
                                 scale=self.bts,
                                 position=Gtk.PositionType.LEFT, lines=1)
            b.connect("clicked", self._on_slice_printer_selected, name, cfg)
            self._slice_printer_box.pack_start(b, False, False, 0)
            self._slice_printer_btns[name] = b
        self._slice_printer_box.show_all()

        self._slice_start_btn.set_sensitive(False)
        self._slice_status_lbl.hide()

        self._gtk.Button_busy(btn, False)
        self._show_view("slice_settings")

    def _on_slice_lh(self, widget, lh):
        self._slice_layer_height = lh
        self._refresh_slice_lh_buttons()

    def _on_slice_infill(self, widget, pct):
        self._slice_infill = pct
        self._refresh_slice_inf_buttons()

    def _on_slice_supports(self, widget, on):
        self._slice_supports = on
        self._refresh_slice_sup_buttons()

    def _on_slice_material(self, widget, mat):
        self._slice_material = mat
        for m, b in self._slice_mat_btns.items():
            ctx = b.get_style_context()
            ctx.remove_class("color1")
            ctx.remove_class("color2")
            ctx.add_class("color1" if m == mat else "color2")

    def _on_slice_printer_selected(self, widget, name, cfg):
        self._slice_printer_name = name
        self._slice_printer_cfg  = cfg
        for pname, b in self._slice_printer_btns.items():
            ctx = b.get_style_context()
            if pname == name:
                ctx.remove_class("color2")
                ctx.add_class("color1")
            else:
                ctx.remove_class("color1")
                ctx.add_class("color2")
        self._slice_start_btn.set_sensitive(True)

    def _refresh_slice_lh_buttons(self):
        for lh, b in self._slice_lh_btns.items():
            ctx = b.get_style_context()
            if lh == self._slice_layer_height:
                ctx.remove_class("color2"); ctx.add_class("color1")
            else:
                ctx.remove_class("color1"); ctx.add_class("color2")

    def _refresh_slice_inf_buttons(self):
        for pct, b in self._slice_inf_btns.items():
            ctx = b.get_style_context()
            if pct == self._slice_infill:
                ctx.remove_class("color2"); ctx.add_class("color1")
            else:
                ctx.remove_class("color1"); ctx.add_class("color2")

    def _refresh_slice_sup_buttons(self):
        on_ctx  = self._slice_sup_on_btn.get_style_context()
        off_ctx = self._slice_sup_off_btn.get_style_context()
        if self._slice_supports:
            on_ctx.remove_class("color2");  on_ctx.add_class("color1")
            off_ctx.remove_class("color1"); off_ctx.add_class("color2")
        else:
            off_ctx.remove_class("color2"); off_ctx.add_class("color1")
            on_ctx.remove_class("color1");  on_ctx.add_class("color2")

    def _get_printer_profile_path(self, printer_name):
        """Return absolute path to the best-matching printer INI for printer_name.

        Scans SLICER_PROFILE_DIR for printer_*.ini files and picks the one whose
        stem (e.g. 'printer_cr10xpro') contains the most characters in common with
        printer_name (case-insensitive substring match, then longest-match wins).
        Falls back to the first discovered profile, or None if none exist.
        """
        try:
            candidates = [
                f for f in os.listdir(SLICER_PROFILE_DIR)
                if f.startswith("printer_") and f.endswith(".ini")
            ]
        except OSError:
            candidates = []

        if not candidates:
            return None

        name_lower = printer_name.lower()
        # Strip "printer_" prefix and ".ini" suffix for matching
        def stem(fname):
            return fname[len("printer_"):-len(".ini")]

        # Prefer the profile whose stem is a substring of printer_name (or vice versa)
        # Among matches, pick longest stem (most specific)
        matches = [f for f in candidates if stem(f) in name_lower or name_lower in stem(f)]
        if matches:
            return os.path.join(SLICER_PROFILE_DIR, max(matches, key=lambda f: len(stem(f))))

        # No substring match — return first alphabetically as fallback
        return os.path.join(SLICER_PROFILE_DIR, sorted(candidates)[0])

    def _on_start_slice(self, widget):
        if not self._slice_printer_name:
            return
        self._slice_start_btn.set_sensitive(False)

        # Switch to the full-screen progress view immediately
        self._set_progress("Starting…", "")
        self._progress_spinner.start()
        self._show_view("slice_progress")

        file_info    = self._slice_file_info
        layer_height = self._slice_layer_height
        infill       = self._slice_infill
        supports     = self._slice_supports
        material     = self._slice_material
        printer_name = self._slice_printer_name
        printer_cfg  = self._slice_printer_cfg

        threading.Thread(
            target=self._do_slice_and_print,
            args=(file_info, layer_height, infill, supports,
                  material, printer_name, printer_cfg),
            daemon=True,
        ).start()

    def _do_slice_and_print(self, file_info, layer_height, infill, supports,
                             material, printer_name, printer_cfg):
        host = printer_cfg.get("moonraker_host", "localhost")
        port = printer_cfg.get("moonraker_port", "7125")
        file_id  = file_info.get("id", "")
        filename = file_info.get("fileName", "model.stl")
        tmp_dir  = tempfile.mkdtemp(prefix="creality_slice_")
        stl_path = os.path.join(tmp_dir, filename)
        gcode_name = os.path.splitext(filename)[0] + "_sliced.gcode"
        gcode_path = os.path.join(tmp_dir, gcode_name)

        def status(step, detail=""):
            GLib.idle_add(self._set_progress, step, detail)

        try:
            # 1. Get download URL
            status("Step 1 / 5", "Getting download URL…")
            url = self._api.get_model_file_download_url(file_id)

            # 2. Download STL
            size_kb = round(file_info.get("fileSize", 0) / 1024)
            status("Step 2 / 5", f"Downloading {filename}\n({size_kb} KB)…")
            resp = requests.get(url, timeout=120, stream=True)
            resp.raise_for_status()
            with open(stl_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    f.write(chunk)

            # 3. Slice with PrusaSlicer
            status("Step 3 / 5",
                   f"Slicing with PrusaSlicer…\n"
                   f"{material} · {layer_height} mm · {infill}% infill"
                   f"{' · supports' if supports else ''}\n"
                   f"(may take 1–2 min on Pi)")
            printer_profile  = self._get_printer_profile_path(printer_name)
            if not printer_profile:
                raise FileNotFoundError(
                    f"No slicer profile found in {SLICER_PROFILE_DIR}.\n"
                    "Add a printer .cfg to printer-configs/ and re-run install.sh."
                )
            filament_profile = self._build_filament_ini(material, tmp_dir)
            cmd = [
                "prusa-slicer", "--export-gcode",
                "--load", printer_profile,
                "--load", filament_profile,
                "--layer-height", str(layer_height),
                "--fill-density", f"{infill}%",
                "--output", gcode_path,
            ]
            if supports:
                cmd.append("--support-material")
            cmd.append(stl_path)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if result.returncode != 0:
                raise RuntimeError(
                    f"PrusaSlicer failed:\n{result.stderr[-300:]}"
                )
            if not os.path.exists(gcode_path):
                raise RuntimeError("PrusaSlicer produced no gcode file.")

            # 4. Upload gcode to Moonraker
            safe_name = "creality_" + gcode_name
            gcode_kb  = round(os.path.getsize(gcode_path) / 1024)
            status("Step 4 / 5",
                   f"Uploading to {printer_name}…\n({gcode_kb} KB gcode)")
            with open(gcode_path, "rb") as f:
                upload_resp = requests.post(
                    f"http://{host}:{port}/server/files/upload",
                    files={"file": (safe_name, f, "application/octet-stream")},
                    data={"root": "gcodes"},
                    timeout=120,
                )
            upload_resp.raise_for_status()

            # 5. Start print
            status("Step 5 / 5", f"Starting print on {printer_name}…")
            print_resp = requests.post(
                f"http://{host}:{port}/printer/print/start",
                json={"filename": safe_name},
                timeout=15,
            )
            print_resp.raise_for_status()

            GLib.idle_add(self._progress_spinner.stop)
            GLib.idle_add(self._set_progress,
                          "Print started!",
                          f"{safe_name}\non {printer_name}")
            GLib.idle_add(self._screen.show_popup_message,
                          f"Printing on {printer_name}: {safe_name}")
            # Return to model detail after a short pause
            GLib.timeout_add(2000, self._go_back)

        except Exception as e:
            logger.exception(f"Slice & print failed: {e}")
            GLib.idle_add(self._progress_spinner.stop)
            GLib.idle_add(self._set_progress,
                          "Error", str(e)[:200])
            GLib.idle_add(self._slice_start_btn.set_sensitive, True)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _download_and_print(self, filename, download_url, printer_name, printer_cfg):
        host = printer_cfg.get("moonraker_host", "localhost")
        port = printer_cfg.get("moonraker_port", "7125")
        try:
            # 1. Download the file
            logger.info(f"Downloading {filename} from Creality Cloud")
            resp = requests.get(download_url, timeout=120, stream=True)
            resp.raise_for_status()

            safe_name = "creality_" + os.path.basename(filename)
            tmp_path  = os.path.join(tempfile.gettempdir(), safe_name)
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    f.write(chunk)
            logger.info(f"Downloaded to {tmp_path}")

            # 2. Upload to the selected printer's Moonraker
            GLib.idle_add(self._screen.show_popup_message,
                          f"Uploading to {printer_name}…")
            with open(tmp_path, "rb") as f:
                upload_resp = requests.post(
                    f"http://{host}:{port}/server/files/upload",
                    files={"file": (safe_name, f, "application/octet-stream")},
                    data={"root": "gcodes"},
                    timeout=120,
                )
            upload_resp.raise_for_status()
            logger.info(f"Uploaded {safe_name} to {printer_name} ({host}:{port})")

            # 3. Start print
            print_resp = requests.post(
                f"http://{host}:{port}/printer/print/start",
                json={"filename": safe_name},
                timeout=15,
            )
            print_resp.raise_for_status()
            logger.info(f"Print started on {printer_name}: {safe_name}")

            GLib.idle_add(self._screen.show_popup_message,
                          f"Printing on {printer_name}: {safe_name}")

            # Clean up temp file
            try:
                os.unlink(tmp_path)
            except Exception:
                pass

        except Exception as e:
            logger.exception(f"Print failed: {e}")
            GLib.idle_add(self._screen.show_popup_message,
                          f"Print failed: {e}")

    # ═════════════════════════════════════════════════════════════════════════
    # Thumbnail helpers
    # ═════════════════════════════════════════════════════════════════════════

    def _load_thumb_async(self, url, image_widget, size):
        """Queue a thumbnail download — processed by the fixed worker pool."""
        self._thumb_queue.put((url, image_widget, size))

    def _thumb_worker(self, session):
        """Worker thread: fetch, decode, and scale — only the final set_from_pixbuf
        runs on the main thread, keeping it free for scrolling."""
        while True:
            url, image_widget, size = self._thumb_queue.get()
            try:
                resp = session.get(url, timeout=4)
                resp.raise_for_status()
                # Decode and scale in the worker thread, not the main thread
                pixbuf = self._decode_and_scale(resp.content, size)
                if pixbuf:
                    GLib.idle_add(image_widget.set_from_pixbuf, pixbuf)
            except Exception as e:
                logger.debug(f"Thumbnail load failed ({url}): {e}")
            finally:
                self._thumb_queue.task_done()

    @staticmethod
    def _decode_and_scale(data, size):
        """Decode image bytes and scale to size×size. Runs in worker thread."""
        try:
            loader = GdkPixbuf.PixbufLoader()
            loader.write(data)
            loader.close()
            pixbuf = loader.get_pixbuf()
            if pixbuf:
                return pixbuf.scale_simple(size, size, GdkPixbuf.InterpType.BILINEAR)
        except Exception as e:
            logger.debug(f"Pixbuf decode failed: {e}")
        return None

    # ═════════════════════════════════════════════════════════════════════════
    # Misc helpers
    # ═════════════════════════════════════════════════════════════════════════

    @staticmethod
    def _listbox_header(row, before, data=None):
        """Add a thin separator between list rows."""
        if before is not None:
            row.set_header(Gtk.Separator())
