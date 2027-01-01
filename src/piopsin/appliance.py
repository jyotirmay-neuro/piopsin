"""What runs at boot on a camera that has the ready-made system: partitions, identity, and choosing the version to run.

Every step looks at what is there and does only what is missing, so it may be interrupted by a power cut at any point
and simply continues at the next boot.

The card has four partitions: boot and system (from the image, read-only), settings (PIOPSIN-CFG, read-only except
while saving) and buffer (PIOPSIN-BUF, the rest of the card, disposable)."""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from piopsin.durable import TwoCopyStore, atomic_write
from piopsin.server import board, system

log = logging.getLogger("piopsin.appliance")

CFG_LABEL, BUF_LABEL = "PIOPSIN-CFG", "PIOPSIN-BUF"
CFG_MIB = 256               # enough for ext4 to keep a second copy of its superblock
ALIGN = 8192                # sectors: 4 MiB, the erase block size of common cards
MIN_BUFFER_MIB = 256
MAY_PARTITION = Path("/usr/lib/piopsin/partition-card")      # exists only in the ready-made image
BOOT = Path("/boot/firmware")

Run = Callable[..., subprocess.CompletedProcess]


def _run(*args: str, input: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=input, capture_output=True, text=True)


# ---------------------------------------------------------------------------- partitions

def partition_name(disk: str, number: int) -> str:
    """/dev/mmcblk0 -> /dev/mmcblk0p3, /dev/sda -> /dev/sda3"""
    return f"{disk}p{number}" if disk[-1].isdigit() else f"{disk}{number}"


def system_disk(run: Run = _run) -> str | None:
    """The disk the system was started from, also when the root is an overlay."""
    for mount in ("/media/root-ro", "/"):
        source = run("findmnt", "-no", "SOURCE", mount).stdout.strip()
        if source.startswith("/dev/"):
            parent = run("lsblk", "-no", "PKNAME", source).stdout.split()
            return f"/dev/{parent[0]}" if parent else None
    return None


