import hashlib
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from piopsin import appliance
from piopsin.appliance import BUF_LABEL, CFG_LABEL, Versions, prepare_storage
from piopsin.durable import TwoCopyStore


class PowerCut(BaseException):
    pass


# ---------------------------------------------------------------- partitions, on a real (loop) disk

def _loop_works() -> bool:
    if os.geteuid() != 0 or not all(map(shutil.which, ("sfdisk", "partx", "losetup", "mkfs.ext4", "e2fsck"))):
        return False
    return subprocess.run(["losetup", "-f"], capture_output=True).returncode == 0


needs_disk = pytest.mark.skipif(not _loop_works(), reason="needs root and loop devices")


class Card:
    """An SD card as it comes from the image: a boot and a system partition."""

    def __init__(self, folder: Path, size="900M"):
        self.image = folder / "card.img"
        subprocess.run(["truncate", "-s", size, self.image], check=True)
        subprocess.run(["sfdisk", "-q", self.image], input="start=16384,size=32MiB,type=c\nsize=64MiB,type=83\n",
                       text=True, check=True)
        self.disk = None
        self.state, self.buffer = folder / "state", folder / "buffer"
        self.calls = 0
        self.cut_at = None
        self.log = []
        self.insert()

    def _nodes(self):
        """What udev does on a real system."""
        name = Path(self.disk).name
        for part in Path(f"/sys/block/{name}").glob(f"{name}p*"):
            major, minor = map(int, (part / "dev").read_text().split(":"))
            node = Path("/dev") / part.name
            if not node.exists():
                os.mknod(node, stat.S_IFBLK | 0o600, os.makedev(major, minor))

    def insert(self):
        self.disk = subprocess.run(["losetup", "--show", "-f", self.image], capture_output=True, text=True,
                                   check=True).stdout.strip()
        subprocess.run(["partx", "--add", self.disk], capture_output=True)
        self._nodes()

    def remove(self):
        for folder in (self.state, self.buffer):
            subprocess.run(["umount", folder], capture_output=True)
        name = Path(self.disk).name
        subprocess.run(["partx", "--delete", self.disk], capture_output=True)
        for node in Path("/dev").glob(f"{name}p*"):
            node.unlink()
        subprocess.run(["losetup", "-d", self.disk], capture_output=True)

    def run(self, *args, input=None):
        if self.cut_at is not None and self.calls == self.cut_at:
            raise PowerCut(args)
        self.calls += 1
        self.log.append(args[0])
        if args[0] == "udevadm":
            self._nodes()
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "blkid" and args[1] == "-t":        # by label on this disk only, not on the host's
            return subprocess.CompletedProcess(args, 2, "", "")
        return appliance._run(*args, input=input)

    def boot(self):
        self.calls = 0
        return prepare_storage(self.state, self.buffer, self.disk, True, self.run)

    def options(self, folder):
        return next(line.split()[3] for line in Path("/proc/self/mounts").read_text().splitlines()
                    if line.split()[1] == str(folder))


@pytest.fixture
def card(tmp_path):
    c = Card(tmp_path)
    yield c
    c.remove()


@needs_disk
def test_first_and_later_boots(card):
    assert card.boot() == {CFG_LABEL: True, BUF_LABEL: True}
    assert "ro" in card.options(card.state).split(",") and "rw" in card.options(card.buffer).split(",")
    assert shutil.disk_usage(card.buffer).total > 500 << 20, "the buffer takes the rest of the card"
    (card.buffer / "x").write_text("kept")
    card.remove()
    card.insert()
    card.log.clear()
    assert card.boot() == {CFG_LABEL: True, BUF_LABEL: True}
    assert "mkfs.ext4" not in card.log and "--append" not in card.log
    assert (card.buffer / "x").read_text() == "kept"


@needs_disk
def test_power_cut_at_every_step_of_the_first_boot(card):
    """Whatever was interrupted, the next boot completes it."""
    original = card.image.read_bytes()[:4 << 20]
    card.boot()
    steps = card.calls
    assert steps >= 10
    for step in range(steps):
        card.remove()
        subprocess.run(["truncate", "-s", "0", card.image], check=True)
        subprocess.run(["truncate", "-s", "900M", card.image], check=True)
        with open(card.image, "r+b") as fh:
            fh.write(original)
        card.insert()
        card.cut_at = step
        with pytest.raises(PowerCut):
            card.boot()
        card.remove()
        card.insert()
        card.cut_at = None
        assert card.boot() == {CFG_LABEL: True, BUF_LABEL: True}, f"cut before step {step}"


