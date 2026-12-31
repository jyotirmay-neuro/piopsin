# PiOpsin

**PiOpsin turns a Raspberry Pi and a camera module into a machine-vision
camera on the network.** Switch it on and it is a camera; cut the power and it
is off. It is made for [camrec](https://github.com/jyotirmay-neuro/camrec),
where it appears next to Basler and Teledyne FLIR cameras with the same
controls: exposure, gain, frame rate, crop, TTL lines, and a full account of
every frame.

The name joins the Pi with *opsin*, the light-sensing protein of the eye.

**Current status: not yet tried on a real Raspberry Pi.** Everything is tested
with simulated cameras and a simulated bad network, and the system of the
ready-made image runs in an emulated Raspberry Pi 3. Real sensors, real speeds
and real TTL signals are untested. Work through the
[hardware checks](docs/HARDWARE_VALIDATION.md) with your own camera before you
rely on it for an experiment.

## What it does

- **Loses no frame when the network fails.** Every frame stays on the camera
  until the recording computer has confirmed it, first in memory, then on the
  SD card. After an interruption the recording continues where it was. If the
  buffer ever fills up, each dropped frame is counted.
- **Streams raw, lossless, MJPEG or H.264.** Lossless keeps every pixel exactly
  at about half the network load.
- **Keeps brightness honest.** Exposure and gain are fixed and read back from
  the camera. Gamma, sharpening, noise reduction and other automatic changes
  are off.
- **Works with cheap modules.** Global-shutter sensors with a trigger input
  start at the price of a webcam. See [supported cameras](docs/CAMERAS.md).
- **Has TTL lines.** Trigger every frame, start and stop recordings on the
  exact frame, record events with each frame, and signal other equipment. See
  [wiring](docs/WIRING.md).
- **Behaves like a camera.** It starts by itself, needs no screen or keyboard,
  and its system is read-only so that cutting the power does no harm.

## What you need

- A Raspberry Pi 3B+ or newer with 64-bit support (a Pi 4 or 5 has a much faster
  network), its proper power supply, and a high-endurance SD card.
- A [camera module](docs/CAMERAS.md).
- A network cable. Wi-Fi works but is slower and less steady.

A Pi 3B+ carries about 25 MB/s, which is, with room to catch up after an
interruption:

| Image (8-bit) | Raw | Lossless, estimated |
| --- | --- | --- |
| 1456 × 1088 | 13 frames/s | 25 frames/s |
| 1280 × 800 | 20 frames/s | 40 frames/s |
| 728 × 544 | 50 frames/s | 100 frames/s |
| 640 × 480 | 65 frames/s | 130 frames/s |

These are calculated. `piopsin bench` measures your own camera and network.

## Get started

1. [Install](docs/INSTALL.md) it: write the ready-made image to an SD card, or
   run the installer on an existing Raspberry Pi OS.
2. Connect the camera to the network, or directly to your computer, and switch
   it on. The board's green light beats while it starts and then stays on.
3. In camrec, open **Check & fix** and click **Install PiOpsin support**, then
   choose **PiOpsin** on the Record tab and click **Find cameras**.

The light: steady means ready, slow blinking means recording, fast blinking
means that something is wrong.

## Commands

The same `piopsin` command works on the camera and on other computers
(`pip install "piopsin[client] @ git+https://github.com/jyotirmay-neuro/piopsin"`).
A camera is named by its address, serial number or name.

| Command | What it does |
| --- | --- |
| `piopsin find` | List the cameras on the network |
| `piopsin status CAMERA` | Show what a camera is doing, and any problem |
| `piopsin fetch CAMERA` | Get frames that were never received, after a crash |
| `piopsin bench CAMERA` | Measure the network to a camera |
| `piopsin lines --camera CAMERA` | Show or set what the TTL lines do |
| `piopsin name --camera CAMERA NAME` | Give a camera a name |
| `sudo piopsin doctor` | On the camera: check everything and say how to fix it |
| `sudo piopsin setup` | On the camera: sensor driver, trigger mode, kernel |

`piopsin serve --sim` runs a simulated camera on any computer, to try camrec
without hardware.

## Use it from Python

```python
from piopsin.client import Camera, StreamEnded

with Camera("192.168.1.42") as camera:
    camera.open()
    print(camera.apply(fps=30, exposure_us=5000).values)
    camera.start()
    for _ in range(100):
        frame = camera.read()
        print(frame.meta.frame_id, frame.meta.timestamp_ns, frame.pixels.mean())
        frame.release()         # confirms it: the camera may forget it now
```

## More

- [Installation and updates](docs/INSTALL.md)
- [Supported cameras](docs/CAMERAS.md)
- [TTL lines and wiring](docs/WIRING.md)
- [Operating systems](docs/OPERATING_SYSTEMS.md)
- [Hardware checks](docs/HARDWARE_VALIDATION.md)
- [How it works](docs/TECHNICAL_DETAILS.md)
- [Development](docs/DEVELOPMENT.md)

PiOpsin is an independent project for Raspberry Pi computers and is not
affiliated with Raspberry Pi Ltd. Its source is under the
[BSD 3-Clause licence](LICENSE).
