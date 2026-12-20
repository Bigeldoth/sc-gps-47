# Testing and training guide

Reference document for every test, evaluation, and training workflow available
in SpaceDrive GPS. Read this before adding a new path — most needs are already
covered.

## TL;DR by intent

| I want to… | Use |
|---|---|
| Verify a code change didn't regress core logic | `pytest tests/` |
| Diagnose a "red overlay / bad coordinate" gameplay issue | Run app + read `logs/spacedrive.log` — see §3 |
| Improve glyph-level recognition (digits, letters) | Retrain TinyGlyphCNN — see §4 |
| Improve text recognition on coordinate rows | Fine-tune Tesseract LSTM — see §5 |
| Compare hybrid and full-text OCR on the same scene | Replay a static screenshot — see §6 |

Always activate the venv first: `.venv\Scripts\Activate.ps1` (Windows) or
`source .venv/bin/activate` (POSIX). The main app runs on Python 3.10–3.14.
Install `requirements.txt` for runtime dependencies. Add `requirements-dev.txt`
for ONNX training and export.

---

## 1. Unit tests (`tests/test_*.py`)

Pure-Python tests, no GPU, no Tesseract binary required for most of them.

```powershell
.venv\Scripts\python.exe -m pytest tests/ -v
```

Files:

- `test_bearing.py` — `normalize_angle_signed`, `ema_angle`,
  `calculate_relative_bearing`. SC X-axis inversion lives here.
- `test_navigation_format.py` — `format_distance` thresholds (m / km / Mm),
  `NavigationEngine.calculate_distance` corner cases.
- `test_velocity_tracker.py` — EMA smoothing, `is_moving` gate, reset on time
  gap, `calculate_velocity_bearing` against synthetic trajectories.

Add new tests next to the module they exercise. Keep them dependency-free
when possible — if you need cv2/numpy/torch, isolate the fixture so a
contributor without those libs can still run the rest of the suite.

---

## 2. Sample-image regression fixtures

`tests/sample_daylight_microtech 580.4026km -14.7753km 815.8260km.png` —
ground-truth-labeled in its filename. Use it to verify a code change still
recovers `X=580.4026, Y=-14.7753, Z=815.8260` from a static frame. Add new
samples by capturing a clean HUD region (top-right 600×45) and naming the
file with the expected coordinates space-separated. A future automated
suite can glob `tests/sample_*.png` and assert against the filename.

---

## 3. Live gameplay diagnostic

The primary "is this fix working" loop is run-the-app + read-the-log.

### Run

```powershell
.venv\Scripts\python.exe src\main.py
```

### Log location

Use `logs/spacedrive.log` under the user data directory (repository root
in development). Set `[Logging] level = DEBUG` in `config.ini` for detailed
output. The default is `INFO`.

### Things to grep for

| Pattern | Meaning |
|---|---|
| `Multi-pass consensus: X=… Y=… Z=…` | Two or more sources (OTSU Tesseract + ADAPTIVE Tesseract + ONNX vote) converged within `_CONSENSUS_TOL_KM` and were averaged. The healthy state. |
| `ONNX sanity gate:` | Tesseract's best pass disagreed by >50 km with ONNX → ONNX preferred. Indicates Tesseract is hallucinating. |
| `OCR rejection: sign-flip on X` | A `-X.XXX → +X.XXX` mirror-flip was caught and rejected (F2 gate). |
| `OCR rejection: implausible X-axis speed` | Per-axis 50 km/s cap fired (F1 gate). |
| `OCR rejection: implausible 3D speed` | 3D-norm backstop fired (F1 gate). |
| `Position extracted: …` | Pre-consensus, per-pass extraction. Don't trust as the "final" value. |
| `Position recovered via …regex` | A relaxed regex saved the frame after the strict `_RE_POS` failed. |

### Quick stats over a session

```bash
grep -c "Position extracted" logs/spacedrive.log    # total per-pass reads
grep -c "Multi-pass consensus" logs/spacedrive.log  # consensus hits
grep -c "OCR rejection" logs/spacedrive.log         # rejected by velocity/sign gates
```

