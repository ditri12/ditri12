# LifeGene Pipette Calibration

Desktop program for the gravimetric calibration of Gilson pipettes with a
RADWAG analytical balance. It reads the balance live, records 4 weights at
the LOW / MID / HIGH test volume, converts them to volume, checks the
systematic and random error against the lab's acceptance limits and produces
a two-page PDF calibration certificate.

![Measure step](docs/screenshots/2_measure.png)

## The screens

A calibration is three steps shown in the header (click a step to go to it):
**1 Details**, **2 Measure**, **3 Result**. *History* is a button at the top
right. The interface is built with CustomTkinter, opens in a light theme (dark
mode is in Settings) and scales itself down on small displays. Shortcuts:
Enter saves the reading, Ctrl+N next pipette, Ctrl+E e-mail, Ctrl+R recalibrate.

| Details | Result | History |
|---|---|---|
| ![Details](docs/screenshots/1_details.png) | ![Result](docs/screenshots/3_result.png) | ![History](docs/screenshots/5_history.png) |

## What is new in version 2

Version 1 was a single 40 KB script. Version 2 is the same workflow rebuilt as
a small, tested application:

* **Package structure** - physics, statistics, balance protocol, certificate,
  storage and GUI are separate modules with unit tests (`pytest`).
* **Correct physics** - Z factor from water density (Tanaka 2001) and an air
  buoyancy correction; values match the ISO 8655-6 reference table.
  The Details step shows water density, air density and Z live.
* **Expanded uncertainty (k = 2)** per test volume on screen and on the certificate.
* **Demo mode** - a built-in balance simulator, so the program can be learned,
  demonstrated and tested without hardware ("Simulate drop" button).
* **Robust balance link** - background polling thread, tolerant parser
  (detached sign, `?`, `XS`/`XI`, `g`/`mg`), automatic reconnect message after
  repeated errors, Tare after every saved reading, Enter saves.
* **Calibration history** - every calculation is stored in a local SQLite
  database (document number, pipette, verdict, all raw weights). Document
  numbers are generated automatically (`LG-CAL-2026-0001`, ...), a certificate
  can be re-created from history at any time, and the Details step warns when a
  serial number was calibrated before.
* **Start with Windows** - on by default (Settings); the program registers
  itself in the user's Start-up entries so the reminders run every morning.
* **Settings dialog** - operator name (printed as "Calibrated by"),
  e-mail recipient, standard / procedure line, balance readability, default
  environment, PDF folder, next-calibration interval. Stored per user in
  `%APPDATA%\LifeGene\PipetteCalibration`.
* **Certificate** - the approved LifeGene / Gilson layout: logo and address,
  navy title banner, Document / Operator / Date / RESULT bar, three info
  columns (air and water temperature, pressure, humidity, Z factor, Standard
  W-004-04), one results block per test volume with normalised limits,
  "Canal 1" results row with A / CV marks, individual weights and volumes;
  page 2 with signature, contact details, decision-rule notes, the bold
  scope-of-calibration notice in a blue box, and the "shall not be reproduced
  except in full" footer. Always exactly two pages, no clipped text.
* **Full PIPETMAN catalogue** - Classic, Neo (N), L and Multi models with the
  original tip assignments (GS-10, DF30, D100, DF200, DF1000, ...).
* **Hebrew on the certificate** - customer, contact, comments and names
  typed in Hebrew print correctly (bundled DejaVu font, right-to-left
  ordering); the standard PDF fonts would show boxes.
* **Dark / light theme**, maximised window, logo from `assets/logo.png`.
* **Windows helpers** - `install.bat`, `run.bat`, and `build_exe.bat`
  (PyInstaller) to hand out a single `PipetteCalibration.exe`.

## Ready-made Windows program (no Python needed)

Every push of this folder builds `PipetteCalibration-<version>.exe` on a
Windows runner (`.github/workflows/build-pipette-exe.yml`) and publishes it
under **Releases** in this repository, together with a zip that contains the
README and a SHA256 list. Download the EXE, put it in any folder (optionally
with a `logo.png` next to it) and double-click it. Windows SmartScreen may
warn because the file is not code-signed: choose *More info* and *Run anyway*.
Settings and the calibration history are stored per user in
`%APPDATA%\LifeGene\PipetteCalibration`, and `app.log` in the same folder
records any error.

To build the EXE yourself on a Windows PC run `build_exe.bat`.

## Installation from source (Windows)

1. Install Python 3.10 or newer from python.org (tick *Add python to PATH*).
2. Copy this folder anywhere (e.g. `C:\PipetteCalibration`).
3. Double-click `install.bat` once.
4. Start the program with `run.bat`, or

```bash
python gilson_calibration.py
```

Optional: put the company logo in `assets/logo.png` (PNG, 400 px high or more).
For e-mail through Outlook the `pywin32` package is installed by `install.bat`;
without Outlook the default mail client opens instead.

## Daily use

1. **Details** - choose the model, enter the serial number and the customer.
   Tip, document number, calibration date and next calibration (+12 months)
   are filled in automatically and can be edited. Air temperature, pressure,
   humidity, water temperature and balance ID are on the same screen; water
   density, air density and the Z factor update live.
