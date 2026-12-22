"""CustomTkinter building blocks shared by the screens and dialogs.

The label / button classes accept the short tkinter option names (``fg``,
``bg``) in ``config`` so the application logic can update them in one line.
"""
from __future__ import annotations

import sys
import tkinter as tk
import tkinter.font as tkfont

import customtkinter as ctk

LIFE_GREEN, GENE_BLUE = "#77b957", "#2e7db6"

PALETTES = {
    "light": dict(bg="#f3f5f9", surface="#ffffff", surface2="#eef2f7", border="#dfe5ed",
                  text="#0f172a", muted="#5b6b80", accent="#2e7db6", accent_hover="#256a9c",
                  green="#3f8f2c", green_hover="#34781f", green_soft="#e6f4e1", red="#dc2626",
                  red_hover="#b91c1c", red_soft="#fde8e8", amber="#b45309", idle="#64748b",
                  entry="#ffffff", active="#e3effa", line="#b4c0cf", off="#94a3b8", knob="#475569", picked="#b9d9ef",
                  low="#2563eb", mid="#0e7490", high="#7c3aed"),
    "dark": dict(bg="#0f172a", surface="#1e293b", surface2="#2b3a50", border="#334155",
                 text="#e2e8f0", muted="#9fb0c5", accent="#3b8fcc", accent_hover="#2e7db6",
                 green="#62b34a", green_hover="#4c9636", green_soft="#1d3b22", red="#f87171",
                 red_hover="#dc2626", red_soft="#4c1d24", amber="#f59e0b", idle="#64748b",
                 entry="#0f1a2e", active="#233a55", line="#475a75", off="#64748b", knob="#ffffff", picked="#2e6f9e",
                 low="#60a5fa", mid="#22d3ee", high="#a78bfa"),
}

# Logical size the screens are designed for; smaller displays are scaled down.
DESIGN_W, DESIGN_H = 1300, 770


def pick_font(candidates: tuple[str, ...], fallback: str) -> str:
    families = set(tkfont.families())
    return next((name for name in candidates if name in families), fallback)


def fit_factor(screen_w: int, screen_h: int, dpi_scale: float) -> float:
    """Extra scaling so the whole layout fits a small or high-DPI display.
    About 70 px of the height belong to the taskbar and the title bar."""
    room_w, room_h = screen_w / dpi_scale, screen_h / dpi_scale - 70
    return max(0.6, min(1.0, room_w / DESIGN_W, room_h / DESIGN_H))


def hairline(app, pixels: float = 1) -> float:
    """Line width that still covers *pixels* real pixels when the UI is scaled
    down (1 logical pixel would round to nothing and borders would vanish)."""
    return max(pixels, (pixels + 0.1) / app.ui_scale)


def _translate(kw: dict) -> dict:
    if "fg" in kw:
        kw["text_color"] = kw.pop("fg")
    if "bg" in kw:
        kw["fg_color"] = kw.pop("bg")
    return kw


class Label(ctk.CTkLabel):
    def __init__(self, master, app, text="", font=None, fg=None, **kw):
        kw.setdefault("height", 0)
        super().__init__(master, text=text, font=font or app.f_body, text_color=fg or app.p["text"], **kw)

    def config(self, **kw):
        self.configure(**_translate(kw))


class Pill(ctk.CTkLabel):
    def __init__(self, master, app, text, colour, fg="#ffffff", **kw):
        super().__init__(master, text=text, fg_color=colour, text_color=fg, font=app.f_caption,
                         corner_radius=12, height=26, padx=6, **kw)

    def set(self, text: str, colour: str, fg: str = "#ffffff"):
        self.configure(text=text, fg_color=colour, text_color=fg)


class Button(ctk.CTkButton):
    def __init__(self, master, app, text, command, kind="secondary", width=0, height=40, **kw):
        p = app.p
        filled = {"primary": (p["accent"], p["accent_hover"]), "success": (p["green"], p["green_hover"])}
        if kind in filled:
            look = dict(fg_color=filled[kind][0], hover_color=filled[kind][1], text_color="#ffffff",
                        text_color_disabled="#e5e7eb", border_width=0)
        else:
            colour = p["red"] if kind == "danger" else p["text"]
            look = dict(fg_color=p["surface"], hover_color=p["surface2"], text_color=colour,
                        text_color_disabled=p["off"], border_width=hairline(app), border_color=p["line"])
        self._look, self._off = look, p["off"]
        super().__init__(master, text=text, command=command, width=width, height=height, corner_radius=11,
                         font=app.f_button, **look, **kw)

    def set_enabled(self, enabled: bool):
        kw = {"state": "normal" if enabled else "disabled"}
        if self._look["border_width"] == 0:
            kw["fg_color"] = self._look["fg_color"] if enabled else self._off
        self.configure(**kw)


