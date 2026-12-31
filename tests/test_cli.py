import csv
import json
import signal
import subprocess
import sys
import time

import numpy as np
import pytest
from helpers import wait_for

from piopsin import bench, cli
from piopsin.client import Camera, CameraError
from piopsin.sim import SimSource


@pytest.fixture
def served(tmp_path):
    """`piopsin serve` as its own process, like on the camera."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "buffer").mkdir()
    procs = []

    def start():
        p = subprocess.Popen([sys.executable, "-m", "piopsin.cli", "serve", "--sim", "--port", str(port), "--state",
                              str(tmp_path / "state"), "--buffer", str(tmp_path / "buffer")])
        procs.append(p)
        return p

    def camera():
        deadline = time.monotonic() + 20
        while True:
            try:
                return Camera("127.0.0.1", port)
            except CameraError:
                assert time.monotonic() < deadline
                time.sleep(0.1)

    yield start, camera, f"127.0.0.1:{port}"
    for p in procs:
        p.kill()
        p.wait()


def test_status_name_and_fetch_across_a_restart(served, tmp_path, capsys):
    start, camera, address = served
    p = start()
    cam = camera()
    cam.open()
    cam.set_name("cage-3")
    cam.apply(fps=100, roi=[0, 0, 160, 120])
    cam.start()
    time.sleep(1.5)
    cam.abandon()
    p.send_signal(signal.SIGTERM)           # an orderly shutdown puts everything on storage
    assert p.wait(20) == 0
    start()
    camera().close()
    assert cli.main(["status", address]) == 0
    out = capsys.readouterr().out
    assert '"cage-3"' in out and "never fully received" in out
    assert cli.main(["fetch", address, "-o", str(tmp_path / "out")]) == 0
    [video] = (tmp_path / "out").glob("*.mkv")
    rows = list(csv.DictReader(open(video.with_suffix(".csv"))))
    assert len(rows) > 100 and [int(r["frame_id"]) for r in rows] == list(range(len(rows)))

    import av
    sim = SimSource()
    sim.apply(cam_settings())
    with av.open(str(video)) as c:
        for i, image in enumerate(c.decode(video=0)):
            assert np.array_equal(image.to_ndarray(format="gray"), sim.pixels(i))
        assert i + 1 == len(rows)
    capsys.readouterr()
    assert cli.main(["fetch", address]) == 0
    assert "no unreceived frames" in capsys.readouterr().out


def cam_settings():
    from piopsin.server.source import Settings

    return Settings(roi=(0, 0, 160, 120))


def test_json_status(served, capsys):
    start, camera, address = served
    start()
    camera().close()
    assert cli.main(["status", address, "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["device"]["serial"] == "51AABB01" and d["status"]["state"] == "idle"


def test_errors_are_one_line(capsys):
    assert cli.main(["status", "127.0.0.1:1"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("piopsin: cannot reach the camera") and err.count("\n") == 1


def test_lines_command(rig, capsys):
    from test_lines import FakePins

    s = rig.service(pins=FakePins)
    address = f"127.0.0.1:{s.port}"
    assert cli.main(["lines", "--camera", address, "set", "17", "trigger", "--active", "low", "--pull", "up"]) == 0
    out = capsys.readouterr().out
    assert "GPIO17" in out and "active low, pull up" in out and "3.3 V" in out
    assert cli.main(["lines", "--camera", address, "set", "17", "event"]) == 0
    assert cli.main(["lines", "--camera", address]) == 0
    assert "event" in capsys.readouterr().out
    assert cli.main(["lines", "--camera", address, "remove", "17"]) == 0
    assert "No line is in use" in capsys.readouterr().out
    assert cli.main(["lines", "--camera", address, "set", "2", "trigger"]) == 2


def test_resolve_by_address():
    assert cli.resolve("10.0.0.5") == ("10.0.0.5", 17960)
    assert cli.resolve("10.0.0.5:99") == ("10.0.0.5", 99)
    assert cli.resolve("cam.example.org") == ("cam.example.org", 17960)
    assert cli.resolve(None)[0] == "127.0.0.1"


def test_setup_command(tmp_path, monkeypatch, capsys):
    from piopsin.server import system

    config = tmp_path / "config.txt"
    config.write_text("camera_auto_detect=1\n")
    monkeypatch.setattr(system, "boot_config", lambda: config)
    assert cli.main(["setup", "--sensor", "ov9281", "--trigger", "external", "--dry-run"]) == 0
    assert "ov9281" not in config.read_text()
    assert cli.main(["setup", "--sensor", "ov9281", "--trigger", "external"]) == 0
    assert "Do NOT cut the power" in capsys.readouterr().out
    assert system.read_boot_settings(config.read_text())["trigger"] == "external"
    assert cli.main(["setup", "--trigger", "off"]) == 0
    assert system.read_boot_settings(config.read_text()) == {"sensor": "ov9281", "trigger": "off", "kernel": "standard"}
    assert cli.main(["setup", "--kernel", "rt"]) == 2
    assert "linux-image-rpi-v8-rt" in capsys.readouterr().err
    assert cli.main(["setup"]) == 0


def test_bench_table():
    text = "\n".join(bench.table(network=25e6, compress=40e6, factor=2.0, ram=400e6, storage=10e6))
    assert "1456x1088        13        25" in text
    assert "raw       20 s from RAM, with storage: 40 s" in text
    fast = "\n".join(bench.table(25e6, 10e6, 2.0, 400e6, 10e6))
    assert "as long as the storage has room" in fast


def test_bench_runs(tmp_path, capsys):
    lines = []
    assert bench.run(lines.append, 25e6, tmp_path, 100 << 20, seconds=0.2) == 0
    assert "Lossless compression" in lines[0] and not list(tmp_path.iterdir())


def test_doctor_off_the_camera(capsys):
    assert cli.main(["doctor"]) == 1
    assert "not a Raspberry Pi" in capsys.readouterr().out


def test_find(rig, capsys):
    s = rig.service(discovery=True, name="cage-3")
    if s.warnings:
        pytest.skip(s.warnings[0])
    wait_for(lambda: cli.main(["find", "--timeout", "0.5"]) == 0, what="the camera")
    assert "cage-3" in capsys.readouterr().out