@needs_disk
@pytest.mark.parametrize("damage", ["superblock", "everything"])
def test_damaged_partitions(card, damage):
    card.boot()
    from piopsin.server import system

    subprocess.run(["mount", "-o", "remount,rw", card.state], check=True)
    system.SettingsFile(card.state).update(name="cage-3")
    card.remove()
    card.insert()
    for number in (3, 4):
        with open(appliance.partition_name(card.disk, number), "r+b") as fh:
            if damage == "superblock":
                fh.seek(1024 + 0x20)             # block-group geometry; the label survives, backups exist
                fh.write(b"\xff" * 24)
            else:
                fh.write(b"\xa5" * (20 << 20))
    assert card.boot() == {CFG_LABEL: True, BUF_LABEL: True}, "the camera always gets its partitions back"
    (card.buffer / "works").write_text("x")
    name = system.SettingsFile(card.state).load()["name"]
    assert name == ("cage-3" if damage == "superblock" else "")


@needs_disk
def test_unknown_layouts_are_left_alone(tmp_path):
    c = Card(tmp_path)
    try:
        subprocess.run(["sfdisk", "-q", "--append", "--force", "--no-reread", c.disk], input="size=64MiB,type=83\n",
                       text=True, check=True, capture_output=True)
        before = subprocess.run(["sfdisk", "--dump", c.disk], capture_output=True, text=True).stdout
        assert before.count("size=") == 3
        appliance.add_partitions(c.disk, c.run)
        assert "PIOPSIN" not in subprocess.run(["blkid", "-p", f"{c.disk}p3"], capture_output=True, text=True).stdout
    finally:
        c.remove()


def test_without_partitions_the_camera_still_starts(tmp_path):
    def nothing(*args, input=None):
        return subprocess.CompletedProcess(args, 1, "", "")

    assert prepare_storage(tmp_path / "s", tmp_path / "b", None, False, nothing) == {CFG_LABEL: False, BUF_LABEL: False}
    assert (tmp_path / "s").is_dir()


# ---------------------------------------------------------------- piopsin.txt

def test_boot_file():
    values, problems = appliance.parse_boot_file(
        "\ufeff# a comment\r\nname = cage-3\r\nwifi_name=Lab = 1\nwifi_password=short\nwifi_country=Germany\n"
        "address=192.168.1.42\naccess_key=\nwhat is this\nresolution=4k\n")
    assert values == {"name": "cage-3", "wifi_name": "Lab = 1"}
    assert len(problems) == 5
    assert "line 8" in problems[0] and "line 9" in problems[1]


def test_wifi_configuration():
    # the well-known test vector for this key derivation (IEEE 802.11i, "password" / "IEEE")
    text = appliance.wpa_config({"wifi_name": "IEEE", "wifi_password": "password", "wifi_country": "de"})
    assert "psk=f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e" in text
    assert "ssid=49454545" in text and "country=DE" in text
    assert "key_mgmt=NONE" in appliance.wpa_config({"wifi_name": "open"})
    assert appliance.wpa_config({}) is None


def test_identity(tmp_path, monkeypatch):
    root, boot, state = tmp_path / "root", tmp_path / "boot", tmp_path / "state"
    boot.mkdir()
    calls = []

    def run(*args, input=None):
        calls.append(args)
        if args[0] == "ssh-keygen":
            return appliance._run(*args) if shutil.which("ssh-keygen") else fake_key(args[-1])
        return subprocess.CompletedProcess(args, 0, "", "")

    def fake_key(path):
        for name in (path, path + ".pub"):
            Path(name).write_text("key " + name)

    monkeypatch.setattr(appliance.board, "serial", lambda: "4F2A9C1B")
    appliance.apply_identity(root, boot, state, run=run)
    assert (root / "etc/hostname").read_text() == "piopsin-4f2a9c1b\n"
    assert not any("ssh" in str(c) for c in calls), "no way in unless somebody asked for one"
    (boot / "piopsin.txt").write_text("name=cage-3\naccess_key=k\nssh_key=ssh-ed25519 AAAA me\naddress=10.1.2.3/24\n"
                                      "wifi_name=lab\nwifi_password=12345678\n")
    assert appliance.apply_identity(root, boot, state, run=run) == []
    from piopsin.server import system

    s = system.SettingsFile(state).load()
    assert (s["name"], s["access_key"]) == ("cage-3", "k")
    keys = root / "home/piopsin/.ssh/authorized_keys"
    assert keys.read_text().startswith("ssh-ed25519") and keys.stat().st_mode & 0o777 == 0o600
    assert "PasswordAuthentication no" in (root / "etc/ssh/sshd_config.d/piopsin.conf").read_text()
    assert "Address=10.1.2.3/24" in (root / "etc/systemd/network/10-piopsin-cable.network.d/address.conf").read_text()
    wifi = root / "etc/wpa_supplicant/wpa_supplicant-wlan0.conf"
    assert wifi.stat().st_mode & 0o777 == 0o600
    host_key = (root / "etc/ssh/ssh_host_ed25519_key").read_bytes()
    shutil.rmtree(root)                         # the next boot starts from the read-only system again
    appliance.apply_identity(root, boot, state, run=run)
    assert (root / "etc/ssh/ssh_host_ed25519_key").read_bytes() == host_key, "the same identity on every boot"


# ---------------------------------------------------------------- versions

def wheel(folder: Path, version: str, content="x", name=None) -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / (name or f"piopsin-{version}-py3-none-any.whl")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("piopsin/cli.py", f"# {version} {content}")
    return path