class Card(ctk.CTkFrame):
    """White rounded card; content goes into ``body``."""

    def __init__(self, master, app, title="", accent=None, pad=(20, 14)):
        p = app.p
        super().__init__(master, fg_color=p["surface"], corner_radius=16, border_width=hairline(app),
                         border_color=p["border"])
        inner = ctk.CTkFrame(self, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=pad[0], pady=pad[1])
        if title:
            head = ctk.CTkFrame(inner, fg_color="transparent")
            head.pack(fill="x", pady=(0, 8))
            if accent:
                ctk.CTkFrame(head, width=10, height=10, corner_radius=5, fg_color=accent).pack(
                    side="left", padx=(0, 8))
            Label(head, app, title, app.f_h).pack(side="left")
        self.body = ctk.CTkFrame(inner, fg_color="transparent")
        self.body.pack(fill="both", expand=True)


def frame(master, **kw) -> ctk.CTkFrame:
    kw.setdefault("fg_color", "transparent")
    return ctk.CTkFrame(master, **kw)


def entry(master, app, var, width=200, mono=False, on_enter=None) -> ctk.CTkEntry:
    p = app.p
    e = ctk.CTkEntry(master, textvariable=var, width=width, height=36, corner_radius=9, border_width=hairline(app),
                     fg_color=p["entry"], border_color=p["line"], text_color=p["text"],
                     font=app.f_mono if mono else app.f_body)
    if app.ui_scale < 1:               # keep the inner field clear of the rounded-down border
        e._entry.grid_configure(pady=3)

    def enter(_event):                 # Enter inside a field never saves a balance reading
        if on_enter:
            on_enter()
        return "break"
    e.bind("<Return>", enter)
    e.bind("<FocusIn>", lambda _e: e.configure(border_color=p["accent"]))
    e.bind("<FocusOut>", lambda _e: e.configure(border_color=p["line"]))
    return e


def option_menu(master, app, var, values, width=300) -> ctk.CTkOptionMenu:
    p = app.p
    return ctk.CTkOptionMenu(master, variable=var, values=values, width=width, height=36, corner_radius=9,
                             fg_color=p["surface2"], button_color=p["accent"], button_hover_color=p["accent_hover"],
                             text_color=p["text"], dropdown_fg_color=p["surface"], dropdown_text_color=p["text"],
                             dropdown_hover_color=p["surface2"], font=app.f_body, dropdown_font=app.f_body,
                             dynamic_resizing=False)


def switch(master, app, text, var, onvalue=True, offvalue=False) -> ctk.CTkSwitch:
    p = app.p
    return ctk.CTkSwitch(master, text=text, variable=var, onvalue=onvalue, offvalue=offvalue, font=app.f_body,
                         text_color=p["text"], progress_color=p["green"], fg_color=p["idle"],
                         button_color=p["knob"], button_hover_color=p["knob"])


class Dialog(ctk.CTkToplevel):
    """Modal dialog centred on the main window; content goes into ``body``."""

    def __init__(self, app, title: str, icon=None):
        super().__init__(app, fg_color=app.p["surface"])
        self.title(title)
        self.resizable(False, False)
        self.transient(app)
        self.body = frame(self)
        self.body.pack(padx=24, pady=20)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.after(30, lambda: self._place(app))
        if icon and sys.platform.startswith("win"):
            # CustomTkinter installs its own icon 200 ms after creation
            self.after(260, lambda: self._set_icon(icon))

    def _set_icon(self, icon):
        try:
            self.iconbitmap(str(icon))
        except tk.TclError:
            pass

    def _place(self, app):
        try:
            self.update_idletasks()
            x = app.winfo_rootx() + (app.winfo_width() - self.winfo_reqwidth()) // 2
            y = app.winfo_rooty() + (app.winfo_height() - self.winfo_reqheight()) // 3
            tk.Toplevel.geometry(self, f"+{max(0, x)}+{max(0, y)}")      # real pixels, no scaling
            self.lift()
        except tk.TclError:
            return                     # closed before it was shown
        self._make_modal()

    def _make_modal(self):
        # polled, not wait_visibility(): that blocks forever when the window is already visible
        try:
            if self.winfo_viewable():
                self.grab_set()
            else:
                self.after(50, self._make_modal)
        except tk.TclError:
            pass
