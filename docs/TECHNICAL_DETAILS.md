# How it works

## A frame's way

1. The sensor sends a frame. The kernel stamps it and counts it, whether or not
   the program gets it.
2. It is encoded (by the video hardware, or by the processor's cores in
   parallel), packed with its metadata into a *record*, and given a checksum.
3. The record goes into the buffer: memory first. When half of it is full, the
   oldest records move to storage, until memory is down to 30 %.
4. The same bytes are sent. The receiver checks the checksum and hands the frame
   on. When the frame has been used, the receiver confirms it.
5. Only then does the camera forget it.

If the connection breaks, the receiver connects again and asks for everything
after the last record it has. Damaged data is asked for again. The camera sends a
sign of life every second, so a dead connection is noticed within two seconds.

**Two numbers** tell losses apart. The *frame number* counts every frame of the
sensor; the *sequence number* every record in the stream. A jump in the frame
number means that the camera dropped frames, because its buffer was full or its
processor too slow. The sequence number never jumps, or the stream has ended.

**When the receiver disappears,** the camera records on for ten minutes
(`orphan_s`), as far as the buffer lasts. Then it ends the stream and keeps the
rest on storage for `piopsin fetch`. No other computer can take over a camera
that records, unless it insists.

## Where the limits are

- A stream that is always faster than the network fills any buffer. Plan with
  80 % of the measured speed.
- The buffer is 40 % of the memory (`ram_mb`) and the buffer partition
  (`buffer_mb`).
- H.264 on a Pi 3 or 4 is made by hardware rated for 1080p at 30 frames/s. A Pi
  5 has none and uses its processor.
- The hardware JPEG encoder is steered by data rate, at most 25 Mbit/s, so the
  quality setting is only approximate there.
- Mono10 comes directly from the sensor, only as raw or lossless.

## Images

Mono8 and BGR8 pass Raspberry Pi's image processor. It subtracts the black level
and scales the crop. Gamma, contrast enhancement, sharpening, noise reduction,
lens shading correction and defect pixel replacement are off, so single hot
pixels remain visible. A crop reduces the data, but the sensor still reads its
whole image, so it does not raise the sensor's highest rate.

"Lossless" is the difference to the left neighbour followed by Huffman coding.
Sensor noise limits it; expect half to two thirds of the raw size.

## Network protocol

TCP port 17960, with one connection for commands (JSON) and one for frames; UDP
port 17961 for finding cameras. Records are described in
[`protocol.py`](../src/piopsin/protocol.py). An access key is proved by HMAC
and never sent. Nothing is encrypted.

## The card

| Partition | Content | Mounted |
| --- | --- | --- |
| 1 `bootfs` | firmware, kernel, `piopsin.txt` | read-only |
| 2 `rootfs` | the system | read-only, with an overlay in memory |
| 3 `PIOPSIN-CFG` | settings, updates, SSH identity | read-only, except while saving |
| 4 `PIOPSIN-BUF` | frame buffer | read-write |

Settings are kept in two copies with checksums. A save replaces the older one.
Partitions 3 and 4 are made at the first start and repaired, or as a last
resort formatted, when they are damaged.

The board's hardware watchdog restarts a system that hangs, and systemd restarts
a camera service that hangs or ends.
