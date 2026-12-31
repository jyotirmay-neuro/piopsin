# TTL lines and wiring

## Before you connect anything

**The pins of a Raspberry Pi take 3.3 V at most.** The usual 5 V TTL signal
destroys the board. Use a level shifter or, better, an optocoupler, which also
keeps electrical noise and ground loops away. Outputs give 3.3 V and only a few
milliamperes: they drive a signal input, not a lamp or a valve.

Always connect the grounds, unless an optocoupler separates the two sides. Wire
with the power off.

**The trigger pad of the camera module is a different matter.** On the Raspberry
Pi Global Shutter Camera (`XTR`) it takes only **1.8 V**. Raspberry Pi's
[instructions](https://www.raspberrypi.com/documentation/accessories/global-shutter-camera.html)
use a 1.5 kΩ resistor in the line and 1.8 kΩ to ground to bring 3.3 V down. The
wire has to be soldered, and on boards with a transistor `Q2` the resistor `R11`
must be removed. On other modules look for a pin called `FSIN`, `TRIG` or
`STROBE` and for its voltage in the maker's documents.

## What a line can do

```bash
piopsin lines --camera CAMERA set 17 start-stop-level
piopsin lines --camera CAMERA set 27 event --pull down
piopsin lines --camera CAMERA                 # show them
piopsin lines --camera CAMERA remove 27
```

Usable pins are GPIO 4 to 13 and 16 to 27. The camera remembers the setting.

| Input | Meaning |
| --- | --- |
| `trigger` | Counts the pulses that take the frames. The pulse goes to the sensor *and* to this pin, so that a missed frame is noticed. |
| `start-stop-level` | Records while the signal is active |
| `start-stop-edge` | One pulse starts the recording, the next one ends it |
| `event` | Its state is stored with every frame |

| Output | Meaning |
| --- | --- |
| `exposure` | The camera's own trigger pulses, on GPIO 18 only |
| `recording` | Active while a recording runs |
| `warning` | The buffer is more than 70 % full, or frames were dropped |
| `user` | Switched by a program |

`--active low` reverses a line, `--pull up` or `down` gives an open input a
defined state, and `--debounce-us` ignores short disturbances.

## Start and stop a recording

Set a line to `start-stop-level` or `start-stop-edge`. In camrec's **Setup** tab
tick **Record arms the camera**. **Record** then waits for the signal. The first
frame is the first one after the signal, because the camera holds back recent
frames while it waits. With `pre_trigger_s` in a camrec profile the recording
also contains up to ten seconds from before it.

## Take every frame by a signal

This needs a [sensor with a trigger input](CAMERAS.md).

```text
                               ┌── divider to 1.8 V (if needed) ── trigger pad of the module
 pulse source ── 3.3 V ────────┤
                               └── GPIO 17, set to "trigger" (counts the pulses)
 ground ───────────────────────── ground of module and board
```

- IMX296: the signal is active **low**. The frame is exposed while it is low, plus
  14.26 µs. Set the line with `--active low`, and the exposure of every frame
  is measured and recorded.
- OV9281: run `sudo piopsin setup --sensor ov9281 --trigger external` and
  restart. Each rising edge takes one frame with the exposure you set.
- OV7251: each pulse takes one frame with the exposure you set.

camrec allows its *Trigger In* and *Exposure Out* roles only for camera models
that passed a bench test, whatever their make. For a PiOpsin camera that test is
described in the [hardware checks](HARDWARE_VALIDATION.md#trigger).

## The camera as pulse source

The Pi can make the trigger pulses itself. They come from a hardware timer and
are as steady as its crystal, and other equipment can listen to the same signal.

```bash
sudo piopsin setup --trigger internal
sudo reboot
piopsin lines --camera CAMERA set 18 exposure
```

Wire GPIO 18 to the trigger pad as above. This takes the analogue audio output
out of use.

All other outputs are switched by software. The real-time kernel keeps their
delay short, but it varies. When microseconds count, use the hardware pulses or
camrec's SyncLink board as the source for everything.
