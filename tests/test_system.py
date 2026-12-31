import os
import socket
import types

import pytest

from piopsin.server import system
from piopsin.server.retry import RetryingSource
from piopsin.server.source import Settings, SourceError
from piopsin.sim import SimSource

STOCK = """# For more options see http://rptl.io/configtxt
dtparam=audio=on
camera_auto_detect=1
[cm5]
dtoverlay=dwc2,dr_mode=host

[all]
"""


# ---------------------------------------------------------------- config.txt

def test_boot_config_round_trip():
    text = system.edit_boot_config(STOCK, "ov9281", "external", "rt")
    assert text.startswith(STOCK.rstrip("\n"))
    block = text[text.index(system.BEGIN):]
    assert "kernel=kernel8_rt.img" in block and "camera_auto_detect=0" in block
    assert "dtoverlay=ov9281,trigger-mode=1" in block
    assert text[:text.index(system.BEGIN)].rstrip().endswith("[all]"), "never inside another board's section"
    assert system.read_boot_settings(text) == {"sensor": "ov9281", "trigger": "external", "kernel": "rt"}
    again = system.edit_boot_config(text, "ov9281", "external", "rt")
    assert again == text, "writing the same choice twice changes nothing"
    back = system.edit_boot_config(text, None, "off", "standard")
    assert back.rstrip() == STOCK.rstrip(), "undoing it restores the file"


def test_boot_config_details():
    t = system.edit_boot_config(STOCK, "imx296", "internal", "standard", "Pi3B+")
    assert "dtoverlay=imx296,always-on" in t and "dtoverlay=pwm,pin=18,func=2" in t and "audio=off" in t
    assert system.read_boot_settings(t) == {"sensor": "imx296", "trigger": "internal", "kernel": "standard"}
    assert "func=a3" in system.edit_boot_config(STOCK, "imx296", "internal", "standard", "Pi5")
    assert "dtoverlay=ov9281\n" in system.edit_boot_config(STOCK, "ov9281", "off", "standard")
    assert "dtoverlay=ov9281" in system.edit_boot_config(STOCK, "ov9282", "off", "standard")
    with pytest.raises(ValueError, match="no trigger input"):
        system.edit_boot_config(STOCK, "imx219", "external", "standard")
    with pytest.raises(ValueError, match="not a sensor name"):
        system.edit_boot_config(STOCK, "x\nkernel=evil", "off", "standard")


def test_write_boot_config_keeps_the_original(tmp_path):
    path = tmp_path / "config.txt"
    path.write_text(STOCK)
    system.write_boot_config(path, "new\n")
    system.write_boot_config(path, "newer\n")
    assert path.read_text() == "newer\n"
    assert (tmp_path / "config.txt.piopsin-backup").read_text() == STOCK


# ---------------------------------------------------------------- settings and mounts

def test_settings_defaults_and_changes(tmp_path):
    f = system.SettingsFile(tmp_path)
    assert f.load() == system.DEFAULTS
    f.update(name="cage-3", lines=[{"gpio": 5, "action": "event"}])
    assert system.SettingsFile(tmp_path).load()["name"] == "cage-3"
    assert system.parse_setting("orphan_s", "30") == 30.0 and system.parse_setting("ram_mb", "100") == 100
    for name, value in (("nope", "1"), ("lines", "x"), ("ram_mb", "-5"), ("ram_mb", "lots")):
        with pytest.raises(ValueError):
            system.parse_setting(name, value)


def test_mount_options_finds_the_innermost_mount(tmp_path):
    mounts = tmp_path / "mounts"
    mounts.write_text("overlay / overlay rw,lowerdir=/x 0 0\n/dev/a /var/lib/piopsin ext4 ro,noatime 0 0\n"
                      "/dev/b /var/lib/piopsin-buffer ext4 rw 0 0\n")
    find = system.mount_options
    from pathlib import Path

    assert find(Path("/var/lib/piopsin/settings.0"), mounts) == ("/var/lib/piopsin", {"ro", "noatime"})
    assert find(Path("/var/lib/piopsin-buffer/x"), mounts)[0] == "/var/lib/piopsin-buffer"
    assert find(Path("/etc"), mounts)[0] == "/"


