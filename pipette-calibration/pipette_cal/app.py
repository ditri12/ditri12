"""Tkinter desktop application.

Layout (follows the Claude Design mock-up from the original project):

    +------------------------------------------------------------------+
    | logo  Pipette Calibration           [scale status] [theme] [cfg] |
    | Setup | Environment | Measurements | Results | History           |
    +--------------------------------------------+---------------------+
    |  tab content (cards)                       |  sidebar: progress, |
    |                                            |  certificate, scale |
    +--------------------------------------------+---------------------+
    | [New calibration]          [Email] [Print] [Save PDF] [Calculate]|
    +------------------------------------------------------------------+

All balance I/O happens on a worker thread (see scale.py); the GUI only
drains queues from the Tk event loop.
"""
from __future__ import annotations

import logging
import queue
import sys
import tempfile
import threading
import tkinter as tk
import tkinter.font as tkfont
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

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

log = logging.getLogger(__name__)

TABS = ("Setup", "Environment", "Measurements", "Results", "History")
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

PALETTES = {
    "dark": dict(bg="#0f172a", surface="#1e293b", surface2="#273449", border="#334155",
                 text="#e2e8f0", muted="#94a3b8", accent="#3b82f6", accent_text="#ffffff",
                 green="#22c55e", red="#ef4444", amber="#f59e0b", entry="#0b1220",
                 low="#3b82f6", mid="#06b6d4", high="#8b5cf6", header="#0b1220"),
    "light": dict(bg="#f1f5f9", surface="#ffffff", surface2="#f8fafc", border="#e2e8f0",
                  text="#0f172a", muted="#64748b", accent="#2563eb", accent_text="#ffffff",
                  green="#16a34a", red="#dc2626", amber="#d97706", entry="#ffffff",
                  low="#2563eb", mid="#0891b2", high="#7c3aed", header="#0f172a"),
}


def _parse_bool(text: str) -> bool:
    t = text.strip().lower()
    if t in ("yes", "y", "true", "1", "on", "כן"):
        return True
    if t in ("no", "n", "false", "0", "off", "לא"):
        return False
    raise ValueError(f"expected yes or no, got {text!r}")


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


def pick_font(candidates: tuple[str, ...], fallback: str) -> str:
    families = set(tkfont.families())
    for name in candidates:
        if name in families:
            return name
    return fallback


# ---------------------------------------------------------------------------
# Small reusable widgets
# ---------------------------------------------------------------------------
class Card(tk.Frame):
    """White/dark card with a coloured accent bar on the left and a title."""

    def __init__(self, master, app: "App", title: str, accent: str | None = None, **kw):
        p = app.p
        super().__init__(master, bg=p["surface"], highlightbackground=p["border"],
                         highlightthickness=1, bd=0, **kw)
        bar = tk.Frame(self, bg=accent or p["accent"], width=4)
        bar.pack(side="left", fill="y")
        inner = tk.Frame(self, bg=p["surface"])
        inner.pack(side="left", fill="both", expand=True, padx=14, pady=10)
        if title:
            tk.Label(inner, text=title.upper(), bg=p["surface"], fg=p["muted"],
                     font=app.f_caption).pack(anchor="w", pady=(0, 6))
        self.body = tk.Frame(inner, bg=p["surface"])
        self.body.pack(fill="both", expand=True)


class Button(tk.Label):
    """Flat button with hover effect (tk.Button ignores colours on Windows)."""

    def __init__(self, master, app: "App", text: str, command, kind: str = "secondary",
                 width: int | None = None, **kw):
        p = app.p
        colours = {
            "primary": (p["accent"], p["accent_text"], "#1d4ed8"),
            "secondary": (p["surface2"], p["text"], p["border"]),
            "success": (p["green"], "#ffffff", "#15803d"),
            "danger": (p["red"], "#ffffff", "#b91c1c"),
            "ghost": (p["surface"], p["muted"], p["surface2"]),
        }[kind]
        self._bg, self._fg, self._hover = colours
        super().__init__(master, text=text, bg=self._bg, fg=self._fg, font=app.f_button,
                         padx=14, pady=7, cursor="hand2", width=width, **kw)
        self._command = command
        self._enabled = True
        self.bind("<Enter>", lambda e: self._enabled and self.config(bg=self._hover))
        self.bind("<Leave>", lambda e: self._enabled and self.config(bg=self._bg))
        self.bind("<Button-1>", self._click)

    def _click(self, _event=None):
        if self._enabled and self._command:
            self._command()

    def set_enabled(self, enabled: bool):
        self._enabled = enabled
        self.config(bg=self._bg if enabled else self._hover, cursor="hand2" if enabled else "arrow",
                    fg=self._fg if enabled else "#9ca3af")


class Pill(tk.Label):
    def __init__(self, master, app: "App", text: str, colour: str, **kw):
        super().__init__(master, text=text, bg=colour, fg="#ffffff", font=app.f_caption,
                         padx=10, pady=3, **kw)

    def set(self, text: str, colour: str):
        self.config(text=text, bg=colour)


