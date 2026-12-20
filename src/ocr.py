"""OCR pipeline for the Star Citizen HUD debug overlay.

Pipeline (NCC-first since Phase E):
  1. Capture (see capture.py) → 2 binary passes (otsu, adaptive) + CLAHE
     enhanced grayscale
  2. NCC/ONNX (once per frame): segment glyphs on 'otsu', classify crops on
     'enhanced' grayscale. If the reconstruction yields valid coords (and
     eventually zone once alphabetic templates exist), Tesseract is
     skipped entirely.
  3. Tesseract fallback OEM3 PSM6 on the binary passes in parallel
     (ThreadPoolExecutor). NCC coords are reused if available.
  4. Post-OCR normalization (Pos:_, lkm/Km, stray underscores)
  5. Strict Pos regex with 3-4 decimal places
  6. If the regex fails: attempt to recover the missing '.'
  7. Geographic range validation (|coord| < 30000 km)
  8. Multi-pass consensus: if ≥2 passes converge within ±1.0 km, average;
     otherwise, best score

HUD navigation uses the local row immediately above the matching absolute
coordinate rows. Older, short captures can still use the third text row.
All passes receive the same isolated row, independent of the Client header.
Root/SolarSystem frames are still rejected. The legacy result key ``ooc``
stores the selected row's zone for compatibility with saved POIs.

Phase E architecture:
  - Segmentation: binary 'otsu' (good at locating bounding boxes even when
    characters are thickened).
  - Classification: CLAHE-enhanced grayscale (preserves the gradient detail
    that binary thresholding destroys).
"""
import pytesseract
import re
import cv2
import os
import sys
import shutil
import logging
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from app_paths import bundle_dir, install_dir
from sc_ocr.templates import TemplateLibrary
from sc_ocr.segment import find_glyph_regions
from sc_ocr.classify import classify_batch
import numpy as np

logger = logging.getLogger(__name__)

# ─── Regex ────────────────────────────────────────────────────────────

_RE_ZONE = re.compile(r'Zone:\s*SolarSystem[_-]?([\d\w]+?)(?:Pos|Zone|$|\s)', re.IGNORECASE)
# Per-axis pattern: either "<n>.<3-4 decimals> km" (full-km display) or
# "<n>.<1-2 decimals> m" (SC switches to meters when an axis is small,
# typically a few km from the zone origin — e.g. `5156.60m`). The two
# capture groups per axis are mutually exclusive: exactly one is populated
# per axis. `(?!k)` after `m` prevents the meter branch from gobbling the
# 'm' of 'km'.
_RE_AXIS = r'(?:(-?\d+\.\d{3,4})\s*km|(-?\d+\.\d{1,2})\s*m(?!k))'
# The last axis can be clipped by the right edge of the capture.
_RE_AXIS_LAX_LAST = r'(?:(-?\d+\.\d{2,4})\s*km|(-?\d+\.\d{1,2})\s*m(?!k))'

_RE_POS = re.compile(
    # Strict 3-axis Pos: line. Per axis: 3-4 decimals (km) OR 1-2 decimals
    # (m). Each match yields 6 groups: (km, m) × 3 axes. If Tesseract drops
    # a digit, the precision constraint rejects the noisy reading rather
    # than recording an approximate position.
    rf'[Pp]os:?\s*{_RE_AXIS}\s*{_RE_AXIS}\s*{_RE_AXIS}',
    re.IGNORECASE,
)
# Fallback regex used only when _RE_POS fails: relaxes the third axis km
# decimal count to 2-4 to handle a clipped final digit. First two
# axes stay strict so we never match a noisy partial reading by accident.
_RE_POS_RELAXED_LAST = re.compile(
    rf'[Pp]os:?\s*{_RE_AXIS}\s*{_RE_AXIS}\s*{_RE_AXIS_LAX_LAST}',
    re.IGNORECASE,
)
# Headless triple-coord regex: matches three axis blocks anywhere in the
# string, no `Pos:` prefix required. Used ONLY as a last resort on lines
# that already look like OOC navigation (contains an OOC zone token), to
# recover frames where OCR lost the 'Pos:' keyword (or rendered it as
# digits, e.g. '905').
_RE_POS_HEADLESS = re.compile(
    rf'{_RE_AXIS}\s*{_RE_AXIS}\s*{_RE_AXIS_LAX_LAST}',
    re.IGNORECASE,
)


def _km_from_axis_groups(km_grp, m_grp):
    """Convert the (km, m) capture pair of an axis to a value in km.

    The 6-group Pos regexes alternate (km_grp, m_grp) per axis. Exactly one
    is non-None — call this helper once per axis. Returns None only if both
    are absent (shouldn't happen on a successful match).
    """
    if km_grp is not None:
        return float(km_grp)
    if m_grp is not None:
        return float(m_grp) / 1000.0
    return None


def _pos_match_to_coords(match):
    """Convert a successful _RE_POS / _RE_POS_RELAXED_LAST / _RE_POS_HEADLESS
    match to an (x, y, z) tuple in km, or None on conversion failure.
    """
    try:
        x = _km_from_axis_groups(match.group(1), match.group(2))
        y = _km_from_axis_groups(match.group(3), match.group(4))
        z = _km_from_axis_groups(match.group(5), match.group(6))
    except (ValueError, IndexError):
        return None
    if None in (x, y, z):
        return None
    return (x, y, z)


# Allow a lost Pos token only on a recognisable zone row. Some HUD fonts
# produce digit substitutions within names such as Stanton or ArcCorp.
_RE_OOC_HINT = re.compile(
    r'(?:[t5]\w{1,5}t[ao0]\w*?[n0o]|[ao4][r5]c\w?[cC50]\w*|microt|hurst|crusad|cellin|stanton|tanton)',
    re.IGNORECASE,
)
# Rejects Root/SolarSystem lines (absolute frame ~14 M km, unusable).
_RE_POS_SYSTEM_FRAME = re.compile(
    r'(?<![a-zA-Z])r[o0e]{1,3}t(?![a-zA-Z])|solar\s*system',
    re.IGNORECASE,
)

# Extracts the zone name before "Pos:" — accepts any format (OOC_, GrimHex, etc.)
_RE_ZONE_NAME = re.compile(r'^(.*?)\s*[Pp]os:?\s*', re.IGNORECASE)


def _is_instance_position(zone, line):
    """Reject metre-only cockpit rows with a long runtime entity ID.

    These can be the third row when a Client header is visible and the
    absolute rows are clipped. Ordinary metre-only local zones remain valid.
    """
    tail = re.sub(r'[\s_]', '', zone)[-14:]
    return sum(c.isdigit() for c in tail) >= 9 and _is_meter_line(line)

