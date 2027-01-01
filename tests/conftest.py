from __future__ import annotations

from dataclasses import replace

import pytest

from piopsin.client import Camera
from piopsin.faults import FaultProxy
from piopsin.server.buffer import MB, Limits
from piopsin.server.service import CameraService, Config
from piopsin.sim import SimSource


class Rig:
    """A simulated camera, optionally behind a faulty network."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self._cleanup = []

    def service(self, source=None, ram=64 * MB, spill=0, spill_from=None, spill_dir="spill",
                **config) -> CameraService:
        """`spill_from`: bytes in RAM at which storage is used. With plenty of RAM above that, a test of the way
        through storage does not depend on how fast this computer's disk is."""
        source = source or SimSource(width=320, height=240)
        limits = Limits(ram_bytes=ram, spill_bytes=spill, reserve_bytes=0, segment_bytes=1 * MB)
        if spill_from is not None:
            limits = replace(limits, spill_above=spill_from / ram, spill_until=0.6 * spill_from / ram)
        config.setdefault("discovery", False)
        made = {k: config.pop(k) for k in ("pins", "save") if k in config}
        s = CameraService(source, Config(host="127.0.0.1", port=0, limits=limits,
                                         spill_dir=self.tmp / spill_dir if spill else None, **config), **made)
        s.start()
        self._cleanup.append(s.close)
        return s

    def proxy(self, service, **kw) -> FaultProxy:
        p = FaultProxy(service.port, **kw)
        self._cleanup.append(p.close)
        return p

    def camera(self, via, **kw) -> Camera:
        cam = Camera("127.0.0.1", via.port, **kw)
        self._cleanup.append(cam.close)
        return cam

    def close(self):
        for f in reversed(self._cleanup):
            f()


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.close()