2. **Measure** - the program connects to the saved balance address
   (10.0.0.112 : 4001 by default) when it starts; *Connect* is
   in the header, and a click on the balance status opens the address, demo
   mode and disconnect options. The live reading is always shown. With **Auto-save when stable**
   (default) you only dispense: as soon as the balance reports a stable
   reading whose spread stays within 3 x readability + 0.01 % of the expected
   mass for 2 s (4 s for small volumes below 15 mg, i.e. P2, P10 and the low
   volumes of P20 and P100), and that is at least 30 % of the expected mass, the weight
   is stored, the balance is tared, a beep confirms, and the next slot is
   armed once the pan reads zero again. All times are in Settings. **Enter** or *Save reading* still save manually. *Zero* /
   *Tare* / *Undo last* / per-slot ✕ are available. Weights can also be
   typed: *Save typed weight* saves into the next slot (Enter), and
   clicking a line types or corrects that single weight, so the program
   works without a connected balance or with a reading from another one. Each volume card shows
   its verdict as soon as its 4 weights are in (green PASS or red FAIL with
   the systematic and random error against the limits; a second beep marks a
   failed volume), so a bad volume can be repeated before the certificate is
   closed. After the 12th weight the results are calculated automatically.
3. **Result** - PASS / FAIL with all figures. Nothing is saved to disk until
   you choose **Save PDF**, **Print** or **E-mail**. **E-mail**
   opens an Outlook draft to the customer's address, in Hebrew and addressed
   to the contact person, with the certificate attached and your Outlook
   signature below the text.
   **Next pipette** keeps the finished pipette aside and opens a
   small dialog for the next one: choose the model, type the serial number,
   press Enter, and the Measure step is ready for the first drop. Simply
   typing a different serial number on the Details step after a result does the
   same without the dialog. Email then attaches one PDF per pipette in
   a single message (Save PDF / Print handle all of them too). Calculating
   the same pipette again overwrites its record instead of failing on the
   document number.
   **Recalibrate after adjustment** is for a pipette that failed: adjust
   it and measure the same pipette again. Everything stays filled in, the
   new run gets the number of the first one with "-R1" (then -R2 ...), the
   certificate carries an "As found: FAIL (LG-CAL-...)" line, and the first
   attempt stays in the history marked "as found - replaced by ...", excluded
   from reminders and from the e-mail.
**History** - search past calibrations (also by customer), filter them (last
   7 days, due soon, failed), double-click to open the certificate, load one back into the form, **Continue customer** to pick a
   customer up again later (the selected calibrations, or all of that
   customer's calibrations of the same day, go back into the e-mail batch,
   the customer details fill the form, and the next pipette can be measured;
   Email then sends the earlier and the new certificates together),
   **E-mail** to e-mail any set of certificates in the standard
   customer message (one PDF each; rows of several customers go out as one
   message per customer), **Save PDFs** / **Print** for the selected rows,
   **Delete** one or several rows
   (Ctrl / Shift to multi-select, with confirmation), or switch the
   recalibration **reminders on / off** per calibration, **Edit customer** to
   fill in or correct customer, contact person and e-mail of past calibrations
   (several rows at once), or **Send reminder now** for the selected rows,
   which e-mails the customer immediately even if reminders are off for that
   calibration or one was already sent (an address is asked for when none is
   on record). The Details step has
   a reminder switch for the pipette you
   are calibrating now; muted rows are grey and show OFF in the Reminder
   column.

### Recalibration reminders

Each certificate carries a next-calibration date one year ahead. When the
program starts (and on *Send all due reminders* in the History screen) it looks for
pipettes whose date falls within the next 30 days or has passed, takes the
latest calibration of each serial number, and sends one e-mail per customer:
**To** the customer e-mail stored with the calibration, **CC** the LifeGene
office (naama@lifegene.co.il, changeable in Settings). The message is in
Hebrew, addressed to the contact person entered on the Details step (or the
company name), tells the customer that the annual calibration is due, lists
the pipettes with their certificate numbers and due dates, and invites them to
reply or contact the office for a quotation. Certificate e-mails are
addressed to the same contact person and copied to the office as well. Pipettes recorded without a customer e-mail are
listed in an internal message to the office only. Two guards prevent
nagging: each certificate is reminded once, and a customer address that
already received a reminder is not e-mailed again for a year (Settings:
*Do not e-mail the same customer again within*); pipettes that become due in
that period are marked as covered. The History screen shows for every
certificate whether and when a reminder was sent, and to whom. With *Send
reminders automatically* switched off, drafts are opened instead of sent. Outlook must be installed on the PC that runs the
program.

## Pipette models and limits

Single channel P2, P10, P20, P100, P200, P1000, P1200 (L series), P5000, P10mL and
multichannel P8x / P12x 10, 20, 200, 300, 1200. Test volumes and the
systematic / random error limits are listed in `pipette_cal/models.py`; see
`docs/PROTOCOL.md` for the formulas and the balance protocol.

## Development

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
python -m pipette_cal
```

| Module | Purpose |
|--------|---------|
| `pipette_cal/models.py` | pipette specs, test volumes, acceptance limits |
| `pipette_cal/physics.py` | water / air density, Z factor, weight to volume |
| `pipette_cal/stats.py` | mean, SD, errors, CV, uncertainty, pass/fail |
| `pipette_cal/scale.py` | RADWAG TCP protocol, parser, polling thread, simulator |
| `pipette_cal/certificate.py` | PDF certificate (reportlab) |
| `pipette_cal/storage.py` | settings file, SQLite history, document numbers |
| `pipette_cal/report.py` | open / print / e-mail (Outlook, keeps the user's signature) |
| `pipette_cal/reminders.py` | annual recalibration reminder e-mail |
| `pipette_cal/app.py` | Tkinter GUI |

The calibration is an internal, non-accredited procedure. The certificate
says so explicitly; do not remove that notice.
