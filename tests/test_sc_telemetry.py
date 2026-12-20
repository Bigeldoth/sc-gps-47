"""Protocol and lifecycle tests for the local read-only game stream."""
from concurrent.futures import ThreadPoolExecutor
import os
import queue
import sys
import threading
import time
from types import SimpleNamespace

import grpc
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import sc_telemetry as sc


# Independent wire fixture: sequence 1, in-game pilot, ship, 200 m/s,
# altitude explicitly zero, 90 degrees. Extra unrelated field at the end.
_PACKET = bytes.fromhex(
    "0a 02 08 01 4a 02 08 03 32 06 12 04 08 03 10 01 "
    "1a 17 12 15 20 01 42 11 1a 0f 0d 00004843 35 00000000 55 0000b442 "
    "22 00"
)


@pytest.fixture
def frame():
    return sc._response_type().FromString(_PACKET)


def test_pilot_projection_and_proto_defaults(frame):
    assert sc._pilot_sample(frame, 10.0) == sc.FlightSample(10.0, 200, 90, True)
    instruments = frame.vehicle.ship.flight.instruments
    instruments.Clear()
    # Zero speed and true north are both omitted by proto3 encoders.
    assert sc._pilot_sample(frame, 11.0) == sc.FlightSample(11.0, 0, 0, False)
    instruments.heading = 360
    assert sc._pilot_sample(frame, 12.0).heading_deg == 0
    instruments.heading = float("nan")
    assert sc._pilot_sample(frame, 13.0).heading_deg is None
    instruments.speed = float("inf")
    assert sc._pilot_sample(frame, 14.0) is None


@pytest.mark.parametrize("exclude", [
    lambda f: f.ClearField("game"),
    lambda f: f.game.ClearField("state"),
    lambda f: setattr(f.game, "paused", True),
    lambda f: setattr(f.player.seat, "locomotion", 1),
    lambda f: setattr(f.player.seat, "locomotion", 2),
    lambda f: setattr(f.player.seat, "role", 2),
    lambda f: setattr(f.vehicle.ship, "kind", 2),
    lambda f: setattr(f.vehicle.ship.drive, "state", 4),
    lambda f: f.vehicle.ship.flight.ClearField("instruments"),
    lambda f: setattr(f.vehicle.ship.flight.instruments, "speed", -10),
])
def test_unusable_flight_readings(frame, exclude):
    exclude(frame)
    assert sc._pilot_sample(frame, 1.0) is None


@pytest.fixture
def local_service(monkeypatch):
    packets = queue.Queue()
    requests = queue.Queue()

    def stream(request, context):
        auth = dict(context.invocation_metadata()).get("authorization")
        requests.put((request, auth))
        if auth != "Bearer example":
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "Invalid token")
        while context.is_active():
            try:
                packet = packets.get(timeout=0.02)
            except queue.Empty:
                continue
            if packet is None:
                return
            yield packet

    service = grpc.method_handlers_generic_handler(
        "sc.game.telemetry.v1.GameTelemetryService",
        {"TelemetryStream": grpc.unary_stream_rpc_method_handler(stream)},
    )
    client = sc.TelemetryClient()
    with ThreadPoolExecutor(max_workers=2) as pool:
        server = grpc.server(pool)
        server.add_generic_rpc_handlers((service,))
        port = server.add_insecure_port("127.0.0.1:0")
        monkeypatch.setattr(sc, "_ENDPOINT", f"127.0.0.1:{port}")
        monkeypatch.setattr(sc, "_RETRY_S", 0.1)
        server.start()
        try:
            yield client, requests, packets
        finally:
            worker = client._worker
            client.stop()
            server.stop(0).wait(timeout=2)
            # Each test creates a fresh client. Do not let a previous client's
            # gRPC event loop tear down while the next fixture starts.
            if worker is not None:
                worker.join(timeout=3)
                assert not worker.is_alive()


def _wait(client, status, count=0):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        reading = client.snapshot()
        if reading.status == status and len(reading.samples) == count:
            return reading
        time.sleep(0.01)
    pytest.fail(f"Expected {status} with {count} samples; got {reading}")


def test_rpc_authentication_and_stop(local_service):
    client, requests, packets = local_service
    client.start("bad\nmetadata")
    assert client.snapshot().status == "unauthenticated"
    assert requests.empty()
    client.start("invalid")
    _wait(client, "unauthenticated")
    assert requests.get_nowait() == (b"", "Bearer invalid")
    with pytest.raises(queue.Empty):
        requests.get(timeout=0.2)  # No automatic retry with rejected credentials.
    client.start("example")
    packets.put(_PACKET)
    snapshot = _wait(client, "connected", 1)
    assert requests.get_nowait() == (b"", "Bearer example")
    assert snapshot.samples[0].speed_m_s == 200
    worker = client._worker
    client.stop()
    assert client.snapshot() == sc.TelemetrySnapshot("off", (), snapshot.epoch + 1)
    worker.join(timeout=2)
    assert not worker.is_alive()


