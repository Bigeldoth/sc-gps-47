"""Re-run a Beta navigation JSONL trace through GPSOverlay, entirely offline.

Run once per checkout with the same input, POIs and Kalman settings. Example:

    python tools/replay_beta_flight.py telemetry.jsonl --output replay.jsonl
        --pois user_poi.json --config config.ini --arrival-m 100 --epoch-radius 9=50 --planetary

The optional instruments CSV has no header. Its columns are wall time (seconds),
heading (degrees), ship speed (m/s) and planetary flag (0/1). Without a CSV the
recorder only supplies one sample per capture, so the intervening speed curve
is approximated by linear interpolation. Per-row planetary and arrival_radius_m
values take priority over CLI defaults for older traces. Capture times and OCR inputs stay
unchanged. This is a filter replay, not an OCR or rendering benchmark.
"""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict, deque
import configparser
from contextlib import ExitStack
import csv
import json
import logging
import math
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import Mock, patch


def load_instruments(path, rows, sample):
    """Align the receiver's wall clock to the JSONL monotonic clock."""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        packets = [tuple(map(float, parts)) for parts in csv.reader(stream) if parts]
    matches = defaultdict(list)
    for wall, hdg, speed, _ in packets:
        matches[hdg, speed].append(wall)
    offsets = []
    for row in rows:
        times = matches.get((row["hdg_deg"], row["ship_speed_m_s"]), ())
        if len(times) == 1 and row.get("t_telemetry") is not None:
            offsets.append(times[0] - row["t_telemetry"])
    if not offsets or max(offsets) - min(offsets) > .005:
        raise ValueError("CSV clock cannot be aligned to unique heading/speed pairs")
    offset = offsets[0]
    samples = [sample(t - offset, speed, hdg, bool(planet)) for t, hdg, speed, planet in packets]
    if any(b.t <= a.t for a, b in zip(samples, samples[1:])):
        raise ValueError("CSV timestamps must increase")
    return samples


def append_sample(history, current, sample, captured):
    """Fill small gaps without crossing a disconnect or extrapolating."""
    if history:
        previous = history[-1]
        gap = current.t - previous.t
        if not 0 < gap <= 1:
            history.clear()
        else:
            # Keep interpolation outside sample_at_capture's 100 ms window.
            # This also preserves the logged heading at late packet arrivals.
            end = min(current.t - .12, captured - .11)
            steps = math.ceil((end - previous.t) / .20)
            for i in range(1, steps + 1):
                weight = (end - previous.t) * i / (steps * gap)
                speed = previous.speed_m_s + weight * (current.speed_m_s - previous.speed_m_s)
                history.append(sample(previous.t + gap * weight, speed, None, current.planetary))
    history.append(current)
    while current.t - history[0].t > 5:
        history.popleft()


def snapshots(rows, telemetry, packets, planetary):
    """Recreate the stream up to each OCR callback, including missed reads."""
    times = [s.t for s in packets]
    history = deque()
    epoch = epoch_start = previous_fix = None
    for row in rows:
        captured = row["t_capture"]
        # Age refers to the last accepted OCR timestamp, including during
        # dropouts. The original decision is used only to recover the clock.
        if row["status"] == "ok":
            previous_fix = captured
        now = captured
        if previous_fix is not None and row.get("coord_age_s") is not None:
            now = max(captured, previous_fix + row["coord_age_s"])
        if epoch_start is None or epoch != row["telemetry_epoch"] or row["telemetry_status"] != "connected":
            epoch = row["telemetry_epoch"]
            epoch_start = captured - .1
            history.clear()
        stamp = row["t_telemetry"]
        if stamp is None or row.get("ship_speed_m_s") is None or row["telemetry_status"] != "connected":
            history.clear()
            samples = ()
        elif packets:
            start = bisect_right(times, max(epoch_start, now - 5))
            samples = tuple(packets[start:bisect_right(times, now)])
            if not samples or min(abs(s.t - stamp) for s in samples) > .005:
                raise ValueError(f"No matching CSV instrument at capture {captured}")
        else:
            current = telemetry.FlightSample(stamp, row["ship_speed_m_s"], row["hdg_deg"],
                                             row.get("planetary", planetary))
            append_sample(history, current, telemetry.FlightSample, captured)
            samples = tuple(history)
        yield now, telemetry.TelemetrySnapshot(row["telemetry_status"], samples, epoch)


def prepare_config(profile, args):
    original = configparser.ConfigParser(interpolation=None)
    with args.config.open(encoding="utf-8-sig") as stream:
        original.read_file(stream)
    config = configparser.ConfigParser()
    config["Navigation"] = {"mode": "beta", "arrival_radius_m": str(args.arrival_m)}
    if original.has_section("Kalman"):
        config["Kalman"] = dict(original["Kalman"])
    with (profile / "config.ini").open("w", encoding="utf-8") as stream:
        config.write(stream)


