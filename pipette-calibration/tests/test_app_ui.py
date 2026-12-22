"""Builds the real window (skipped where there is no display)."""
import json
import tkinter as tk

import pytest

from pipette_cal import app as app_module
from pipette_cal.storage import AppConfig, History
from pipette_cal.ui import Dialog, fit_factor


def test_fit_factor():
    assert fit_factor(1920, 1080, 1.0) == 1.0
    assert fit_factor(1366, 768, 1.0) < 1.0             # small laptop: scaled down
    assert fit_factor(1920, 1080, 1.5) < 1.0            # full HD at 150 %
    assert fit_factor(640, 480, 1.0) == 0.6


def test_old_settings_switch_to_the_light_theme_once(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(AppConfig, "path", classmethod(lambda cls: path))
    path.write_text(json.dumps({"theme": "dark", "scale_ip": "10.0.0.5"}))
    cfg = AppConfig.load()
    assert (cfg.theme, cfg.scale_ip) == ("light", "10.0.0.5")
    cfg.theme = "dark"
    cfg.save()
    assert AppConfig.load().theme == "dark"             # a later choice is kept


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(AppConfig, "path", classmethod(lambda cls: tmp_path / "config.json"))
    monkeypatch.setattr(app_module.autostart, "is_supported", lambda: False)
    for name in ("showinfo", "showwarning", "showerror"):
        monkeypatch.setattr(app_module.messagebox, name, lambda *a, **k: None)
    monkeypatch.setattr(app_module.messagebox, "askyesno", lambda *a, **k: True)
    try:
        window = app_module.App(AppConfig(auto_connect=False), History(tmp_path / "h.sqlite"))
    except tk.TclError as exc:
        pytest.skip(f"no display: {exc}")
    yield window
    window._on_close()


def test_three_steps_manual_entry_recalibration_and_batch(app):
    app.v_customer.set("מעבדה")
    app.v_serial.set("GK1")
    app._show_tab("Measure")
    volumes = [v for v in app.spec().test_volumes for _ in range(4)]
    for v in volumes:                                   # 30 % too much: must fail
        app.v_manual.set(f"{v * 1.3} mg")
        app._save_manual()
    app._calculate()
    app.update()
    assert app.current_tab.get() == "Result" and app.result.verdict == "FAIL"
    app._recalibrate()
    assert app.v_doc.get().endswith("-R1") and app.current_tab.get() == "Measure"
    for v in volumes:
        app.v_manual.set(f"{v * 0.997} mg")
        app._save_manual()
    app._calculate()
    assert app.result.verdict == "PASS"
    app._add_another_pipette()
    app.update()
    assert len(app.batch) == 1 and app.v_customer.get() == "מעבדה"
    assert [w for w in app.winfo_children() if isinstance(w, Dialog)]
    app._show_tab("History")
    assert len(app.history_tree.get_children()) == 2
    app.v_filter.set("Failed")
    app._refresh_history()
    assert len(app.history_tree.get_children()) == 1