# For missing '.' recovery: 7 or 8 digits before 'km'.
# e.g. '41335653km' (7 digits = 4 integer + 3-4 potential decimals).
_RE_DIGITS_KM = re.compile(r'(-?)(\d{6,9})\s*km', re.IGNORECASE)


# ─── Geographic validation (Phase B) ────────────────────────────────────

# A plausible OOC coordinate stays below 30 000 km in absolute value.
# The Stanton system is ~60 000 km in diameter, and any POI on a
# planet/moon/station is always within that radius. Beyond → OCR hallucination
# (typically the Root/SolarSystem frame that slipped through).
_OOC_COORD_MAX_KM = 30_000.0


def _coords_in_range(x, y, z):
    """True if (x, y, z) is within the plausible OOC range."""
    return (
        abs(x) < _OOC_COORD_MAX_KM
        and abs(y) < _OOC_COORD_MAX_KM
        and abs(z) < _OOC_COORD_MAX_KM
    )


# ─── Tesseract configuration (Phase C) ────────────────────────────────

# `classify_bln_numeric_mode=1` forces numeric baseline normalization,
# reducing 5↔S, 0↔O, 1↔l confusion on HUD digits.
_TESSERACT_CONFIG_BASE = (
    r'--oem 3 --psm 6 '
    r'-c preserve_interword_spaces=1 '
    r'-c classify_bln_numeric_mode=1 '
    r'-c tessedit_char_whitelist=0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz:._- '
)


def resolve_tesseract_path(tesseract_path=None) -> str | None:
    """Find the executable even when an older profile points to another OS."""
    try:
        configured = os.path.expandvars(str(tesseract_path or "").strip().strip('"'))
        if configured:
            path = Path(configured).expanduser()
            if path.is_file():
                return str(path.resolve())
            if path.parent == Path("."):
                command = shutil.which(configured)
                if command:
                    return command
    except (OSError, RuntimeError, ValueError):
        # A stale user directory or broken link must not prevent auto-detection.
        logger.debug("Ignoring unusable Tesseract path override")

    candidates = [install_dir() / "tesseract" / "tesseract.exe"]
    if sys.platform == "win32":
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            root = os.environ.get(key)
            if root:
                candidates.append(Path(root) / "Tesseract-OCR" / "tesseract.exe")
    else:
        candidates.extend(Path(folder) / "tesseract" for folder in (
            "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin",
        ))
    for path in candidates:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return shutil.which("tesseract")


def _build_tesseract_config():
    """Builds the Tesseract config with user_words/patterns if present.

    `data/user_words.txt`: one word per line (Stanton, Hurston, OOC_X...).
    `data/user_patterns.txt`: one pattern per line (\\n* for digit, etc.).

    Tesseract weights hypotheses that match these dictionaries/patterns,
    reducing hallucinations on known names.
    """
    config = _TESSERACT_CONFIG_BASE
    if getattr(sys, 'frozen', False):
        base_dir = os.path.dirname(sys.executable)
    else:
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    user_words = os.path.join(base_dir, 'data', 'user_words.txt')
    user_patterns = os.path.join(base_dir, 'data', 'user_patterns.txt')
    if os.path.exists(user_words):
        config += f' -c user_words_file={user_words}'
        logger.debug(f"Tesseract user_words: {user_words}")
    if os.path.exists(user_patterns):
        config += f' -c user_patterns_file={user_patterns}'
        logger.debug(f"Tesseract user_patterns: {user_patterns}")
    return config



# ─── Post-OCR corrections ─────────────────────────────────────────────

_OCR_CORRECTIONS = {
    'Zore:': 'Zone:',
    'SolarSystern': 'SolarSystem',
    'So1arSystem': 'SolarSystem',
    'SovarSysten': 'SolarSystem',
    'SolarSysten': 'SolarSystem',
    'Camdir': 'CamDir',
    'CarmDir': 'CamDir',
    'CarnDir': 'CamDir',
    'Cam0ir': 'CamDir',
    'CarnOir': 'CamDir',
    'RoetPos': 'RootPos',
    'Roet_Pos': 'Root_Pos',
    'R0ot': 'Root',
    'Rcot': 'Root',
    'GGC': 'OOC',
    'Micratech': 'Microtech',
    # Common confusions in the OOC and Zone prefixes.
    'Ooc ': 'OOC ',
    '00c ': 'OOC ',
    'O0c ': 'OOC ',
    '0oc ': 'OOC ',
    'Zone;': 'Zone:',
    'Zane:': 'Zone:',
    'Zane;': 'Zone:',
    'Zose;': 'Zone:',
    'Zaner': 'Zone:',
    'Zoner': 'Zone:',
}


