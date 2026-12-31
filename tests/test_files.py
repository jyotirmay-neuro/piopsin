"""Things that only show on the camera if they are wrong, checked here."""

import configparser
import re
from pathlib import Path

from piopsin import appliance
from piopsin.server import system

ROOT = Path(__file__).parents[1] / "appliance"


def unit(path):
    p = configparser.ConfigParser(strict=False, interpolation=None)
    p.optionxform = str
    p.read(path)
    return p


def test_units_call_existing_steps():
    for path in ROOT.glob("*/etc/systemd/system/*.service"):
        command = unit(path)["Service"]["ExecStart"]
        module, step = re.fullmatch(r"/usr/bin/python3 -m (\S+) (\w+)", command).groups()
        assert module == "piopsin.appliance"
        assert step in ("storage", "identity", "launch")


def test_paths_agree():
    env = dict(line.split("=", 1) for line in (ROOT / "common/etc/default/piopsin").read_text().splitlines()
               if line and not line.startswith("#"))
    assert Path(env["PIOPSIN_STATE"]) == system.STATE_DIR and Path(env["PIOPSIN_BUFFER"]) == system.SPILL_DIR
    assert (ROOT / "image-files" / str(appliance.MAY_PARTITION).lstrip("/")).exists()
    assert (ROOT / "image-files/etc/systemd/network/10-piopsin-cable.network").exists()


def test_watchdogs_fit_the_hardware():
    seconds = unit(ROOT / "image-files/etc/systemd/system.conf.d/piopsin.conf")["Manager"]["RuntimeWatchdogSec"]
    assert int(seconds.rstrip("s")) <= 15
    service = unit(ROOT / "common/etc/systemd/system/piopsin.service")["Service"]
    assert service["Restart"] == "always" and service["Type"] == "notify"


def test_only_the_system_partition_is_an_overlay():
    """Without recurse=0 the settings and the buffer would silently live in RAM."""
    for name in ("install.sh", "image/stage-piopsin/00-install/01-run.sh"):
        text = (ROOT / name).read_text()
        uses = re.findall(r"overlayroot=tmpfs\S*", text)
        assert uses and all("recurse=0" in u for u in uses), name


def test_every_option_in_the_example_is_known():
    keys = re.findall(r"^#([a-z_]+)=", (ROOT / "image/piopsin.txt").read_text(), re.M)
    assert set(keys) == set(appliance.KNOWN)
    assert appliance.parse_boot_file((ROOT / "image/piopsin.txt").read_text()) == ({}, [])