Healthy session targets: consensus hits > 50 % of acceptances, rejections
under 10 %, no cascade of >5 consecutive `OCR rejection` lines (cascades
mean the buffer is stuck).

---

## 4. Glyph-level training: `TinyGlyphCNN` → ONNX

Used by the NCC-first hybrid pipeline (`config.ini → [OCR] glyph_engine =
onnx`). Recognises one character at a time on a 24×16 binary crop.

### Inputs

- **Real labeled crops**: `dataset/raw/{char_safe}/*.png` — auto-collected
  with `tools/dataset_builder.py` from video or live capture, dual-threshold
  (high → auto, mid → `_to_review`). Source: gameplay MP4 or live screen.
- **Synthetic crops**: `dataset/synthetic/{char_safe}/*.png` — generated
  from a TTF that matches the SC HUD font (`tools/find_sc_font.py` helps).

### Pipeline

```powershell
# 1. Auto-label real glyphs from a gameplay video.
.venv\Scripts\python.exe tools\dataset_builder.py --source video --video path\to\clip.mp4

# 2. Manually sort dataset/raw/_to_review/ into dataset/raw/{char}/.
#    Skip this step if you trust the auto-labeling on a high threshold.

# 3. (Optional) Generate synthetic glyphs for class balance.
.venv\Scripts\python.exe tools\dataset_synthetic.py --font tools\fonts\Electrolize-Regular.ttf --samples-per-char 200

# 4. Train + export ONNX.
.venv\Scripts\python.exe tools\train_model.py --data-real dataset\raw --data-synth dataset\synthetic --out models\ --epochs 30
```

Produces `models/spacedrive_ocr.onnx` and `models/spacedrive_ocr.classes.json`,
both auto-loaded by the runtime. Validate the export: the script runs an
ONNXRuntime sanity check vs the PyTorch checkpoint at the end.

### When to retrain

- The HUD font changed (CIG patch).
- A new character must be recognised (e.g. dataset only had digits + caps;
  now we need `:` and lowercase).
- Confusion matrix shows a stubborn 6↔8 or 0↔6 → harvest more real samples
  for those classes, bump `real_weight`, retrain.

---

## 5. Tesseract LSTM training on coordinate rows

The training tool generates a `.traineddata` file that Tesseract can use
in both hybrid and full-text modes.

### One-shot orchestrator

```powershell
.venv\Scripts\python.exe tools\train_tesseract.py `
    --video C:\path\to\gameplay.mp4 `
    --max-frames 1000 --max-iterations 4000
```

Steps the orchestrator runs:

1. Locate ``tesseract.exe`` / ``lstmtraining.exe`` / ``combine_tessdata.exe``
   on PATH or under ``C:\Program Files\Tesseract-OCR\``.
2. Run `scripts/build_tesseract_ncc_dataset.py` directly on the video. ONNX
   classifies the glyphs. Tesseract character boxes recover the navigation
   row when that pass fails. The script writes paired `.png` and `.gt.txt`
   files and records the training and evaluation splits. Use `--videos-dir C:\path\to\clips` in place
   of `--video` to process a directory of MP4 files.
3. Auto-download ``eng.traineddata`` from ``tessdata_best`` if the system one
   is the integer-quantised ``fast`` build (``lstmtraining`` rejects fast models).
4. For each pair, generate a ``.box`` file (naive even-spacing — CTC alignment
   refines it) and run ``tesseract <img> <stem> --psm 13 lstm.train`` to
   produce ``<stem>.lstmf``.
5. Run ``lstmtraining --continue_from eng.lstm …`` with the configured
   iteration budget, then ``lstmtraining --stop_training`` to package the
   final ``models/tessdata/spacedrive.traineddata``.

### Review labels before training

Run the dataset builder alone to review image and transcript pairs. Keep
`train.stems.txt` and `eval.stems.txt` alongside them. If you already have
these files, run only the training command with `--skip-prepare`.

```powershell
.venv\Scripts\python.exe scripts\build_tesseract_ncc_dataset.py `
    --video C:\path\to\gameplay.mp4 --output dataset\tesseract

.venv\Scripts\python.exe tools\train_tesseract.py --skip-prepare `
    --tess-dir dataset\tesseract --max-iterations 4000
```

### Wiring the fine-tuned model

