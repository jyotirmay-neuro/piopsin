# Development

The project needs Python 3.10 or newer; [uv](https://docs.astral.sh/uv/) is
convenient.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]" hatchling
.venv/bin/ruff check src tests
.venv/bin/python -m pytest -n 4
```

No Raspberry Pi is needed. `sim.py` is a camera whose every pixel is known in
advance, `faults.py` a network that breaks on command, and
`tests/fake_picamera2` stands in for the camera software. The partition tests
use a loop disk and run only as root on Linux.

| Part | Where |
| --- | --- |
| Records and connections | `protocol.py`, `client.py`, `decode.py`, `lossless.py` |
| Buffer, stream, service | `server/buffer.py`, `server/stream.py`, `server/service.py` |
| Camera module | `server/camera.py`, `server/imaging.py`, `sensors/` |
| TTL lines | `server/lines.py` |
| Settings, health, start-up configuration | `server/system.py`, `durable.py` |
| Partitions, identity, updates at boot | `appliance.py`, `appliance/` |

## Build the SD card image

On Linux with Docker, best on a 64-bit ARM computer:

```bash
./appliance/image/build.sh
```

The result is in `appliance/image/deploy`. The "SD card image" workflow on GitHub
does the same.

## Make an update file

```bash
uv build --wheel
```