def add_partitions(disk: str, run: Run = _run) -> bool:
    """Append the settings and buffer partitions where they are missing. True when both exist afterwards."""
    def table() -> dict[str, int]:
        """Partition -> the sector after its end."""
        out = run("sfdisk", "--dump", disk).stdout
        found = re.findall(r"^(/dev/\S+)\s*:\s*start=\s*(\d+),\s*size=\s*(\d+)", out, re.M)
        return {name: int(start) + int(size) for name, start, size in found}

    for number, size in ((3, f"size={CFG_MIB}MiB, "), (4, "")):
        ends = table()
        if partition_name(disk, number) in ends:
            continue
        if number - 1 != len(ends):
            log.error("%s does not have the expected partitions; leaving it alone", disk)
            return False
        # Without a start, sfdisk would use the first gap: the few megabytes before the boot partition.
        start = -(-max(ends.values()) // ALIGN) * ALIGN
        # The disk is in use, so the kernel cannot re-read the whole table; partx adds just the new entry.
        done = run("sfdisk", "--append", "--force", "--no-reread", "--no-tell-kernel", disk,
                   input=f"start={start}, {size}type=83\n")
        if done.returncode:
            log.error("partition %d could not be added: %s", number, done.stderr.strip())
            return False
        run("partx", "--add", "--nr", str(number), disk)
        run("udevadm", "settle", "--timeout=10")
        log.info("added partition %s", partition_name(disk, number))
    return True


def _label(device: str, run: Run) -> str:
    return run("blkid", "-p", "-s", "LABEL", "-o", "value", device).stdout.strip()


def _format(device: str, label: str, run: Run) -> bool:
    options = ["-T", "largefile4"] if label == BUF_LABEL else []
    # Not erasing the partition first: on a large, slow card that would take longer than a start may last.
    done = run("mkfs.ext4", "-q", "-F", "-E", "nodiscard", "-b", "4096", "-m", "0", "-L", label, *options, device)
    if done.returncode:
        log.error("%s could not be formatted: %s", device, done.stderr.strip())
    return done.returncode == 0


def make_usable(device: str, label: str, run: Run = _run) -> bool:
    """Check and repair a file system; format it when it has none or is beyond repair.

    The buffer holds nothing that matters more than being able to record. The settings have a second copy of
    everything, so a repair almost always saves them; if not, defaults are better than a camera that does not start."""
    if _label(device, run) != label:
        # New, or its first block is damaged. In that case the copy at block 32768 brings everything back.
        run("e2fsck", "-y", "-b", "32768", "-B", "4096", device)
        if _label(device, run) != label:
            return _format(device, label, run)
        # That pass may mark the file system clean and still leave it unmountable (a broken orphan file).
        run("e2fsck", "-f", "-y", device)
        log.warning("%s was damaged and has been repaired from its backup", label)
    code = run("e2fsck", "-p", device).returncode
    if code & ~0b11 == 0:               # fine, or repaired automatically
        return True
    code = run("e2fsck", "-f", "-y", device).returncode
    if code & ~0b11 == 0:
        log.warning("%s was damaged and has been repaired", label)
        return True
    log.error("%s is beyond repair and is formatted anew", label)
    return _format(device, label, run)


def find_by_label(label: str, run: Run = _run) -> str | None:
    return run("blkid", "-t", f"LABEL={label}", "-o", "device").stdout.split("\n")[0].strip() or None


def prepare_storage(state: Path = system.STATE_DIR, buffer: Path = system.SPILL_DIR, disk: str | None = None,
                    may_partition: bool | None = None, run: Run = _run) -> dict[str, bool]:
    """Bring up both data partitions and mount them. A camera without them still works, only with less comfort."""
    devices: dict[str, str | None] = {CFG_LABEL: None, BUF_LABEL: None}
    if MAY_PARTITION.exists() if may_partition is None else may_partition:
        disk = disk or system_disk(run)
        if disk and add_partitions(disk, run):
            devices = {CFG_LABEL: partition_name(disk, 3), BUF_LABEL: partition_name(disk, 4)}
    else:
        run("udevadm", "settle", "--timeout=10")        # a USB drive takes a moment to appear
    mounted = {}
    for label, folder, options in ((CFG_LABEL, state, "ro,noatime"), (BUF_LABEL, buffer, "noatime,commit=5")):
        # Without our own partitions, one the user labelled counts too (a USB drive as buffer, for instance).
        device = devices[label] or find_by_label(label, run)
        folder.mkdir(parents=True, exist_ok=True)
        if os.path.ismount(folder):
            mounted[label] = True
            continue
        mounted[label] = bool(device) and make_usable(device, label, run) \
            and run("mount", "-o", options, device, str(folder)).returncode == 0
        if device and not mounted[label]:
            log.error("%s could not be mounted", label)
    return mounted


# ---------------------------------------------------------------------------- piopsin.txt and identity

KNOWN = ("name", "access_key", "ssh_key", "password", "wifi_name", "wifi_password", "wifi_country", "address")


def parse_boot_file(text: str) -> tuple[dict[str, str], list[str]]:
    """`piopsin.txt` from the boot partition, which any computer can edit: (values, problems)."""
    values, problems = {}, []
    for number, line in enumerate(text.replace("\ufeff", "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, eq, value = line.partition("=")
        key = key.strip().lower()
        if not eq or key not in KNOWN:
            problems.append(f"line {number} of piopsin.txt is not understood: {line[:40]!r}")
            continue
        if value.strip():
            values[key] = value.strip()
    if len(values.get("wifi_password", "x" * 8)) < 8:
        problems.append("wifi_password in piopsin.txt needs at least 8 characters")
        del values["wifi_password"]
    if not re.fullmatch(r"[A-Za-z]{2}", values.get("wifi_country", "XX")):
        problems.append("wifi_country in piopsin.txt must be two letters, for example DE")
        del values["wifi_country"]
    address = values.get("address", "10.0.0.1/8")
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}/\d{1,2}", address):
        problems.append("address in piopsin.txt must look like 192.168.1.42/24")
        del values["address"]
    return values, problems


def wpa_config(values: dict[str, str]) -> str | None:
    if "wifi_name" not in values:
        return None
    name = values["wifi_name"].encode().hex()
    if "wifi_password" in values:
        # what wpa_passphrase does; keeps quoting out of it
        key = hashlib.pbkdf2_hmac("sha1", values["wifi_password"].encode(), values["wifi_name"].encode(), 4096, 32).hex()
        security = f"psk={key}"
    else:
        security = "key_mgmt=NONE"
    return (f"ctrl_interface=DIR=/run/wpa_supplicant\ncountry={values.get('wifi_country', 'GB').upper()}\n"
            f"network={{\n\tssid={name}\n\t{security}\n}}\n")


def fixed_address(values: dict[str, str]) -> str | None:
    """A drop-in for systemd-networkd's cable configuration."""
    return f"[Network]\nAddress={values['address']}\n" if "address" in values else None


def _write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=mode)
    path.chmod(mode)
    path.write_text(text)


def apply_identity(root: Path = Path("/"), boot: Path = BOOT, state: Path = system.STATE_DIR,
                   user: str = "piopsin", run: Run = _run) -> list[str]:
    """Set up what the read-only system forgets at every boot: host name, SSH keys, Wi-Fi, access. Returns problems."""
    values, problems = {}, []
    source = boot / "piopsin.txt"
    if source.exists():
        values, problems = parse_boot_file(source.read_text(encoding="utf-8", errors="replace"))
    # settings
    settings = system.SettingsFile(state)
    now = settings.load()
    changes = {k: values[k] for k in ("name", "access_key") if k in values and values[k] != now[k]}
    if changes:
        settings.update(**changes)
    # host name: the same on every boot, different for every camera
    hostname = f"piopsin-{board.serial().lower()}"
    _write(root / "etc/hostname", hostname + "\n")
    run("hostname", hostname)
    # SSH: off unless someone provided a way in
    if "ssh_key" in values or "password" in values:
        _host_keys(root / "etc/ssh", state, run)
        if "ssh_key" in values:
            keys = root / f"home/{user}/.ssh/authorized_keys"
            _write(keys, values["ssh_key"] + "\n", 0o600)
            keys.parent.chmod(0o700)
            run("chown", "-R", f"{user}:{user}", str(keys.parent))
        if "password" in values:
            run("chpasswd", input=f"{user}:{values['password']}\n")
        _write(root / "etc/ssh/sshd_config.d/piopsin.conf",
               f"PermitRootLogin no\nPasswordAuthentication {'yes' if 'password' in values else 'no'}\n")
        run("systemctl", "start", "--no-block", "ssh.service")
    wifi = wpa_config(values)
    if wifi is not None:
        _write(root / "etc/wpa_supplicant/wpa_supplicant-wlan0.conf", wifi, 0o600)
        run("rfkill", "unblock", "wifi")
        run("systemctl", "start", "--no-block", "wpa_supplicant@wlan0.service")
    address = fixed_address(values)
    if address is not None:
        _write(root / "etc/systemd/network/10-piopsin-cable.network.d/address.conf", address)
    return problems


def _host_keys(ssh: Path, state: Path, run: Run) -> None:
    """The SSH identity is kept with the settings, or every boot would look like an attack to the other side."""
    kept = state / "ssh"
    names = ("ssh_host_ed25519_key", "ssh_host_ed25519_key.pub")
    if not all((kept / n).exists() for n in names):
        with system.writable(state):
            kept.mkdir(parents=True, exist_ok=True)
            for n in names:
                (kept / n).unlink(missing_ok=True)
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "piopsin", "-f", str(kept / names[0]))
    ssh.mkdir(parents=True, exist_ok=True)
    for n in names:
        if (kept / n).exists():
            shutil.copyfile(kept / n, ssh / n)
            (ssh / n).chmod(0o600 if n.endswith("key") else 0o644)


