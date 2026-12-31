"""A TCP proxy that misbehaves on command, for testing what a bad network does to a recording.

Put it between client and camera: `cut()` closes the connections, `stall()` keeps them open but passes nothing (an
unplugged cable), `corrupt()` flips a byte, and `rate` limits the speed.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time


class FaultProxy:
    def __init__(self, target_port: int, target_host: str = "127.0.0.1", rate: float | None = None):
        self.target = (target_host, target_port)
        self.rate = rate                    # bytes per second towards the client; None = unlimited
        self.refuse = False
        self._stalled = threading.Event()
        self._corrupt = 0
        self._pairs: list[tuple[socket.socket, socket.socket]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.corrupted = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            if self.refuse:
                client.close()
                continue
            try:
                camera = socket.create_connection(self.target, timeout=5)
                camera.settimeout(None)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._pairs.append((client, camera))
            threading.Thread(target=self._pump, args=(client, camera, False), daemon=True).start()
            threading.Thread(target=self._pump, args=(camera, client, True), daemon=True).start()

    def _pump(self, src: socket.socket, dst: socket.socket, to_client: bool) -> None:
        try:
            while data := src.recv(65536):
                while self._stalled.is_set() and not self._stop.is_set():
                    time.sleep(0.01)
                if to_client and self.rate:
                    time.sleep(len(data) / self.rate)
                if to_client and self._corrupt and len(data) > 4096:
                    self._corrupt -= 1
                    self.corrupted += 1
                    data = bytearray(data)
                    data[len(data) // 2] ^= 0xFF
                dst.sendall(data)
        except OSError:
            pass
        _close(src)
        _close(dst)

    def cut(self, refuse: bool = False) -> None:
        """Close every connection; with `refuse`, new ones fail until `restore()`."""
        self.refuse = refuse
        with self._lock:
            pairs, self._pairs = self._pairs, []
        for pair in pairs:
            for s in pair:
                _close(s)

    def stall(self) -> None:
        self._stalled.set()

    def restore(self) -> None:
        self.refuse = False
        self._stalled.clear()

    def corrupt(self, chunks: int = 1) -> None:
        self._corrupt = chunks

    def close(self) -> None:
        self._stop.set()
        _close(self._listener)
        self.cut()


def _close(s: socket.socket) -> None:
    with contextlib.suppress(OSError):
        s.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        s.close()
