"""Verify offline replay, clock alignment and isolation from the user's profile."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))
import replay_beta_flight as replay
import sc_telemetry
from flight_navigation import sample_at_capture


def reading(t, heading=0, epoch=1, **overrides):
    row = dict(t_wall=t + 100, t_capture=t, t_telemetry=t, coord_age_s=.2,
               status="ok", reason=None, mode="beta", telemetry_epoch=epoch,
               hdg_deg=heading, ship_speed_m_s=0, telemetry_status="connected",
               x=0, y=500, z=0, ooc="Moon", target="Test")
    return dict(row, **overrides)


def test_interpolated_speed_does_not_replace_heading_or_bridge_epochs():
    rows = [reading(1, 359), reading(1.4, 1, t_telemetry=1.49),
            reading(1.8, 2, epoch=2),
            reading(2.2, None, epoch=2, t_telemetry=None, ship_speed_m_s=None)]
    snapshots = list(replay.snapshots(rows, sc_telemetry, [], True))
    assert len(snapshots[1][1].samples) > 2
    assert sample_at_capture(snapshots[1][1], 1.4).heading_deg == 1
    assert len(snapshots[2][1].samples) == 1
    assert not snapshots[3][1].samples


def test_csv_replays_measured_packets_until_callback(tmp_path):
    csv = tmp_path / "instruments.csv"
    csv.write_text("101,359,0,1\n101.05,1,1,1\n101.35,2,2,1\n", encoding="utf-8")
    rows = [reading(1, 359)]
    samples = replay.load_instruments(csv, rows, sc_telemetry.FlightSample)
    (_, snapshot), = replay.snapshots(rows, sc_telemetry, samples, False)
    assert [s.speed_m_s for s in snapshot.samples] == [0, 1]
    assert snapshot.samples[0].planetary
    with pytest.raises(ValueError, match="aligned"):
        replay.load_instruments(csv, [reading(1, 250)], sc_telemetry.FlightSample)


def test_cli_runs_gps_offscreen_and_preserves_input_files(tmp_path):
    trace = tmp_path / "input.jsonl"
    pois = tmp_path / "pois.json"
    config = tmp_path / "config.ini"
    output = tmp_path / "output.jsonl"
    rows = [reading(1, 359), reading(1.4, 1, epoch=2), reading(1.8, 10, epoch=2),
            reading(2.2, 15, epoch=2, x=None, y=None, z=None, ooc=None,
                    status="no_read", reason="no_coords", coord_age_s=.6),
            reading(2.6, 20, epoch=2, arrival_radius_m=150., planetary=True),
            reading(3.0, 25, epoch=2, arrival_radius_m=50., planetary=False)]
    trace.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    poi = dict(name="Test", x=-.075, y=500, z=0, ooc="Moon", kind="surface")
    pois.write_text(json.dumps([poi]), encoding="utf-8")
    config.write_text("[Kalman]\ncoast_s = 4\n[Debug]\nrecord_telemetry = True\n", encoding="utf-8")
    originals = {p: p.read_bytes() for p in (trace, pois, config)}
    cmd = [sys.executable, str(ROOT / "tools/replay_beta_flight.py"), str(trace),
           "--config", str(config), "--pois", str(pois), "--output", str(output),
           "--arrival-m", "100", "--epoch-radius", "2=50", "--planetary"]
    result = subprocess.run(cmd, check=True, capture_output=True, timeout=30, cwd=tmp_path)
    assert json.loads(result.stdout)["heading_mismatches"] == 0
    data = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert len(data) == len(rows)
    assert data[0]["brg_deg"] is None
    assert data[1]["heading_correction_deg"] == pytest.approx(89)
    assert data[2]["heading_correction_deg"] == pytest.approx(80)
    assert data[3]["status"] == "no_read"
    assert data[3]["coord_age_s"] == pytest.approx(.6)
    assert data[4]["arrival_radius_m"] == 150 and data[4]["brg_deg"] is None
    assert data[5]["arrival_radius_m"] == 50 and data[5]["brg_deg"] is None
    assert all(p.read_bytes() == original for p, original in originals.items())
    assert set(tmp_path.iterdir()) == {*originals, output}