# ---------------------------------------------------------------------------
# Main application
# ---------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self, config: AppConfig | None = None, history: History | None = None):
        super().__init__()
        self.cfg = config or AppConfig.load()
        self.history = history or History()
        self.p = PALETTES[self.cfg.theme if self.cfg.theme in PALETTES else "dark"]

        self.title(f"{__app_name__} v{__version__}")
        self.minsize(1180, 740)
        icon = self._asset("app.ico")
        if icon and sys.platform.startswith("win"):
            try:
                self.iconbitmap(default=str(icon))
            except tk.TclError:
                pass
        try:
            self.state("zoomed")            # Windows: open maximised
        except tk.TclError:
            self.attributes("-zoomed", True) if self.tk.call("tk", "windowingsystem") == "x11" \
                else self.geometry("1280x800")

        ui = pick_font(("Segoe UI", "Helvetica Neue", "DejaVu Sans", "Liberation Sans"), "TkDefaultFont")
        mono = pick_font(("Consolas", "Cascadia Mono", "DejaVu Sans Mono", "Liberation Mono"), "TkFixedFont")
        self.f_title = tkfont.Font(family=ui, size=15, weight="bold")
        self.f_h = tkfont.Font(family=ui, size=11, weight="bold")
        self.f_body = tkfont.Font(family=ui, size=10)
        self.f_small = tkfont.Font(family=ui, size=9)
        self.f_caption = tkfont.Font(family=ui, size=8, weight="bold")
        self.f_button = tkfont.Font(family=ui, size=10, weight="bold")
        self.f_mono = tkfont.Font(family=mono, size=10)
        self.f_display = tkfont.Font(family=mono, size=38, weight="bold")
        self.f_verdict = tkfont.Font(family=ui, size=26, weight="bold")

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
        self.current_tab = tk.StringVar(value=TABS[0])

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
        self.v_manual = tk.StringVar()

        self.v_model.trace_add("write", lambda *_: self._on_model_change())
        self.v_serial.trace_add("write", lambda *_: self._on_serial_change())
        for v in (self.v_temp, self.v_air, self.v_hum, self.v_press):
            v.trace_add("write", lambda *_: self._update_env_readout())

        self._build()
        self.bind_all("<Return>", self._on_enter)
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

    # ------------------------------------------------------------------
    # Building the UI
    # ------------------------------------------------------------------
    _PAGE_WIDGETS = ("spec_info", "serial_info", "env_readout", "live_hint", "auto_status", "slot_rows",
                     "live_target", "batch_info", "side_labels", "history_tree", "reminder_info")

    def _ready(self, name: str) -> bool:
        """True when the page widget *name* exists and has not been destroyed
        by a rebuild (theme change / settings)."""
        return getattr(self, name, None) is not None

    def _build(self):
        p = self.p
        self.configure(bg=p["bg"])
        self._style_ttk()
        for name in self._PAGE_WIDGETS:          # forget widgets of the previous build
            setattr(self, name, None)
        for child in list(self.winfo_children()):
            child.destroy()
        self._build_header()
        self._build_tabbar()
        body = tk.Frame(self, bg=p["bg"])
        body.pack(fill="both", expand=True, padx=18, pady=(10, 6))
        # the sidebar is packed first so it always keeps its width; the
        # content area receives whatever is left.
        self.sidebar = tk.Frame(body, bg=p["bg"], width=290)
        self.sidebar.pack(side="right", fill="y", padx=(16, 0))
        self.sidebar.pack_propagate(False)
        self.content = tk.Frame(body, bg=p["bg"])
        self.content.pack(side="left", fill="both", expand=True)
        self._build_sidebar()
        self._build_footer()
        self.pages = {
            "Setup": self._page_setup(), "Environment": self._page_environment(),
            "Measurements": self._page_measurements(), "Results": self._page_results(),
            "History": self._page_history(),
        }
        self._show_tab(self.current_tab.get())
        self._on_model_change()
        self._update_env_readout()
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_scale_widgets()
        self._refresh_auto_labels()
        self._refresh_history()

    def _style_ttk(self):
        p = self.p
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure("TCombobox", fieldbackground=p["entry"], background=p["surface2"],
                    foreground=p["text"], arrowcolor=p["muted"], bordercolor=p["border"],
                    lightcolor=p["border"], darkcolor=p["border"], padding=5)
        s.map("TCombobox", fieldbackground=[("readonly", p["entry"])],
              foreground=[("readonly", p["text"])])
        self.option_add("*TCombobox*Listbox.background", p["surface"])
        self.option_add("*TCombobox*Listbox.foreground", p["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", p["accent"])
        s.configure("Treeview", background=p["surface"], fieldbackground=p["surface"],
                    foreground=p["text"], bordercolor=p["border"], rowheight=26,
                    font=self.f_body)
        s.configure("Treeview.Heading", background=p["surface2"], foreground=p["muted"],
                    font=self.f_caption, relief="flat")
        s.map("Treeview", background=[("selected", p["accent"])],
              foreground=[("selected", "#ffffff")])
        s.configure("TCheckbutton", background=p["surface"], foreground=p["text"], font=self.f_body)
        s.map("TCheckbutton", background=[("active", p["surface"])])
        for name in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            s.configure(name, background=p["surface2"], troughcolor=p["surface"],
                        bordercolor=p["border"], arrowcolor=p["muted"])

    def _build_header(self):
        p = self.p
        h = tk.Frame(self, bg=p["header"], height=64)
        h.pack(fill="x")
        h.pack_propagate(False)
        logo = tk.Frame(h, bg=p["header"])
        logo.pack(side="left", padx=18)
        logo_img = self._load_logo()
        if logo_img is not None:
            self._logo_img = logo_img
            tk.Label(logo, image=logo_img, bg=p["header"]).pack(side="left", padx=(0, 12))
        else:
            txt = tk.Frame(logo, bg=p["header"])
            txt.pack(side="left", padx=(0, 14))
            row = tk.Frame(txt, bg=p["header"])
            row.pack(anchor="w")
            tk.Label(row, text="LIFE", fg="#8cd36a", bg=p["header"],
                     font=(self.f_title.cget("family"), 17, "bold")).pack(side="left")
            tk.Label(row, text="GENE", fg="#4a9be0", bg=p["header"],
                     font=(self.f_title.cget("family"), 17, "bold")).pack(side="left")
            tk.Label(txt, text="Supporting Science", fg="#94a3b8", bg=p["header"],
                     font=(self.f_small.cget("family"), 8, "italic")).pack(anchor="w")
        tk.Frame(logo, bg="#334155", width=1, height=34).pack(side="left", padx=(0, 14))
        tk.Label(logo, text="Pipette Calibration", fg="#f8fafc", bg=p["header"],
                 font=self.f_title).pack(side="left")
        tk.Label(logo, text=f"v{__version__}", fg="#64748b", bg=p["header"],
                 font=self.f_small).pack(side="left", padx=8, pady=(6, 0))

        right = tk.Frame(h, bg=p["header"])
        right.pack(side="right", padx=18)
        Button(right, self, "Settings", self._open_settings, "ghost").pack(side="right", padx=(8, 0))
        Button(right, self, "Light mode" if self.cfg.theme == "dark" else "Dark mode",
               self._toggle_theme, "ghost").pack(side="right")
        self.scale_pill = Pill(right, self, "BALANCE: DISCONNECTED", "#475569", cursor="hand2")
        self.scale_pill.pack(side="right", padx=12)
        self.scale_pill.bind("<Button-1>", lambda e: self._show_tab("Measurements"))

    def _build_tabbar(self):
        p = self.p
        bar = tk.Frame(self, bg=p["surface"], highlightthickness=0)
        bar.pack(fill="x")
        tk.Frame(bar, bg=p["border"], height=1).pack(side="bottom", fill="x")
        self.tab_buttons: dict[str, tk.Label] = {}
        self.tab_underlines: dict[str, tk.Frame] = {}
        for name in TABS:
            cell = tk.Frame(bar, bg=p["surface"])
            cell.pack(side="left", padx=(18 if name == TABS[0] else 0, 6))
            lbl = tk.Label(cell, text=name, bg=p["surface"], fg=p["muted"], font=self.f_h,
                           padx=12, pady=10, cursor="hand2")
            lbl.pack()
            ul = tk.Frame(cell, bg=p["surface"], height=3)
            ul.pack(fill="x")
            lbl.bind("<Button-1>", lambda e, n=name: self._show_tab(n))
            self.tab_buttons[name] = lbl
            self.tab_underlines[name] = ul

    def _show_tab(self, name: str):
        p = self.p
        self.current_tab.set(name)
        for n, lbl in self.tab_buttons.items():
            active = n == name
            lbl.config(fg=p["text"] if active else p["muted"])
            self.tab_underlines[n].config(bg=p["green"] if active else p["surface"])
        for n, page in self.pages.items():
            page.pack_forget()
        self.pages[name].pack(fill="both", expand=True)
        if name == "History":
            self._refresh_history()

    def _build_sidebar(self):
        p = self.p
        prog = Card(self.sidebar, self, "Progress", p["green"])
        prog.pack(fill="x", pady=(0, 12))
        self.progress_label = tk.Label(prog.body, text="0 / 12 measurements", bg=p["surface"],
                                       fg=p["text"], font=self.f_h)
        self.progress_label.pack(anchor="w")
        self.progress_blocks: dict[tuple[Level, int], tk.Frame] = {}
        for lv in LEVELS:
            row = tk.Frame(prog.body, bg=p["surface"])
            row.pack(fill="x", pady=3)
            tk.Label(row, text=lv.value, width=5, anchor="w", bg=p["surface"],
                     fg=p[lv.value.lower()], font=self.f_caption).pack(side="left")
            for i in range(REPLICATES):
                b = tk.Frame(row, bg=p["border"], width=34, height=10)
                b.pack(side="left", padx=2)
                self.progress_blocks[(lv, i)] = b
        self.progress_hint = tk.Label(prog.body, text="", bg=p["surface"], fg=p["muted"],
                                      font=self.f_small, wraplength=230, justify="left")
        self.progress_hint.pack(anchor="w", pady=(6, 0))

        cert = Card(self.sidebar, self, "Certificate", p["accent"])
        cert.pack(fill="x", pady=(0, 12))
        self.side_labels: dict[str, tk.Label] = {}
        for key in ("Document", "Pipette", "Serial", "Date", "Result"):
            row = tk.Frame(cert.body, bg=p["surface"])
            row.pack(fill="x", pady=2)
            tk.Label(row, text=key, width=9, anchor="w", bg=p["surface"], fg=p["muted"],
                     font=self.f_small).pack(side="left")
            val = tk.Label(row, text="-", anchor="w", bg=p["surface"], fg=p["text"],
                           font=self.f_body)
            val.pack(side="left", fill="x", expand=True)
            self.side_labels[key] = val

        sc = Card(self.sidebar, self, "Balance", p["amber"])
        sc.pack(fill="x")
        self.side_scale_value = tk.Label(sc.body, text="---", bg=p["surface"], fg=p["text"],
                                         font=(self.f_mono.cget("family"), 16, "bold"))
        self.side_scale_value.pack(anchor="w")
        self.side_scale_status = tk.Label(sc.body, text="Not connected", bg=p["surface"],
                                          fg=p["muted"], font=self.f_small)
        self.side_scale_status.pack(anchor="w")
        self.side_connect_btn = Button(sc.body, self, "Connect", self._toggle_connect, "primary")
        self.side_connect_btn.pack(anchor="w", pady=(8, 2))
        self.side_scale_addr = tk.Label(sc.body, text="", bg=p["surface"], fg=p["muted"], font=self.f_small,
                                        cursor="hand2", anchor="w")
        self.side_scale_addr.pack(anchor="w")
        self.side_scale_addr.bind("<Button-1>", lambda e: self._show_tab("Measurements"))

    def _build_footer(self):
        p = self.p
        f = tk.Frame(self, bg=p["surface"], highlightbackground=p["border"], highlightthickness=1)
        f.pack(fill="x", side="bottom")
        inner = tk.Frame(f, bg=p["surface"])
        inner.pack(fill="x", padx=18, pady=10)
        Button(inner, self, "New calibration", self._new_calibration, "secondary").pack(side="left")
        self.btn_add = Button(inner, self, "Add another pipette", self._add_another_pipette, "secondary")
        self.btn_add.pack(side="left", padx=8)
        self.btn_recal = Button(inner, self, "Recalibrate (after adjustment)", self._recalibrate, "secondary")
        self.btn_recal.pack(side="left")
        self.btn_calc = Button(inner, self, "Calculate", self._calculate, "success")
        self.btn_calc.pack(side="right")
        self.btn_pdf = Button(inner, self, "Save PDF", self._save_pdf, "primary")
        self.btn_pdf.pack(side="right", padx=8)
        self.btn_print = Button(inner, self, "Print", self._print, "secondary")
        self.btn_print.pack(side="right", padx=(0, 0))
        self.btn_email = Button(inner, self, "Email", self._email, "secondary")
        self.btn_email.pack(side="right", padx=8)
        self._refresh_output_buttons()

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    def _entry(self, master, var, width=22, readonly=False, mono=False):
        p = self.p
        e = tk.Entry(master, textvariable=var, width=width, bg=p["entry"], fg=p["text"],
                     insertbackground=p["text"], relief="flat", font=self.f_mono if mono else self.f_body,
                     highlightthickness=1, highlightbackground=p["border"],
                     highlightcolor=p["accent"], disabledbackground=p["surface2"],
                     disabledforeground=p["muted"])
        if readonly:
            e.config(state="disabled")
        e.bind("<Return>", lambda ev: "break")     # Enter inside a field never saves a reading
        return e

    def _field(self, master, label, widget_factory, row, col, hint=""):
        p = self.p
        cell = tk.Frame(master, bg=p["surface"])
        cell.grid(row=row, column=col, sticky="new", padx=(0, 18), pady=6)
        tk.Label(cell, text=label, bg=p["surface"], fg=p["accent"], font=self.f_caption).pack(anchor="w")
        w = widget_factory(cell)
        w.pack(fill="x", ipady=4, pady=(3, 0))
        if hint:
            tk.Label(cell, text=hint, bg=p["surface"], fg=p["muted"], font=self.f_small).pack(anchor="w")
        return w

    def _page_setup(self):
        p = self.p
        page = tk.Frame(self.content, bg=p["bg"])
        card = Card(page, self, "Pipette")
        card.pack(fill="x", pady=(0, 12))
        g = card.body
        for c in range(3):
            g.columnconfigure(c, weight=1)
        self._field(g, "Model", lambda m: ttk.Combobox(
            m, textvariable=self.v_model, state="readonly",
            values=[name for name, _, _ in CATALOGUE], font=self.f_body), 0, 0)
        self._field(g, "Tip", lambda m: self._entry(m, self.v_tip), 0, 1,
                    "Suggested from the model - editable")
        self._field(g, "Serial number", lambda m: self._entry(m, self.v_serial), 0, 2)
        self.spec_info = tk.Label(g, text="", bg=p["surface"], fg=p["muted"], font=self.f_small,
                                  justify="left")
        self.spec_info.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.serial_info = tk.Label(g, text="", bg=p["surface"], fg=p["amber"], font=self.f_small,
                                    justify="left")
        self.serial_info.grid(row=2, column=0, columnspan=3, sticky="w")

        card2 = Card(page, self, "Certificate")
        card2.pack(fill="x", pady=(0, 12))
        g2 = card2.body
        for c in range(3):
            g2.columnconfigure(c, weight=1)
        self._field(g2, "Document number", lambda m: self._entry(m, self.v_doc, mono=True), 0, 0,
                    "Generated automatically - editable")
        e_date = self._field(g2, "Calibration date", lambda m: self._entry(m, self.v_date), 0, 1,
                             "dd/mm/yyyy")
        e_date.bind("<FocusOut>", lambda e: self._on_date_change())
        e_next = self._field(g2, "Next calibration", lambda m: self._entry(m, self.v_next), 0, 2,
                             f"Default: {self.cfg.next_calibration_months} months after calibration")
        e_next.bind("<Key>", lambda e: setattr(self, "_next_date_auto", False))
        self._field(g2, "Place of calibration",
                    lambda m: tk.Label(m, text=self.cfg.place_of_calibration, anchor="w",
                                       bg=p["surface2"], fg=p["text"], font=self.f_body, padx=6), 1, 0)
        self._field(g2, "Calibrated by",
                    lambda m: tk.Label(m, text=self.operator(), anchor="w", bg=p["surface2"],
                                       fg=p["text"], font=self.f_body, padx=6), 1, 1)
        self._field(g2, "Comments", lambda m: self._entry(m, self.v_comments), 2, 0)
        g2.grid_slaves(row=2, column=0)[0].grid_configure(columnspan=3)

        card3 = Card(page, self, "Customer", p["amber"])
        card3.pack(fill="x", pady=(0, 12))
        g3 = card3.body
        for c in range(3):
            g3.columnconfigure(c, weight=1)
        self._field(g3, "Customer / company", lambda m: self._entry(m, self.v_customer), 0, 0,
                    "Printed on the certificate and used for reminders")
        self._field(g3, "Contact person", lambda m: self._entry(m, self.v_contact), 0, 1,
                    "E-mails are addressed to this name")
        self._field(g3, "Customer e-mail", lambda m: self._entry(m, self.v_customer_email), 0, 2,
                    "Recipient of the certificate and reminder e-mails")
        self.batch_info = tk.Label(g3, text="", bg=p["surface"], fg=p["muted"], font=self.f_small, justify="left")
        self.batch_info.grid(row=2, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(g3, text="Do not send recalibration reminders for this pipette",
                        variable=self.v_no_reminder).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        return page

    def _page_environment(self):
        p = self.p
        page = tk.Frame(self.content, bg=p["bg"])
        card = Card(page, self, "Environmental conditions")
        card.pack(fill="x", pady=(0, 12))
        g = card.body
        for c in range(5):
            g.columnconfigure(c, weight=1)
        self._field(g, "Air temperature (°C)", lambda m: self._entry(m, self.v_air, mono=True), 0, 0)
        self._field(g, "Air pressure (hPa)", lambda m: self._entry(m, self.v_press, mono=True), 0, 1,
                    "1013.25 if unknown")
        self._field(g, "Relative humidity (%)", lambda m: self._entry(m, self.v_hum, mono=True), 0, 2)
        self._field(g, "Water temperature (°C)", lambda m: self._entry(m, self.v_temp, mono=True), 0, 3,
                    "Measured in the test water, 0 - 40 °C")
        self._field(g, "Balance ID", lambda m: self._entry(m, self.v_balance), 0, 4,
                    "Printed on the certificate")

        card2 = Card(page, self, "Derived conversion factors", p["amber"])
        card2.pack(fill="x")
        g2 = card2.body
        self.env_readout: dict[str, tk.Label] = {}
        for i, (key, unit) in enumerate((("Water density", "kg/m³"), ("Air density", "kg/m³"),
                                         ("Z factor", "µL/mg"))):
            cell = tk.Frame(g2, bg=p["surface"])
            cell.grid(row=0, column=i, padx=(0, 36), sticky="w")
            tk.Label(cell, text=key.upper(), bg=p["surface"], fg=p["muted"], font=self.f_caption).pack(anchor="w")
            val = tk.Label(cell, text="-", bg=p["surface"], fg=p["text"],
                           font=(self.f_mono.cget("family"), 16, "bold"))
            val.pack(anchor="w")
            tk.Label(cell, text=unit, bg=p["surface"], fg=p["muted"], font=self.f_small).pack(anchor="w")
            self.env_readout[key] = val
        tk.Label(g2, text=("Volume = mass × Z.  Z corrects for the density of water at the test "
                           "temperature and for air buoyancy (steel reference weights, 8000 kg/m³)."),
                 bg=p["surface"], fg=p["muted"], font=self.f_small, wraplength=760,
                 justify="left").grid(row=1, column=0, columnspan=3, sticky="w", pady=(10, 0))
        return page

    def _page_measurements(self):
        p = self.p
        page = tk.Frame(self.content, bg=p["bg"])

        conn = Card(page, self, "Balance connection", p["amber"])
        conn.pack(fill="x", pady=(0, 12))
        row = tk.Frame(conn.body, bg=p["surface"])
        row.pack(fill="x")
        tk.Label(row, text="IP", bg=p["surface"], fg=p["muted"], font=self.f_caption).pack(side="left")
        self._entry(row, self.v_ip, width=15, mono=True).pack(side="left", padx=(6, 14), ipady=3)
        tk.Label(row, text="PORT", bg=p["surface"], fg=p["muted"], font=self.f_caption).pack(side="left")
        self._entry(row, self.v_port, width=6, mono=True).pack(side="left", padx=(6, 14), ipady=3)
        ttk.Checkbutton(row, text="Demo mode (no balance)", variable=self.v_demo).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(row, text="Auto-save when stable", variable=self.v_auto).pack(side="left", padx=(0, 14))
        self.btn_connect = Button(row, self, "Connect", self._toggle_connect, "primary")
        self.btn_connect.pack(side="left")
        row2 = tk.Frame(conn.body, bg=p["surface"])
        row2.pack(fill="x", pady=(8, 0))
        self.btn_listen = Button(row2, self, "Start listening", self._toggle_listen, "secondary")
        self.btn_listen.pack(side="left")
        self.btn_zero = Button(row2, self, "Zero", lambda: self._scale_cmd("zero"), "secondary")
        self.btn_zero.pack(side="left", padx=8)
        self.btn_tare = Button(row2, self, "Tare", lambda: self._scale_cmd("tare"), "secondary")
        self.btn_tare.pack(side="left")
        self.btn_drop = Button(row2, self, "Simulate drop", self._simulate_drop, "ghost")
        self.btn_drop.pack(side="left", padx=8)

        live = tk.Frame(page, bg=p["surface"], highlightbackground=p["border"], highlightthickness=1)
        live.pack(fill="x", pady=(0, 12))
        left = tk.Frame(live, bg=p["surface"])
        left.pack(side="left", padx=18, pady=10)
        tk.Label(left, text="LIVE READING", bg=p["surface"], fg=p["muted"], font=self.f_caption).pack(anchor="w")
        self.live_value = tk.Label(left, text="--.------", bg=p["surface"], fg=p["text"], font=self.f_display)
        self.live_value.pack(anchor="w")
        self.live_raw = tk.Label(left, text="", bg=p["surface"], fg=p["muted"], font=self.f_mono)
        self.live_raw.pack(anchor="w")
        right = tk.Frame(live, bg=p["surface"])
        right.pack(side="right", padx=18, pady=10, fill="y")
        self.live_stable = Pill(right, self, "NO DATA", "#475569")
        self.live_stable.pack(anchor="e")
        self.live_target = tk.Label(right, text="", bg=p["surface"], fg=p["text"], font=self.f_h,
                                    justify="right")
        self.live_target.pack(anchor="e", pady=(10, 0))
        self.live_hint = tk.Label(right, text="", bg=p["surface"], fg=p["muted"], font=self.f_small)
        self.live_hint.pack(anchor="e", pady=(4, 0))
        self.auto_status = tk.Label(right, text="", bg=p["surface"], fg=p["amber"], font=self.f_caption)
        self.auto_status.pack(anchor="e", pady=(2, 0))
        btns = tk.Frame(right, bg=p["surface"])
        btns.pack(anchor="e", pady=(8, 0))
        Button(btns, self, "Undo last", self._undo_last, "ghost").pack(side="left", padx=(0, 6))
        self.btn_save = Button(btns, self, "Save reading  ⏎", self._save_reading, "success")
        self.btn_save.pack(side="left")
        manual = tk.Frame(right, bg=p["surface"])
        manual.pack(anchor="e", pady=(8, 0))
        tk.Label(manual, text="Manual weight (g)", bg=p["surface"], fg=p["muted"], font=self.f_caption).pack(side="left")
        self.manual_entry = self._entry(manual, self.v_manual, width=12, mono=True)
        self.manual_entry.pack(side="left", padx=8, ipady=3)
        self.manual_entry.bind("<Return>", lambda e: self._save_manual())
        Button(manual, self, "Save typed", self._save_manual, "primary").pack(side="left")
        tk.Label(manual, text="or click a slot to type / correct it", bg=p["surface"], fg=p["muted"],
                 font=self.f_small).pack(side="left", padx=8)

        grid = tk.Frame(page, bg=p["bg"])
        grid.pack(fill="both", expand=True)
        self.slot_rows: dict[tuple[Level, int], dict[str, tk.Label]] = {}
        self.level_headers: dict[Level, tk.Label] = {}
        self.level_status: dict[Level, tk.Label] = {}
        for ci, lv in enumerate(LEVELS):
            grid.columnconfigure(ci, weight=1, uniform="lv")
            card = Card(grid, self, "", p[lv.value.lower()])
            card.grid(row=0, column=ci, sticky="nsew", padx=(0 if ci == 0 else 6, 0 if ci == 2 else 6))
            hdr = tk.Label(card.body, text=lv.value, bg=p["surface"], fg=p[lv.value.lower()], font=self.f_h)
            hdr.pack(anchor="w")
            self.level_headers[lv] = hdr
            head = tk.Frame(card.body, bg=p["surface"])
            head.pack(fill="x", pady=(6, 2))
            for text, w in (("#", 3), ("Weight (g)", 13), ("Volume (µL)", 12), ("", 3)):
                tk.Label(head, text=text, width=w, anchor="w", bg=p["surface"], fg=p["muted"],
                         font=self.f_caption).pack(side="left")
            for i in range(REPLICATES):
                r = tk.Frame(card.body, bg=p["surface"], highlightthickness=1, highlightbackground=p["surface"])
                r.pack(fill="x", pady=2)
                n = tk.Label(r, text=str(i + 1), width=3, anchor="w", bg=p["surface"], fg=p["muted"], font=self.f_body)
                n.pack(side="left")
                wv = tk.Label(r, text="", width=13, anchor="w", bg=p["surface"], fg=p["text"], font=self.f_mono)
                wv.pack(side="left")
                vol = tk.Label(r, text="", width=12, anchor="w", bg=p["surface"], fg=p["muted"], font=self.f_mono)
                vol.pack(side="left")
                x = tk.Label(r, text="✕", width=3, bg=p["surface"], fg=p["muted"], cursor="hand2", font=self.f_body)
                x.pack(side="left")
                x.bind("<Button-1>", lambda e, l=lv, k=i: self._clear_slot(l, k))
                for widget in (r, n, wv, vol):
                    widget.bind("<Button-1>", lambda e, l=lv, k=i: self._edit_slot(l, k))
                    widget.config(cursor="xterm")
                self.slot_rows[(lv, i)] = {"frame": r, "n": n, "w": wv, "v": vol, "x": x}
            status = tk.Label(card.body, text="", bg=p["surface"], fg=p["muted"], font=self.f_small,
                              justify="left", anchor="w", wraplength=330)
            status.pack(fill="x", pady=(6, 0))
            self.level_status[lv] = status
        return page

    def _page_results(self):
        p = self.p
        page = tk.Frame(self.content, bg=p["bg"])
        self.verdict_frame = tk.Frame(page, bg=p["surface2"], highlightbackground=p["border"], highlightthickness=1)
        self.verdict_frame.pack(fill="x", pady=(0, 12))
        self.verdict_label = tk.Label(self.verdict_frame, text="No results yet", bg=p["surface2"],
                                      fg=p["muted"], font=self.f_verdict, pady=12)
        self.verdict_label.pack(side="left", padx=18)
        self.verdict_sub = tk.Label(self.verdict_frame, text="Complete 12 measurements or press Calculate.",
                                    bg=p["surface2"], fg=p["muted"], font=self.f_body, justify="left",
                                    wraplength=640)
        self.verdict_sub.pack(side="left", padx=6, fill="x", expand=True)

        grid = tk.Frame(page, bg=p["bg"])
        grid.pack(fill="both", expand=True)
        self.result_cards: dict[Level, dict[str, tk.Label]] = {}
        rows = (("Average volume", "mean"), ("Systematic error", "sys"), ("Random error (SD)", "rnd"),
                ("Random error (%)", "cv"), ("Uncertainty (k=2)", "unc"), ("Accuracy", "acc"),
                ("Weights g → µL", "weights"))
        for ci, lv in enumerate(LEVELS):
            grid.columnconfigure(ci, weight=1, uniform="res")
            card = Card(grid, self, "", p[lv.value.lower()])
            card.grid(row=0, column=ci, sticky="nsew", padx=(0 if ci == 0 else 6, 0 if ci == 2 else 6))
            top = tk.Frame(card.body, bg=p["surface"])
            top.pack(fill="x")
            tk.Label(top, text=lv.value, bg=p["surface"], fg=p[lv.value.lower()], font=self.f_h).pack(side="left")
            labels: dict[str, tk.Label] = {}
            labels["nominal"] = tk.Label(top, text="", bg=p["surface"], fg=p["muted"], font=self.f_small)
            labels["nominal"].pack(side="left", padx=8)
            labels["pill"] = Pill(top, self, "-", "#475569")
            labels["pill"].pack(side="right")
            for text, key in rows:
                r = tk.Frame(card.body, bg=p["surface"])
                r.pack(fill="x", pady=3)
                tk.Label(r, text=text, width=16, anchor="w", bg=p["surface"], fg=p["muted"],
                         font=self.f_small).pack(side="left")
                val = tk.Label(r, text="-", anchor="w", bg=p["surface"], fg=p["text"], font=self.f_mono,
                               justify="left")
                val.pack(side="left", fill="x", expand=True)
                labels[key] = val
            self.result_cards[lv] = labels
        return page

    def _page_history(self):
        p = self.p
        page = tk.Frame(self.content, bg=p["bg"])
        card = Card(page, self, "Calibration history")
        card.pack(fill="both", expand=True)
        top = tk.Frame(card.body, bg=p["surface"])
        top.pack(fill="x", pady=(0, 8))
        tk.Label(top, text="SEARCH", bg=p["surface"], fg=p["muted"], font=self.f_caption).pack(side="left")
        e = self._entry(top, self.v_search, width=28)
        e.pack(side="left", padx=8, ipady=3)
        e.bind("<KeyRelease>", lambda ev: self._refresh_history())
        Button(top, self, "Send reminders now", lambda: self._run_reminders(silent=False), "secondary").pack(side="right")
        self.reminder_info = tk.Label(top, text="", bg=p["surface"], fg=p["muted"], font=self.f_small)
        self.reminder_info.pack(side="right", padx=10)
        actions = tk.Frame(card.body, bg=p["surface"])
        actions.pack(fill="x", pady=(0, 6))
        Button(actions, self, "Continue customer", self._history_continue_customer, "success").pack(side="left")
        Button(actions, self, "Email selected", self._history_email_selected, "primary").pack(side="left", padx=8)
        Button(actions, self, "Save PDFs", self._history_save_selected, "secondary").pack(side="left")
        Button(actions, self, "Print", self._history_print_selected, "secondary").pack(side="left", padx=8)
        Button(actions, self, "Load into form", self._history_load, "secondary").pack(side="left")
        tk.Label(actions, text="apply to all selected rows", bg=p["surface"], fg=p["muted"],
                 font=self.f_small).pack(side="left", padx=10)
        admin = tk.Frame(card.body, bg=p["surface"])
        admin.pack(fill="x", pady=(0, 6))
        Button(admin, self, "Edit customer", self._history_edit_customer, "secondary").pack(side="left")
        Button(admin, self, "Reminders on / off", self._history_toggle_reminder, "secondary").pack(side="left", padx=8)
        Button(admin, self, "Send reminder now", self._history_send_reminder, "secondary").pack(side="left")
        Button(admin, self, "Delete", self._history_delete, "danger").pack(side="left", padx=8)
        tk.Label(admin, text="Select one row, or several with Ctrl / Shift.",
                 bg=p["surface"], fg=p["muted"], font=self.f_small).pack(side="left", padx=6)
        cols = ("document", "date", "model", "serial", "customer", "contact", "email", "verdict", "next", "reminder")
        table = tk.Frame(card.body, bg=p["surface"])
        table.pack(fill="both", expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.history_tree = ttk.Treeview(table, columns=cols, show="headings", selectmode="extended")
        for c, w in zip(cols, (125, 105, 60, 95, 130, 110, 160, 55, 80, 170)):
            self.history_tree.heading(c, text=c.upper())
            self.history_tree.column(c, width=w, minwidth=w, anchor="w", stretch=(c == "reminder"))
        vsb = ttk.Scrollbar(table, orient="vertical", command=self.history_tree.yview)
        hsb = ttk.Scrollbar(table, orient="horizontal", command=self.history_tree.xview)
        self.history_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        self.history_tree.tag_configure("PASS", foreground=p["green"])
        self.history_tree.tag_configure("FAIL", foreground=p["red"])
        self.history_tree.tag_configure("muted", foreground=p["muted"])
        return page

    # ------------------------------------------------------------------
    # Form logic
    # ------------------------------------------------------------------
    def spec(self) -> PipetteSpec:
        return resolve_catalogue_name(self.v_model.get())[0]

    def series(self) -> str:
        return resolve_catalogue_name(self.v_model.get())[1]

    def operator(self) -> str:
        return self.cfg.operator.strip() or DEFAULT_OPERATOR

    def _on_model_change(self):
        if not self._ready("spec_info"):
            return
        s = self.spec()
        self.v_tip.set(s.default_tip)
        self.spec_info.config(text=(
            f"Range {s.range_label.replace('uL', 'µL')}  ·  {s.channels} channel{'s' if s.channels > 1 else ''}  ·  "
            f"Test volumes: {s.test_volumes[0]:g} / {s.test_volumes[1]:g} / {s.test_volumes[2]:g} µL      "
            f"Limits: systematic error ± {s.sys_limit_ul:g} µL,  random error ≤ {s.rnd_limit_ul:g} µL"))
        for lv in LEVELS:
            self.level_headers[lv].config(text=f"{lv.value}   {s.volume_for(lv):g} µL")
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
            for lbl in self.env_readout.values():
                lbl.config(text="-")
            return
        self.env_readout["Water density"].config(text=f"{water_density(env.temperature_c):.3f}")
        self.env_readout["Air density"].config(
            text=f"{air_density(env.air_t, env.humidity_pct, env.pressure_hpa):.4f}")
        self.env_readout["Z factor"].config(text=f"{z_factor(env):.5f}")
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
        for b in (self.btn_connect, self.side_connect_btn):
            b.config(text="Connecting..." if busy else b.cget("text"))
            b.set_enabled(not busy)
        if busy:
            self.scale_pill.set("BALANCE: CONNECTING...", self.p["amber"])
            self.side_scale_status.config(text=f"Connecting to {self.v_ip.get().strip()}:{self.v_port.get()} ...")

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
            if not self.scale.connected and self.scale_pill.cget("text") != "BALANCE: DISCONNECTED":
                self._refresh_scale_widgets()
        self.after(100, self._poll_scale)

    def _show_reading(self, r: Reading):
        p = self.p
        self.live_value.config(text=r.formatted(), fg=p["text"] if r.stable else p["amber"])
        self.live_raw.config(text=r.raw)
        self.live_stable.set("STABLE" if r.stable else "UNSTABLE", p["green"] if r.stable else p["amber"])
        self.side_scale_value.config(text=f"{r.formatted()} g")

    def _refresh_scale_widgets(self):
        p = self.p
        connected = bool(self.scale and self.scale.connected)
        listening = bool(connected and self.scale.listening)
        demo = isinstance(self.scale, SimulatedScale)
        self.btn_connect.config(text="Disconnect" if connected else "Connect")
        self.side_connect_btn.config(text="Disconnect" if connected else "Connect")
        self.side_scale_addr.config(text="Demo mode (simulator)" if self.v_demo.get() else
                                    f"{self.v_ip.get().strip()}:{self.v_port.get()}")
        self.btn_listen.config(text="Stop listening" if listening else "Start listening")
        for b in (self.btn_listen, self.btn_zero, self.btn_tare):
            b.set_enabled(connected)
        self.btn_drop.set_enabled(demo)
        if connected:
            label = "SIMULATOR" if demo else f"{self.scale.ip}:{self.scale.port}"
            self.scale_pill.set(f"BALANCE: {label}", p["green"] if listening else p["amber"])
            self.side_scale_status.config(text=("Listening" if listening else "Connected, paused") +
                                               (" (demo)" if demo else ""))
        else:
            self.scale_pill.set("BALANCE: DISCONNECTED", "#475569")
            self.side_scale_status.config(text="Not connected")
            self.side_scale_value.config(text="---")
            self.live_stable.set("NO DATA", "#475569")

    # ------------------------------------------------------------------
    # Measurements
    # ------------------------------------------------------------------
    def _next_slot(self) -> tuple[Level, int] | None:
        for lv in LEVELS:
            if len(self.weights[lv]) < REPLICATES:
                return lv, len(self.weights[lv])
        return None

    def _on_enter(self, _event=None):
        if self.current_tab.get() != "Measurements":
            return
        if isinstance(self.focus_get(), tk.Entry):
            return
        self._save_reading()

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

    def _refresh_auto_labels(self, status: str = "", colour: str | None = None):
        p = self.p
        if self.v_auto.get():
            self.live_hint.config(text="Auto-save is on: dispense, wait for a stable reading.  Enter still saves manually.")
        else:
            self.live_hint.config(text="Press  Enter  to save the reading into the next slot")
        if status != self.auto_status.cget("text"):
            log.info("auto-save: %s", status or "-")      # state changes only, for app.log
        self.auto_status.config(text=status, fg=colour or p["amber"])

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
                                      f"{unflagged_after:.1f} s")
        else:
            self._refresh_auto_labels(f"STABLE  {span:.1f} / {need:.1f} s{'  (small volume)' if small else ''} ...")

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
                                  self.p["green"])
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
        done = 0
        for lv in LEVELS:
            for i in range(REPLICATES):
                row = self.slot_rows[(lv, i)]
                block = self.progress_blocks[(lv, i)]
                if i < len(self.weights[lv]):
                    w = self.weights[lv][i]
                    row["w"].config(text=f"{w:.6f}")
                    row["v"].config(text=f"{w * 1000 * z:.3f}")
                    row["frame"].config(highlightbackground=p["surface"])
                    row["x"].config(fg=p["red"])
                    block.config(bg=p[lv.value.lower()])
                    done += 1
                else:
                    row["w"].config(text="")
                    row["v"].config(text="")
                    row["x"].config(fg=p["surface"])
                    active = nxt == (lv, i)
                    row["frame"].config(highlightbackground=p["accent"] if active else p["surface"])
                    block.config(bg=p["accent"] if active else p["border"])
        self._refresh_level_status(z)
        self.progress_label.config(text=f"{done} / {REPLICATES * 3} measurements")
        self.progress_hint.config(text=(
            "All measurements recorded - press Calculate." if nxt is None else
            f"Next: {nxt[0].value} #{nxt[1] + 1} - dispense {self.spec().volume_for(nxt[0]):g} µL"
            + (", it is saved when stable." if self.v_auto.get() else " and press Enter.")))
        self._refresh_target()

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
            if len(ws) < 2:
                lbl.config(text="", fg=p["muted"])
                continue
            try:
                res = evaluate_level(spec, lv, ws, z, self.cfg.balance_readability_mg)
            except ValueError:
                lbl.config(text="", fg=p["muted"])
                continue
            if len(ws) < REPLICATES:
                lbl.config(fg=p["muted"], text=(
                    f"so far ({len(ws)}/{REPLICATES}): mean {res.mean_ul:.3f} µL\n"
                    f"systematic {res.systematic_error_ul:+.3f} µL   SD {res.random_error_ul:.3f} µL"))
                continue
            ok = res.passed
            parts = [f"{'PASS' if ok else 'FAIL'}   mean {res.mean_ul:.3f} µL",
                     f"systematic {res.systematic_error_ul:+.3f} µL   (limit ± {res.sys_limit_ul:g})   "
                     f"{'ok' if res.systematic_pass else 'OUT OF LIMIT'}",
                     f"random {res.random_error_ul:.3f} µL   (limit ≤ {res.rnd_limit_ul:g})   "
                     f"{'ok' if res.random_pass else 'OUT OF LIMIT'}"]
            lbl.config(text="\n".join(parts), fg=p["green"] if ok else p["red"])

    def _refresh_target(self):
        if not self._ready("live_target"):
            return
        nxt = self._next_slot()
        if nxt is None:
            self.live_target.config(text="Done")
        else:
            lv, i = nxt
            self.live_target.config(text=f"{lv.value}  #{i + 1}  →  {self.spec().volume_for(lv):g} µL",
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
                raise ValueError("Please enter the pipette serial number (Setup tab).")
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
        self._show_tab("Results")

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
        colour = p["green"] if ok else p["red"]
        self.verdict_label.config(text=f"CALIBRATION {result.verdict}", fg=colour)
        failed = [lv.level.value for lv in result.levels if not lv.passed]
        self.verdict_sub.config(text=(
            f"Gilson {full_model_name(result.spec, self.series())}  ·  S/N {self.v_serial.get().strip()}  ·  "
            f"Z = {result.z:.5f} µL/mg\n"
            + ("All test volumes are within the acceptance limits." if ok else
               f"Out of limits at: {', '.join(failed)}.  Adjust and press 'Recalibrate (after adjustment)'.")
            + "\nNext pipette of the same customer: type its serial number (or press 'Add another pipette'); "
              "Email sends all certificates together."), fg=p["text"])
        for lv in result.levels:
            c = self.result_cards[lv.level]
            c["nominal"].config(text=f"nominal {lv.nominal_ul:g} µL")
            c["pill"].set(lv.level.value and ("PASS" if lv.passed else "FAIL"), p["green"] if lv.passed else p["red"])
            c["mean"].config(text=f"{lv.mean_ul:.3f} µL")
            c["sys"].config(text=f"{lv.systematic_error_ul:+.3f} µL  ({lv.systematic_error_pct:+.2f} %)\n"
                                 f"limit ± {lv.sys_limit_ul:g} µL",
                            fg=p["green"] if lv.systematic_pass else p["red"])
            c["rnd"].config(text=f"{lv.random_error_ul:.3f} µL\nlimit ≤ {lv.rnd_limit_ul:g} µL",
                            fg=p["green"] if lv.random_pass else p["red"])
            c["cv"].config(text=f"{lv.random_error_pct:.2f} %   (CV {lv.cv_pct:.2f} %)")
            c["unc"].config(text=f"± {lv.uncertainty_ul:.3f} µL")
            c["acc"].config(text=f"{lv.accuracy_pct:.2f} %")
            c["weights"].config(text="\n".join(f"{w:.6f} → {v:.3f}" for w, v in zip(lv.weights_g, lv.volumes_ul)))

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
        self.verdict_label.config(text="No results yet", fg=self.p["muted"])
        self.verdict_sub.config(text="Complete 12 measurements or press Calculate.", fg=self.p["muted"])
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
        have = self.result is not None
        for b in (self.btn_pdf, self.btn_print, self.btn_email, self.btn_add, self.btn_recal):
            b.set_enabled(have or (b is self.btn_email and bool(self.batch)))
        if self._ready("batch_info"):
            if self.batch:
                names = ", ".join(f"{r.model} {r.serial_no or '-'}" for r in self.batch)
                self.batch_info.config(text=f"Pipettes waiting for one e-mail ({len(self.batch)}): {names}")
            else:
                self.batch_info.config(text="")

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
        serial number, then straight to the Measurements tab."""
        p = self.p
        win = tk.Toplevel(self, bg=p["surface"])
        win.title("Next pipette")
        win.transient(self)
        win.grab_set()
        win.resizable(False, False)
        body = tk.Frame(win, bg=p["surface"])
        body.pack(padx=22, pady=18)
        customer = self.v_customer.get().strip() or self.v_customer_email.get().strip() or "the same customer"
        tk.Label(body, text=f"Next pipette for {customer}", bg=p["surface"], fg=p["text"],
                 font=self.f_h).grid(row=0, column=0, columnspan=2, sticky="w")
        if note:
            tk.Label(body, text=note, bg=p["surface"], fg=p["muted"], font=self.f_small).grid(
                row=1, column=0, columnspan=2, sticky="w", pady=(2, 10))
        tk.Label(body, text="Model", bg=p["surface"], fg=p["accent"], font=self.f_caption).grid(
            row=2, column=0, sticky="w", pady=(6, 2))
        model_var = tk.StringVar(value=self.v_model.get())
        cb = ttk.Combobox(body, textvariable=model_var, state="readonly",
                          values=[name for name, _, _ in CATALOGUE], font=self.f_body, width=34)
        cb.grid(row=2, column=1, sticky="ew", pady=(6, 2), padx=(12, 0))
        tk.Label(body, text="Serial number", bg=p["surface"], fg=p["accent"], font=self.f_caption).grid(
            row=3, column=0, sticky="w", pady=(6, 2))
        serial_var = tk.StringVar()
        entry = self._entry(body, serial_var, width=36)
        entry.grid(row=3, column=1, sticky="ew", pady=(6, 2), padx=(12, 0), ipady=3)
        msg = tk.Label(body, text="", bg=p["surface"], fg=p["red"], font=self.f_small)
        msg.grid(row=4, column=0, columnspan=2, sticky="w")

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
            self._show_tab("Measurements")
            if self.scale and self.scale.connected and not self.scale.listening:
                try:
                    self.scale.start_listening()
                    self._refresh_scale_widgets()
                except ScaleError:
                    pass
        btns = tk.Frame(body, bg=p["surface"])
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(14, 0))
        Button(btns, self, "Cancel", win.destroy, "secondary").pack(side="left", padx=(0, 8))
        Button(btns, self, "Start measuring  ⏎", start, "success").pack(side="left")
        entry.bind("<Return>", start)
        cb.bind("<Return>", start)
        win.bind("<Escape>", lambda e: win.destroy())
        entry.focus_set()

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
        self.verdict_label.config(text="No results yet", fg=self.p["muted"])
        self.verdict_sub.config(text="Complete 12 measurements or press Calculate.", fg=self.p["muted"])
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._refresh_auto_labels()
        if self._ready("batch_info") and self.batch:
            self.batch_info.config(fg=self.p["green"])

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
        self.verdict_label.config(text="Recalibration in progress", fg=self.p["amber"])
        self.verdict_sub.config(text=f"As found: {verdict} ({self.recal_of.document_no}). "
                                     "Measure the 12 drops again after adjusting the pipette.", fg=self.p["muted"])
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._refresh_auto_labels()
        self._show_tab("Measurements")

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
        self.verdict_label.config(text="No results yet", fg=self.p["muted"])
        self.verdict_sub.config(text="Complete 12 measurements or press Calculate.", fg=self.p["muted"])
        self._refresh_slots()
        self._refresh_sidebar()
        self._refresh_output_buttons()
        self._show_tab("Setup")

    def _refresh_sidebar(self):
        if not self._ready("side_labels"):
            return
        p = self.p
        self.side_labels["Document"].config(text=self.v_doc.get() or "-")
        self.side_labels["Pipette"].config(text=f"Gilson {self.spec().model}")
        self.side_labels["Serial"].config(text=self.v_serial.get().strip() or "-")
        self.side_labels["Date"].config(text=self.v_date.get())
        if self.result:
            self.side_labels["Result"].config(text=self.result.verdict,
                                              fg=p["green"] if self.result.passed else p["red"])
        else:
            self.side_labels["Result"].config(text="pending", fg=p["muted"])

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def _refresh_history(self):
        if not self._ready("history_tree"):
            return
        self.history_tree.delete(*self.history_tree.get_children())
        marks = self.history.reminder_marks()
        for rec in self.history.list(search=self.v_search.get()):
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
            self.history_tree.insert("", "end", iid=str(rec.id), tags=("muted" if rec.no_reminder else rec.verdict,),
                                     values=(rec.document_no, rec.calibrated_at[:16], rec.model, rec.serial_no,
                                             rec.customer, rec.contact_name, rec.customer_email, rec.verdict, nxt,
                                             reminder))

    def _run_reminders(self, silent: bool):
        """Send the recalibration reminder e-mail for pipettes due within the
        configured number of days. Runs at start-up and from the History tab."""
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
        p = self.p
        win = tk.Toplevel(self, bg=p["surface"])
        win.title("Edit customer details")
        win.transient(self)
        win.grab_set()
        win.resizable(False, False)
        body = tk.Frame(win, bg=p["surface"])
        body.pack(padx=20, pady=16)
        tk.Label(body, text=f"{len(ids)} calibration(s) selected. Empty fields keep the current value.",
                 bg=p["surface"], fg=p["muted"], font=self.f_small).grid(row=0, column=0, columnspan=2,
                                                                          sticky="w", pady=(0, 8))
        vars_ = {}
        for i, (label, key) in enumerate((("Customer / company", "customer"), ("Contact person", "contact_name"),
                                          ("Customer e-mail", "customer_email")), start=1):
            tk.Label(body, text=label, bg=p["surface"], fg=p["muted"], font=self.f_small,
                     anchor="w").grid(row=i, column=0, sticky="w", pady=4, padx=(0, 14))
            v = tk.StringVar(value=getattr(first, key) if first and len(ids) == 1 else "")
            vars_[key] = v
            self._entry(body, v, width=38).grid(row=i, column=1, sticky="ew", ipady=3)

        def save():
            kw = {k: (v.get() if v.get().strip() else None) for k, v in vars_.items()}
            if len(ids) == 1:          # single row: allow clearing a field on purpose
                kw = {k: v.get() for k, v in vars_.items()}
            n = self.history.update_customer(ids, **kw)
            win.destroy()
            self._refresh_history()
            for i in ids:
                self.history_tree.selection_add(str(i))
            messagebox.showinfo("Edit customer", f"Customer details updated for {n} calibration(s).", parent=self)
        btns = tk.Frame(body, bg=p["surface"])
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(12, 0))
        Button(btns, self, "Cancel", win.destroy, "secondary").pack(side="left", padx=(0, 8))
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
            self.history_tree.selection_add(str(i))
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

    def _history_pdf(self):
        rec = self._selected_record()
        if not rec:
            return
        try:
            info, result = self._rebuild_from_record(rec)
        except (KeyError, ValueError) as exc:
            messagebox.showerror("History", f"This record cannot be rebuilt: {exc}", parent=self)
            return
        info.logo_path = self._logo_path()
        info.signature_path = self._signature_path()
        info.signer_name = self.cfg.signer_name
        target = filedialog.asksaveasfilename(
            parent=self, title="Re-create certificate", defaultextension=".pdf", filetypes=[("PDF", "*.pdf")],
            initialdir=self.cfg.pdf_folder or str(Path.home() / "Documents"),
            initialfile=default_filename(info, result.spec.model))
        if target:
            build_certificate(target, info, result)
            if messagebox.askyesno("History", f"Saved:\n{target}\n\nOpen it now?", parent=self):
                open_file(Path(target))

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
        self._show_tab("Results")

    # ------------------------------------------------------------------
    # Settings / theme / misc
    # ------------------------------------------------------------------
    def _open_settings(self):
        p = self.p
        win = tk.Toplevel(self, bg=p["surface"])
        win.title("Settings")
        win.transient(self)
        win.grab_set()
        win.resizable(False, False)
        body = tk.Frame(win, bg=p["surface"])
        body.pack(padx=20, pady=16)
        fields = (
            ("Calibrated by (operator)", "operator", str),
            ("Signer name (next to the signature)", "signer_name", str),
            ("Default e-mail recipient (certificates)", "email_to", str),
            ("Office copy on certificate e-mails (CC)", "email_cc", str),
            ("Office copy on reminders (CC)", "reminder_email_to", str),
            ("Remind this many days before the due date", "reminder_days_before", int),
            ("Send reminders automatically (yes/no)", "reminder_auto_send", _parse_bool),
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
            ("Connect to the balance at start-up (yes/no)", "auto_connect", _parse_bool),
            ("Start the program when Windows starts (yes/no)", "start_with_windows", _parse_bool),
            ("Default water temperature (°C)", "default_temperature_c", float),
            ("Default air temperature (°C)", "default_air_temperature_c", float),
            ("Default humidity (%)", "default_humidity_pct", float),
            ("Default pressure (hPa)", "default_pressure_hpa", float),
            ("PDF folder", "pdf_folder", str),
        )
        vars_: dict[str, tk.StringVar] = {}
        for i, (label, key, _) in enumerate(fields):
            tk.Label(body, text=label, bg=p["surface"], fg=p["muted"], font=self.f_small,
                     anchor="w").grid(row=i, column=0, sticky="w", pady=4, padx=(0, 14))
            value = getattr(self.cfg, key)
            v = tk.StringVar(value=("yes" if value else "no") if isinstance(value, bool) else str(value))
            vars_[key] = v
            self._entry(body, v, width=38).grid(row=i, column=1, sticky="ew", ipady=3)
        msg = tk.Label(body, text="", bg=p["surface"], fg=p["red"], font=self.f_small)
        msg.grid(row=len(fields), column=0, columnspan=2, sticky="w")

        def save():
            try:
                for _, key, typ in fields:
                    setattr(self.cfg, key, typ(vars_[key].get().strip()))
            except ValueError as exc:
                msg.config(text=f"Invalid value: {exc}")
                return
            self.cfg.save()
            try:
                autostart.set_enabled(self.cfg.start_with_windows)
            except OSError as exc:
                messagebox.showwarning("Settings", f"Could not change the Windows start-up entry:\n{exc}", parent=self)
            win.destroy()
            self._build()
        btns = tk.Frame(body, bg=p["surface"])
        btns.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="e", pady=(12, 0))
        Button(btns, self, "Cancel", win.destroy, "secondary").pack(side="left", padx=(0, 8))
        Button(btns, self, "Save", save, "primary").pack(side="left")

    def _toggle_theme(self):
        self.cfg.theme = "light" if self.cfg.theme == "dark" else "dark"
        self.cfg.save()
        self.p = PALETTES[self.cfg.theme]
        self._build()
        if self.result:
            self._show_results(self.result)
        if self.last_reading:
            self._show_reading(self.last_reading)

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
            from PIL import Image, ImageTk
            img = Image.open(path).convert("RGBA")
            ratio = 40 / img.height
            img = img.resize((max(1, round(img.width * ratio)), 40), Image.LANCZOS)
            return ImageTk.PhotoImage(img)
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
