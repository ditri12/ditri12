"""CustomTkinter desktop application.

A calibration is three steps, shown in the header, plus the history:

    +------------------------------------------------------------------+
    | LIFEGENE      (1) Details - (2) Measure - (3) Result   balance … |
    +--------------------------------------------+---------------------+
    |  cards of the current step                 |  customer + batch,  |
    |                                            |  this certificate,  |
    |  [back]                    [main action]   |  shortcuts          |
    +--------------------------------------------+---------------------+

The widgets live in ui.py. All balance I/O happens on a worker thread (see
scale.py); the GUI only drains queues from the Tk event loop.
"""
from __future__ import annotations

import logging
import queue
import sys
import tempfile
import threading
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import customtkinter as ctk

from . import __app_name__, __version__
from .certificate import CertificateInfo, build_certificate, default_filename
from .models import (CATALOGUE, LEVELS, REPLICATES, Level, PipetteSpec, full_model_name,
                     resolve_catalogue_name)
from .physics import Environment, air_density, water_density, z_factor
from .report import certificate_email, compose_email, open_file, print_file
from . import autostart
from .reminders import check_and_send, send_manual
from .scale import BaseScale, RadwagScale, Reading, ScaleError, SimulatedScale
from .stats import CalibrationResult, evaluate, evaluate_level
from .storage import AppConfig, CalibrationRecord, History, now_iso
from .ui import (GENE_BLUE, LIFE_GREEN, PALETTES, Button, Card, Dialog, Label, Pill, entry, fit_factor, frame, hairline,
                 option_menu, pick_font, switch)

log = logging.getLogger(__name__)

STEPS = ("Details", "Measure", "Result")
HISTORY_FILTERS = ("All", "Last 7 days", "Due soon", "Failed")
DEFAULT_OPERATOR = "Dmitri Trakhtman"

# Automatic capture: a drop is saved when the balance reports a stable reading
# that has not moved for AUTO_STABLE_READINGS consecutive readings spanning at
# least AUTO_STABLE_SECONDS, and that is at least AUTO_MIN_FRACTION of the
# expected mass of the current test volume. After a capture the program tares
# and waits until the reading is back below AUTO_REARM_FRACTION before it will
# capture again, so one drop can never be recorded twice.
AUTO_STABLE_READINGS = 3
AUTO_MIN_FRACTION = 0.30
AUTO_REARM_FRACTION = 0.15
AUTO_MIN_ABS_G = 0.00005          # never capture below 0.05 mg whatever the volume
DATE_FMT = "%d/%m/%Y"


def add_months(d: date, months: int) -> date:
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                      31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return date(year, month, day)


def parse_date(text: str) -> date:
    text = text.strip()
    for fmt in (DATE_FMT, "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Date {text!r} must be in the form dd.mm.yyyy")