def test_update_is_tried_then_kept(tmp_path):
    v = Versions(tmp_path / "state")
    assert v.choose() is None
    assert v.install(wheel(tmp_path / "in", "0.2")) == "0.2"
    assert v.choose().name.startswith("piopsin-0.2")
    v.confirm()
    for _ in range(5):
        assert v.choose().name.startswith("piopsin-0.2")


def test_update_that_does_not_run_is_undone(tmp_path):
    v = Versions(tmp_path / "state")
    v.install(wheel(tmp_path / "in", "0.2"))
    v.choose()
    v.confirm()
    v.install(wheel(tmp_path / "in", "0.3"))
    assert [v.choose().name[8:11] for _ in range(4)] == ["0.3", "0.3", "0.3", "0.2"]
    v.install(wheel(tmp_path / "in", "0.4"))
    (v.folder / "piopsin-0.4-py3-none-any.whl").write_bytes(b"damaged later")
    assert v.choose().name[8:11] == "0.2"
    (v.folder / "piopsin-0.2-py3-none-any.whl").unlink()
    assert v.choose() is None, "in the end there is always the built-in version"


def test_a_failed_first_update_returns_to_the_built_in_version(tmp_path):
    v = Versions(tmp_path / "state")
    v.install(wheel(tmp_path / "in", "0.2"))
    assert [v.choose() is None for _ in range(5)] == [False, False, False, True, True]


@pytest.mark.parametrize("bad", ["name", "content", "truncated"])
def test_bad_update_files_are_refused(tmp_path, bad):
    path = wheel(tmp_path / "in", "0.2", name="something.whl" if bad == "name" else None)
    if bad == "content":
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("other.py", "")
    elif bad == "truncated":
        path.write_bytes(path.read_bytes()[:40])
    with pytest.raises(ValueError):
        Versions(tmp_path / "state").install(path)


def test_power_cut_at_every_write_of_an_update(tmp_path, monkeypatch):
    """At any moment the camera runs a complete version: the old one, or the new one."""
    from piopsin import durable

    new = wheel(tmp_path / "in", "0.3", "y" * 5000)
    real = durable.atomic_write
    for cut in range(3):
        for torn in (False, True):
            v = Versions(tmp_path / f"state-{cut}-{torn}")
            v.install(wheel(tmp_path / "in", "0.2"))
            v.choose()
            v.confirm()
            count = {"n": 0}

            def write(path, data, count=count, cut=cut, torn=torn):
                if count["n"] == cut:
                    if torn:
                        path.write_bytes(data[:len(data) // 2])     # storage that lies about its writes
                    raise PowerCut
                count["n"] += 1
                real(path, data)

            with monkeypatch.context() as m:
                m.setattr(durable, "atomic_write", write)
                m.setattr(appliance, "atomic_write", write)
                try:
                    v.install(new)
                except PowerCut:
                    pass
            chosen = Versions(v._state).choose()
            assert chosen is not None and Versions.check(chosen) in ("0.2", "0.3")


def test_updates_from_the_boot_partition(tmp_path):
    v = Versions(tmp_path / "state")
    good = wheel(tmp_path / "boot", "0.2")
    (tmp_path / "boot" / "piopsin-0.3-py3-none-any.whl").write_bytes(b"junk")
    problems = appliance.pick_up_updates(tmp_path / "boot", v)
    assert len(problems) == 1 and "0.3" in problems[0]
    assert v.choose().name == good.name
    v.confirm()
    appliance.pick_up_updates(tmp_path / "boot", v)
    assert TwoCopyStore(v._state, "version").load()["good"], "the same file again is not a new trial"


def test_failed_update_on_the_boot_partition_is_not_retried_forever(tmp_path):
    v = Versions(tmp_path / "state")
    wheel(tmp_path / "boot", "0.2")
    for _ in range(4):
        appliance.pick_up_updates(tmp_path / "boot", v)
        v.choose()
    assert v.choose() is None
    appliance.pick_up_updates(tmp_path / "boot", v)
    assert v.choose() is None


def test_launch_runs_the_wheel(tmp_path):
    """The real thing: a wheel built from this source, started the way the camera starts it."""
    built = subprocess.run([sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", tmp_path / "dist",
                            Path(__file__).parents[1]], capture_output=True, text=True)
    if built.returncode:
        pytest.skip(f"cannot build a wheel here: {built.stderr[-200:]}")
    [path] = (tmp_path / "dist").glob("*.whl")
    v = Versions(tmp_path / "state")
    v.install(path)
    env = {**os.environ, "PYTHONPATH": str(v.choose())}
    code = "import piopsin, piopsin.sensors as s, piopsin.cli; print(piopsin.__file__, s.find('ov9281').title)"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=tmp_path)
    assert str(path.name) in out.stdout and "OmniVision" in out.stdout, out.stderr
    assert hashlib.sha256(path.read_bytes()).hexdigest() == TwoCopyStore(v._state, "version").load()["current"]["sha256"]