def test_writable_remounts_only_when_read_only(monkeypatch, tmp_path):
    calls = []

    def run(cmd, check):
        calls.append(cmd[2])

    monkeypatch.setattr(system, "mount_options", lambda p: ("/data", {"ro"}))
    with pytest.raises(RuntimeError), system.writable(tmp_path, run):
        assert calls == ["remount,rw"]
        raise RuntimeError
    assert calls == ["remount,rw", "remount,ro"], "read-only again even after an error"
    monkeypatch.setattr(system, "mount_options", lambda p: ("/", {"rw"}))
    with system.writable(tmp_path, run):
        pass
    assert len(calls) == 2


def test_buffer_limits(tmp_path):
    s = dict(system.DEFAULTS)
    a = system.buffer_limits(s, tmp_path, memory=1000 << 20)
    assert a.ram_bytes == 400 << 20 and a.spill_bytes > 0
    assert system.buffer_limits({**s, "buffer_mb": 0}, tmp_path).spill_bytes == 0
    assert system.buffer_limits(s, tmp_path / "none").spill_bytes == 0
    assert system.buffer_limits({**s, "ram_mb": 50, "buffer_mb": 10}, tmp_path).spill_bytes == 10 << 20


# ---------------------------------------------------------------- health, light, systemd

def test_health(tmp_path):
    (tmp_path / "temp").write_text("48312\n")
    h = system.Health(tmp_path / "temp", lambda *a, **k: types.SimpleNamespace(stdout="throttled=0x50001\n"))()
    assert h["temperature_c"] == 48.312
    assert any("right now" in p for p in h["problems"]) and any("since the start" in p for p in h["problems"])

    def missing(*_a, **_k):
        raise FileNotFoundError

    assert system.Health(tmp_path / "x", missing)()["problems"] == []


def test_status_light(tmp_path):
    led = tmp_path / "ACT"
    led.mkdir()
    light = system.StatusLight(tmp_path)
    light.show("recording")
    assert (led / "trigger").read_text() == "timer" and (led / "delay_on").read_text() == "900"
    light.show("ready")
    assert (led / "trigger").read_text() == "none" and (led / "brightness").read_text() == "1"
    system.StatusLight(tmp_path / "none").show("ready")


def test_notify(tmp_path, monkeypatch):
    path = str(tmp_path / "n")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.bind(path)
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        system.notify("READY=1")
        assert s.recv(100) == b"READY=1"
    monkeypatch.delenv("NOTIFY_SOCKET")
    system.notify("nobody listens")


def test_os_facts(tmp_path):
    (tmp_path / "release").write_text('PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nVERSION_CODENAME=trixie\n')
    (tmp_path / "rt").write_text("1\n")
    f = system.os_facts(tmp_path / "release", tmp_path / "rt")
    assert f["codename"] == "trixie" and f["realtime"] is True and f["machine"] == os.uname().machine


# ---------------------------------------------------------------- a camera that is missing or fails

def test_missing_camera_is_reported_and_picked_up(rig):
    state = {"there": False}

    def make():
        if not state["there"]:
            raise SourceError("no camera module found")
        return SimSource(width=320, height=240)

    s = rig.service(RetryingSource(make))
    cam = rig.camera(s)
    assert cam.device["model"].startswith("NO-CAMERA/") and cam.device["problem"] == "no camera module found"
    assert cam.status()["warnings"] == ["no camera module found"]
    cam.open()
    from piopsin.client import CameraError
    with pytest.raises(CameraError, match="no camera module found"):
        cam.apply(fps=10)
    state["there"] = True
    cam.apply(fps=50)
    cam.start()
    assert cam.read(5) is not None
    assert cam.status()["warnings"] == []


def test_failed_camera_is_opened_anew():
    made = []

    class Flaky(SimSource):
        def apply(self, settings):
            if self is made[0]:
                raise SourceError("the camera module sends no frames: check its cable")
            return super().apply(settings)

    def make():
        made.append(Flaky())
        return made[-1]

    s = RetryingSource(make)
    with pytest.raises(SourceError):
        s.apply(Settings())
    assert s.apply(Settings(fps=20)).values["fps"] == 20
    assert len(made) == 2
