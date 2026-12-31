# Installation and updates

## The ready-made image

This is the recommended way. It gives the full protection against power cuts.

1. Get `piopsin-….img.xz` from the
   [releases](https://github.com/jyotirmay-neuro/piopsin/releases) page, or
   [build it](DEVELOPMENT.md#build-the-sd-card-image).
2. Write it to an SD card with
   [Raspberry Pi Imager](https://www.raspberrypi.com/software/): choose **Use
   custom** as the operating system, and skip its customisation settings.
3. Optional: open the card's `bootfs` drive on your computer and edit
   `piopsin.txt`. There you can set a name, an access key, Wi-Fi, a fixed address
   and remote login. By cable the camera works without any of it.
4. Put the card into the Pi, connect the camera module with the power off, plug
   in the network cable, and switch on.

The first start takes longer because the camera prepares the rest of the card.

**Cutting the power** is the normal way to switch the camera off, with one
exception: while `piopsin setup` changes the start-up configuration. It says
when it is safe again. Frames that had not reached the recording computer when
the power went are kept as far as they were on the card, and can be had with
`piopsin fetch`. Frames that were only in memory are lost.

A card can still fail by itself when power goes during a write, whatever the
software does. High-endurance or industrial cards are made for that.

## An existing Raspberry Pi OS

On a 64-bit Raspberry Pi OS (Lite is enough):

```bash
sudo apt install -y git
git clone https://github.com/jyotirmay-neuro/piopsin.git
sudo ./piopsin/appliance/install.sh --rt
sudo reboot
sudo piopsin doctor
```

`--rt` also installs the real-time kernel; leave it out to keep the present one.

Until you protect the system, shut it down properly before cutting the power.
`sudo ./piopsin/appliance/install.sh --protect` makes it read-only. Then:

- everything changed on the camera is forgotten at the next start, except
  PiOpsin's own settings, which move to the boot partition;
- network interruptions are bridged from memory only. For a longer buffer, format
  a USB drive with `sudo mkfs.ext4 -L PIOPSIN-BUF /dev/sdX1` (this erases it)
  before protecting the system. On a Pi 3B+ a USB drive shares its speed with
  the network;
- to update the system, run the installer with `--unprotect`, restart, update,
  and protect it again.

## Modules that are not found

Raspberry Pi's own modules are detected by themselves. Many others need their
driver named once:

```bash
sudo piopsin setup --sensor ov9281
sudo reboot
```

Names are those of the sensor chip: `imx296`, `ov9281`, `ov7251`, `ov5647`,
`imx219`, `imx708`, `imx477`, `imx290`.

## Updates

Copy `piopsin-VERSION-py3-none-any.whl` from the releases page to the card's
`bootfs` drive and switch the camera on, or run `sudo piopsin update FILE` on
it. A new version has three attempts to run for a minute. If it does not, the
camera returns to the previous one by itself.

The operating system is updated by writing a new image. The settings and the
buffer are on the same card, so note your settings first.

## Who can use the camera

Without an access key, every computer on the same network can use the camera and
see its picture, as with other network cameras. Set `access_key` in `piopsin.txt`
or with `sudo piopsin config access_key YOUR_KEY`. The key prevents use; it does
not encrypt the pictures. Do not connect the camera directly to the internet.
In camrec, enter the key in the settings as `piopsin_key`.
