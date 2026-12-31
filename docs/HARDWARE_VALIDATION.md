# Hardware checks

**None of these have been done yet.** The software was written and tested without
a Raspberry Pi. Do the checks for the board and module you use, write down the
results, and please report them.

What was tried instead, in an emulated Raspberry Pi 3 (QEMU) with the system of the
ready-made image and its real-time kernel: the first start with partitioning,
later starts, the camera service without a camera module, its commands over the
network, and power cuts while settings and frames were being written. The
emulator has no camera, no hardware watchdog and no realistic speed, and its card
never fails by itself.

Keep the versions (`piopsin status CAMERA --json`) with the results.

## Basics

| # | Check | Expected |
| --- | --- | --- |
| 1 | `sudo piopsin doctor` on the camera | No line marked PROBLEM |
| 2 | Switch on, and time until the light is steady | 30 s or less on a Pi 3B+, after the first start |
| 3 | `piopsin find` from a computer on the same network, then with the cable directly between camera and computer | Found both times, within a minute |
| 4 | `piopsin bench CAMERA`, then the command it prints, on the camera | Note the speeds |
| 5 | Record ten minutes with camrec at the highest rate the table gives | `camrec check` reports COMPLETE with no missing frame |

## Images

| # | Check | Expected |
| --- | --- | --- |
| 6 | A still, evenly lit card at exposures of 1, 2, 4 and 8 ms | Mean brightness above black doubles each time, within 3 % |
| 7 | The same recorded as raw and as lossless | Same mean and noise |
| 8 | Set a crop and compare it with the full image | It shows the selected part, at the same scale |
| 9 | Highest frame rate at full image | No gap in the frame numbers over ten minutes |
| 10 | An LED flashed by a pulse generator, at a known delay after the frame's timestamp | Tells at which moment of the frame the timestamp is taken. Note it: until then it is unknown |

## Network interruptions

| # | Check | Expected |
| --- | --- | --- |
| 11 | Unplug the network cable for 60 s while recording | camrec shows "unreachable", then catches up; no missing frame |
| 12 | The same, and press Stop while it is unplugged | The recording ends at the moment of the press, complete |
| 13 | Leave it unplugged until the buffer is full | The number of missing frames is exact: last frame number + 1 − frames recorded |
| 14 | Close camrec with the task manager while recording, then `piopsin fetch CAMERA` | The frames up to the end are there |
| 15 | Record for 24 h | COMPLETE; temperature and memory (`piopsin status`) stay level |

## Power cuts

Ready-made image only. Pull the plug; do not shut down.

| # | Check | Expected |
| --- | --- | --- |
| 16 | During the first start, five times at different moments | It always completes at a later start |
| 17 | 50 times while idle | It always starts, with its settings |
| 18 | 20 times while recording with the network cable unplugged (so that the buffer is written) | It always starts; `piopsin fetch` gives intact frames |
| 19 | 20 times directly after `piopsin name --camera CAMERA x1`, `x2`, … | The name is the old or the new one, never empty |

## Kernels

| # | Check | Expected |
| --- | --- | --- |
| 20 | Checks 4 and 5 with the real-time and the standard kernel | If the real-time kernel costs more than 10 % of the network speed on a Pi 3B+, use the standard one there |
| 21 | Delay between a start signal and the `recording` output, on an oscilloscope, 1000 times | Note the longest one for both kernels |

## Trigger

For sensors with a trigger input. Measure voltages before connecting: see
[wiring](WIRING.md).

| # | Check | Expected |
| --- | --- | --- |
| 22 | 10,000 pulses at 80 % of the highest rate, pulse also wired to a `trigger` line | 10,000 frames, trigger counts 1 to 10,000 without a gap |
| 23 | Pulses at 150 % of the highest rate | Fewer frames, and the gaps in the trigger count show exactly which pulses were missed |
| 24 | IMX296: pulse lengths of 0.5, 1, 5 and 10 ms | Recorded exposure is the pulse length + 14.26 µs; brightness follows it |
| 25 | An LED lit only within the pulse, then only just outside it | Visible, then invisible |
| 26 | `start-stop-level` with a known pulse of 10 s, 20 times | The same number of frames, ± 1 |

When 22 to 25 pass for a sensor and a board, that pair can get its own model
description in camrec with sync level L3, which opens camrec's *Trigger In* role
for it. See camrec's "Camera model library".
