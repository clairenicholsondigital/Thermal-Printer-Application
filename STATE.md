# Thermal Prep 1.6.0 (branch `robust-actual-size`, not released) — 9 December 2026

1.6.0 makes A4 PDF Actual size robust and checkable, with no correction factor:
- placement is "Top, long side across" by default (lossless quarter turn, 10 mm from the top),
  with "As on the page" kept byte-identical to 1.5.0;
- measuring scales sit beside the drawing, in empty space only;
- the final printer bytes are read back before sending, and the print stops if they differ
  from the preview by more than two dots;
- a print journal (`~/.config/thermal-prep/print-journal.json`) survives restarts and is
  included in the problem report;
- measured scale lengths are recorded per print (tolerance 0.5 mm) and never applied as a
  correction;
- `/UserUnit` PDFs are refused and `/Rotate` is recorded;
- the Fill A4 size wording allows for the driver's 95.3% fit.

Picture (JPG/PNG) Actual size still uses the earlier empirical corrections; unchanged.
No new shipped files: the 1.5.0 strict updater manifest can install it. Not published,
not installed, not printed. Validation is in VALIDATION.md. Analysis behind it:
/root/reports/f11-actual-size-debug-20261209/REPORT.md.

Next physical step: one Actual-size print of the real PDF at the default settings. Measure
its two scales in Check the printed size, then save a problem report.

---

# Rongta F11 A4 PDF Actual size — 6 December 2026

Source version: 1.5.0. The currently published stable release is v1.4.3 at
beeba040f5b76c7fccf1428a0cc1b5653b786895. Dad's installed version and firmware have
not been verified. No Pi installation, Bluetooth transmission or physical print
was performed during this work.

The approved workflow is: open an A4 PDF containing known-size artwork, select
Actual size, then Print. Keep the full PDF page's scale and original positions.
Do not crop to ink, recenter, add a border, apply old empirical corrections or
silently shrink content. Stop if the driver cannot retain some ink positions.
Fill A4 and the previous picture preparation path remain available separately.

Implemented in app.py, converter.py and printer_driver.py. The official F11
encoder is retained; one inverse geometric transform feeds it an explicit CUPS
raster, bypassing CUPS image DPI inference/fitting. Binary and PPD hashes are
pinned. Varying darkness/feed parameters observed in the vendor output are
normalised to the requested darkness value 8 and intended 60 mm eject feed,
with fresh CRCs across all print modes; image packets are retained.
The checked print cache includes metadata, preventing reuse across size modes.
The UI hides irrelevant geometry/calibration controls for PDF Actual size and
shows original scale/positions. Picture preparation waits for saved corrections;
failed loading is shown instead of silently changing scale.

Validation: 111 Python tests passed. The full browser suite passed 1,159 checks
at 360, 390, 480, 800, 1024, 1280, 1440 and 1920 pixels with real file conversion
and simulated printer/update operations. A final focused run passed 297 browser
checks at 390 and 1280 px. Twenty-eight real-driver jobs passed on
x86_64 and emulated Pi aarch64; source and decoded positions/dimensions match
within two dots, ten repeats per architecture match hashes, and matching cross-architecture cases
also match hashes. See VALIDATION.md and scripts/verify-f11-actual.py.

UI measurement (original → updated, same 900 px viewport height): at 390 px,
Adjust plus More options is 2.2 → 1.8 screens; at 1280 px it is 1.6 → 1.1.
No horizontal overflow at 360/390/1280/1440. Empty-area counts on those working
states remain 0 on phone and 1 on desktop. Shared control heights and type scale
are retained; the removed desktop border input was 54 px high. Existing general
layout/icon flags were not treated as a request for a redesign. Marked phone and
desktop screenshots were inspected.

The update uses the unchanged strict file manifest and dependencies/protocol 1;
the new driver helper is inside printer_driver.py. The unmodified 1.4.3 updater
successfully staged the 1.5.0 package and retained its existing driver files.

Evidence and build artifacts: /root/reports/f11-size-audit-20261206/.
Next: install the prepared version on the Pi, explicitly print the same A4 PDF
twice, and compare ruler width/height/positions with the per-print job hashes.
Do not claim a physical fix until that passes. Matching bytes with changing
physical height require investigation of delivery/firmware/paper feed.