# ---------------------------------------------------------------------------
# Main application
# ---------------------------------------------------------------------------
class App(ctk.CTk):
    def __init__(self, config: AppConfig | None = None, history: History | None = None):
        super().__init__()
        self.cfg = config or AppConfig.load()
        self.history = history or History()
        if self.cfg.theme not in PALETTES:
            self.cfg.theme = "light"
        self.p = PALETTES[self.cfg.theme]

        self.title(f"{__app_name__} v{__version__}")
        icon = self._asset("app.ico")
        if icon and sys.platform.startswith("win"):
            try:
                self.iconbitmap(default=str(icon))
            except tk.TclError:
                pass
        self._apply_scaling()
        self.geometry("1360x850")
        self.minsize(1180, 720)
        self.after(60, self._maximise)

        ui = pick_font(("Segoe UI", "Helvetica Neue", "Inter", "DejaVu Sans"), "TkDefaultFont")
        mono = pick_font(("Consolas", "Cascadia Mono", "DejaVu Sans Mono", "Liberation Mono"), "TkFixedFont")

        def font(size, bold=False, family=ui):
            return ctk.CTkFont(family=family, size=size, weight="bold" if bold else "normal")
        self.f_logo = font(20, True)
        self.f_title = font(18, True)
        self.f_h = font(14, True)
        self.f_strong = font(13, True)
        self.f_body = font(13)
        self.f_small = font(12)
        self.f_caption = font(11, True)
        self.f_button = font(13, True)
        self.f_mono = font(13, family=mono)
        self.f_mono_small = font(12, family=mono)
        self.f_display = font(56, True, mono)
        self.f_mean = font(30, True)
        self.f_verdict = font(36, True)
        self.f_verdict_small = font(22, True)

        # ---- state -----------------------------------------------------
        self.scale: BaseScale | None = None
        self._connecting = False
        self.last_reading: Reading | None = None
        self._auto_armed = True            # False after a capture until the pan reads ~0 again
        self._auto_run: list[Reading] = []  # consecutive stable readings being evaluated
        self._auto_above_since: float | None = None   # when the reading first exceeded the capture threshold
        self._auto_recent: list[Reading] = []         # last ~1.5 s of readings, independent of band resets
        self._auto_flash_after: str | None = None
        self.weights: dict[Level, list[float]] = {lv: [] for lv in LEVELS}
        self.result: CalibrationResult | None = None
        self.current_record: CalibrationRecord | None = None
        self.pdf_path: Path | None = None
        self.batch: list[CalibrationRecord] = []       # finished pipettes waiting for one e-mail
        self.recal_of: CalibrationRecord | None = None  # as-found attempt the current run replaces
        self._loading = False                           # True while a history record fills the form
        self._next_date_auto = True
        self.current_tab = tk.StringVar(value=STEPS[0])
        self._last_step = STEPS[0]             # step to return to from the history
        self._pill_connected: bool | None = None

        # ---- form variables (survive theme rebuilds) --------------------
        self.v_model = tk.StringVar(value=CATALOGUE[4][0])      # PIPETMAN Classic P200
        self.v_tip = tk.StringVar(value=CATALOGUE[4][1].default_tip)
        self.v_serial = tk.StringVar()
        self.v_doc = tk.StringVar(value=self.history.next_document_number())
        today = date.today()
        self.v_date = tk.StringVar(value=today.strftime(DATE_FMT))
        self.v_next = tk.StringVar(value=add_months(today, self.cfg.next_calibration_months).strftime(DATE_FMT))
        self.v_comments = tk.StringVar()
        self.v_customer = tk.StringVar()
        self.v_contact = tk.StringVar()
        self.v_customer_email = tk.StringVar()
        self.v_no_reminder = tk.BooleanVar(value=False)
        self.v_temp = tk.StringVar(value=f"{self.cfg.default_temperature_c:g}")
        self.v_air = tk.StringVar(value=f"{self.cfg.default_air_temperature_c:g}")
        self.v_hum = tk.StringVar(value=f"{self.cfg.default_humidity_pct:g}")
        self.v_press = tk.StringVar(value=f"{self.cfg.default_pressure_hpa:g}")
        self.v_balance = tk.StringVar(value=self.cfg.balance_id)
        self.v_ip = tk.StringVar(value=self.cfg.scale_ip)
        self.v_port = tk.StringVar(value=str(self.cfg.scale_port))
        self.v_demo = tk.BooleanVar(value=self.cfg.demo_mode)
        self.v_auto = tk.BooleanVar(value=self.cfg.auto_capture)
        self.v_auto.trace_add("write", lambda *_: self._on_auto_toggle())
        self.v_search = tk.StringVar()
        self.v_filter = tk.StringVar(value=HISTORY_FILTERS[0])
        self.v_manual = tk.StringVar()

        self.v_model.trace_add("write", lambda *_: self._on_model_change())
        self.v_serial.trace_add("write", lambda *_: self._on_serial_change())
        for v in (self.v_temp, self.v_air, self.v_hum, self.v_press):
            v.trace_add("write", lambda *_: self._update_env_readout())

        for v in (self.v_customer, self.v_contact, self.v_customer_email, self.v_doc, self.v_date):
            v.trace_add("write", lambda *_: self._refresh_sidebar())

        self._build()
        self.bind_all("<Return>", self._on_enter)
        self.bind_all("<Control-KeyPress>", self._on_shortcut)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_scale)
        if self.cfg.auto_connect:
            self.after(600, lambda: self._connect(silent=True))
        self.after(4000, lambda: self._run_reminders(silent=True))
        try:
            if autostart.is_supported() and self.cfg.start_with_windows != autostart.is_enabled():
                autostart.set_enabled(self.cfg.start_with_windows)
        except OSError as exc:
            log.warning("auto-start registration failed: %s", exc)

    def _maximise(self):
        try:
            self.state("zoomed")            # Windows: open maximised
        except tk.TclError:
            try:
                self.attributes("-zoomed", True)
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # Building the UI
    # ------------------------------------------------------------------
    _PAGE_WIDGETS = ("spec_info", "serial_info", "env_readout", "live_hint", "auto_status", "slot_rows",
                     "live_target", "batch_box", "side_labels", "history_tree", "reminder_info", "btn_recal",
                     "verdict_label")

    def _ready(self, name: str) -> bool:
        """True when the page widget *name* exists and has not been destroyed
        by a rebuild (theme change / settings)."""
        return getattr(self, name, None) is not None

    def _apply_scaling(self):
        dpi = ctk.ScalingTracker.get_window_dpi_scaling(self)
        factor = fit_factor(self.winfo_screenwidth(), self.winfo_screenheight(), dpi)
        ctk.set_widget_scaling(factor)
        ctk.set_window_scaling(factor)
        self.ui_scale = dpi * factor           # logical -> real pixels, for the ttk table

    def _build(self):
        p = self.p
        ctk.set_appearance_mode(self.cfg.theme)
        self.configure(fg_color=p["bg"])
        for name in self._PAGE_WIDGETS:          # forget widgets of the previous build
            setattr(self, name, None)
        for child in list(self.winfo_children()):
            child.destroy()
        self._style_ttk()
        self._build_header()
        body = frame(self)
        body.pack(fill="both", expand=True, padx=24, pady=(16, 16))
        # the sidebar is packed first so it always keeps its width; the
        # content area receives whatever is left.
        self.sidebar = frame(body, width=286)
        self.sidebar.pack_propagate(False)
        self.content = frame(body)
        self._build_sidebar()
        self.pages = {"Details": self._page_details(), "Measure": self._page_measure(),
                      "Result": self._page_result(), "History": self._page_history()}
        self._on_model_change(keep_tip=True)
        self._update_env_readout()
        self._refresh_slots()
        self._refresh_scale_widgets()
        self._refresh_auto_labels()
        self._refresh_output_buttons()
        self._show_tab(self.current_tab.get())
        if self.result:
            self._show_results(self.result)
        if self.last_reading:
            self._show_reading(self.last_reading)

    def _style_ttk(self):
        p, k = self.p, self.ui_scale
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        body = (self.f_body.cget("family"), -round(13 * k))
        head = (self.f_body.cget("family"), -round(11 * k), "bold")
        s.configure("Treeview", background=p["surface"], fieldbackground=p["surface"], foreground=p["text"],
                    borderwidth=0, relief="flat", rowheight=round(36 * k), font=body)
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Treeview.Heading", background=p["surface2"], foreground=p["muted"], font=head,
                    relief="flat", borderwidth=0, padding=(round(6 * k), round(8 * k)))
        s.map("Treeview.Heading", background=[("active", p["border"])])
        s.map("Treeview", background=[("selected", p["active"])], foreground=[("selected", p["text"])])

    def _verdict_images(self) -> dict:
        """Small rounded PASS / FAIL badges for the history table."""
        from PIL import Image, ImageDraw, ImageFont, ImageTk
        k, over = self.ui_scale, 4
        w, h = round(52 * k), round(22 * k)
        font_file = self._asset("fonts/DejaVuSans-Bold.ttf")
        size = round(11 * k * over)
        font = ImageFont.truetype(str(font_file), size) if font_file else ImageFont.load_default(size)
        out = {}
        for verdict, colour in (("PASS", PALETTES["light"]["green"]), ("FAIL", PALETTES["light"]["red"])):
            img = Image.new("RGBA", (w * over, h * over), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((0, 0, w * over - 1, h * over - 1), radius=h * over // 3, fill=colour)
            d.text((w * over / 2, h * over / 2), verdict, font=font, fill="#ffffff", anchor="mm")
            out[verdict] = ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS), master=self)
        return out

    # ---- header with the three steps -----------------------------------
    def _build_header(self):
        p = self.p
        h = ctk.CTkFrame(self, fg_color=p["surface"], corner_radius=0, height=64)
        h.pack(fill="x")
        h.pack_propagate(False)
        ctk.CTkFrame(self, fg_color=p["border"], corner_radius=0, height=hairline(self)).pack(fill="x")
        logo = frame(h)
        logo.pack(side="left", padx=24)
        logo_img = self._load_logo()
        if logo_img is not None:
            Label(logo, self, "", image=logo_img).pack(side="left", padx=(0, 12))
        else:
            row = frame(logo)
            row.pack(anchor="w")
            Label(row, self, "LIFE", self.f_logo, LIFE_GREEN).pack(side="left")
            Label(row, self, "GENE", self.f_logo, GENE_BLUE if self.cfg.theme == "light" else p["accent"]).pack(
                side="left")
        Label(logo, self, f"Pipette Calibration  v{__version__}", self.f_small, p["muted"]).pack(anchor="w")

        steps = frame(h)
        steps.place(relx=0.46, rely=0.5, anchor="center")
        self.step_widgets: dict[str, tuple] = {}
        self.step_lines: list = []
        for i, name in enumerate(STEPS, 1):
            circle = Label(steps, self, str(i), self.f_h, width=30, height=30, corner_radius=15, cursor="hand2")
            circle.pack(side="left")
            text = Label(steps, self, name, self.f_h, cursor="hand2")
            text.pack(side="left", padx=(8, 0))
            for w in (circle, text):
                w.bind("<Button-1>", lambda _e, n=name: self._show_tab(n))
            self.step_widgets[name] = (circle, text)
            if i < len(STEPS):
                line = tk.Frame(steps, width=round(44 * self.ui_scale), height=2, bg=p["border"])
                line.pack(side="left", padx=12)
                self.step_lines.append(line)

        right = frame(h)
        right.pack(side="right", padx=24)
        self.btn_history = Button(right, self, "History", self._toggle_history, width=92, height=34)
        self.btn_history.pack(side="right", padx=(8, 0))
        Button(right, self, "Settings", self._open_settings, width=84, height=34).pack(side="right", padx=(8, 0))
        self.btn_connect = Button(right, self, "Connect", self._toggle_connect, "primary", width=90, height=34)
        self.btn_connect.pack(side="right", padx=(8, 0))
        self.scale_pill = Pill(right, self, "", p["surface2"], p["muted"], cursor="hand2")
        self.scale_pill.pack(side="right")
        self.scale_pill.bind("<Button-1>", lambda _e: self._open_balance_dialog())

    def _show_tab(self, name: str):
        """Show a step (Details / Measure / Result) or the History screen."""
        if name in STEPS:
            self._last_step = name
        self.current_tab.set(name)
        for page in self.pages.values():
            page.pack_forget()
        self.sidebar.pack_forget()
        self.content.pack_forget()
        if name != "History":
            self.sidebar.pack(side="right", fill="y", padx=(16, 0))
        self.content.pack(side="left", fill="both", expand=True)
        self.pages[name].pack(fill="both", expand=True)
        self._refresh_steps()
        self.btn_history.configure(text="Back" if name == "History" else "History")
        self.focus_set()                       # so that Enter saves a reading on the Measure step
        if name == "History":
            self._refresh_history()

    def _refresh_steps(self):
        p = self.p
        done = {"Details": bool(self.v_serial.get().strip()), "Measure": self._next_slot() is None,
                "Result": self.result is not None}
        for i, name in enumerate(STEPS):
            circle, text = self.step_widgets[name]
            current = name == self.current_tab.get()
            ticked = done[name] and not current
            circle.config(text="✓" if ticked else str(i + 1),
                          bg=p["accent"] if current else LIFE_GREEN if ticked else p["surface2"],
                          fg="#ffffff" if current or ticked else p["muted"])
            text.config(fg=p["text"] if current else p["muted"])
            if i < len(self.step_lines):
                self.step_lines[i].configure(bg=LIFE_GREEN if done[name] else p["border"])

    def _toggle_history(self):
        self._show_tab(self._last_step if self.current_tab.get() == "History" else "History")

    # ---- sidebar ---------------------------------------------------------
    def _side_row(self, master, key: str) -> Label:
        row = frame(master)
        row.pack(fill="x", pady=3)
        Label(row, self, key, self.f_small, self.p["muted"], width=78, anchor="w").pack(side="left")
        val = Label(row, self, "-", self.f_strong, anchor="w", justify="left", wraplength=160)
        val.pack(side="left", fill="x", expand=True)
        return val

    def _build_sidebar(self):
        p = self.p
        cust = Card(self.sidebar, self, "Current customer", LIFE_GREEN, pad=(16, 12))
        cust.pack(fill="x", pady=(0, 12))
        labels = {key: self._side_row(cust.body, key) for key in ("Customer", "Contact", "E-mail")}
        self.batch_box = frame(cust.body)      # certificates waiting for the e-mail
        self.batch_box.pack(fill="x")

        cert = Card(self.sidebar, self, "This certificate", GENE_BLUE, pad=(16, 12))
        cert.pack(fill="x", pady=(0, 12))
        for key in ("Document", "Pipette", "Serial", "Date", "Measured", "Result"):
            labels[key] = self._side_row(cert.body, key)
        self.side_labels = labels

        keys = Card(self.sidebar, self, "Shortcuts", p["amber"], pad=(16, 12))
        keys.pack(fill="x")
        for key, text in (("Enter", "save the reading"), ("Ctrl + N", "next pipette"),
                          ("Ctrl + E", "e-mail certificates"), ("Ctrl + R", "recalibrate")):
            row = frame(keys.body)
            row.pack(fill="x", pady=2)
            Label(row, self, key, self.f_caption, width=66, height=24, corner_radius=6,
                  fg_color=p["surface2"]).pack(side="left")
            Label(row, self, text, self.f_small, p["muted"]).pack(side="left", padx=8)

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    def _field(self, master, label, widget_factory, row, col, span=1):
        cell = frame(master)
        cell.grid(row=row, column=col, columnspan=span, sticky="new", padx=(0, 14), pady=(0, 8))
        Label(cell, self, label, self.f_caption, self.p["muted"]).pack(anchor="w", pady=(0, 3))
        w = widget_factory(cell)
        w.pack(fill="x")
        return w

    def _text_field(self, master, label, var, row, col, span=1, width=120, mono=False):
        return self._field(master, label, lambda m: entry(m, self, var, width, mono), row, col, span)

    def _page_details(self):
        p = self.p
        page = frame(self.content)

        foot = frame(page)
        foot.pack(side="bottom", fill="x", pady=(10, 0))
        Button(foot, self, "New calibration", self._new_calibration).pack(side="left")
        Button(foot, self, "Load from history", lambda: self._show_tab("History")).pack(side="left", padx=8)
        Button(foot, self, "Start measuring  →", lambda: self._show_tab("Measure"), "success", width=200,
               height=44).pack(side="right")

        card = Card(page, self, "Pipette", GENE_BLUE)
        card.pack(fill="x", pady=(0, 12))
        g = card.body
        for c, w in enumerate((5, 4, 2)):
            g.columnconfigure(c, weight=w, uniform="pip")
        self._field(g, "Model", lambda m: option_menu(m, self, self.v_model, [n for n, _, _ in CATALOGUE]), 0, 0)
        self._text_field(g, "Serial number", self.v_serial, 0, 1)
        self._text_field(g, "Tip", self.v_tip, 0, 2)
        self.spec_info = Label(g, self, "", self.f_small, p["muted"], justify="left")
        self.spec_info.grid(row=1, column=0, columnspan=3, sticky="w")
        self.serial_info = Label(g, self, "", self.f_small, p["amber"], justify="left")
        self.serial_info.grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))

        card = Card(page, self, "Customer", LIFE_GREEN)
        card.pack(fill="x", pady=(0, 12))
        g = card.body
        for c in range(3):
            g.columnconfigure(c, weight=1, uniform="cus")
        self._text_field(g, "Customer / company", self.v_customer, 0, 0)
        self._text_field(g, "Contact person", self.v_contact, 0, 1)
        self._text_field(g, "Customer e-mail", self.v_customer_email, 0, 2)
        switch(g, self, "Send the annual recalibration reminder for this pipette", self.v_no_reminder,
               onvalue=False, offvalue=True).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 0))

        card = Card(page, self, "Environment and certificate", p["amber"])
        card.pack(fill="x")
        g = card.body
        for c in range(6):
            g.columnconfigure(c, weight=1, uniform="env")
        for c, (label, var) in enumerate((("Air °C", self.v_air), ("Pressure hPa", self.v_press),
                                          ("Humidity %", self.v_hum), ("Water °C", self.v_temp))):
            self._text_field(g, label, var, 0, c, width=80, mono=True)
        self._text_field(g, "Balance ID", self.v_balance, 0, 4, span=2)
        self.env_readout = Label(g, self, "", self.f_small, p["muted"], justify="left")
        self.env_readout.grid(row=1, column=0, columnspan=6, sticky="w", pady=(0, 10))
        self._text_field(g, "Document number", self.v_doc, 2, 0, span=2)
        e_date = self._text_field(g, "Calibration date", self.v_date, 2, 2, span=2)
        e_date.bind("<FocusOut>", lambda _e: self._on_date_change())
        e_next = self._text_field(g, "Next calibration", self.v_next, 2, 4, span=2)
        e_next.bind("<Key>", lambda _e: setattr(self, "_next_date_auto", False))
        self._text_field(g, "Comments (printed on the certificate)", self.v_comments, 3, 0, span=6)
        Label(g, self, f"Calibrated by {self.operator()}   ·   {self.cfg.place_of_calibration}", self.f_small,
              p["muted"]).grid(row=4, column=0, columnspan=6, sticky="w")
        return page

    def _page_measure(self):
        p = self.p
        page = frame(self.content)

        foot = frame(page)
        foot.pack(side="bottom", fill="x", pady=(10, 0))
        Button(foot, self, "←  Details", lambda: self._show_tab("Details")).pack(side="left")
        self.btn_calc = Button(foot, self, "Calculate  →", self._calculate, "success", width=180, height=44)
        self.btn_calc.pack(side="right")

        live = Card(page, self)
        live.pack(fill="x", pady=(0, 12))
        top = frame(live.body)
        top.pack(fill="x")
        right = frame(top)
        right.pack(side="right", anchor="n")
        left = frame(top)
        left.pack(side="left")
        Label(left, self, "LIVE READING (g)", self.f_caption, p["muted"]).pack(anchor="w")
        self.live_value = Label(left, self, "--.------", self.f_display)
        self.live_value.pack(anchor="w")
        self.live_raw = Label(left, self, "", self.f_mono, p["muted"])
        self.live_raw.pack(anchor="w")
        self.live_stable = Pill(right, self, "NO DATA", p["idle"])
        self.live_stable.pack(anchor="e")
        self.live_target = Label(right, self, "", self.f_verdict_small, justify="right")
        self.live_target.pack(anchor="e", pady=(10, 0))
        self.live_hint = Label(right, self, "", self.f_small, p["muted"])
        self.live_hint.pack(anchor="e", pady=(4, 0))
        self.stable_bar = ctk.CTkProgressBar(live.body, height=8, corner_radius=4, progress_color=p["green"],
                                             fg_color=p["surface2"])
        self.stable_bar.set(0)
        self.stable_bar.pack(fill="x", pady=(10, 0))
        status = frame(live.body)
        status.pack(fill="x", pady=(6, 0))
        self.auto_status = Label(status, self, "", self.f_caption, p["amber"], anchor="w")
        self.auto_status.pack(side="left")
        switch(status, self, "Save automatically when stable", self.v_auto).pack(side="right")

        row = frame(live.body)
        row.pack(fill="x", pady=(8, 0))
        self.manual_entry = entry(row, self, self.v_manual, 130, mono=True, on_enter=self._save_manual)
        self.manual_entry.pack(side="left")
        Label(row, self, "g", self.f_small, p["muted"]).pack(side="left", padx=(6, 0))
        Button(row, self, "Save typed weight", self._save_manual, height=36).pack(side="left", padx=8)
        Button(row, self, "Undo last", self._undo_last, height=36).pack(side="left")
        self.btn_save = Button(row, self, "Save reading  ⏎", self._save_reading, "primary", height=36)
        self.btn_save.pack(side="right", padx=(8, 0))
        self.btn_tare = Button(row, self, "Tare", lambda: self._scale_cmd("tare"), width=64, height=36)
        self.btn_tare.pack(side="right", padx=(8, 0))
        self.btn_zero = Button(row, self, "Zero", lambda: self._scale_cmd("zero"), width=64, height=36)
        self.btn_zero.pack(side="right", padx=(8, 0))
        self.btn_drop = Button(row, self, "Simulate drop", self._simulate_drop, height=36)

        grid = frame(page)
        grid.pack(fill="x")
        self.slot_rows: dict[tuple[Level, int], dict] = {}
        self.level_headers: dict[Level, Label] = {}
        self.level_pills: dict[Level, Pill] = {}
        self.level_status: dict[Level, Label] = {}
        for ci, lv in enumerate(LEVELS):
            grid.columnconfigure(ci, weight=1, uniform="lv")
            card = Card(grid, self, pad=(14, 12))
            card.grid(row=0, column=ci, sticky="nsew", padx=(0 if ci == 0 else 6, 0 if ci == 2 else 6))
            head = frame(card.body)
            head.pack(fill="x", pady=(0, 8))
            Label(head, self, lv.value, self.f_title, p[lv.value.lower()]).pack(side="left")
            self.level_headers[lv] = Label(head, self, "", self.f_body, p["muted"])
            self.level_headers[lv].pack(side="left", padx=8)
            self.level_pills[lv] = Pill(head, self, "0 / 4", p["surface2"], p["muted"])
            self.level_pills[lv].pack(side="right")
            for i in range(REPLICATES):
                r = ctk.CTkFrame(card.body, fg_color="transparent", corner_radius=9)
                r.pack(fill="x", pady=1)
                n = Label(r, self, str(i + 1), self.f_caption, width=26, height=26, corner_radius=13)
                n.pack(side="left", padx=(5, 8), pady=4)
                wv = Label(r, self, "", self.f_mono, width=84, anchor="w")
                wv.pack(side="left")
                x = Label(r, self, "✕", self.f_small, p["red"], width=24, cursor="hand2")
                x.pack(side="right", padx=(0, 4))
                vol = Label(r, self, "", self.f_mono, p["muted"], anchor="w")
                vol.pack(side="left", padx=(6, 0))
                x.bind("<Button-1>", lambda _e, l=lv, k=i: self._clear_slot(l, k))
                for widget in (r, n, wv, vol):
                    widget.bind("<Button-1>", lambda _e, l=lv, k=i: self._edit_slot(l, k))
                    widget.configure(cursor="hand2")
                self.slot_rows[(lv, i)] = {"frame": r, "n": n, "w": wv, "v": vol, "x": x}
            status = Label(card.body, self, "", self.f_small, p["muted"], justify="left", anchor="nw",
                           height=52, wraplength=290)
            status.pack(fill="x", pady=(8, 0))
            self.level_status[lv] = status
        Label(page, self, "Click a line to type or correct its weight.", self.f_small, p["muted"]).pack(
            anchor="w", pady=(8, 0))
        return page

    def _page_result(self):
        p = self.p
        page = frame(self.content)

        foot = frame(page)
        foot.pack(side="bottom", fill="x", pady=(10, 0))
        self.btn_recal = Button(foot, self, "Recalibrate after adjustment", self._recalibrate)
        self.btn_recal.pack(side="left")
        Button(foot, self, "New calibration", self._new_calibration).pack(side="left", padx=8)
        self.btn_email = Button(foot, self, "E-mail", self._email, "primary", width=170, height=44)
        self.btn_email.pack(side="right")
        self.btn_add = Button(foot, self, "+  Next pipette", self._add_another_pipette, "success", width=140, height=44)
        self.btn_add.pack(side="right", padx=8)
        self.btn_pdf = Button(foot, self, "Save PDF", self._save_pdf, width=90, height=44)
        self.btn_pdf.pack(side="right")
        self.btn_print = Button(foot, self, "Print", self._print, width=70, height=44)
        self.btn_print.pack(side="right", padx=8)

        self.verdict_frame = ctk.CTkFrame(page, fg_color=p["surface2"], corner_radius=16)
        self.verdict_frame.pack(fill="x", pady=(0, 12))
        inner = frame(self.verdict_frame)
        inner.pack(fill="x", padx=22, pady=16)
        self.verdict_label = Label(inner, self, "", self.f_verdict)
        self.verdict_label.pack(side="left")
        self.verdict_sub = Label(inner, self, "", self.f_body, justify="left", anchor="w", wraplength=720)
        self.verdict_sub.pack(side="left", padx=(22, 0), fill="x", expand=True)

        grid = frame(page)
        grid.pack(fill="x")
        self.result_cards: dict[Level, dict] = {}
        for ci, lv in enumerate(LEVELS):
            grid.columnconfigure(ci, weight=1, uniform="res")
            card = Card(grid, self, pad=(16, 14))
            card.grid(row=0, column=ci, sticky="nsew", padx=(0 if ci == 0 else 6, 0 if ci == 2 else 6))
            head = frame(card.body)
            head.pack(fill="x")
            w: dict = {}
            Label(head, self, lv.value, self.f_title, p[lv.value.lower()]).pack(side="left")
            w["nominal"] = Label(head, self, "", self.f_body, p["muted"])
            w["nominal"].pack(side="left", padx=8)
            w["pill"] = Pill(head, self, "-", p["surface2"], p["muted"])
            w["pill"].pack(side="right")
            w["mean"] = Label(card.body, self, "-", self.f_mean)
            w["mean"].pack(anchor="w", pady=(8, 0))
            Label(card.body, self, "mean volume, µL", self.f_small, p["muted"]).pack(anchor="w", pady=(0, 10))
            for text, key in (("Systematic error", "sys"), ("Random error (SD)", "rnd")):
                r = frame(card.body)
                r.pack(fill="x", pady=(4, 0))
                Label(r, self, text, self.f_small, p["muted"]).pack(side="left")
                w[key + "_lim"] = Label(r, self, "", self.f_small, p["muted"])
                w[key + "_lim"].pack(side="right")
                w[key] = Label(card.body, self, "-", self.f_strong, anchor="w")
                w[key].pack(fill="x", pady=(2, 3))
                w[key + "_bar"] = ctk.CTkProgressBar(card.body, height=6, corner_radius=3, fg_color=p["surface2"],
                                                     progress_color=p["green"])
                w[key + "_bar"].set(0)
                w[key + "_bar"].pack(fill="x", pady=(0, 6))
            for text, key in (("Random error (%)", "cv"), ("Uncertainty (k=2)", "unc"), ("Accuracy", "acc")):
                r = frame(card.body)
                r.pack(fill="x", pady=2)
                Label(r, self, text, self.f_small, p["muted"], width=122, anchor="w").pack(side="left")
                w[key] = Label(r, self, "-", self.f_body, anchor="w")
                w[key].pack(side="left")
            w["weights"] = Label(card.body, self, "", self.f_mono_small, p["muted"], justify="left", anchor="w")
            w["weights"].pack(fill="x", pady=(8, 0))
            self.result_cards[lv] = w
        self._reset_results()
        return page

    def _reset_results(self, title="No results yet", text="Complete the 12 measurements or press Calculate.",
                       colour=None):
        p = self.p
        self.verdict_frame.configure(fg_color=p["surface2"])
        self.verdict_label.config(text=title, fg=colour or p["muted"])
        self.verdict_sub.config(text=text, fg=p["muted"])
        for w in self.result_cards.values():
            w["pill"].set("-", p["surface2"], p["muted"])
            for key in ("mean", "sys", "rnd", "cv", "unc", "acc"):
                w[key].config(text="-", fg=p["text"])
            for key in ("nominal", "sys_lim", "rnd_lim", "weights"):
                w[key].config(text="")
            w["sys_bar"].set(0)
            w["rnd_bar"].set(0)

    def _page_history(self):
        p, k = self.p, self.ui_scale
        page = frame(self.content)
        card = Card(page, self, "Calibration history", GENE_BLUE)
        card.pack(fill="both", expand=True)
        top = frame(card.body)
        top.pack(fill="x", pady=(0, 10))
        Label(top, self, "Search", self.f_small, p["muted"]).pack(side="left", padx=(0, 8))
        e = entry(top, self, self.v_search, 250)
        e.pack(side="left")
        e.bind("<KeyRelease>", lambda _e: self._refresh_history())
        ctk.CTkSegmentedButton(top, values=list(HISTORY_FILTERS), variable=self.v_filter, height=34, corner_radius=9,
                               font=self.f_small, fg_color=p["surface2"], unselected_color=p["surface2"],
                               unselected_hover_color=p["border"], selected_color=p["picked"],
                               selected_hover_color=p["picked"], text_color=p["text"],
                               command=lambda _v: self._refresh_history()).pack(side="left", padx=12)
        Button(top, self, "Send all due reminders", lambda: self._run_reminders(silent=False), height=36).pack(
            side="right")
        self.reminder_info = Label(top, self, "", self.f_small, p["muted"], wraplength=260)
        self.reminder_info.pack(side="right", padx=10)

        actions = frame(card.body)
        actions.pack(fill="x", pady=(0, 10))
        for text, command, kind in (("Continue customer", self._history_continue_customer, "success"),
                                    ("E-mail", self._history_email_selected, "primary"),
                                    ("Save PDFs", self._history_save_selected, "secondary"),
                                    ("Print", self._history_print_selected, "secondary"),
                                    ("Load into form", self._history_load, "secondary"),
                                    ("Edit customer", self._history_edit_customer, "secondary"),
                                    ("Reminders on / off", self._history_toggle_reminder, "secondary"),
                                    ("Send reminder now", self._history_send_reminder, "secondary")):
            Button(actions, self, text, command, kind, height=36).pack(side="left", padx=(0, 8))
        Button(actions, self, "Delete", self._history_delete, "danger", height=36).pack(side="right")

        Label(card.body, self, "Select one row, or several with Ctrl / Shift; the buttons apply to every selected "
              "row. Double-click opens the certificate.", self.f_small, p["muted"]).pack(side="bottom", anchor="w",
                                                                                      pady=(8, 0))
        cols = (("document", 180), ("date", 125), ("model", 65), ("serial", 100), ("customer", 150),
                ("contact", 110), ("email", 180), ("next", 90), ("reminder", 190))
        table = frame(card.body)
        table.pack(fill="both", expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self._badges = self._verdict_images()
        self.history_tree = ttk.Treeview(table, columns=[c for c, _ in cols], show="tree headings",
                                         selectmode="extended")
        self.history_tree.heading("#0", text="RESULT", anchor="w")
        self.history_tree.column("#0", width=round(92 * k), minwidth=round(92 * k), stretch=False)
        for c, w in cols:
            self.history_tree.heading(c, text=c.upper(), anchor="w")
            self.history_tree.column(c, width=round(w * k), minwidth=round(w * k * 0.7), anchor="w",
                                     stretch=c in ("customer", "email", "reminder"))
        look = dict(fg_color="transparent", button_color=p["border"], button_hover_color=p["muted"])
        vsb = ctk.CTkScrollbar(table, orientation="vertical", command=self.history_tree.yview, **look)
        hsb = ctk.CTkScrollbar(table, orientation="horizontal", command=self.history_tree.xview, **look)
        self.history_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        self.history_tree.tag_configure("muted", foreground=p["muted"])
        self.history_tree.bind("<Double-1>", self._history_open)
        return page

    def _history_open(self, event):
        """Double-click: show the certificate of that row as a PDF."""
        row = self.history_tree.identify_row(event.y)
        rec = self.history.get(int(row)) if row else None
        if not rec:
            return
        try:
            open_file(self._pdf_for_record(rec, Path(tempfile.mkdtemp(prefix="lifegene_view_"))))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Certificate", f"Could not open the certificate:\n{exc}", parent=self)

    # ------------------------------------------------------------------
    # Form logic
    # ------------------------------------------------------------------
    def spec(self) -> PipetteSpec:
        return resolve_catalogue_name(self.v_model.get())[0]

    def series(self) -> str:
        return resolve_catalogue_name(self.v_model.get())[1]

    def operator(self) -> str:
        return self.cfg.operator.strip() or DEFAULT_OPERATOR

    def _on_model_change(self, keep_tip: bool = False):
        if not self._ready("spec_info"):
            return
        s = self.spec()
        if not keep_tip:                       # a rebuild must not undo an edited tip
            self.v_tip.set(s.default_tip)
        self.spec_info.config(text=(
            f"Range {s.range_label.replace('uL', 'µL')}  ·  {s.channels} channel{'s' if s.channels > 1 else ''}  ·  "
            f"Test volumes {s.test_volumes[0]:g} / {s.test_volumes[1]:g} / {s.test_volumes[2]:g} µL  ·  "
            f"Limits: systematic error ± {s.sys_limit_ul:g} µL,  random error ≤ {s.rnd_limit_ul:g} µL"))
        for lv in LEVELS:
            self.level_headers[lv].config(text=f"{s.volume_for(lv):g} µL")
        self._refresh_sidebar()
        self._refresh_target()

    def _on_serial_change(self):
        if not self._ready("serial_info"):
            return
        # A different serial number typed after a finished calibration means the
        # next pipette of the same customer: keep the finished one for the e-mail
        # and start a new measurement, exactly like "Add another pipette".
        if (self.result is not None and self.current_record is not None and not self._loading
                and self.v_serial.get().strip() != self.current_record.serial_no.strip()):
            typed = self.v_serial.get()
            self._start_next_pipette(keep_serial=typed)
        rec = self.history.last_for_serial(self.v_serial.get())
        if rec:
            self.serial_info.config(text=f"Previous calibration of this serial: {rec.document_no} "
                                         f"on {rec.calibrated_at[:10]}  ({rec.verdict})")
        else:
            self.serial_info.config(text="")
        self._refresh_sidebar()

    def _on_date_change(self):
        try:
            d = parse_date(self.v_date.get())
        except ValueError:
            return
        if self._next_date_auto:
            self.v_next.set(add_months(d, self.cfg.next_calibration_months).strftime(DATE_FMT))
        self._refresh_sidebar()

    def _environment(self) -> Environment:
        try:
            env = Environment(float(self.v_temp.get()), float(self.v_hum.get()), float(self.v_press.get()),
                              float(self.v_air.get()))
        except ValueError:
            raise ValueError("Temperatures, humidity and pressure must be numbers.") from None
        env.validate()
        return env

    def _update_env_readout(self):
        if not self._ready("env_readout"):
            return
        try:
            env = self._environment()
        except ValueError:
            self.env_readout.config(text="Enter valid temperatures, humidity and pressure.", fg=self.p["red"])
            return
        self.env_readout.config(fg=self.p["muted"], text=(
            f"Z factor {z_factor(env):.5f} µL/mg   ·   water density {water_density(env.temperature_c):.3f} kg/m³   ·   "
            f"air density {air_density(env.air_t, env.humidity_pct, env.pressure_hpa):.4f} kg/m³"))
        self._refresh_slots()

    # ------------------------------------------------------------------
    # Balance
    # ------------------------------------------------------------------
    def _toggle_connect(self):
        if self._connecting:
            return
        if self.scale and self.scale.connected:
            self.scale.disconnect()
            self.scale = None
            self._refresh_scale_widgets()
            return
        self._connect(silent=False)

    def _connect(self, silent: bool):
        """Open the balance connection on a worker thread; *silent* suppresses
        the error dialog (used for the automatic connection at start-up)."""
        try:
            if self.v_demo.get():
                scale: BaseScale = SimulatedScale(poll_interval=self.cfg.poll_interval_s)
            else:
                scale = RadwagScale(self.v_ip.get().strip(), int(self.v_port.get()), self.cfg.poll_interval_s)
        except ValueError:
            if not silent:
                messagebox.showerror("Balance", "The port must be a number.", parent=self)
            return
        self.cfg.scale_ip, self.cfg.demo_mode = self.v_ip.get().strip(), self.v_demo.get()
        self.cfg.scale_port = scale.port if isinstance(scale, RadwagScale) else self.cfg.scale_port
        self.cfg.save()
        self._connecting = True
        self._set_connecting_ui(True)

        def work():
            try:
                scale.connect()
                error = None
            except ScaleError as exc:
                error = str(exc)
            self.after(0, lambda: done(error))

        def done(error: str | None):
            self._connecting = False
            if error is None:
                self.scale = scale
                try:
                    self.scale.start_listening()
                except ScaleError as exc:
                    error = str(exc)
            if error is not None:
                log.warning("balance connection failed: %s", error)
                if not silent:
                    messagebox.showerror("Balance", error, parent=self)
            self._set_connecting_ui(False)
            self._refresh_scale_widgets()
            self._refresh_target()

        threading.Thread(target=work, name="balance-connect", daemon=True).start()

    def _set_connecting_ui(self, busy: bool):
        self.btn_connect.set_enabled(not busy)
        if busy:
            self.btn_connect.configure(text="Connecting...")
            self.scale_pill.set("●  Connecting...", self.p["surface2"], self.p["amber"])

    def _toggle_listen(self):
        if not self.scale or not self.scale.connected:
            return
        if self.scale.listening:
            self.scale.stop_listening()
        else:
            self.scale.start_listening()
        self._refresh_scale_widgets()

    def _scale_cmd(self, cmd: str):
        if not self.scale or not self.scale.connected:
            messagebox.showinfo("Balance", "Connect to the balance first.", parent=self)
            return
        try:
            getattr(self.scale, cmd)()
        except (ScaleError, OSError) as exc:
            messagebox.showerror("Balance", str(exc), parent=self)

    def _simulate_drop(self):
        if isinstance(self.scale, SimulatedScale):
            lv, _ = self._next_slot() or (Level.HIGH, 0)
            grams = self.spec().volume_for(lv) / 1000.0 / z_factor(self._safe_env())
            self.scale.add_drop(grams)

    def _safe_env(self) -> Environment:
        try:
            return self._environment()
        except ValueError:
            return Environment(self.cfg.default_temperature_c, self.cfg.default_humidity_pct,
                               self.cfg.default_pressure_hpa, self.cfg.default_air_temperature_c)

    def _poll_scale(self):
        if self.scale:
            reading = None
            try:
                while True:
                    reading = self.scale.readings.get_nowait()
                    if self.v_auto.get():
                        self._auto_capture(reading)
            except queue.Empty:
                pass
            if reading:
                self.last_reading = reading
                self._show_reading(reading)
            try:
                while True:
                    kind, msg = self.scale.events.get_nowait()
                    if kind == "error":
                        self._refresh_scale_widgets()
                        messagebox.showerror("Balance", msg, parent=self)
            except queue.Empty:
                pass
            if not self.scale.connected and self._pill_connected:
                self._refresh_scale_widgets()
        self.after(100, self._poll_scale)

    def _show_reading(self, r: Reading):
        p = self.p
        self.live_value.config(text=r.formatted(), fg=p["text"] if r.stable else p["amber"])
        self.live_raw.config(text=r.raw)
        self.live_stable.set("STABLE" if r.stable else "UNSTABLE", p["green"] if r.stable else p["amber"])

    def _refresh_scale_widgets(self):
        p = self.p
        connected = bool(self.scale and self.scale.connected)
        listening = bool(connected and self.scale.listening)
        demo = isinstance(self.scale, SimulatedScale)
        self._pill_connected = connected
        for b in (self.btn_zero, self.btn_tare, self.btn_save):
            b.set_enabled(connected)
        self.btn_drop.pack_forget()
        self.btn_connect.pack_forget()
        if demo and connected:
            self.btn_drop.pack(side="right", padx=(8, 0))
        if connected:
            label = "Simulator" if demo else f"Balance {self.scale.ip}"
            if listening:
                self.scale_pill.set(f"●  {label}", p["green_soft"], p["green"])
            else:
                self.scale_pill.set(f"●  {label} (paused)", p["surface2"], p["amber"])
        else:
            self.btn_connect.configure(text="Connect")
            self.btn_connect.pack(side="right", padx=(8, 0), before=self.scale_pill)
            self.scale_pill.set("●  Balance not connected", p["surface2"], p["muted"])
            self.live_stable.set("NO DATA", p["idle"])
            self.live_value.config(text="--.------", fg=p["muted"])
            self.live_raw.config(text="")

    # ------------------------------------------------------------------
    # Measurements
    # ------------------------------------------------------------------
    def _next_slot(self) -> tuple[Level, int] | None:
        for lv in LEVELS:
            if len(self.weights[lv]) < REPLICATES:
                return lv, len(self.weights[lv])
        return None

    def _on_enter(self, _event=None):
        if self.current_tab.get() != "Measure" or self.grab_current():
            return
        if isinstance(self.focus_get(), tk.Entry):
            return
        self._save_reading()

    def _on_shortcut(self, event):
        """Ctrl+N / E / R. Windows key codes are used so the shortcuts also
        work while the keyboard is switched to Hebrew."""
        if self.grab_current():                 # a dialog is open
            return
        actions = {"n": self._add_another_pipette, "e": self._email, "r": self._recalibrate}
        key = chr(event.keycode).lower() if sys.platform.startswith("win") else event.keysym.lower()
        if key in actions:
            actions[key]()

    def _expected_mass_g(self) -> float | None:
        slot = self._next_slot()
        if slot is None:
            return None
        return self.spec().volume_for(slot[0]) / 1000.0 / z_factor(self._safe_env())

    def _on_auto_toggle(self):
        self.cfg.auto_capture = self.v_auto.get()
        self.cfg.save()
        self._auto_run = []
        self._auto_armed = True
        if self._ready("live_hint"):
            self._refresh_auto_labels()

    def _refresh_auto_labels(self, status: str = "", colour: str | None = None,
                             progress: float = 0.0):
        p = self.p
        if self.v_auto.get():
            self.live_hint.config(text="dispense and wait, it is saved when stable")
        else:
            self.live_hint.config(text="press Enter to save the reading")
        if status != self.auto_status.cget("text"):
            log.info("auto-save: %s", status or "-")      # state changes only, for app.log
        self.auto_status.config(text=status, fg=colour or p["amber"])
        self.stable_bar.set(max(0.0, min(1.0, progress)))

    def _auto_capture(self, r: Reading):
        """Called for every reading while auto-save is on."""
        if not self._ready("auto_status"):
            return
        expected = self._expected_mass_g()
        if expected is None:                       # all slots full
            return
        min_capture = max(expected * AUTO_MIN_FRACTION, AUTO_MIN_ABS_G)
        rearm_below = max(expected * AUTO_REARM_FRACTION, AUTO_MIN_ABS_G * 0.5)
        value = r.value_g

        if not self._auto_armed:
            # wait for the tare to take effect / the pan to read ~0 again
            if abs(value) < rearm_below:
                self._auto_armed = True
                self._auto_run = []
                self._refresh_auto_labels("READY - waiting for the next drop")
            return

        if value < min_capture:
            self._auto_run = []
            self._auto_above_since = None
            self._refresh_auto_labels(f"READY - waiting for a drop (saves above {min_capture:.5f} g)")
            return

        # A run of readings counts as stable only if every reading in it stays
        # within the tolerance of the FIRST one (catches slow creep, not just
        # jumps). The tolerance follows the balance readability, not the volume.
        # Allowed spread of the window: 3 x readability plus 0.01 % of the mass.
        # For a 1 ug balance that is ~3 ug at 0.2 mg (P2) and ~100 ug at 1 g;
        # the old "10 x readability" floor was 5 % of a P2 drop and let a
        # still-creeping reading pass.
        readability_g = self.cfg.balance_readability_mg / 1000.0
        tolerance = 4 * readability_g + expected * 0.0001
        now = r.timestamp
        if self._auto_above_since is None:
            self._auto_above_since = now          # first reading above the capture threshold
        self._auto_recent = [x for x in self._auto_recent if now - x.timestamp <= 1.5] + [r]
        small = expected * 1000.0 < self.cfg.auto_small_mass_mg
        need = self.cfg.auto_stable_seconds_small if small else self.cfg.auto_stable_seconds
        unflagged_after = self.cfg.auto_unflagged_seconds_small if small else self.cfg.auto_unflagged_seconds
        if self._auto_run:
            values = [x.value_g for x in self._auto_run] + [value]
            spread = max(values) - min(values)
            if spread > tolerance:
                self._auto_run = []
                self._refresh_auto_labels(f"SETTLING - reading moved by {spread:.6f} g")
        self._auto_run.append(r)
        n = len(self._auto_run)
        span = self._auto_run[-1].timestamp - self._auto_run[0].timestamp
        flagged = r.stable and all(x.stable for x in self._auto_run)
        # Safety net for a noisy balance whose readings never stay inside the
        # strict band: once the drop has been on the pan for 3 x the required
        # window, the balance has flagged the last readings stable, and the
        # last 1.5 s stayed within three times the band, take the reading.
        on_pan = now - self._auto_above_since
        recent = self._auto_recent
        recent_ok = (len(recent) >= AUTO_STABLE_READINGS and all(x.stable for x in recent)
                     and max(x.value_g for x in recent) - min(x.value_g for x in recent) <= 3 * tolerance)
        noisy_ok = recent_ok and on_pan >= max(3 * need, unflagged_after)
        if noisy_ok and not (flagged and n >= AUTO_STABLE_READINGS and span >= need):
            log.info("auto-save: noisy readings, capturing on the balance flag after %.1f s on the pan", on_pan)
        if (flagged and n >= AUTO_STABLE_READINGS and span >= need) or span >= unflagged_after or noisy_ok:
            log.info("auto-save: capturing %.6f g after %d readings / %.1f s (expected %.6f g, small=%s, "
                     "tolerance %.6f g, balance flag stable=%s, raw=%r)",
                     value, n, span, expected, small, tolerance, r.stable, r.raw)
            self._auto_run = []
            self._auto_recent = []
            self._auto_above_since = None
            self._auto_armed = False
            self._commit_reading(value, auto=True)
        elif not r.stable:
            self._refresh_auto_labels(f"UNSTABLE (balance flag) - unchanged {span:.1f} s, saves at "
                                      f"{unflagged_after:.1f} s", progress=span / unflagged_after)
        else:
            self._refresh_auto_labels(f"STABLE  {span:.1f} / {need:.1f} s{'  (small volume)' if small else ''} ...",
                                      progress=span / need)

    @staticmethod
    def _parse_weight(text: str) -> float:
        """Accept '0.019946', '0,019946', '19.946 mg' or '0.019946 g'."""
        t = text.strip().lower().replace(",", ".")
        factor = 1.0
        if t.endswith("mg"):
            factor, t = 1e-3, t[:-2]
        elif t.endswith("g"):
            t = t[:-1]
        value = float(t) * factor
        if not (0.0 <= value < 100.0):
            raise ValueError("out of range")
        return value

    def _save_manual(self):
        """Weight typed in the manual field goes into the next free slot."""
        text = self.v_manual.get()
        if not text.strip():
            self.manual_entry.focus_set()
            return
        try:
            value = self._parse_weight(text)
        except ValueError:
            messagebox.showwarning("Manual weight", f"'{text}' is not a valid weight in grams (e.g. 0.019946).",
                                   parent=self)
            return
        if self._next_slot() is None:
            messagebox.showinfo("Measurements", "All 12 measurements are recorded.", parent=self)
            return
        self.v_manual.set("")
        self._auto_armed, self._auto_run = False, []
        self._commit_reading(value, auto=False, tare=bool(self.scale and self.scale.connected))
        self.manual_entry.focus_set()

    def _edit_slot(self, lv: Level, idx: int):
        """Type or correct the weight of one slot (click on the row)."""
        current = self.weights[lv][idx] if idx < len(self.weights[lv]) else None
        if current is None and idx > len(self.weights[lv]):
            messagebox.showinfo("Measurements", f"Fill {lv.value} #{len(self.weights[lv]) + 1} first.", parent=self)
            return
        text = simpledialog.askstring(
            "Weight", f"{lv.value} #{idx + 1}  -  weight in grams:",
            initialvalue=f"{current:.6f}" if current is not None else "", parent=self)
        if text is None:
            return
        try:
            value = self._parse_weight(text)
        except ValueError:
            messagebox.showwarning("Weight", f"'{text}' is not a valid weight in grams (e.g. 0.019946).", parent=self)
            return
        if current is None:
            self._auto_armed, self._auto_run = False, []
            self._commit_reading(value, auto=False, tare=bool(self.scale and self.scale.connected))
        else:
            self.weights[lv][idx] = value
            self.result, self.pdf_path = None, None
            self._refresh_slots()
            self._refresh_output_buttons()
            self._refresh_auto_labels(f"CORRECTED {lv.value} #{idx + 1}:  {value:.6f} g", self.p["amber"])

    def _commit_reading(self, value: float, auto: bool, tare: bool = True):
        """Store *value* in the next slot, tare the balance, advance."""
        slot = self._next_slot()
        if slot is None:
            return
        lv, idx = slot
        self.weights[lv].append(value)
        try:
            if self.scale and tare:
                self.scale.tare()                # ready for the next drop
        except (ScaleError, OSError) as exc:
            log.warning("tare failed: %s", exc)
        if isinstance(self.scale, SimulatedScale):
            self.scale.target_g = self.scale._offset_g = 0.0
        self.last_reading = None
        self._refresh_slots()
        self._refresh_auto_labels(f"SAVED {lv.value} #{idx + 1}:  {value:.6f} g"
                                  + ("  (auto)" if auto else "  (manual)" if not tare or not self.last_reading else ""),
                                  self.p["green"], progress=1.0)
        if auto:
            self.bell()                      # audible confirmation, hands stay on the pipette
        if len(self.weights[lv]) == REPLICATES:
            try:
                z = z_factor(self._safe_env())
                if not evaluate_level(self.spec(), lv, self.weights[lv], z, self.cfg.balance_readability_mg).passed:
                    self.after(250, self.bell)     # second beep: this volume is out of limits
            except ValueError:
                pass
        if self._next_slot() is None:
            self.after(150, self._calculate)

    def _save_reading(self):
        if not self.last_reading or not self.scale or not self.scale.connected:
            messagebox.showinfo("Balance", "No reading from the balance yet.", parent=self)
            return
        slot = self._next_slot()
        if slot is None:
            messagebox.showinfo("Measurements", "All 12 measurements are recorded.", parent=self)
            return
        lv, _ = slot
        value = self.last_reading.value_g
        if value <= 0:
            if not messagebox.askyesno("Measurements", f"The reading is {value:+.6f} g. Save it anyway?",
                                       parent=self):
                return
        self._auto_armed = False
        self._auto_run = []
        self._commit_reading(value, auto=False)

    def _undo_last(self):
        for lv in reversed(LEVELS):
            if self.weights[lv]:
                self.weights[lv].pop()
                break
        self._refresh_slots()

    def _clear_slot(self, lv: Level, idx: int):
        if idx < len(self.weights[lv]):
            del self.weights[lv][idx]
            self._refresh_slots()

    def _refresh_slots(self):
        if not self._ready("slot_rows"):
            return
        p = self.p
        nxt = self._next_slot()
        z = z_factor(self._safe_env())
        for lv in LEVELS:
            colour = p[lv.value.lower()]
            for i in range(REPLICATES):
                row = self.slot_rows[(lv, i)]
                filled, active = i < len(self.weights[lv]), nxt == (lv, i)
                w = self.weights[lv][i] if filled else 0.0
                row["w"].config(text=f"{w:.6f}" if filled else "")
                row["v"].config(text=f"{w * 1000 * z:.3f} µL" if filled else "")
                row["x"].config(text="✕" if filled else "")
                row["frame"].configure(fg_color=p["active"] if active else "transparent")
                row["n"].config(bg=colour if filled else p["surface"] if active else p["surface2"],
                                fg=("#ffffff" if self.cfg.theme == "light" else p["bg"]) if filled else
                                colour if active else p["muted"])
        self._refresh_level_status(z)
        self._refresh_target()
        self._refresh_steps()
        self._refresh_sidebar()

    def _refresh_level_status(self, z: float):
        """Live verdict per test volume: as soon as a volume has its 4 weights
        its systematic and random error are checked against the limits and
        shown in the card (green PASS / red FAIL); with 2-3 weights a
        provisional mean and SD are shown in grey."""
        p = self.p
        spec = self.spec()
        for lv in LEVELS:
            lbl = self.level_status.get(lv)
            if lbl is None:
                continue
            ws = self.weights[lv]
            pill = self.level_pills[lv]
            pill.set(f"{len(ws)} / {REPLICATES}", p["surface2"], p["muted"])
            lbl.config(text="", fg=p["muted"])
            if len(ws) < 2:
                continue
            try:
                res = evaluate_level(spec, lv, ws, z, self.cfg.balance_readability_mg)
            except ValueError:
                continue
            if len(ws) < REPLICATES:
                lbl.config(text=(f"so far: mean {res.mean_ul:.3f} µL\n"
                                 f"systematic {res.systematic_error_ul:+.3f} µL,  SD {res.random_error_ul:.3f} µL"))
                continue
            ok = res.passed
            pill.set("PASS" if ok else "FAIL", PALETTES["light"]["green" if ok else "red"])
            lbl.config(fg=p["green"] if ok else p["red"], text=(
                f"mean {res.mean_ul:.3f} µL\n"
                f"systematic {res.systematic_error_ul:+.3f} (limit ± {res.sys_limit_ul:g})"
                f"{'' if res.systematic_pass else '  OUT OF LIMIT'}\n"
                f"random {res.random_error_ul:.3f} (limit ≤ {res.rnd_limit_ul:g})"
                f"{'' if res.random_pass else '  OUT OF LIMIT'}"))

    def _refresh_target(self):
        if not self._ready("live_target"):
            return
        nxt = self._next_slot()
        if nxt is None:
            self.live_target.config(text="All 12 recorded", fg=self.p["green"])
        else:
            lv, i = nxt
            self.live_target.config(text=f"{lv.value} #{i + 1}   {self.spec().volume_for(lv):g} µL",
                                    fg=self.p[lv.value.lower()])

    # ------------------------------------------------------------------
    # Calculation & output
    # ------------------------------------------------------------------
    def _certificate_info(self) -> CertificateInfo:
        cal = parse_date(self.v_date.get())
        nxt = parse_date(self.v_next.get())
        if nxt <= cal:
            raise ValueError("Next calibration must be after the calibration date.")
        if not self.v_doc.get().strip():
            raise ValueError("Document number is required.")
        return CertificateInfo(
            document_no=self.v_doc.get().strip(), calibration_date=cal, next_calibration_date=nxt,
            serial_no=self.v_serial.get().strip(), tip=self.v_tip.get().strip(),
            operator=self.operator(), balance_id=self.v_balance.get().strip(),
            place=self.cfg.place_of_calibration, comments=self.v_comments.get(),
            series=self.series(), procedure=self.cfg.procedure, logo_path=self._logo_path(),
            signature_path=self._signature_path(), signer_name=self.cfg.signer_name,
            customer=self.v_customer.get().strip(),
            as_found_document=self.recal_of.document_no if self.recal_of else "",
            as_found_verdict=self.recal_of.verdict if self.recal_of else "")

    def _calculate(self):
        try:
            if not self.v_serial.get().strip():
                raise ValueError("Please enter the pipette serial number (Details step).")
            env = self._environment()
            info = self._certificate_info()
            result = evaluate(self.spec(), env, self.weights, self.cfg.balance_readability_mg)
        except ValueError as exc:
            messagebox.showwarning("Cannot calculate", str(exc), parent=self)
            return
        self.result, self.pdf_path = result, None
        self._show_results(result)
        self._store_record(info, result)
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._show_tab("Result")

    def _store_record(self, info: CertificateInfo, result: CalibrationResult):
        payload = {
            "model": result.spec.model, "series": info.series, "serial_no": info.serial_no, "tip": info.tip,
            "document_no": info.document_no, "calibration_date": info.calibration_date.isoformat(),
            "next_calibration_date": info.next_calibration_date.isoformat(),
            "operator": info.operator, "balance_id": info.balance_id, "place": info.place,
            "comments": info.comments, "procedure": info.procedure,
            "balance_readability_mg": result.balance_readability_mg,
            "environment": {"temperature_c": result.environment.temperature_c,
                            "humidity_pct": result.environment.humidity_pct,
                            "pressure_hpa": result.environment.pressure_hpa,
                            "air_temperature_c": result.environment.air_t},
            "weights_g": {lv.value: list(result.level(lv).weights_g) for lv in LEVELS},
            "z": result.z, "verdict": result.verdict,
        }
        payload["customer"] = self.v_customer.get().strip()
        payload["contact_name"] = self.v_contact.get().strip()
        payload["customer_email"] = self.v_customer_email.get().strip()
        rec = CalibrationRecord(info.document_no, now_iso(), result.spec.model, info.serial_no,
                                info.tip, result.verdict, info.operator, payload,
                                customer=payload["customer"], customer_email=payload["customer_email"],
                                next_calibration=info.next_calibration_date.isoformat(),
                                no_reminder=self.v_no_reminder.get(), contact_name=payload["contact_name"])
        if self.recal_of:
            payload["as_found_document"] = self.recal_of.document_no
            payload["as_found_verdict"] = self.recal_of.verdict
        try:
            existing = self.history.get_by_document(rec.document_no)
            if existing is None:
                self.history.add(rec)
            elif (self.current_record and existing.id == self.current_record.id) or \
                    existing.serial_no.strip() == rec.serial_no.strip():
                # the same pipette calculated again: overwrite its record
                self.history.replace(rec)
            else:
                # the number belongs to another pipette: take the next free number instead
                rec.document_no = self.history.next_document_number()
                payload["document_no"] = rec.document_no
                self.v_doc.set(rec.document_no)
                self.history.add(rec)
                log.info("document number was taken by %s - stored as %s", existing.serial_no, rec.document_no)
            self.current_record = rec
            self._refresh_sidebar()
            if self.recal_of and self.recal_of.id is not None:
                self.history.mark_superseded(self.recal_of.id, rec.document_no)
                # keep self.recal_of: Save PDF / Print of this result still need the as-found line
        except Exception as exc:  # noqa: BLE001 - duplicate document number etc.
            log.warning("history: %s", exc)
            messagebox.showwarning("History", f"The calibration was not stored in the history:\n{exc}\n\n"
                                              "Use a different document number and calculate again "
                                              "if you want it recorded.", parent=self)

    def _show_results(self, result: CalibrationResult):
        p = self.p
        ok = result.passed
        self.verdict_frame.configure(fg_color=p["green_soft"] if ok else p["red_soft"])
        self.verdict_label.config(text=result.verdict, fg=p["green"] if ok else p["red"])
        failed = [lv.level.value for lv in result.levels if not lv.passed]
        self.verdict_sub.config(fg=p["text"], text=(
            f"Gilson {full_model_name(result.spec, self.series())}   ·   S/N {self.v_serial.get().strip()}   ·   "
            f"{self.v_doc.get().strip()}\n"
            + ("All test volumes are within the acceptance limits." if ok else
               f"Out of limits at: {', '.join(failed)}. Adjust the pipette and press 'Recalibrate after adjustment'.")
            + f"  Next calibration {self.v_next.get()}."))
        for lv in result.levels:
            c = self.result_cards[lv.level]
            c["nominal"].config(text=f"{lv.nominal_ul:g} µL")
            c["pill"].set("PASS" if lv.passed else "FAIL", PALETTES["light"]["green" if lv.passed else "red"])
            c["mean"].config(text=f"{lv.mean_ul:.3f}")
            for key, value, limit, good, text, lim in (
                    ("sys", abs(lv.systematic_error_ul), lv.sys_limit_ul, lv.systematic_pass,
                     f"{lv.systematic_error_ul:+.3f} µL   ({lv.systematic_error_pct:+.2f} %)",
                     f"limit ± {lv.sys_limit_ul:g} µL"),
                    ("rnd", lv.random_error_ul, lv.rnd_limit_ul, lv.random_pass, f"{lv.random_error_ul:.3f} µL",
                     f"limit ≤ {lv.rnd_limit_ul:g} µL")):
                colour = p["green"] if good else p["red"]
                c[key].config(text=text, fg=colour)
                c[key + "_lim"].config(text=lim)
                c[key + "_bar"].configure(progress_color=colour)
                c[key + "_bar"].set(min(1.0, value / limit) if limit else 0)
            c["cv"].config(text=f"{lv.random_error_pct:.2f} %   (CV {lv.cv_pct:.2f} %)")
            c["unc"].config(text=f"± {lv.uncertainty_ul:.3f} µL")
            c["acc"].config(text=f"{lv.accuracy_pct:.2f} %")
            c["weights"].config(text="\n".join(f"{w:.6f} g  {v:.3f} µL" for w, v in zip(lv.weights_g, lv.volumes_ul)))

    def _ensure_pdf(self) -> Path | None:
        """Return a PDF path for print/e-mail, generating a temporary one if needed."""
        if not self.result:
            messagebox.showinfo("Certificate", "Calculate the results first.", parent=self)
            return None
        if self.pdf_path and self.pdf_path.exists():
            return self.pdf_path
        try:
            info = self._certificate_info()
            tmp = Path(tempfile.gettempdir()) / default_filename(info, self.result.spec.model)
            build_certificate(tmp, info, self.result)
            return tmp
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Certificate", f"Could not create the PDF:\n{exc}", parent=self)
            return None

    def _save_pdf(self):
        if not self.result:
            messagebox.showinfo("Certificate", "Calculate the results first.", parent=self)
            return
        try:
            info = self._certificate_info()
        except ValueError as exc:
            messagebox.showwarning("Certificate", str(exc), parent=self)
            return
        initial_dir = self.cfg.pdf_folder or str(Path.home() / "Documents")
        records = self._batch_records()
        if len(records) > 1:
            folder = filedialog.askdirectory(parent=self, title=f"Folder for the {len(records)} certificates",
                                             initialdir=initial_dir)
            if not folder:
                return
            try:
                paths = [self._pdf_for_record(rec, Path(folder)) for rec in records]
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Certificate", f"Could not create the PDFs:\n{exc}", parent=self)
                return
            self.pdf_path = paths[-1]
            self.cfg.pdf_folder = folder
            self.cfg.save()
            messagebox.showinfo("Certificate", f"Saved {len(paths)} certificates in:\n{folder}", parent=self)
            return
        target = filedialog.asksaveasfilename(
            parent=self, title="Save calibration certificate", defaultextension=".pdf",
            filetypes=[("PDF", "*.pdf")], initialdir=initial_dir,
            initialfile=default_filename(info, self.result.spec.model))
        if not target:
            return
        try:
            self.pdf_path = build_certificate(target, info, self.result)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Certificate", f"Could not create the PDF:\n{exc}", parent=self)
            return
        self.cfg.pdf_folder = str(Path(target).parent)
        self.cfg.save()
        if messagebox.askyesno("Certificate", f"Saved:\n{target}\n\nOpen it now?", parent=self):
            open_file(self.pdf_path)

    def _print(self):
        records = self._batch_records()
        if len(records) > 1:
            folder = Path(tempfile.mkdtemp(prefix="lifegene_print_"))
            try:
                for rec in records:
                    print_file(self._pdf_for_record(rec, folder))
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Print", str(exc), parent=self)
            return
        path = self._ensure_pdf()
        if path:
            try:
                print_file(path)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Print", str(exc), parent=self)

    def _email(self):
        records = self._batch_records()
        if not records:
            messagebox.showinfo("Email", "Calculate the results first.", parent=self)
            return
        to = self.v_customer_email.get().strip() or self.cfg.email_to
        customer = self.v_customer.get().strip()
        contact = self.v_contact.get().strip() or customer
        if self._email_records(records, to, customer, contact):
            self.batch = []
            self._refresh_output_buttons()

    def _email_records(self, records: list[CalibrationRecord], to: str, customer: str, contact: str) -> bool:
        """One e-mail with one PDF per record. Returns True when the message was created."""
        folder = Path(tempfile.mkdtemp(prefix="lifegene_cert_"))
        try:
            paths = [self._pdf_for_record(rec, folder) for rec in records]
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Email", f"Could not create the PDF(s):\n{exc}", parent=self)
            return False
        subject, body, html = certificate_email(records, contact, customer, self.cfg.email_cc or "info@lifegene.co.il")
        try:
            msg = compose_email(to, subject, body, paths, cc=self.cfg.email_cc, html=html)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Email", str(exc), parent=self)
            return False
        messagebox.showinfo("Email", msg, parent=self)
        return True

    # ---- continue a customer's batch later / e-mail from the history ----------
    def _history_continue_customer(self):
        """Pick up a customer again: the selected calibrations (or all of that
        customer's calibrations of the same day) go into the e-mail batch, the
        customer details fill the form, and the next pipette can be measured.
        Email then sends the earlier and the new certificates together."""
        ids = self._selected_ids()
        if not ids:
            return
        records = [r for r in (self.history.get(i) for i in ids) if r]
        if len(records) == 1:
            same_day = self.history.same_customer_same_day(records[0])
            if len(same_day) > 1 and messagebox.askyesno(
                    "Continue customer", f"{records[0].customer or records[0].customer_email or 'This customer'} has "
                                         f"{len(same_day)} calibrations on {records[0].calibrated_at[:10]}.\n\n"
                                         "Include all of them in the e-mail batch?", parent=self):
                records = same_day
        records = [r for r in records if not r.payload.get("superseded_by")]
        if (any(self.weights.values()) or self.batch) and not messagebox.askyesno(
                "Continue customer", "Discard the current measurements / batch and continue with the selected "
                                     "customer?", parent=self):
            return
        first = records[0]
        self._loading = True
        self.v_customer.set(first.customer)
        self.v_contact.set(first.contact_name)
        self.v_customer_email.set(first.customer_email)
        self.v_no_reminder.set(False)
        self._loading = False
        self.batch = list(records)
        self.result, self.pdf_path, self.current_record, self.recal_of = None, None, None, None
        self.weights = {lv: [] for lv in LEVELS}
        self._auto_armed, self._auto_run, self._auto_above_since = True, [], None
        self._loading = True
        self.v_serial.set("")
        self._loading = False
        self.v_comments.set("")
        self.v_doc.set(self.history.next_document_number())
        self._reset_results()
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._refresh_auto_labels()
        names = ", ".join(f"{r.model} {r.serial_no or '-'}" for r in records)
        self._ask_next_pipette(f"{len(records)} certificate(s) already in the e-mail batch: {names}")

    def _selected_records(self) -> list[CalibrationRecord]:
        ids = self._selected_ids()
        return [r for r in (self.history.get(i) for i in ids) if r]

    def _history_email_selected(self):
        """E-mail the selected certificates in the standard customer message,
        one PDF each. Rows of several customers are sent as one message per
        customer (grouped by the e-mail address on record)."""
        records = self._selected_records()
        if not records:
            return
        groups: dict[str, list[CalibrationRecord]] = {}
        for r in records:
            groups.setdefault(r.customer_email.strip().lower(), []).append(r)
        if len(groups) > 1 and not messagebox.askyesno(
                "Email", f"The {len(records)} selected certificates belong to {len(groups)} different customer "
                         "addresses. Send one e-mail per customer?", parent=self):
            return
        for email, recs in groups.items():
            first = recs[0]
            to = email
            if not to:
                names = ", ".join(f"{r.model} {r.serial_no or '-'}" for r in recs)
                to = simpledialog.askstring("Email", f"No customer e-mail on record for:\n{names}\n\nSend to:",
                                            parent=self) or ""
                if not to.strip():
                    continue
            contact = first.contact_name or first.customer
            if len(groups) == 1 and not messagebox.askyesno(
                    "Email", f"Send {len(recs)} certificate(s) to {to}?", parent=self):
                return
            self._email_records(recs, to.strip(), first.customer, contact)

    def _history_save_selected(self):
        """Save the selected certificates as PDF files into one folder."""
        records = self._selected_records()
        if not records:
            return
        initial_dir = self.cfg.pdf_folder or str(Path.home() / "Documents")
        if len(records) == 1:
            info, result = self._rebuild_from_record(records[0])
            target = filedialog.asksaveasfilename(
                parent=self, title="Save certificate", defaultextension=".pdf", filetypes=[("PDF", "*.pdf")],
                initialdir=initial_dir, initialfile=default_filename(info, result.spec.model))
            if not target:
                return
            folder, paths = Path(target).parent, [self._pdf_for_record(records[0], Path(target).parent)]
            if Path(target).name != paths[0].name:
                paths[0].replace(target)
                paths = [Path(target)]
        else:
            folder_s = filedialog.askdirectory(parent=self, title=f"Folder for the {len(records)} certificates",
                                               initialdir=initial_dir)
            if not folder_s:
                return
            folder = Path(folder_s)
            try:
                paths = [self._pdf_for_record(rec, folder) for rec in records]
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Save PDFs", f"Could not create the PDFs:\n{exc}", parent=self)
                return
        self.cfg.pdf_folder = str(folder)
        self.cfg.save()
        if messagebox.askyesno("Save PDFs", f"Saved {len(paths)} certificate(s) in:\n{folder}\n\nOpen the folder?",
                               parent=self):
            open_file(folder)

    def _history_print_selected(self):
        records = self._selected_records()
        if not records:
            return
        if not messagebox.askyesno("Print", f"Print {len(records)} certificate(s)?", parent=self):
            return
        folder = Path(tempfile.mkdtemp(prefix="lifegene_print_"))
        try:
            for rec in records:
                print_file(self._pdf_for_record(rec, folder))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Print", str(exc), parent=self)

    def _refresh_output_buttons(self):
        if not self._ready("btn_recal"):
            return
        have = self.result is not None
        for b in (self.btn_pdf, self.btn_print, self.btn_add, self.btn_recal):
            b.set_enabled(have)
        n = len(self._batch_records())
        self.btn_email.set_enabled(n > 0)
        self.btn_email.configure(text=f"E-mail {n} certificates" if n > 1 else "E-mail certificate")
        self._refresh_steps()
        self._refresh_batch()

    def _refresh_batch(self):
        """Sidebar: finished pipettes of this customer waiting for one e-mail."""
        if not self._ready("batch_box"):
            return
        for child in self.batch_box.winfo_children():
            child.destroy()
        records, p = self._batch_records(), self.p
        self.batch_box.configure(height=1)
        if not records:
            return
        Label(self.batch_box, self, f"{len(records)} certificate{'s' if len(records) > 1 else ''} ready to e-mail",
              self.f_small, p["green"]).pack(anchor="w", pady=(8, 4))
        for r in records[-4:]:
            Label(self.batch_box, self, f"{r.model}  ·  {r.serial_no or '-'}  ·  {r.verdict}", self.f_caption,
                  p["text"] if r.verdict == "PASS" else p["red"], fg_color=p["surface2"], corner_radius=8,
                  height=24).pack(anchor="w", pady=2)
        if len(records) > 4:
            Label(self.batch_box, self, f"and {len(records) - 4} more", self.f_small, p["muted"]).pack(anchor="w")
        Button(self.batch_box, self, "E-mail now", self._email, "primary", height=32).pack(fill="x", pady=(8, 0))

    # ---- several pipettes of one customer in one e-mail ------------------
    def _add_another_pipette(self):
        """Keep the finished calibration in the batch and start the next pipette
        for the same customer (same environment, new document number)."""
        if not self.result or not self.current_record:
            messagebox.showinfo("Batch", "Calculate the current pipette first.", parent=self)
            return
        self._start_next_pipette(keep_serial="")
        self._ask_next_pipette(f"{len(self.batch)} pipette(s) of this customer are kept for the e-mail.")

    def _ask_next_pipette(self, note: str = ""):
        """Small dialog for the next pipette of the same customer: model and
        serial number, then straight to the Measure step."""
        p = self.p
        win = Dialog(self, "Next pipette", self._asset("app.ico"))
        body = win.body
        customer = self.v_customer.get().strip() or self.v_customer_email.get().strip() or "the same customer"
        Label(body, self, f"Next pipette for {customer}", self.f_title).pack(anchor="w")
        if note:
            Label(body, self, note, self.f_small, p["muted"], wraplength=420, justify="left").pack(anchor="w",
                                                                                                  pady=(4, 0))
        model_var, serial_var = tk.StringVar(value=self.v_model.get()), tk.StringVar()
        Label(body, self, "Model", self.f_caption, p["muted"]).pack(anchor="w", pady=(14, 3))
        option_menu(body, self, model_var, [name for name, _, _ in CATALOGUE], 420).pack(fill="x")
        Label(body, self, "Serial number", self.f_caption, p["muted"]).pack(anchor="w", pady=(10, 3))
        serial = entry(body, self, serial_var, 420, on_enter=lambda: start())
        serial.pack(fill="x")
        msg = Label(body, self, "", self.f_small, p["red"])
        msg.pack(anchor="w", pady=(4, 0))

        def start(_event=None):
            serial = serial_var.get().strip()
            if not serial:
                msg.config(text="Enter the serial number.")
                return
            win.destroy()
            self._loading = True            # the serial-change automation must not run here
            self.v_model.set(model_var.get())
            self.v_serial.set(serial)
            self._loading = False
            self._refresh_sidebar()
            self._show_tab("Measure")
            if self.scale and self.scale.connected and not self.scale.listening:
                try:
                    self.scale.start_listening()
                    self._refresh_scale_widgets()
                except ScaleError:
                    pass
        btns = frame(body)
        btns.pack(anchor="e", pady=(10, 0))
        Button(btns, self, "Cancel", win.destroy).pack(side="left", padx=(0, 8))
        Button(btns, self, "Start measuring  ⏎", start, "success").pack(side="left")
        win.after(120, serial.focus_set)

    def _start_next_pipette(self, keep_serial: str):
        """Move the finished pipette into the e-mail batch and prepare the form
        for the next one of the same customer (customer, contact, e-mail and
        environment stay; weights, comments and document number are new)."""
        if self.current_record and self.current_record not in self.batch:
            self.batch.append(self.current_record)
        self.weights = {lv: [] for lv in LEVELS}
        self.result, self.pdf_path, self.current_record = None, None, None
        self.recal_of = None
        self._auto_armed, self._auto_run, self._auto_above_since = True, [], None
        if self.v_serial.get() != keep_serial:
            self.v_serial.set(keep_serial)
        self.v_comments.set("")
        self.v_doc.set(self.history.next_document_number())
        self._reset_results()
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._refresh_auto_labels()

    def _recalibrate(self):
        """The pipette just measured failed (or needs a repeat): keep everything
        about it, clear the 12 weights and measure again under a document
        number derived from the first one (…-R1). The first attempt stays in
        the history as the as-found result, marked as superseded."""
        if not self.result or not self.current_record:
            messagebox.showinfo("Recalibrate", "Calculate the current pipette first.", parent=self)
            return
        verdict = self.result.verdict
        if not messagebox.askyesno(
                "Recalibrate", f"Result of {self.current_record.document_no}: {verdict}.\n\n"
                               "Start a new measurement of the SAME pipette after adjustment?\n"
                               "The current result is kept in the history as the as-found result and "
                               "will not be used for reminders; the new certificate gets the number "
                               f"{self.history.recalibration_document_number(self.current_record.document_no)}.",
                parent=self, icon="question"):
            return
        self.recal_of = self.current_record
        if self.current_record in self.batch:
            self.batch.remove(self.current_record)
        self.v_doc.set(self.history.recalibration_document_number(self.current_record.document_no))
        self.weights = {lv: [] for lv in LEVELS}
        self.result, self.pdf_path, self.current_record = None, None, None
        self._auto_armed, self._auto_run, self._auto_above_since = True, [], None
        self._reset_results("Recalibration", f"As found: {verdict} ({self.recal_of.document_no}). Measure the 12 drops "
                            "again after adjusting the pipette.", self.p["amber"])
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._refresh_auto_labels()
        self._show_tab("Measure")

    def _batch_records(self) -> list[CalibrationRecord]:
        """Everything that goes into the e-mail: the batch plus the current result."""
        records = list(self.batch)
        if self.current_record and self.current_record not in records:
            records.append(self.current_record)
        return records

    def _pdf_for_record(self, rec: CalibrationRecord, folder: Path) -> Path:
        info, result = self._rebuild_from_record(rec)
        info.logo_path, info.signature_path = self._logo_path(), self._signature_path()
        info.signer_name = self.cfg.signer_name
        return build_certificate(folder / default_filename(info, result.spec.model), info, result)

    def _new_calibration(self):
        if (any(self.weights.values()) or self.batch) and not messagebox.askyesno(
                "New calibration", "Discard the current measurements" +
                (f" and the {len(self.batch)} pipette(s) waiting for an e-mail" if self.batch else "") +
                " and start a new calibration?", parent=self):
            return
        self.weights = {lv: [] for lv in LEVELS}
        self.result, self.pdf_path, self.current_record = None, None, None
        self.batch = []
        self.recal_of = None
        self._auto_armed, self._auto_run = True, []
        self._refresh_auto_labels()
        self.v_serial.set("")
        self.v_comments.set("")
        self.v_customer.set("")
        self.v_contact.set("")
        self.v_customer_email.set("")
        self.v_no_reminder.set(False)
        self.v_doc.set(self.history.next_document_number())
        today = date.today()
        self.v_date.set(today.strftime(DATE_FMT))
        self._next_date_auto = True
        self._on_date_change()
        self._reset_results()
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._show_tab("Details")

    def _refresh_sidebar(self):
        if not self._ready("side_labels"):
            return
        p, side = self.p, self.side_labels
        side["Customer"].config(text=self.v_customer.get().strip() or "-")
        side["Contact"].config(text=self.v_contact.get().strip() or "-")
        side["E-mail"].config(text=self.v_customer_email.get().strip() or "-")
        side["Document"].config(text=self.v_doc.get() or "-")
        side["Pipette"].config(text=f"Gilson {self.spec().model}")
        side["Serial"].config(text=self.v_serial.get().strip() or "-")
        side["Date"].config(text=self.v_date.get())
        side["Measured"].config(text=f"{sum(len(w) for w in self.weights.values())} of {REPLICATES * len(LEVELS)}")
        if self.result:
            side["Result"].config(text=self.result.verdict, fg=p["green"] if self.result.passed else p["red"])
        else:
            side["Result"].config(text="pending", fg=p["muted"])

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def _refresh_history(self):
        if not self._ready("history_tree"):
            return
        self.history_tree.delete(*self.history_tree.get_children())
        marks = self.history.reminder_marks()
        for rec in self.history.list(search=self.v_search.get()):
            if not self._history_filter(rec):
                continue
            mark = marks.get(rec.document_no)
            reminder = ""
            if mark:
                sent_at, sent_to = mark
                reminder = (f"skipped {sent_at[:10]}" if sent_to.startswith("not sent") else
                            f"sent {sent_at[:10]} to {sent_to.split(';')[0]}" + (" (manual)" if "(manual)" in sent_to else ""))
            if rec.payload.get("superseded_by"):
                reminder = f"as found - replaced by {rec.payload['superseded_by']}"
            elif rec.no_reminder:
                reminder = "OFF" + (f"  ({reminder})" if reminder else "")
            nxt = rec.next_calibration or rec.payload.get("next_calibration_date", "")
            try:
                nxt = parse_date(nxt).strftime(DATE_FMT) if nxt else ""
            except ValueError:
                pass
            self.history_tree.insert("", "end", iid=str(rec.id), image=self._badges.get(rec.verdict, ""),
                                     tags=("muted",) if rec.no_reminder else (),
                                     values=(rec.document_no, rec.calibrated_at[:16], rec.model, rec.serial_no,
                                             rec.customer, rec.contact_name, rec.customer_email, nxt,
                                             reminder))

    def _history_filter(self, rec: CalibrationRecord) -> bool:
        """The quick filters above the table."""
        choice, today = self.v_filter.get(), date.today()
        if choice == "Failed":
            return rec.verdict == "FAIL"
        try:
            if choice == "Last 7 days":
                return parse_date(rec.calibrated_at[:10]) >= today - timedelta(days=7)
            if choice == "Due soon":            # due within the reminder period, or overdue
                due = parse_date(rec.next_calibration or rec.payload.get("next_calibration_date", ""))
                return (due <= today + timedelta(days=self.cfg.reminder_days_before)
                        and not rec.payload.get("superseded_by"))
        except ValueError:
            return False
        return True

    def _run_reminders(self, silent: bool):
        """Send the recalibration reminder e-mail for pipettes due within the
        configured number of days. Runs at start-up and from the History screen."""
        try:
            n, msg = check_and_send(self.history, self.cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("reminder failed: %s", exc)
            if not silent:
                messagebox.showerror("Reminders", str(exc), parent=self)
            return
        if self._ready("reminder_info"):
            self.reminder_info.config(text=msg if n else "")
        if n or not silent:
            messagebox.showinfo("Reminders", msg, parent=self)

    def _selected_ids(self) -> list[int]:
        ids = [int(i) for i in self.history_tree.selection()]
        if not ids:
            messagebox.showinfo("History", "Select one or more calibrations first.", parent=self)
        return ids

    def _selected_record(self) -> CalibrationRecord | None:
        ids = self._selected_ids()
        if not ids:
            return None
        if len(ids) > 1:
            messagebox.showinfo("History", "Select a single calibration for this action.", parent=self)
            return None
        return self.history.get(ids[0])

    def _select_row(self, rec_id: int):
        if self.history_tree.exists(str(rec_id)):          # may be hidden by a filter
            self.history_tree.selection_add(str(rec_id))

    def _history_delete(self):
        ids = self._selected_ids()
        if not ids:
            return
        docs = [self.history_tree.item(str(i), "values")[0] for i in ids]
        shown = "\n".join(docs[:8]) + ("\n..." if len(docs) > 8 else "")
        if not messagebox.askyesno("Delete", f"Delete {len(ids)} calibration(s) from the history?\n\n{shown}\n\n"
                                             "This cannot be undone.", parent=self, icon="warning"):
            return
        n = self.history.delete(ids)
        if self.current_record and self.current_record.id in ids:
            self.current_record = None
        self.batch = [r for r in self.batch if r.id not in ids]
        self._refresh_history()
        self._refresh_output_buttons()
        messagebox.showinfo("Delete", f"{n} calibration(s) deleted.", parent=self)

    def _history_edit_customer(self):
        """Fill in or change customer, contact person and e-mail of the selected
        calibrations (all selected rows receive the same values; a field left
        empty keeps each row's current value)."""
        ids = self._selected_ids()
        if not ids:
            return
        first = self.history.get(ids[0])
        win = Dialog(self, "Edit customer details", self._asset("app.ico"))
        body, p = win.body, self.p
        Label(body, self, f"{len(ids)} calibration(s) selected" + (". Empty fields keep the current value."
              if len(ids) > 1 else ""), self.f_small, p["muted"]).pack(anchor="w", pady=(0, 6))
        vars_ = {}
        for label, key in (("Customer / company", "customer"), ("Contact person", "contact_name"),
                           ("Customer e-mail", "customer_email")):
            v = vars_[key] = tk.StringVar(value=getattr(first, key) if first and len(ids) == 1 else "")
            Label(body, self, label, self.f_caption, p["muted"]).pack(anchor="w", pady=(8, 3))
            entry(body, self, v, 380).pack(fill="x")

        def save():
            kw = {k: (v.get() if v.get().strip() else None) for k, v in vars_.items()}
            if len(ids) == 1:          # single row: allow clearing a field on purpose
                kw = {k: v.get() for k, v in vars_.items()}
            n = self.history.update_customer(ids, **kw)
            win.destroy()
            self._refresh_history()
            for i in ids:
                self._select_row(i)
            messagebox.showinfo("Edit customer", f"Customer details updated for {n} calibration(s).", parent=self)
        btns = frame(body)
        btns.pack(anchor="e", pady=(16, 0))
        Button(btns, self, "Cancel", win.destroy).pack(side="left", padx=(0, 8))
        Button(btns, self, "Save", save, "primary").pack(side="left")

    def _history_send_reminder(self):
        """Manual reminder for the selected calibrations: works even when
        reminders are switched off for them or were already sent."""
        ids = self._selected_ids()
        if not ids:
            return
        records = [r for r in (self.history.get(i) for i in ids) if r]
        missing = [r for r in records if not r.customer_email.strip()]
        override = ""
        if missing:
            override = simpledialog.askstring(
                "Send reminder", f"{len(missing)} of the selected calibration(s) have no customer e-mail.\n"
                                 "Enter the address to send ALL selected reminders to:", parent=self) or ""
            if not override.strip():
                return
        targets = sorted({(override or r.customer_email).strip().lower() for r in records})
        if not messagebox.askyesno("Send reminder", f"Send the recalibration reminder for {len(records)} pipette(s) "
                                                    f"to:\n{chr(10).join(targets)}\n\n(copy to "
                                                    f"{self.cfg.reminder_email_to or 'the office'})", parent=self):
            return
        try:
            msg = send_manual(self.history, self.cfg, records, email_override=override.strip())
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Send reminder", str(exc), parent=self)
            return
        self._refresh_history()
        messagebox.showinfo("Send reminder", msg, parent=self)

    def _history_toggle_reminder(self):
        ids = self._selected_ids()
        if not ids:
            return
        records = [self.history.get(i) for i in ids]
        # if any selected record still receives reminders, switch all off; otherwise switch all on
        turn_off = any(r and not r.no_reminder for r in records)
        self.history.set_no_reminder(ids, turn_off)
        self._refresh_history()
        for i in ids:
            self._select_row(i)
        messagebox.showinfo("Reminders", f"Recalibration reminders {'switched OFF' if turn_off else 'switched ON'} "
                                         f"for {len(ids)} calibration(s).", parent=self)

    @staticmethod
    def _rebuild_from_record(rec: CalibrationRecord) -> tuple[CertificateInfo, CalibrationResult]:
        pl = rec.payload
        env = Environment(**pl["environment"])
        weights = {lv: list(pl["weights_g"][lv.value]) for lv in LEVELS}
        spec, series = resolve_catalogue_name(pl["model"])
        series = pl.get("series", series)
        result = evaluate(spec, env, weights, pl.get("balance_readability_mg", 0.001))
        info = CertificateInfo(
            document_no=pl["document_no"], calibration_date=date.fromisoformat(pl["calibration_date"]),
            next_calibration_date=date.fromisoformat(pl["next_calibration_date"]),
            serial_no=pl["serial_no"], tip=pl["tip"], operator=pl.get("operator", ""),
            balance_id=pl.get("balance_id", ""), place=pl.get("place", ""), comments=pl.get("comments", ""),
            series=series, procedure=pl.get("procedure", ""), customer=pl.get("customer", ""),
            as_found_document=pl.get("as_found_document", ""), as_found_verdict=pl.get("as_found_verdict", ""))
        return info, result

    def _history_load(self):
        rec = self._selected_record()
        if not rec:
            return
        try:
            info, result = self._rebuild_from_record(rec)
        except (KeyError, ValueError) as exc:
            messagebox.showerror("History", f"This record cannot be loaded: {exc}", parent=self)
            return
        self._loading = True
        self.v_model.set(full_model_name(result.spec, info.series))
        self.v_tip.set(info.tip)
        self.v_serial.set(info.serial_no)
        self.v_doc.set(info.document_no)
        self.v_date.set(info.calibration_date.strftime(DATE_FMT))
        self.v_next.set(info.next_calibration_date.strftime(DATE_FMT))
        self.v_comments.set(info.comments)
        self.v_customer.set(rec.customer)
        self.v_contact.set(rec.contact_name)
        self.v_customer_email.set(rec.customer_email)
        self.v_no_reminder.set(rec.no_reminder)
        self.v_temp.set(f"{result.environment.temperature_c:g}")
        self.v_air.set(f"{result.environment.air_t:g}")
        self.v_hum.set(f"{result.environment.humidity_pct:g}")
        self.v_press.set(f"{result.environment.pressure_hpa:g}")
        self.v_balance.set(info.balance_id)
        self.weights = {lv: list(result.level(lv).weights_g) for lv in LEVELS}
        self.result, self.pdf_path, self.current_record = result, None, rec
        self._loading = False
        self._show_results(result)
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._show_tab("Result")

    # ------------------------------------------------------------------
    # Settings / theme / misc
    # ------------------------------------------------------------------
    def _open_balance_dialog(self):
        """Address, demo mode and connection control, behind the status pill."""
        win = Dialog(self, "Balance connection", self._asset("app.ico"))
        body, p = win.body, self.p
        connected = bool(self.scale and self.scale.connected)
        Label(body, self, "Balance connection", self.f_h).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
        for row, (text, var) in enumerate((("IP address", self.v_ip), ("Port", self.v_port)), 1):
            Label(body, self, text, self.f_small, p["muted"]).grid(row=row, column=0, sticky="w", pady=5, padx=(0, 16))
            entry(body, self, var, 220, mono=True).grid(row=row, column=1, sticky="ew", pady=5)
        switch(body, self, "Demo mode (no balance)", self.v_demo).grid(row=3, column=0, columnspan=2, sticky="w",
                                                                         pady=(8, 0))
        if connected:
            Label(body, self, "Disconnect first to use another address.", self.f_small, p["muted"]).grid(
                row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        btns = frame(body)
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(18, 0))

        def run(action):
            win.destroy()
            action()
        Button(btns, self, "Close", win.destroy).pack(side="left", padx=(0, 8))
        if connected:
            Button(btns, self, "Pause reading" if self.scale.listening else "Resume reading",
                   lambda: run(self._toggle_listen)).pack(side="left", padx=(0, 8))
        Button(btns, self, "Disconnect" if connected else "Connect", lambda: run(self._toggle_connect),
               "danger" if connected else "primary").pack(side="left")

    def _open_settings(self):
        p = self.p
        win = Dialog(self, "Settings", self._asset("app.ico"))
        fields = (
            ("Calibrated by (operator)", "operator", str),
            ("Signer name (next to the signature)", "signer_name", str),
            ("Default e-mail recipient (certificates)", "email_to", str),
            ("Office copy on certificate e-mails (CC)", "email_cc", str),
            ("Office copy on reminders (CC)", "reminder_email_to", str),
            ("Remind this many days before the due date", "reminder_days_before", int),
            ("Send reminders automatically", "reminder_auto_send", bool),
            ("Do not e-mail the same customer again within (days)", "reminder_repeat_days", int),
            ("Auto-save after stable for (s)", "auto_stable_seconds", float),
            ("Auto-save without stability flag after (s)", "auto_unflagged_seconds", float),
            ("Small volume below (mg)", "auto_small_mass_mg", float),
            ("Small volume: stable for (s)", "auto_stable_seconds_small", float),
            ("Small volume: without flag after (s)", "auto_unflagged_seconds_small", float),
            ("Place of calibration", "place_of_calibration", str),
            ("Standard / procedure (on certificate)", "procedure", str),
            ("Next calibration after (months)", "next_calibration_months", int),
            ("Balance readability (mg)", "balance_readability_mg", float),
            ("Balance poll interval (s)", "poll_interval_s", float),
            ("Connect to the balance at start-up", "auto_connect", bool),
            ("Start the program when Windows starts", "start_with_windows", bool),
            ("Default water temperature (°C)", "default_temperature_c", float),
            ("Default air temperature (°C)", "default_air_temperature_c", float),
            ("Default humidity (%)", "default_humidity_pct", float),
            ("Default pressure (hPa)", "default_pressure_hpa", float),
            ("PDF folder", "pdf_folder", str),
        )
        body = ctk.CTkScrollableFrame(win.body, width=640, height=520, fg_color="transparent")
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        dark = tk.BooleanVar(value=self.cfg.theme == "dark")
        switch(body, self, "Dark mode", dark).grid(row=0, column=1, sticky="w", pady=6)
        vars_: dict[str, tk.Variable] = {}
        for i, (label, key, typ) in enumerate(fields, 1):
            value = getattr(self.cfg, key)
            if typ is bool:
                vars_[key] = tk.BooleanVar(value=value)
                switch(body, self, label, vars_[key]).grid(row=i, column=1, sticky="w", pady=6)
                continue
            vars_[key] = tk.StringVar(value=str(value))
            Label(body, self, label, self.f_small, p["muted"]).grid(row=i, column=0, sticky="w", pady=4, padx=(0, 14))
            entry(body, self, vars_[key], 300).grid(row=i, column=1, sticky="ew", pady=4, padx=(0, 10))
        msg = Label(win.body, self, "", self.f_small, p["red"])
        msg.pack(anchor="w", pady=(8, 0))

        def save():
            try:
                values = {key: vars_[key].get() if typ is bool else typ(vars_[key].get().strip())
                          for _, key, typ in fields}
            except ValueError as exc:
                msg.config(text=f"Invalid value: {exc}")
                return
            for key, value in values.items():
                setattr(self.cfg, key, value)
            self.cfg.theme = "dark" if dark.get() else "light"
            self.p = PALETTES[self.cfg.theme]
            self.cfg.save()
            try:
                autostart.set_enabled(self.cfg.start_with_windows)
            except OSError as exc:
                messagebox.showwarning("Settings", f"Could not change the Windows start-up entry:\n{exc}", parent=self)
            win.destroy()
            self._build()
        btns = frame(win.body)
        btns.pack(anchor="e", pady=(8, 0))
        Button(btns, self, "Cancel", win.destroy).pack(side="left", padx=(0, 8))
        Button(btns, self, "Save", save, "primary").pack(side="left")

    @staticmethod
    def _resource_dirs() -> list[Path]:
        """Folders searched for assets: next to the EXE / script first, then the
        bundled package folder (PyInstaller unpacks it to sys._MEIPASS)."""
        dirs: list[Path] = []
        if getattr(sys, "frozen", False):
            dirs.append(Path(sys.executable).resolve().parent)
            dirs.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)))
        dirs.append(Path(__file__).resolve().parent.parent)
        dirs.append(Path.cwd())
        return dirs

    @classmethod
    def _asset(cls, *names: str) -> Path | None:
        for base in cls._resource_dirs():
            for name in names:
                for folder in (base / "assets", base):
                    candidate = folder / name
                    if candidate.exists():
                        return candidate
        return None

    @classmethod
    def _logo_path(cls) -> Path | None:
        return cls._asset("logo.png", "logo.jpg", "logo.jpeg")

    @classmethod
    def _signature_path(cls) -> Path | None:
        return cls._asset("signature.png", "signature.jpg", "signature.jpeg")

    def _load_logo(self):
        path = self._logo_path()
        if not path:
            return None
        try:
            from PIL import Image
            img = Image.open(path).convert("RGBA")
            return ctk.CTkImage(img, size=(max(1, round(img.width * 34 / img.height)), 34))
        except Exception as exc:  # noqa: BLE001 - PIL missing or unreadable file
            log.warning("logo not loaded: %s", exc)
            return None

    def _on_close(self):
        if self.scale:
            self.scale.disconnect()
        self.history.close()
        self.destroy()


def main() -> None:
    """Entry point. Logs to the console when there is one, otherwise (windowed
    EXE) to app.log in the per-user application-data folder."""
    from .storage import app_data_dir
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    try:
        handlers.append(logging.FileHandler(app_data_dir() / "app.log", encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        App().mainloop()
    except Exception:  # noqa: BLE001 - last-resort report for the windowed build
        log.exception("fatal error")
        try:
            messagebox.showerror(__app_name__, "The program stopped because of an unexpected error.\n"
                                 f"Details were written to {app_data_dir() / 'app.log'}")
        except tk.TclError:
            pass
        raise