# ---------------------------------------------------------------------------- versions

TRIES = 3
HEALTHY_S = 60.0


class Versions:
    """Updates are single files next to the built-in version. A new one has `TRIES` starts to prove itself by running
    for `HEALTHY_S`; otherwise the camera goes back to the one before."""

    def __init__(self, state: Path = system.STATE_DIR):
        self.folder = state / "versions"
        self._state = state
        self._store = TwoCopyStore(state, "version", lambda: system.writable(state))

    def _load(self) -> dict[str, Any]:
        return {"current": None, "previous": None, "tries": 0, "good": True, "rejected": [],
                **(self._store.load() or {})}

    @staticmethod
    def check(path: Path) -> str:
        """The version in a wheel file. ValueError when it is not one of ours or damaged."""
        m = re.fullmatch(r"piopsin-([0-9A-Za-z.+]+)-py3-none-any\.whl", path.name)
        if not m:
            raise ValueError(f"{path.name} is not a piopsin update (piopsin-VERSION-py3-none-any.whl)")
        try:
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
                names = set(z.namelist())
        except (OSError, zipfile.BadZipFile) as exc:
            raise ValueError(f"{path.name} is damaged: {exc}") from None
        if bad or "piopsin/cli.py" not in names:
            raise ValueError(f"{path.name} is damaged or incomplete")
        return m.group(1)

    def install(self, path: Path, again: bool = True) -> str | None:
        """Make this file the version to run. Without `again`, one that has already failed is skipped (None)."""
        version = self.check(path)
        data = path.read_bytes()
        entry = {"file": path.name, "sha256": hashlib.sha256(data).hexdigest()}
        d = self._load()
        if d["current"] == entry and d["good"]:
            return version
        if not again and (entry["sha256"] in d["rejected"] or d["current"] == entry):
            return None
        with system.writable(self._state):
            atomic_write(self.folder / path.name, data)
        previous = d["current"] if d["good"] else d["previous"]
        # Only this save makes the update count: a power cut before it leaves everything as it was.
        self._store.save({"current": entry, "previous": previous, "tries": 0, "good": False,
                          "rejected": [r for r in d["rejected"] if r != entry["sha256"]]})
        keep = {e["file"] for e in (entry, previous) if e}
        with system.writable(self._state):
            for old in self.folder.glob("*.whl"):
                if old.name not in keep:
                    old.unlink()
        return version

    def _intact(self, entry: dict[str, str] | None) -> Path | None:
        if not entry:
            return None
        path = self.folder / entry["file"]
        try:
            return path if hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"] else None
        except OSError:
            return None

    def choose(self) -> Path | None:
        """The update to run now, or None for the built-in version. Counts the attempt if it is still on trial."""
        d = self._load()
        if d["current"] is None:
            return None
        path = self._intact(d["current"])
        if path is not None and d["good"]:
            return path
        if path is not None and d["tries"] < TRIES:
            self._store.save({**d, "tries": d["tries"] + 1})
            return path
        log.error("version %s did not work; going back", d["current"]["file"])
        self._store.save({"current": d["previous"], "previous": None, "tries": 0, "good": True,
                          "rejected": [*d["rejected"], d["current"]["sha256"]][-10:]})
        return self._intact(d["previous"])

    def confirm(self) -> None:
        d = self._load()
        if not d["good"]:
            self._store.save({**d, "good": True, "tries": 0})
            log.info("version %s works and is kept", d["current"]["file"])