def _normalize_ooc_line(line):
    """Normalizes an OOC line before applying _RE_POS.

    Scope corrections to the surrounding digits and separators to avoid
    corrupting zone names.
    """
    # 1. Missing space before Pos: ('OOC_L2Pos:' → 'OOC_L2 Pos:')
    line = re.sub(r'(?<=[^\s])([Pp]os:)', r' \1', line)
    # 2. Pos:_ → Pos:  (underscore/multiple spaces after the colon)
    line = re.sub(r'(Pos:?)[\s_]+', r'\1 ', line)
    # 3. Common 'Pos' misreads in the HUD font:
    #   - 'P' is confused with '9' (similar curve)
    #   - 'o' is confused with 0/a/9/Q
    #   - 's' is confused with 5/S/a/6
    #   - the trailing ':' is dropped or read as i/!/;/,/.
    # Canonicalise to 'Pos:' whenever the token is followed by ':' or any
    # close-enough terminator. The lookbehind only blocks letters (not
    # digits) — OCR can glue 'P05' onto a preceding digit run
    # like 'A5C5059P05', and `9P05` is still a real Pos token.
    line = re.sub(
        r'(?<![A-Za-z])[Pp9][0oOaA9qQ][sSa56][:\s;,.!iI|]?',
        lambda m: 'Pos:' if m.group(0)[-1] in ':;,.!iI|' else (
            'Pos ' if m.group(0)[-1] in ' \t' else 'Pos'
        ),
        line,
    )
    # 4. G/O → 0 in digit contexts (green channel artefact: 586.4G26 → 586.4026)
    line = re.sub(r'(?<=[\d.])[GO](?=[\d.])', '0', line)
    line = re.sub(r'(?<=\d)[GO](?=\s*km)', '0', line)
    # 4b. Z → 2 fix-up RUN EARLY (before km canon) so `-103.597Zk` first
    # becomes `-103.5972k` and the km rule below can then turn it into 'km'.
    line = re.sub(r'(?<=[\d.])Z(?=[\dk])', '2', line)
    line = re.sub(r'(?<=[-\s])Z(?=\d)', '2', line)
    # 5. Repair a garbled 'm' in 'km' at a coordinate boundary.
    line = re.sub(
        r'(?<=\d)k[^\s\-\d](?=[\s\-\d]|$)', 'km', line,
    )
    line = re.sub(r'(?<=\d)k(?=[\s\-]|$)', 'km', line)
    # 5b. Stranded 'k' followed by 'm' on the next side after extra junk:
    # 'km7' → 'km' (drop trailing alnum hallucinated AFTER a valid km).
    line = re.sub(r'(?<=\dkm)[a-zA-Z0-9](?=\s|$)', '', line)
    # Legacy variants (Tesseract) — kept for back-compat.
    line = re.sub(r'(?<=[\d.])[lLiI1]?[kK][mMnNhH](?=[\s_\-\d]|$)', 'km', line)
    line = re.sub(r'km[\s_]+(-?\d)', r'km \1', line)
    # 6. Comma decimal separator: -748,258 → -748.258.
    line = re.sub(r'(?<=\d),(?=\d)', '.', line)
    # 7. J ↔ 7 in coord position (after sign / whitespace).
    line = re.sub(r'(?<=[-\s])J(?=\d)', '7', line)
    # 8. Z ↔ 2 — also already handled in step 4b but re-run here in case the
    # Pos canon / G→0 step turned an alnum context into a digit one.
    line = re.sub(r'(?<=[\d.])Z(?=[\dk])', '2', line)
    line = re.sub(r'(?<=[-\s])Z(?=\d)', '2', line)
    # 9. Space inside a coordinate ('-263 .8255' → '-263.8255').
    line = re.sub(r'(\d)\s+\.(\d)', r'\1.\2', line)
    # 9b. OCR can replace the decimal point with a space or drop it
    # entirely. We can only safely insert it inside a Pos line where we
    # expect '<1-3 digit integer>.<3-4 digit fraction>km'. Constraint kept
    # tight so we don't merge legitimate space-separated tokens.
    line = re.sub(
        r'(?<=\d)\s+(\d{3,4})(?=\s*km)', r'.\1', line,
    )
    # 9c. Collapse space after a leading negative sign ('- 263' → '-263')
    # when the next token is clearly a coordinate.
    line = re.sub(r'(?<=\s)-\s+(?=\d+\.)', '-', line)
    # 10. Missing space before negative coord ('P05:-748' → 'P05: -748').
    line = re.sub(r'(?<=[Pp]os:)(-?\d)', r' \1', line)
    return line


def _is_meter_line(line: str) -> bool:
    """True if the line expresses ALL coordinates in meters (no km at all).

    Used together with a runtime entity ID to exclude cockpit positions.
    A metre-only row can still be valid in a local zone.

    Mixed-unit lines (e.g. ``Pos: 5156.60m -280.9130km -42.5880km``) are
    legitimate OOC reads where one axis happens to be close enough to the
    zone origin that SC switched it to meters. These return False and are
    parsed normally — _RE_POS now accepts km|m per axis.
    """
    # If any km unit is present, this is an OOC-frame line (mixed or pure km).
    if re.search(r'\d+\.\d+\s*km\b', line, re.IGNORECASE):
        return False
    # No km + at least one m suffix → pure-meter sub-container line.
    return bool(re.search(r'\d+\.\d+\s*m\b(?!\s*k)', line, re.IGNORECASE))


# ─── Missing '.' recovery (Phase B) ──────────────────────────────────

def _try_recover_decimal(digits_str, sign_str=''):
    """Attempts to insert a '.' at various positions in a digit string.

    SC displays coords with exactly 4 decimal places (e.g. '4133.5653').
    If Tesseract merged the dot ('41335653'), we try to insert a '.'
    at a position that gives a value within the plausible range.

    Args:
        digits_str: digit-only string (e.g. '41335653').
        sign_str: '-' or '' for the sign.

    Returns:
        Float if a position yields a value in the OOC range, None otherwise.
    """
    if len(digits_str) < 4:
        return None
    sign_factor = -1.0 if sign_str == '-' else 1.0
    # Preferred position: 4 decimal places (standard SC format).
    # Try that position first, then 3 (if one decimal was lost),
    # then widen the search.
    candidate_positions = []
    n = len(digits_str)
    for n_decimals in (4, 3, 2):
        pos = n - n_decimals
        if 1 <= pos < n:
            candidate_positions.append(pos)
    for pos in candidate_positions:
        with_dot = digits_str[:pos] + '.' + digits_str[pos:]
        try:
            val = sign_factor * float(with_dot)
        except ValueError:
            continue
        if abs(val) < _OOC_COORD_MAX_KM:
            return val
    return None


def _try_recover_pos_line(line):
    """Attempts to recover (x, y, z) when _RE_POS fails due to a missing '.'.

    Looks for 3 occurrences of `(\\d{6,9})km` in the line and attempts to
    insert a '.' at the last-4-digits position for each one.
    """
    matches = list(_RE_DIGITS_KM.finditer(line))
    if len(matches) < 3:
        return None
    coords = []
    for m in matches[:3]:
        sign_str = m.group(1)
        digits = m.group(2)
        val = _try_recover_decimal(digits, sign_str)
        if val is None:
            return None
        coords.append(val)
    if len(coords) == 3 and _coords_in_range(*coords):
        return tuple(coords)
    return None


# ─── Multi-pass consensus (Phase B) ──────────────────────────────────

# F5 — ONNX sanity tolerance. When Tesseract's best pass disagrees with the
# ONNX/NCC result by more than this on any axis, we prefer ONNX. Sized to
# catch sign drops (~1500 km), digit hallucinations (~700 km) and 0↔6 in the
# hundreds (~60 km) without firing on regular sub-km Tesseract decimal noise.
_ONNX_SANITY_TOL_KM = 50.0

# Tolerance to consider two passes converging. Raised from 0.1 km to 1.0 km
# after a video-replay analysis showed the OTSU and ADAPTIVE Tesseract passes
# almost always agree on the integer and tens digits but disagree on the
# 3rd-4th decimal (centimeter-millimeter noise). A 0.1 km gate fired on only
# ~5 % of frames and the rest fell through to the brittle best-score fallback;
# a 1.0 km gate keeps consensus active while still rejecting the catastrophic
# misreads we care about (sign drops, lost digits, all > 50 km).
_CONSENSUS_TOL_KM = 1.0


