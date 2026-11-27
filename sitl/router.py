"""MAVLink router: one simulator port, several clients (test scaffolding).

Why this exists: this ArduPilot SITL build offers a single TCP MAVLink port
(SERIAL0, 5760) and refuses new clients once the first one leaves. The app needs
that port for MAVSDK, and the flight test needs a second link to play the pilot's
ground station (select GUIDED, read the final state). So the simulator talks to
this router, which serves:

    127.0.0.1:5770  <- the app / MAVSDK
    127.0.0.1:5771  <- the test's ground station (pymavlink)

Messages are re-sent whole. A client that reads slowly gets messages dropped
instead of stalling the simulator link - blocking here froze MAVSDK's telemetry
in an earlier version, which looked exactly like the drone refusing to move.
"""

from __future__ import annotations

import queue
import socket
import sys
import threading
import time

from pymavlink.dialects.v20 import ardupilotmega as mavlink

SIM_ADDRESS = ("127.0.0.1", 5760)
APP_PORT = 5770
GCS_PORT = 5771
QUEUE_DEPTH = 500


def decode(parser, chunk: bytes) -> list[bytes]:
    """Split a TCP chunk into complete MAVLink messages (raw bytes)."""
    messages = parser.parse_buffer(chunk)
    if not messages:
        return []
    out = []
    for msg in messages:
        raw = msg.get_msgbuf()
        if raw:
            out.append(bytes(raw))
        kind = msg.get_type()
        if kind == "COMMAND_LONG":
            print(
                f"[wire] sys {msg.get_srcSystem()} CMD {msg.command} "
                f"p1={msg.param1:g} p2={msg.param2:g} p7={msg.param7:g}",
                flush=True,
            )
        elif kind == "COMMAND_ACK":
            print(
                f"[wire] ACK {msg.command} result {msg.result} "
                f"from sys {msg.get_srcSystem()}",
                flush=True,
            )
    return out


class Client:
    """One connected program, with a bounded outbound queue."""

    def __init__(self, sock: socket.socket, name: str) -> None:
        self.sock = sock
        self.name = name
        self.queue: queue.Queue[bytes] = queue.Queue(maxsize=QUEUE_DEPTH)
        self.dropped = 0

    def offer(self, raw: bytes) -> None:
        try:
            self.queue.put_nowait(raw)
        except queue.Full:
            # Dropping a whole message keeps the stream valid; blocking here is
            # what made the telemetry freeze.
            self.dropped += 1

    def writer(self) -> None:
        while True:
            raw = self.queue.get()
            try:
                self.sock.sendall(raw)
            except OSError:
                return

    def reader(self, forward) -> None:
        parser = mavlink.MAVLink(None)
        parser.robust_parsing = True
        while True:
            try:
                chunk = self.sock.recv(4096)
            except OSError:
                return
            if not chunk:
                return
            for raw in decode(parser, chunk):
                forward(raw)


def serve_client(sock: socket.socket, name: str, clients: list, lock, forward) -> None:
    """Run one connected program until it hangs up."""
    client = Client(sock, name)
    with lock:
        clients.append(client)
    threading.Thread(target=client.writer, daemon=True).start()
    print(f"[router] {name} connected", flush=True)
    try:
        client.reader(forward)
    finally:
        with lock:
            if client in clients:
                clients.remove(client)
        print(
            f"[router] {name} disconnected (dropped {client.dropped} messages)",
            flush=True,
        )


def main() -> int:
    print(f"[router] connecting to simulator {SIM_ADDRESS}", flush=True)
    sim = socket.create_connection(SIM_ADDRESS, timeout=15)
    sim.settimeout(None)

    clients: list[Client] = []
    clients_lock = threading.Lock()
    sim_write_lock = threading.Lock()

    def to_sim(raw: bytes) -> None:
        with sim_write_lock:
            try:
                sim.sendall(raw)
            except OSError:
                pass

    def to_clients(raw: bytes) -> None:
        with clients_lock:
            for client in clients:
                client.offer(raw)

    # Simulator -> every client.
    def sim_reader() -> None:
        parser = mavlink.MAVLink(None)
        parser.robust_parsing = True
        while True:
            try:
                chunk = sim.recv(4096)
            except OSError:
                return
            if not chunk:
                return
            for raw in decode(parser, chunk):
                to_clients(raw)

    threading.Thread(target=sim_reader, daemon=True).start()

    def serve(port: int, name: str) -> None:
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen(4)
        print(f"[router] {name} waiting on 127.0.0.1:{port}", flush=True)
        while True:
            sock, _ = server.accept()
            sock.settimeout(None)
            threading.Thread(
                target=serve_client,
                args=(sock, name, clients, clients_lock, to_sim),
                daemon=True,
            ).start()

    threading.Thread(target=serve, args=(APP_PORT, "app"), daemon=True).start()
    threading.Thread(target=serve, args=(GCS_PORT, "gcs"), daemon=True).start()

    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
