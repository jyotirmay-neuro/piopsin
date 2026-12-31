# Supported cameras

What matters is the sensor chip, not who made the module. Drivers are those of
the Raspberry Pi kernel; no maker's own driver is needed.

## Sensors with a trigger input

A TTL pulse takes each frame, and the global shutter exposes the whole image at
once. These come closest to an industrial camera.

| Sensor | Modules | Full image | Colour | Trigger |
| --- | --- | --- | --- | --- |
| Sony IMX296 | Raspberry Pi Global Shutter Camera and compatible | 1456 × 1088 | colour or mono | Pulse length sets the exposure. Changes without restart. |
| OmniVision OV9281, OV9282 | many low-cost modules (Arducam, InnoMaker, Waveshare, …) | 1280 × 800 | mono | One frame per rising edge, exposure as set. Changing needs a restart. |
| OmniVision OV7251 | small low-cost modules | 640 × 480 | mono | One frame per pulse, exposure as set. Changes without restart. |

Whether the module brings the sensor's trigger pin out, and at which voltage,
is up to its maker. Check that before buying, and see [wiring](WIRING.md).

## Sensors without a trigger input

They run at their own fixed rate. TTL lines can start and stop a recording on
the exact frame and mark events, but not take single frames. Their rolling
shutter exposes the rows one after the other, which distorts fast movement.

| Sensor | Modules | Full image |
| --- | --- | --- |
| OmniVision OV5647 | Camera Module 1 and the many modules like it | 1296 × 972 |
| Sony IMX219 | Camera Module 2, NoIR | 1640 × 1232 |
| Sony IMX708 | Camera Module 3 | 2304 × 1296 |
| Sony IMX477 | High Quality Camera | 2028 × 1520 |
| Sony IMX290, IMX327, IMX462 | low-light modules | 1920 × 1080 |

"Full image" is the whole field of view at a resolution useful for video. These
sensors have more pixels for still pictures, which PiOpsin does not offer.

For infrared light choose a version without infrared filter ("NoIR"), or a mono
sensor. Camera Module 3's autofocus is switched off, because a moving lens
changes the scale of the image.

Any other sensor that Raspberry Pi OS supports runs with a general profile,
without trigger. A profile is one small file in `src/piopsin/sensors`.

## How a camera is called in camrec

`PiOpsin IMX296-M/Pi3B+ · 4F2A9C1B` is an IMX296 in mono (`C` for colour) on a
Pi 3B+, followed by its serial number. The number comes from the board, so it
stays the same with a new SD card, and changes when you move the module to
another board.