def _consensus_coords(pass_results):
    """Looks for a consensus among passes that extracted coordinates.

    Args:
        pass_results: list of tuples (pass_name, score, data) where data may
            contain (x, y, z) that are not None.

    Returns:
        Tuple (consensus_data, consensus_score) if ≥2 passes converge
        within ±1.0 km, None otherwise. consensus_data is the average of
        the converging passes.
    """
    valid = [
        (name, score, data) for name, score, data in pass_results
        if data.get("x") is not None and _coords_in_range(data["x"], data["y"], data["z"])
    ]
    if len(valid) < 2:
        return None
    # For each valid pass, count how many other passes are within ±tol.
    best_cluster = None
    best_size = 1
    for i, (_, _, ref) in enumerate(valid):
        cluster = [valid[i]]
        for j, (_, _, other) in enumerate(valid):
            if i == j:
                continue
            if (
                abs(other["x"] - ref["x"]) <= _CONSENSUS_TOL_KM
                and abs(other["y"] - ref["y"]) <= _CONSENSUS_TOL_KM
                and abs(other["z"] - ref["z"]) <= _CONSENSUS_TOL_KM
            ):
                cluster.append(valid[j])
        if len(cluster) > best_size:
            best_size = len(cluster)
            best_cluster = cluster
    if best_cluster is None or best_size < 2:
        return None
    # Average over the cluster
    n = len(best_cluster)
    avg_x = sum(d["x"] for _, _, d in best_cluster) / n
    avg_y = sum(d["y"] for _, _, d in best_cluster) / n
    avg_z = sum(d["z"] for _, _, d in best_cluster) / n
    # Take other fields (ooc, location, camdir) from the highest-scoring pass
    best = max(best_cluster, key=lambda t: t[1])
    consensus = dict(best[2])
    consensus["x"] = avg_x
    consensus["y"] = avg_y
    consensus["z"] = avg_z
    consensus_score = max(s for _, s, _ in best_cluster)
    return consensus, consensus_score


# ─── OCRProcessor ─────────────────────────────────────────────────────

