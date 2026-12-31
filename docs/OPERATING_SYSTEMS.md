# Operating systems

Open-source systems only. The first row is what PiOpsin is made for and what the
ready-made image contains.

| System | Real-time | Camera support | PiOpsin |
| --- | --- | --- | --- |
| **Raspberry Pi OS Lite 64-bit, trixie, real-time kernel** | yes | by Raspberry Pi | **recommended** |
| Raspberry Pi OS Lite 64-bit, trixie, standard kernel | no | by Raspberry Pi | supported |
| Raspberry Pi OS Lite 64-bit, bookworm | yes, same kernel package | by Raspberry Pi | installer; no TTL lines (its libgpiod is too old) |
| DietPi 64-bit | with the same kernel | needs switching on | experimental |
| Debian arm64 | yes | needs Raspberry Pi's libcamera | experimental |
| Buildroot, Yocto | yes | needs integration | possible, not provided |
| Ubuntu Server | not targeted | picamera2 from a separate archive | last choice |
| Zephyr, FreeRTOS, RTEMS | true real-time systems | none found for these cameras | not possible |
| any 32-bit system | no | varies | not supported |

"Supported" describes what the software is written and tested for in simulation.
See the [hardware checks](HARDWARE_VALIDATION.md) for what has been tried.

## Why not a true real-time system

Sensor drivers and image processing for these cameras exist only for Linux. A
Linux with the real-time patches (`PREEMPT_RT`), which are part of the
standard kernel since version 6.12, is the closest there is. Raspberry Pi
provides it as the package `linux-image-rpi-v8-rt`, for Pi 3, 4 and 5 alike.

It improves how promptly software reacts: the outputs switched by software, and
the handling of start and stop signals. It does not change when a frame is
exposed. That is decided by the sensor, by the trigger pulse, or by the hardware
timer, with any kernel.

A real-time kernel may reduce the network speed a little, which matters most on a
Pi 3B+. Compare them on your camera:

```bash
piopsin bench CAMERA                              # with the present kernel
sudo piopsin setup --kernel standard && sudo reboot    # on the camera
piopsin bench CAMERA                              # and again
```

If the standard kernel is clearly faster and you do not use software-switched
outputs, keep it.

## What is not open source

Every system on a Raspberry Pi starts with the maker's closed firmware for the
graphics processor. On a Pi 3 and 4 it also runs the image processor and the
video encoder. No choice of operating system changes that.
