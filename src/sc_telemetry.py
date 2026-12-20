"""Read-only local Star Citizen 5.0 telemetry for the Beta navigation mode.

The client owns one worker event loop. The UI only reads immutable snapshots.
Flight samples use the same local monotonic clock as screen capture, never the
server's UTC clock. An epoch change invalidates any cached motion comparison.
"""
import asyncio
from contextlib import closing
from dataclasses import dataclass
import logging
import math
import threading
import time

_ENDPOINT = "127.0.0.1:2942"
_STREAM = "/sc.game.telemetry.v1.GameTelemetryService/TelemetryStream"
_HISTORY_S = 5.0
_STALE_S = 0.6
_RETRY_S = 1.0

_IN_GAME = 3
_SEATED = 3
_PILOT = 1
_SPACESHIP = 1
_TRAVELING = 4


@dataclass(frozen=True)
class FlightSample:
    t: float
    speed_m_s: float
    heading_deg: float | None
    planetary: bool = False


@dataclass(frozen=True)
class TelemetrySnapshot:
    status: str = "off"
    samples: tuple[FlightSample, ...] = ()
    epoch: int = 0


def _response_type():
    """Describe only the wire fields consumed by SpaceDrive.

    Field numbers and units follow the public sc.game.telemetry.v1 contract
    at https://developers.robertsspaceindustries.com/sc/sdk/5.0.0/telemetry/.
    A private descriptor pool avoids installing the full SDK or action API.
    Use explicit presence for altitude; omitted speed/heading mean zero in
    the game's proto3 instruments message.
    """
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    field = descriptor_pb2.FieldDescriptorProto
    schema = descriptor_pb2.FileDescriptorProto(name="flight_readings.proto", syntax="proto2")

    def message(name, *fields):
        definition = schema.message_type.add(name=name)
        for tag, key, kind in fields:
            item = definition.field.add(name=key, number=tag)
            if isinstance(kind, str):
                item.type = field.TYPE_MESSAGE
                item.type_name = kind
            else:
                item.type = kind

    message("Clock", (1, "sequence", field.TYPE_UINT64))
    message("Session", (1, "state", field.TYPE_UINT32), (2, "paused", field.TYPE_BOOL))
    message("Seat", (1, "locomotion", field.TYPE_UINT32), (2, "role", field.TYPE_UINT32))
    message("Player", (2, "seat", "Seat"))
    message("Drive", (1, "state", field.TYPE_UINT32))
    message("Instruments", (1, "speed", field.TYPE_FLOAT), (6, "altitude", field.TYPE_FLOAT),
            (10, "heading", field.TYPE_FLOAT))
    message("Flight", (3, "instruments", "Instruments"))
    message("Ship", (1, "name", field.TYPE_STRING), (2, "model", field.TYPE_STRING),
            (4, "kind", field.TYPE_UINT32), (8, "flight", "Flight"), (13, "drive", "Drive"))
    message("Vehicle", (2, "ship", "Ship"))
    message("Reading", (1, "clock", "Clock"), (3, "vehicle", "Vehicle"),
            (6, "player", "Player"), (9, "game", "Session"))
    pool = descriptor_pool.DescriptorPool()
    pool.Add(schema)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("Reading"))


def _pilot_sample(frame, now):
    seat = frame.player.seat
    ship = frame.vehicle.ship
    if (frame.game.state != _IN_GAME or frame.game.paused
            or seat.locomotion != _SEATED or seat.role != _PILOT
            or ship.kind != _SPACESHIP or ship.drive.state == _TRAVELING
            or not ship.flight.HasField("instruments")):
        return None

    instruments = ship.flight.instruments
    if not math.isfinite(instruments.speed) or instruments.speed < 0:
        return None
    heading = instruments.heading
    heading = heading % 360.0 if 0.0 <= heading <= 360.0 else None
    planetary = instruments.HasField("altitude") and math.isfinite(instruments.altitude)
    return FlightSample(now, instruments.speed, heading, planetary)


async def _next_frame(stream, sequence):
    """Wait for *progress*. Receiving a repeat must not reset the timeout."""
    import grpc

    while True:
        frame = await stream.read()
        if frame is grpc.aio.EOF:
            return None
        if not frame.HasField("clock"):
            raise ValueError("Missing game frame header")
        if frame.clock.sequence != sequence:
            return frame