```ini
# config.ini
[OCR]
tesseract_lang = spacedrive
tesseract_tessdata_dir = models/tessdata
```

At runtime, ``src/ocr.py`` resolves ``tesseract_lang``: if the
``<tessdata_dir>/<lang>.traineddata`` file is missing it warns and falls
back to ``eng``, so the app stays operational on a fresh clone even before
the model is built.

### Known pitfalls

- **`fast` vs `best` traineddata**: the orchestrator auto-downloads the
  float build (~15 MB). If you provide your own, it must be ≥ 10 MB.
- **CRLF line endings in listfiles**: Python's text-mode write promotes
  ``\n`` to ``\r\n`` on Windows and ``lstmtraining`` keeps the trailing
  ``\r`` as part of the path → "Deserialize header failed" on every
  sample. The orchestrator writes listfiles with explicit LF endings;
  do the same if you handcraft them.
- If `Compute CTC targets failed` appears, check that each transcript fits
  the visible row. Correct misread digits, decimal points and signs in
  `.gt.txt` files before training.
- **Tesseract configs**: ``lstm.train`` is a config keyword resolved via
  ``<tessdata-dir>/configs/lstm.train``. The orchestrator mirrors the
  system ``configs/`` directory into the work dir.

### Shipping the trained model

``models/`` is gitignored by default. Once you have a model with a
satisfactory BCER (target: ≤ 10 %) on a held-out validation clip,
force-add it so end users get a working GPS out of the box:

```powershell
git add -f models/tessdata/spacedrive.traineddata
git commit -m "ship: tesseract LSTM fine-tune (BCER=…%, dataset=…)"
```

Apache 2.0 derivative of ``eng.traineddata``. ~15 MB.

**Do NOT ship a model with BCER > 50 %** — the runtime auto-falls-back
to ``eng`` when the custom traineddata is missing, but if it's present
and bad we silently regress Tesseract for every user.

---

## 6. Compare OCR modes on the same screenshot

Set `[Debug] test_screenshot` in `config.ini` to the path of a saved
HUD screenshot and restart the app. Test `[OCR] pipeline_mode = hybrid`
with `glyph_engine = onnx` and `glyph_engine = ncc`. Repeat with
`pipeline_mode = full_text` for Tesseract alone. Compare each result with
the expected zone and coordinates. Clear `test_screenshot` and restart
before reading the live HUD again.

### Video replay (not yet automated)

We don't have a "feed a gameplay MP4 into the live pipeline" runner today.
Workaround: play the MP4 fullscreen on the same monitor + launch the app —
the screen-capture loop reads the video frames the same way it would read
the live game. `record2.mp4` (1440p 30 fps, ~71 s) is the reference clip
used while developing the F1-F5 noise-rejection gates.

If you want a deterministic replay (no timing jitter from the playback
window), see the open task to add a `--video` flag to `src/capture.py`.

---

## 7. Where to look when something is off

| Symptom | First grep / check |
|---|---|
| Overlay stays red | Check that the selected monitor shows `r_DisplayInfo 2` and look for `Position extracted` and `OCR rejection` in the log. |
| Coordinates jump 1500 km | `OCR rejection: sign-flip` count (F2 should catch nearly all) |
| Coordinates jump ~60 km | `OCR rejection: implausible Y-axis` (0↔6 confusion) |
| Position oscillates by ~200 m | Expected — median smoothing absorbs ±1 LSB noise on the 4th decimal |
| Multi-pass consensus rate < 30 % | OTSU/ADAPTIVE disagree too much. Bump `_CONSENSUS_TOL_KM` or check binarisation thresholds |

---

## 8. Files cheat sheet

```
tests/                          ← unit tests + this doc + sample fixtures
tools/dataset_builder.py        ← real glyph harvesting
tools/dataset_synthetic.py      ← TTF-based synthetic glyphs
tools/train_model.py            ← TinyGlyphCNN training + ONNX export
tools/train_tesseract.py        ← Tesseract LSTM training
scripts/build_tesseract_ncc_dataset.py  ← video → image/transcript pairs
models/                         ← ONNX classifier and class labels
dataset/                        ← scratch space for labeled crops (gitignored)
```