def replay(args, rows, pois, profile):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, str(args.source.resolve() / "src"))
    logging.basicConfig(level=logging.ERROR)
    import app_paths
    with ExitStack() as stack:
        # main.py also resolves the log path at import time.
        stack.enter_context(patch.object(app_paths, "user_data_dir", return_value=profile))
        import main
        import sc_telemetry as telemetry
        app = main.QApplication.instance() or main.QApplication([])
        for attribute in ("HotkeyListener", "TelemetryClient", "QTimer"):
            stack.enter_context(patch.object(main, attribute, Mock()))
        stack.enter_context(patch.object(main, "load_passphrase", return_value=""))
        for method in ("_setup_worker_thread", "setup_tray_icon", "_check_incomplete_update"):
            stack.enter_context(patch.object(main.GPSOverlay, method, lambda self: None))
        main.TelemetryClient.return_value.snapshot.return_value = telemetry.TelemetrySnapshot()
        packets = (load_instruments(args.instruments, rows, telemetry.FlightSample)
                   if args.instruments else [])
        now = rows[0]["t_capture"]
        stack.enter_context(patch.object(time, "monotonic", lambda: now))
        view = main.GPSOverlay()
        view._telemetry = Mock()
        previous_target = None
        radii = dict(args.epoch_radius)
        radius = args.arrival_m
        for row, (now, flight) in zip(rows, snapshots(rows, telemetry, packets, args.planetary)):
            if flight.epoch in radii:
                radius = radii[flight.epoch]
            view._arrival_radius_m = row.get("arrival_radius_m", radius)
            name = row["target"]
            if name != previous_target:
                if name is None:
                    view.nav.clear_target()
                else:
                    poi = pois[name]
                    view.nav.set_target(poi["x"], poi["y"], poi["z"], name, poi["ooc"], poi["kind"])
                previous_target = name
            view._flight.snapshot.return_value = flight
            data = {key: row.get(key) for key in ("x", "y", "z", "ooc", "location", "t_capture")}
            if row["reason"] in ("ocr_error", "capture_unavailable"):
                data.update(error=row["reason"], capture_unavailable=row["reason"] == "capture_unavailable")
            view._telemetry.record.reset_mock()
            view._on_worker_result(data)
            view._telemetry.record.assert_called_once()
            result = dict(view._telemetry.record.call_args.kwargs)
            result.update(t_wall=row["t_wall"], arrival_radius_m=view._arrival_radius_m)
            if result["status"] == "ok":
                for axis in "xyz":
                    result.setdefault(f"filtered_{axis}", view.current_data[axis])
            yield result
        view.deleteLater()
        app.processEvents()


def epoch_radius(value):
    epoch, radius = value.split("=")
    return int(epoch), float(radius)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path, required=True, help="New JSONL file")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1],
                        help="Checkout containing src/ and config.ini")
    parser.add_argument("--config", type=Path, required=True, help="Read Kalman settings only")
    parser.add_argument("--pois", type=Path, required=True, help="JSON array of targets")
    parser.add_argument("--instruments", type=Path)
    parser.add_argument("--planetary", action="store_true", help="Assume planetary instruments in JSONL")
    parser.add_argument("--arrival-m", type=float, help="Initial radius in metres for older traces")
    parser.add_argument("--epoch-radius", type=epoch_radius, action="append", default=[], metavar="EPOCH=METERS")
    args = parser.parse_args()
    if not (args.source / "src/main.py").is_file():
        parser.error("Expected src/main.py under --source")
    if args.output.exists():
        parser.error("Choose a new --output file to preserve previous runs")
    rows = [json.loads(line) for line in args.input.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    if not rows or any(row["mode"] != "beta" for row in rows):
        parser.error("Expected a non-empty Beta trace")
    if args.arrival_m is None:
        args.arrival_m = rows[0].get("arrival_radius_m")
        if args.arrival_m is None:
            parser.error("Provide --arrival-m for traces without an initial arrival radius")
    names = {r["target"] for r in rows if r["target"] is not None}
    targets = [p for p in json.loads(args.pois.read_text(encoding="utf-8-sig")) if p["name"] in names]
    pois = {p["name"]: p for p in targets}
    if len(targets) != len(pois) or names != pois.keys():
        parser.error("Each logged target must appear exactly once in the POI file")
    with TemporaryDirectory(prefix="spacedrive-replay-") as directory:
        profile = Path(directory)
        prepare_config(profile, args)
        results = list(replay(args, rows, pois, profile))
    with args.output.open("x", encoding="utf-8") as stream:
        for result in results:
            stream.write(json.dumps(result, separators=(",", ":"), allow_nan=False) + "\n")
    print(json.dumps({"rows": len(results), "instruments": "csv" if args.instruments else "interpolated",
                      "decisions": Counter(r["reason"] or r["status"] for r in results),
                      "bearings": sum(r["brg_deg"] is not None for r in results),
                      "heading_mismatches": sum(a["hdg_deg"] != b["hdg_deg"] for a, b in zip(rows, results))}))


if __name__ == "__main__":
    main()