class TelemetryClient:
    def __init__(self):
        self._lock = threading.Lock()
        # grpc.aio can still be releasing the previous Windows event loop
        # after cancel() returns. Only workers wait for that teardown.
        self._stream_lock = threading.Lock()
        self._snapshot = TelemetrySnapshot()
        self._worker = None
        self._task = None

    def snapshot(self) -> TelemetrySnapshot:
        with self._lock:
            return self._snapshot

    def start(self, passphrase: str):
        """Start or replace a stream without waiting on I/O from the UI."""
        with self._lock:
            if (not passphrase.strip() or len(passphrase) > 128
                    or not passphrase.isascii() or not passphrase.isprintable()):
                self._reset("unauthenticated")
                return
            self._reset("connecting")
            self._worker = threading.Thread(target=self._run, args=(passphrase,),
                                            name="SpaceDrive-telemetry", daemon=True)
            self._worker.start()

    def stop(self):
        with self._lock:
            self._reset("off")

    def _reset(self, status):
        self._worker = None
        if self._task is not None:
            self._task.get_loop().call_soon_threadsafe(self._task.cancel)
            self._task = None
        self._snapshot = TelemetrySnapshot(status, epoch=self._snapshot.epoch + 1)

    def _publish(self, status, sample=None, *, reset=False):
        with self._lock:
            if threading.current_thread() is not self._worker:
                return
            previous = self._snapshot
            discontinuity = (reset or (bool(previous.samples) and sample is None)
                             or (previous.status == "connected" and status != "connected"))
            samples = ()
            if sample is not None:
                if not discontinuity:
                    # Several packets may share a Windows clock tick. Keep
                    # the last speed on that tick to avoid zero-length spans.
                    samples = tuple(s for s in previous.samples if 0 < sample.t - s.t <= _HISTORY_S)
                samples += (sample,)
            self._snapshot = TelemetrySnapshot(status, samples, previous.epoch + int(discontinuity))

    def _run(self, passphrase):
        with self._stream_lock:
            # Another Save or a switch to Live may have superseded us
            # while the old loop was closing. Skip obsolete credentials.
            with self._lock:
                if threading.current_thread() is not self._worker:
                    return
            try:
                # gRPC monitors a socket via add_reader. The default Windows
                # Proactor loop can stall on channel teardown/re-creation.
                # Select a compatible loop locally, leaving Qt and other
                # asyncio users in the process untouched.
                if hasattr(asyncio, "Runner"):
                    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                        runner.run(self._listen(passphrase))
                else:  # Python 3.10
                    with closing(asyncio.SelectorEventLoop()) as loop:
                        loop.run_until_complete(self._listen(passphrase))
            except asyncio.CancelledError:
                # The traceback can retain the native channel until it is
                # released here. Keep the stream lock through that cleanup.
                pass
            except Exception as exc:
                # Never include RPC details, headers or the passphrase in logs.
                logging.getLogger(__name__).error("Game telemetry worker stopped (%s)", type(exc).__name__)
                self._publish("error")

    async def _listen(self, passphrase):
        with self._lock:
            if threading.current_thread() is not self._worker:
                return
            self._task = asyncio.current_task()
        try:
            # Live mode never loads the transport or initiates connections.
            import grpc

            response_type = _response_type()
            metadata = (("authorization", "Bearer " + passphrase),)
            sequence = None
            ship_id = None
            while True:
                try:
                    # Do not let host HTTP proxy settings route the token off-machine.
                    async with grpc.aio.insecure_channel(
                            _ENDPOINT, options=(("grpc.enable_http_proxy", 0),)) as channel:
                        rpc = channel.unary_stream(_STREAM, response_deserializer=response_type.FromString)
                        stream = rpc(b"", metadata=metadata)
                        while True:
                            frame = await asyncio.wait_for(_next_frame(stream, sequence), _STALE_S)
                            if frame is None:
                                self._publish("unavailable")
                                break
                            sample = _pilot_sample(frame, time.monotonic())
                            ship = frame.vehicle.ship
                            current_id = (ship.model, ship.name) if sample is not None else None
                            restarted = sequence is not None and frame.clock.sequence < sequence
                            self._publish("connected", sample, reset=restarted or current_id != ship_id)
                            sequence = frame.clock.sequence
                            ship_id = current_id
                except asyncio.TimeoutError:
                    self._publish("stale")
                except grpc.aio.AioRpcError as exc:
                    if exc.code() == grpc.StatusCode.UNAUTHENTICATED:
                        self._publish("unauthenticated")
                        return  # A new passphrase must be supplied by the player.
                    self._publish("unavailable")
                await asyncio.sleep(_RETRY_S)
        finally:
            with self._lock:
                if threading.current_thread() is self._worker:
                    self._task = None