def test_replacement_waits_for_loop_teardown_and_skips_superseded_worker(local_service, monkeypatch):
    client, requests, packets = local_service
    listen = client._listen
    entered = queue.Queue()
    closing = threading.Event()
    release = threading.Event()

    async def delayed_teardown(phrase):
        entered.put(threading.current_thread())
        try:
            await listen(phrase)
        finally:
            closing.set()
            release.wait(timeout=3)

    monkeypatch.setattr(client, "_listen", delayed_teardown)
    client.start("example")
    first = client._worker
    try:
        packets.put(_PACKET)
        _wait(client, "connected", 1)
        assert entered.get_nowait() is first
        assert requests.get_nowait() == (b"", "Bearer example")
        client.start("obsolete")
        obsolete = client._worker
        assert closing.wait(timeout=2)
        assert client.snapshot().status == "connecting"
        with pytest.raises(queue.Empty):
            entered.get(timeout=0.1)
        client.stop()
        client.start("replacement")
        current = client._worker
    finally:
        release.set()

    _wait(client, "unauthenticated")
    for worker in (first, obsolete, current):
        worker.join(timeout=2)
        assert not worker.is_alive()
    assert entered.get_nowait() is current
    assert entered.empty()
    assert requests.get_nowait() == (b"", "Bearer replacement")
    assert requests.empty()


def test_repeated_stream_replacement_and_live_shutdown(local_service):
    client, requests, packets = local_service
    workers = []
    for i in range(6):
        if i % 2:
            client.stop()
        client.start("example")
        workers.append(client._worker)
        assert requests.get(timeout=3) == (b"", "Bearer example")
        if i == 0:
            packets.put(_PACKET)
            _wait(client, "connected", 1)

    client.stop()
    for worker in workers:
        worker.join(timeout=2)
        assert not worker.is_alive()
    assert client.snapshot().status == "off"
    assert client.snapshot().samples == ()
    assert requests.empty()


def test_session_boundaries_clear_history(local_service, frame, monkeypatch):
    client, _, packets = local_service
    clock = iter((1.0, 1.05, 1.1, 1.15, 1.2, 1.25))
    monkeypatch.setattr(sc, "time", SimpleNamespace(monotonic=clock.__next__))
    client.start("example")
    packets.put(_PACKET)
    initial = _wait(client, "connected", 1)
    frame.clock.sequence = 2
    packets.put(frame.SerializeToString())
    normal = _wait(client, "connected", 2)
    assert normal.epoch == initial.epoch
    assert normal.samples[0].t <= normal.samples[1].t <= time.monotonic()

    frame.clock.sequence = 3
    frame.vehicle.ship.model = "other"
    packets.put(frame.SerializeToString())
    changed = _wait(client, "connected", 1)
    assert changed.epoch > normal.epoch

    frame.clock.sequence = 4
    frame.vehicle.ship.drive.state = 4
    packets.put(frame.SerializeToString())
    quantum = _wait(client, "connected")
    assert quantum.epoch > changed.epoch

    packets.put(_PACKET)
    returned = _wait(client, "connected", 1)
    assert returned.epoch > quantum.epoch

    frame.clock.sequence = 5
    frame.player.seat.role = 3
    packets.put(frame.SerializeToString())
    disembarked = _wait(client, "connected")
    assert disembarked.epoch > returned.epoch


def test_history_is_limited_and_same_tick_packets_coalesce(local_service, frame, monkeypatch):
    client, _, packets = local_service
    clock = iter((1.0, 1.2, 1.2, 6.1))
    monkeypatch.setattr(sc, "time", SimpleNamespace(monotonic=clock.__next__))
    client.start("example")
    for sequence in range(1, 5):
        frame.clock.sequence = sequence
        frame.vehicle.ship.flight.instruments.speed = sequence
        packets.put(frame.SerializeToString())
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        samples = client.snapshot().samples
        if samples and samples[-1].speed_m_s == 4:
            break
        time.sleep(0.01)
    assert [(s.t, s.speed_m_s) for s in samples] == [(1.2, 3.0), (6.1, 4.0)]


def test_frozen_frame_reconnect_and_eof(local_service, frame, monkeypatch):
    client, requests, packets = local_service
    monkeypatch.setattr(sc, "_STALE_S", 0.25)
    client.start("example")
    packets.put(_PACKET)
    initial = _wait(client, "connected", 1)
    packets.put(_PACKET)
    stale = _wait(client, "stale")
    assert stale.epoch > initial.epoch
    assert requests.get_nowait() == (b"", "Bearer example")
    assert requests.get(timeout=2) == (b"", "Bearer example")
    frame.clock.sequence = 2
    packets.put(frame.SerializeToString())
    updated = _wait(client, "connected", 1)
    assert updated.samples[0].t > initial.samples[0].t
    packets.put(None)
    assert _wait(client, "unavailable").epoch > updated.epoch