class OCRProcessor:
    SYSTEM_ID_MAP = {
        "9948564368677": "Stanton",
        "Stanton": "Stanton",
    }

    def __init__(
        self,
        tesseract_path=None,
        glyph_engine="ncc",
        onnx_model_path="models/spacedrive_ocr.onnx",
        onnx_classes_path="models/spacedrive_ocr.classes.json",
        onnx_confidence_threshold=0.85,
        pipeline_mode="hybrid",
        tesseract_lang="eng",
        tesseract_tessdata_dir="",
    ):
        # Tesseract language pack: 'eng' (stock) or 'spacedrive' (fine-tuned
        # LSTM produced by tools/train_tesseract.py). `tessdata_dir` lets
        # the runtime load `models/tessdata/spacedrive.traineddata` without
        # touching the system tessdata folder. Empty → use the default.
        self.tesseract_lang = (tesseract_lang or "eng").strip() or "eng"
        self.tesseract_tessdata_dir = (tesseract_tessdata_dir or "").strip()
        self.pipeline_mode = (pipeline_mode or "hybrid").lower()
        if self.pipeline_mode not in ("hybrid", "full_text"):
            logger.warning(
                "Unknown pipeline_mode '%s', falling back to 'hybrid'", pipeline_mode
            )
            self.pipeline_mode = "hybrid"
        self.tesseract_config = _build_tesseract_config()
        self._init_tesseract(tesseract_path)

        self._pool = ThreadPoolExecutor(max_workers=3)

        # Phase D: load the template library for NCC
        # The Windows launcher and the installer can use different working
        # directories. Resolve bundled resources from PyInstaller's data root.
        assets = bundle_dir()
        self.template_lib = TemplateLibrary(str(assets / "data" / "templates"))
        if self.template_lib.has_templates():
            logger.info(f"NCC templates loaded: {self.template_lib.stats()}")
        else:
            logger.info("No NCC templates found, falling back to Tesseract for coordinates")

        # Glyph classifier selection (pure NumPy NCC or ONNX CNN)
        self.glyph_engine = glyph_engine.lower()
        self._glyph_classifier = self._build_glyph_classifier(
            str(assets / onnx_model_path), str(assets / onnx_classes_path),
            onnx_confidence_threshold,
        )

        # Frame dedup cache: avoids re-running Tesseract if the HUD has not changed.
        self._last_frame_hash: int | None = None
        self._last_result: dict | None = None

        # Per-frame CLAHE-enhanced grayscale, populated by extract_data().
        # NCC/ONNX classification uses this; Tesseract uses the binary passes.
        self._enhanced_image = None

        # Per-frame cached NCC coords, populated by extract_data() once and
        # reused across the parallel Tesseract passes in _ocr_single_pass.
        self._frame_ncc_coords = None

    def reset_capture_state(self):
        """Discard frame caches when the capture source changes, keeping engines loaded."""
        self._last_frame_hash = None
        self._last_result = None
        self._enhanced_image = None
        self._frame_ncc_coords = None

    def _build_glyph_classifier(self, onnx_model_path, onnx_classes_path, onnx_threshold):
        """Builds the classification callable (classify_batch signature)."""
        if self.glyph_engine == "onnx":
            try:
                from sc_ocr.onnx_classifier import ONNXGlyphClassifier
                onnx_clf = ONNXGlyphClassifier(
                    onnx_model_path, onnx_classes_path, confidence_threshold=onnx_threshold,
                )
                logger.info("Glyph classifier: ONNX (model %s)", onnx_model_path)
                return onnx_clf.classify_batch
            except Exception as exc:
                logger.error("ONNX classifier init failed (%s) — falling back to NCC.", exc)
                self.glyph_engine = "ncc"

        logger.info("Glyph classifier: NCC template matching")
        return classify_batch

    def _init_tesseract(self, tesseract_path=None):
        path = resolve_tesseract_path(tesseract_path)
        if not path:
            logger.error("Tesseract not found. Install Tesseract OCR or set [OCR] tesseract_path.")
            raise pytesseract.TesseractNotFoundError()
        pytesseract.pytesseract.tesseract_cmd = path
        logger.info("Tesseract found: %s", path)

    def _ocr_image_to_text(self, img):
        return pytesseract.image_to_string(
            img,
            lang=self._resolve_tesseract_lang(),
            config=self._tesseract_config_with_tessdata(),
        )

    @staticmethod
    def _find_text_rows(binary_img, min_density=0.04, min_height=6):
        """Horizontal-projection row finder.

        Sums white pixels per Y row, marks bands where the density rises
        above ``min_density`` (fraction of width) and stays there for at
        least ``min_height`` rows. Returns ``[(y_start, y_end)]`` top-to-bottom.

        Beats ``sc_ocr.segment.find_glyph_regions`` for SC HUD row splitting:
        the inter-line gaps drop to near-zero density while the lines stay
        > 5 % full, so the histogram cleanly separates the 3 text bands.
        Glyph-bounding-box clustering misses the gap because connected
        components from ascenders/descenders bleed across the row boundary.
        """
        if binary_img is None or binary_img.size == 0:
            return []
        h, w = binary_img.shape[:2]
        if w == 0:
            return []
        density = (binary_img > 0).sum(axis=1) / float(w)
        bands: list[tuple[int, int]] = []
        in_band = False
        start = 0
        for y in range(h):
            if density[y] > min_density:
                if not in_band:
                    start = y
                    in_band = True
            else:
                if in_band:
                    if y - start >= min_height:
                        bands.append((start, y))
                    in_band = False
        if in_band and h - start >= min_height:
            bands.append((start, h))
        return bands

    def _ocr_image_to_text_per_row(self, binary_img):
        """Tesseract-only: cut into rows then OCR each row with ``--psm 7``.

        Cleaner than ``--psm 6`` on the whole HUD because Tesseract no longer
        has to figure out structure across CamDir / system-Pos / OOC-Pos
        lines that share the same column. PSM 7 = single text line,
        OEM 1 = LSTM only (no legacy engine fallback) — exactly what the
        thin monospaced HUD font wants.

        Falls back to the whole-image path when row detection yields fewer
        than 2 bands (HUD obscured / low contrast) so we never lose data.
        """
        bands = self._find_text_rows(binary_img)
        if len(bands) < 2:
            return self._ocr_image_to_text(binary_img)
        h, w = binary_img.shape[:2]
        cfg = (
            self._tesseract_config_with_tessdata()
            .replace("--psm 6", "--psm 7")
            .replace("--oem 3", "--oem 1")
        )
        lang = self._resolve_tesseract_lang()
        texts: list[str] = []
        pad_y = 4
        for y0, y1 in bands:
            crop = binary_img[max(0, y0 - pad_y):min(h, y1 + pad_y), :]
            try:
                t = pytesseract.image_to_string(crop, lang=lang, config=cfg)
            except Exception as exc:
                logger.debug("Per-row OCR failed at y=%d-%d: %s", y0, y1, exc)
                t = ""
            t = t.strip()
            if t:
                texts.append(t)
        return "\n".join(texts)

    def _resolve_tesseract_lang(self):
        """Returns the effective lang code, falling back to 'eng' if the
        configured custom language pack is missing from disk."""
        lang = self.tesseract_lang
        if lang == "eng":
            return lang
        tessdata = self.tesseract_tessdata_dir
        if tessdata:
            candidate = os.path.join(tessdata, f"{lang}.traineddata")
            if os.path.isfile(candidate):
                return lang
            logger.warning(
                "tesseract_lang='%s' but %s not found — falling back to 'eng'",
                lang, candidate,
            )
            return "eng"
        # No tessdata_dir override: defer to Tesseract's own search path.
        return lang

    def _tesseract_config_with_tessdata(self):
        """Augments the base config string with `--tessdata-dir` when the
        user pointed us at a custom location (e.g. shipped models/tessdata)."""
        tessdata = self.tesseract_tessdata_dir
        if not tessdata:
            return self.tesseract_config
        if not os.path.isdir(tessdata):
            logger.warning(
                "tesseract_tessdata_dir='%s' does not exist — ignored", tessdata,
            )
            return self.tesseract_config
        # Quote the path to survive spaces ("Program Files", "ProgramData", …).
        return f'{self.tesseract_config} --tessdata-dir "{tessdata}"'

    @staticmethod
    def _navigation_row_index(binary, bands):
        """Find the local row above SolarSystem and Root without reading names.

        Those two rows end with the same right-aligned XYZ strings. The
        SolarSystem label and ID also extend much farther left than Root.
        Comparing only Z, or counting rows, is ambiguous on the 5.0 HUD.
        """
        if len(bands) < 3:
            return None
        if len(bands) < 4 or binary.shape[1] < 2:
            return 2
        height = int(np.median([end - start for start, end in bands]))
        width = binary.shape[1]
        # Ignore isolated specks to the left of the first character.
        def text_width(start, end):
            profile = (binary[start:end] > 0).mean(axis=0)
            ink = np.convolve(profile, np.ones(height) / height, mode="same")
            columns = np.flatnonzero(ink > 0.13)
            return width - int(columns[0]) if columns.size else 0

        widths = [text_width(*band) for band in bands]
        # Use the first 80% of the glyphs as the template: the capture can
        # clip the baseline of Root. Allow a small vertical alignment error.
        suffix = min(width // 2, 32 * height)
        margin = max(2, height // 5)
        for i in range(len(bands) - 2, 1, -1):
            if widths[i] - widths[i + 1] < 8 * height or widths[i + 1] < suffix:
                continue
            start, end = bands[i]
            below, bottom = bands[i + 1]
            visible = min(end - start, bottom - below, 4 * height // 5)
            if visible < 0.55 * height:
                continue
            template = binary[start:start + visible, -suffix:]
            search = binary[below - margin:bottom + margin, -suffix:]
            if search.shape[0] < template.shape[0] or template.std() < 1:
                continue
            template = cv2.GaussianBlur(template, (5, 5), 1.5)
            search = cv2.GaussianBlur(search, (5, 5), 1.5)
            similarity = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
            if similarity.max() >= 0.63:
                # A missing band must not move selection up into the cockpit.
                if start - bands[i - 1][0] > 1.5 * (below - start):
                    return None
                return i - 1
        # Older HUD strips can end just after the third line.
        return 2

    @classmethod
    def _navigation_row_images(cls, images):
        """Isolate one HUD row for every pass, including native-resolution BGR."""
        binary = images.get('otsu')
        if binary is None:
            binary = images.get('adaptive')
        bands = cls._find_text_rows(binary)
        index = cls._navigation_row_index(binary, bands)
        if index is None:
            return None
        y0, y1 = bands[index]
        # A fixed 4 px margin clips the space around 4K glyphs and can
        # cause Tesseract to lose a unit. Never cross the inter-row gap.
        padding = max(4, round((y1 - y0) / 6))
        y0 = max(y0 - padding, (bands[index - 1][1] + y0) // 2)
        next_start = bands[index + 1][0] if index + 1 < len(bands) else binary.shape[0]
        y1 = min(y1 + padding, (y1 + next_start) // 2)
        reference_height = binary.shape[0]
        selected = {}
        for name, source in images.items():
            if source is None:
                continue
            height = source.shape[0]
            start = y0 * height // reference_height
            end = (y1 * height + reference_height - 1) // reference_height
            selected[name] = source[start:end, :]
        return selected

    @staticmethod
    def _white_text_pass(raw, otsu):
        """Recover fine strokes that can split a 4K '1' into two digits.

        Threshold the white HUD at native resolution, before interpolation.
        Only use it when the resulting glyph mask agrees with segmentation.
        Bright sky, low contrast and coloured text keep the normal passes.
        """
        if raw is None or otsu is None or raw.ndim != 3 or raw.shape[2] != 3:
            return None
        mask = cv2.inRange(raw, (230, 230, 230), (255, 255, 255))
        if not 0.02 < cv2.countNonZero(mask) / mask.size < 0.35:
            return None
        reference = cv2.resize(otsu, (mask.shape[1], mask.shape[0]), interpolation=cv2.INTER_AREA)
        reference = cv2.threshold(reference, 127, 255, cv2.THRESH_BINARY)[1]
        overlap = cv2.countNonZero(cv2.bitwise_and(mask, reference))
        if overlap < 0.60 * cv2.countNonZero(cv2.bitwise_or(mask, reference)):
            return None
        scale = otsu.shape[1] / mask.shape[1]
        return cv2.resize(mask, None, fx=scale, fy=scale)

    def extract_data(self, images):
        logger.debug("OCR extraction from %d passes (mode=%s)", len(images), self.pipeline_mode)

        images = self._navigation_row_images(images)
        if images is None:
            self.reset_capture_state()
            return self._empty_data()

        # Separate the CLAHE-enhanced grayscale (used by NCC/ONNX for
        # classification) from the binary passes (used by Tesseract).
        # The enhanced image is NOT a Tesseract input.
        images = dict(images)  # avoid mutating caller's dict
        self._enhanced_image = images.pop('enhanced', None)
        raw_image = images.pop('raw', None)
        tesseract_images = {k: v for k, v in images.items() if k in ('otsu', 'adaptive')}
        white = self._white_text_pass(raw_image, images.get("otsu"))
        if white is not None:
            tesseract_images = {"white": white, **tesseract_images}

        # In full-text mode use Tesseract on the selected row without a glyph vote.
        if self.pipeline_mode == "full_text":
            self._frame_ncc_coords = None
            return self._parse_images_parallel(tesseract_images)

        # Frame deduplication: fast hash on downsampled pixels.
        # If the HUD is identical to the previous tick, return the cached result
        # without re-running Tesseract (~0.1 ms instead of ~150 ms).
        hash_sources = list(tesseract_images.values())
        if self._enhanced_image is not None:
            hash_sources.append(self._enhanced_image)
        frame_hash = hash(b''.join(img[::4, ::4].tobytes() for img in hash_sources))
        if frame_hash == self._last_frame_hash and self._last_result is not None:
            logger.debug("Identical frame — cached OCR result reused (Tesseract skipped)")
            return self._last_result

        # NCC-first: run glyph classification ONCE per frame (segment on otsu,
        # classify on enhanced). Cache the coords so _ocr_single_pass can reuse
        # them across the parallel Tesseract passes instead of re-running NCC.
        # If a full HUD reconstruction succeeds (coords + zone), we can skip
        # Tesseract entirely — gated on NCC actually producing a complete dict
        # (requires alphabetic templates, see commit 5).
        self._frame_ncc_coords = None
        otsu_image = tesseract_images.get('otsu')
        if otsu_image is not None:
            ncc_full = self._try_ncc_full_extraction(otsu_image, self._enhanced_image)
            if ncc_full is not None:
                self._frame_ncc_coords = (ncc_full["x"], ncc_full["y"], ncc_full["z"])
                if ncc_full.get("ooc") is not None:
                    logger.info("[ncc-first] Full HUD reconstructed via NCC, Tesseract skipped")
                    self._last_frame_hash = frame_hash
                    self._last_result = ncc_full
                    return ncc_full
                logger.debug("[ncc-first] NCC coords cached, Tesseract still needed for zone/metadata")

        result = self._parse_images_parallel(tesseract_images)
        self._last_frame_hash = frame_hash
        self._last_result = result
        return result

    @staticmethod
    def _empty_data():
        return {
            "location": "Unknown",
            "x": None, "y": None, "z": None,
            "ooc": None,
        }

    def _try_ncc_full_extraction(self, binary_image, enhanced_image):
        """One-shot NCC pass per frame. Segments on binary, classifies on enhanced.

        Returns a partial data dict (always with `x`, `y`, `z` if coords were
        found; `ooc` / `location` are populated when available). Returns None if
        NCC could not recover coordinates.
        """
        coords = self._extract_coords_via_ncc(binary_image, enhanced_image, "ncc-first")
        if coords is None:
            return None
        x, y, z = coords
        return {
            "location": "Unknown",
            "x": x, "y": y, "z": z,
            "ooc": None,
        }

    def _ocr_single_pass(self, pass_name, img):
        # Per-row PSM 7 + LSTM-only was measured to add ~80 % latency
        # without improving accuracy on the stock eng.traineddata — the
        # 0↔G / 8↔& confusions Tesseract makes are systemic to the model,
        # not the segmentation. `_ocr_image_to_text_per_row` is kept
        # available for future use once a fine-tuned spacedrive.traineddata
        # ships and per-line OCR can actually outperform the whole-HUD path.
        ocr_text = self._ocr_image_to_text(img)
        ocr_text = self._correct_ocr_errors(ocr_text)
        lines = [line.strip() for line in ocr_text.split('\n') if line.strip()]

        data = {
            "location": "Unknown",
            "x": None, "y": None, "z": None,
            "ooc": None,
        }
        score = 0

        for line in lines:
            if _RE_POS_SYSTEM_FRAME.search(line):
                data["_excluded_frame"] = True
            if "Zone:" in line and "SolarSystem" in line:
                logger.debug(f"[{pass_name}] Zone line detected: {line}")
                zone_match = _RE_ZONE.search(line)
                if zone_match:
                    system_id = zone_match.group(1).strip()
                    matched_name = None
                    for known_id, name in self.SYSTEM_ID_MAP.items():
                        if known_id in system_id or system_id in known_id:
                            matched_name = name
                            break
                    data["location"] = matched_name if matched_name else "Unknown"
                    logger.info(f"[{pass_name}] System detected: ID={system_id}, Name={data['location']}")
                    score += 10
            elif "Pos:" in line or "pos:" in line.lower():
                # This is already the isolated navigation row. Meter-only
                # coordinates are valid here, including near the zone origin.
                # Reject Root/SolarSystem (absolute frame ~14 M km).
                if _RE_POS_SYSTEM_FRAME.search(line):
                    logger.debug(f"[{pass_name}] Root/SolarSystem line rejected: {line[:80]}")
                    continue

                # Extract the zone name = everything before "Pos:"
                zone_match = _RE_ZONE_NAME.match(line)
                zone_name = zone_match.group(1).strip() if zone_match else ""
                if _is_instance_position(zone_name, line):
                    data["_excluded_frame"] = True
                    continue
                logger.debug(f"[{pass_name}] Zone line: zone={zone_name!r} | {line[:120]}")

                # Phase D: prefer the once-per-frame NCC result cached by
                # extract_data() (NCC-first pipeline). Falls back to Tesseract
                # parsing of the normalized line if NCC found nothing.
                coords = self._frame_ncc_coords
                if coords is None:
                    normalized = _normalize_ooc_line(line)
                    coords = self._extract_coords_from_line(normalized, pass_name)

                if coords is not None:
                    x, y, z = coords
                    # Geographic range validation (Phase B).
                    if not _coords_in_range(x, y, z):
                        logger.debug(
                            f"[{pass_name}] Coords out of range (absolute frame?): "
                            f"X={x:.1f} Y={y:.1f} Z={z:.1f} km — ignored"
                        )
                        continue
                    data["x"], data["y"], data["z"] = x, y, z
                    data["ooc"] = zone_name or "Unknown"
                    logger.info(
                        f"[{pass_name}] Position extracted: zone={zone_name!r} "
                        f"X={x} Y={y} Z={z}"
                    )
                    score += 10

        if any(v is not None for v in (data["x"], data["y"], data["z"])):
            score += 5
        if "km" in ocr_text.lower():
            score += 5

        return score, data

    def _extract_coords_via_ncc(self, binary_image, enhanced_image, pass_name):
        """Extracts coordinates via custom NCC (Phase D).

        Segmentation and classification are decoupled:
          - `binary_image` is used only to locate glyph bounding boxes
            (find_glyph_regions). Otsu thickens characters but keeps the
            connected components separate, making it good at segmentation.
          - `enhanced_image` (CLAHE grayscale) is used to crop glyphs for
            classification — it preserves the fine gradient detail that
            binary thresholding destroys.

        If `enhanced_image` is None, falls back to cropping from
        `binary_image` (backward-compat behavior).

        Line-by-line strategy:
          1. Segment into text bands (rows) on binary
          2. For each row, classify glyphs (NCC/ONNX) from the enhanced crop
          3. Reconstruct the string and apply the Pos regex
          4. Geographic range validation (implicitly rejects Root/SolarSystem
             which have coords ~14 M km)
          5. Return the first row that yields valid coordinates

        Returns:
            tuple (x, y, z) or None
        """
        # ONNX classifier does not need templates; NCC does.
        if self.glyph_engine != "onnx" and not self.template_lib.has_templates():
            return None

        try:
            seg_result = find_glyph_regions(binary_image)
            glyphs = seg_result['glyphs']
            if not glyphs:
                return None

            # Group glyphs by row
            glyphs_by_row = {}
            for g in glyphs:
                glyphs_by_row.setdefault(g['row_idx'], []).append(g)

            # Process each row in order, return the first with valid coordinates
            for row_idx in sorted(glyphs_by_row.keys()):
                coords = self._extract_coords_from_row_ncc(
                    binary_image, enhanced_image, glyphs_by_row[row_idx], row_idx, pass_name
                )
                if coords is not None and _coords_in_range(*coords):
                    return coords

            return None

        except Exception as e:
            logger.error(f"[{pass_name}] NCC error: {e}")
            return None

    def _extract_coords_from_row_ncc(self, binary_image, enhanced_image, row_glyphs, row_idx, pass_name):
        """Classifies glyphs in a row and attempts to extract (x, y, z).

        Crops are taken from `enhanced_image` when available (grayscale, rich
        in gradient detail) and fall back to `binary_image` otherwise.
        """
        row_glyphs = sorted(row_glyphs, key=lambda g: g['x'])

        classify_source = enhanced_image if enhanced_image is not None else binary_image

        # Prepare crops in x order
        glyph_images = []
        for g in row_glyphs:
            x, y, w, h = g['x'], g['y'], g['w'], g['h']
            crop = classify_source[y:y+h, x:x+w]
            if crop.size > 0:
                glyph_images.append((g['id'], crop))

        if not glyph_images:
            return None

        classifications = self._glyph_classifier(
            glyph_images, self.template_lib, glyphs_meta=row_glyphs
        )

        # Reconstruct the string with a space if horizontal gap > 6 px
        char_by_id = {c['glyph_id']: c['char'] for c in classifications}
        chars = []
        prev_x_end = None
        for g in row_glyphs:
            c = char_by_id.get(g['id'])
            if c is None:
                c = '?'
            if prev_x_end is not None and (g['x'] - prev_x_end) > 6:
                chars.append(' ')
            chars.append(c)
            prev_x_end = g['x'] + g['w']

        reconstructed = ''.join(chars)
        if not reconstructed.strip():
            return None

        logger.debug(f"[{pass_name}] NCC row{row_idx}: {reconstructed!r}")

        # If NCC already recognized "Pos:" (letter templates available), use
        # the reconstructed string as-is; otherwise virtually prepend "Pos: "
        # so the coords regex can still match a digits-only reconstruction.
        if "Pos:" in reconstructed or "pos:" in reconstructed.lower():
            candidate = reconstructed
        else:
            candidate = "Pos: " + reconstructed
        normalized = _normalize_ooc_line(candidate)

        if _RE_POS_SYSTEM_FRAME.search(normalized):
            return None

        # Strict match only: NCC + heuristic '.' must reconstruct the decimal
        # point correctly. If the strict regex fails, it is likely an absolute
        # frame (Root/SolarSystem ~14 M km without '.') — skip this row instead
        # of risking a false match via recovery.
        coord_match = _RE_POS.search(normalized)
        if coord_match:
            coords = _pos_match_to_coords(coord_match)
            if coords is not None:
                return coords

        return None

    def _extract_coords_from_line(self, normalized_line, pass_name):
        """Extracts (x, y, z) from a normalized OOC line.

        Tries the strict regex first (4 decimal places), then missing '.'
        recovery if it fails. Returns None if neither method yields a valid
        triplet.
        """
        coord_match = _RE_POS.search(normalized_line)
        if coord_match:
            coords = _pos_match_to_coords(coord_match)
            if coords is not None:
                return coords
            logger.error(f"[{pass_name}] Coordinate conversion failed for match")
            return None
        # Allow a clipped final coordinate at the right edge of the HUD.
        relaxed = _RE_POS_RELAXED_LAST.search(normalized_line)
        if relaxed:
            coords = _pos_match_to_coords(relaxed)
            if coords is not None:
                logger.info(
                    f"[{pass_name}] Position recovered via relaxed last-coord regex: "
                    f"X={coords[0]} Y={coords[1]} Z={coords[2]}"
                )
                return coords
        # Require a recognisable zone name before trying a triple without a Pos prefix.
        if _RE_OOC_HINT.search(normalized_line):
            head = _RE_POS_HEADLESS.search(normalized_line)
            if head:
                coords = _pos_match_to_coords(head)
                if coords is not None and _coords_in_range(*coords):
                    logger.info(
                        f"[{pass_name}] Position recovered via headless triple-coord "
                        f"regex (Pos keyword was lost): X={coords[0]} Y={coords[1]} Z={coords[2]}"
                    )
                    return coords
        # Attempt to recover the missing '.' (Phase B).
        recovered = _try_recover_pos_line(normalized_line)
        if recovered is not None:
            logger.info(
                f"[{pass_name}] Position recovered via '.' insertion: "
                f"X={recovered[0]} Y={recovered[1]} Z={recovered[2]}"
            )
            return recovered
        logger.debug(f"[{pass_name}] Pos regex not matched: {normalized_line[:120]!r}")
        return None

    def _parse_images_parallel(self, images):
        """Runs OCR in parallel and applies multi-pass consensus.

        Strategy:
          1. All passes run in parallel (otsu + adaptive Tesseract).
          2. Inject the cached ONNX/NCC coords as a synthetic third vote when
             available — so a single bad source can never propagate alone.
          3. If ≥2 sources converge within ±_CONSENSUS_TOL_KM → average.
          4. Otherwise → take the source with the best score.
          5. ONNX sanity gate: if the chosen result disagrees with the ONNX
             reading by > 50 km on any axis, prefer ONNX (more constrained
             classifier than free-form Tesseract regex).
        """
        futures = {
            self._pool.submit(self._ocr_single_pass, pass_name, img): pass_name
            for pass_name, img in images.items()
        }
        pass_results = []
        for future in futures:
            pass_name = futures[future]
            score, data = future.result()
            pass_results.append((pass_name, score, data))

        # A digits-only ONNX result cannot overrule a frame exclusion.
        # All recognition passes looked at the same physical row.
        if any(data.get("_excluded_frame") for _, _, data in pass_results):
            return self._empty_data()

        # F5 — add ONNX/NCC as a third vote when it produced coords this frame.
        # The score (0.85) is above the typical Tesseract-pass score so that on
        # disagreement it tips the consensus toward ONNX. Other fields (ooc,
        # location, metadata) are pulled from the best Tesseract pass so we
        # don't lose them.
        ncc_data_for_vote = None
        if self._frame_ncc_coords is not None:
            best_tess = max(pass_results, key=lambda t: t[1], default=None)
            template = dict(best_tess[2]) if best_tess else self._empty_data()
            ncc_data_for_vote = dict(template)
            ncc_data_for_vote["x"], ncc_data_for_vote["y"], ncc_data_for_vote["z"] = (
                self._frame_ncc_coords
            )
            pass_results.append(("onnx_vote", 0.85, ncc_data_for_vote))

        # Attempt multi-pass consensus (Phase B).
        consensus = _consensus_coords(pass_results)
        if consensus is not None:
            consensus_data, _ = consensus
            logger.debug(
                f"Multi-pass consensus: X={consensus_data['x']:.4f} "
                f"Y={consensus_data['y']:.4f} Z={consensus_data['z']:.4f}"
            )
            return consensus_data

        # A spurious extra digit at startup can seed the tracking filter
        # thousands of kilometres away. Wait for a new frame if independent
        # text passes disagree catastrophically and there is no consensus.
        if "white" in images:
            reads = [data for _, _, data in pass_results if data.get("x") is not None]
            if len(reads) > 1 and any(
                abs(row[axis] - reads[0][axis]) > _ONNX_SANITY_TOL_KM
                for row in reads[1:] for axis in ("x", "y", "z")
            ):
                return self._empty_data()

        # Fallback: best score.
        best_data = None
        best_score = -1
        for _, score, data in pass_results:
            if score > best_score:
                best_score = score
                best_data = data

        # F5 — ONNX sanity gate. If best_data exists and ncc_data is available
        # and they disagree by > _ONNX_SANITY_TOL_KM on any axis, prefer ONNX.
        if (
            best_data is not None
            and ncc_data_for_vote is not None
            and best_data.get("x") is not None
            and best_data is not ncc_data_for_vote
        ):
            disagreement = max(
                abs(best_data["x"] - ncc_data_for_vote["x"]),
                abs(best_data["y"] - ncc_data_for_vote["y"]),
                abs(best_data["z"] - ncc_data_for_vote["z"]),
            )
            if disagreement > _ONNX_SANITY_TOL_KM:
                logger.warning(
                    "ONNX sanity gate: tesseract best disagrees by %.2f km — "
                    "preferring ONNX (%.4f, %.4f, %.4f) over (%.4f, %.4f, %.4f)",
                    disagreement,
                    ncc_data_for_vote["x"], ncc_data_for_vote["y"], ncc_data_for_vote["z"],
                    best_data["x"], best_data["y"], best_data["z"],
                )
                best_data = ncc_data_for_vote
        if best_data is None:
            best_data = {
                "location": "Unknown",
                "x": None, "y": None, "z": None,
                "ooc": None,
            }
        return best_data

    def _correct_ocr_errors(self, text):
        for wrong, correct in _OCR_CORRECTIONS.items():
            text = text.replace(wrong, correct)
        return text

    def shutdown(self):
        self._pool.shutdown(wait=False)


if __name__ == "__main__":
    processor = OCRProcessor()
    img = cv2.imread("test_capture.png")
    if img is not None:
        result = processor.extract_data({"test": img})
        print(f"OCR result: {result}")
    else:
        print("Image test_capture.png not found.")