def pick_up_updates(boot: Path = BOOT, versions: Versions | None = None) -> list[str]:
    """Install an update that was copied to the boot partition. Returns problems."""
    problems = []
    versions = versions or Versions()
    for path in sorted(boot.glob("piopsin-*.whl")):
        try:
            version = versions.install(path, again=False)
            if version is not None:
                log.info("version %s from the boot partition is installed", version)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            problems.append(f"update not installed: {exc}")
    return problems


def launch(argv: list[str], versions: Versions | None = None) -> None:
    """Replace this process with the camera service of the chosen version."""
    env = dict(os.environ)
    try:
        chosen = (versions or Versions()).choose()
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with the updates, the built-in version must run
        log.error("updates are ignored: %s", exc)
        chosen = None
    if chosen is not None:
        env["PYTHONPATH"] = str(chosen)
        env["PIOPSIN_ON_TRIAL"] = "1"
    os.execve(sys.executable, [sys.executable, "-m", "piopsin.cli", "serve", *argv], env)


# ---------------------------------------------------------------------------- entry point for the system's units

def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="piopsin-appliance")
    p.add_argument("step", choices=("storage", "identity", "launch"))
    p.add_argument("rest", nargs="*")
    args = p.parse_args(argv)
    if args.step == "storage":
        for label, ok in prepare_storage().items():
            log.info("%s: %s", label, "ready" if ok else "not available")
    elif args.step == "identity":
        problems = apply_identity() + pick_up_updates()
        for text in problems:
            log.error("%s", text)
        _write(Path("/run/piopsin/problems"), "\n".join(problems))
    else:
        launch(args.rest)
    return 0


def boot_problems(path: Path = Path("/run/piopsin/problems")) -> list[str]:
    try:
        return [line for line in path.read_text().splitlines() if line]
    except OSError:
        return []


class Trial:
    """Called every second by the running service: after `HEALTHY_S` without trouble an update is accepted."""

    def __init__(self, versions: Versions | None = None):
        self._versions = versions or Versions()
        self._since = time.monotonic()
        self._open = os.environ.get("PIOPSIN_ON_TRIAL") == "1"

    def tick(self) -> None:
        if self._open and time.monotonic() - self._since > HEALTHY_S:
            self._open = False
            try:
                self._versions.confirm()
            except Exception as exc:  # noqa: BLE001 - it is tried again after the next start
                log.warning("the update could not be confirmed: %s", exc)


if __name__ == "__main__":
    sys.exit(main())
