# RPIThread

**A Thread border router on a plain Raspberry Pi 4B or Pi 5B. No dongle, no extra radio.**

Thread devices speak IEEE 802.15.4. The Raspberry Pi 4 and 5 have no radio for that, but their Wi-Fi chip
(BCM43455c0) uses the same 2.4 GHz band. RPIThread patches the chip's firmware so that it sends and
receives raw 802.15.4 frames, and plugs the result into the standard
[OpenThread Border Router](https://openthread.io/guides/border-router).

```
 Matter / Thread device
        ))) 802.15.4
 BCM43455 Wi-Fi chip      patched firmware: modulation, demodulation, acknowledgements
        | SDIO
 brcmfmac                 patched driver: passes commands through
        | netlink
 rcp.py                   looks like a USB Thread dongle (Spinel)
        | pseudo-terminal
 OpenThread Border Router unmodified, in Docker
        |
 your LAN                 Home Assistant, Matter controllers, ...
```

> [!WARNING]
> This is an experiment, not a product. Nobody has certified this use of the chip, it does not
> listen before it talks, and you are responsible for following the radio rules where you live.
> If you need something dependable, a USB Thread dongle costs little. If you enjoy making hardware
> do what it was not made for, read on.

## What you need

- A **Raspberry Pi 4 Model B or Raspberry Pi 5 Model B**. Not a Pi 3, 400, Zero or CM4: see
  [Other boards](CLAUDE.md#other-boards). Pi 5 support is included but not yet tested on hardware.
- **64-bit** Raspberry Pi OS (or Debian with the Raspberry Pi kernel). Home Assistant OS is not supported:
  it has no package manager, compiler or kernel headers for the patched driver.
- A **wired network connection**. The onboard Wi-Fi stops being Wi-Fi.
- 1 GB of free space on the SD card.

## Install

```sh
git clone <this repository> RPIThread
cd RPIThread
sudo ./install.sh
```

It asks before it changes anything, takes about five minutes, starts the border router and makes it
start at every boot. If no Thread network is stored yet, it forms one.

```sh
rpithread status      # running? who is connected?
rpithread test        # watch the radio for 30 seconds
rpithread doctor      # check every part; safe to paste into a bug report
```

If the installer stops, it says why. If that does not help, open this directory with an AI coding agent
such as Claude Code: [CLAUDE.md](CLAUDE.md) holds what it needs to get an unusual system going.

| Option | |
|---|---|
| `--yes` | do not ask |
| `--channel N` | Thread channel for a new network, 12 to 24 (default 15) |
| `--backbone IFACE` | LAN interface, if it is not the one with the default route |
| `--no-start` | install only |

Settings are in `/etc/rpithread.conf`. To remove everything and get your Wi-Fi back:
`sudo /opt/rpithread/uninstall.sh` (add `--purge` to delete the Thread network's keys too).

## Home Assistant

This project runs on Raspberry Pi OS. If Home Assistant runs on this Pi with host networking (Container
or Supervised), add the *OpenThread Border Router* integration with the URL `http://127.0.0.1:8081`.
Home Assistant OS itself cannot install this kernel driver; on Home Assistant OS, use a USB Thread dongle.
If Home Assistant runs elsewhere, set `REST_LISTEN=0.0.0.0` in `/etc/rpithread.conf` first, but note that
this interface has no password and hands out the network key.

Then make this network the preferred one under *Settings → Devices & services → Thread*.

## Pairing devices

**With your phone** it works like with any border router, once the phone knows the network's
credentials (in the Home Assistant app: *Settings → Companion app → Troubleshooting → Sync Thread
credentials*).

**From the Pi itself**, if [python-matter-server](https://github.com/home-assistant-libs/python-matter-server)
runs on it with Bluetooth enabled (`--bluetooth-adapter 0`):

```sh
sudo rpithread pair 12345678901        # the 11-digit code, or the MT:... text of the QR code
```

Use this command and not the server's own function: Bluetooth shares the antenna with our radio, and the
command makes the two take turns.

## What to expect

Measured with one device, a mains-powered Matter air-quality sensor in the same room:

| | |
|---|---|
| Transmissions acknowledged at the first attempt | 75–100 % |
| Received frames that arrive damaged | 5–25 % |
| Ping, 64 bytes | about 50 ms, 0–7 % lost |
| Ping, 1000 bytes (nine frames each way) | about 550 ms, no losses in 15 |
| Time until a device is back after a restart | under a minute in our tests |

Thread repeats lost frames, so what remains visible is a little more delay. Enough for sensors, switches
and lamps. Expect trouble with many devices, firmware updates over Thread, or long distances.

### Limits

- **Channels 12 to 24 only.** 11, 25 and 26 are out of reach.
- **No listening before talking (CSMA/CA).** Frames are simply sent. OpenThread insists that a radio can
  do it, so the daemon claims that it can.
- **Battery-powered (sleepy) devices are untested.** Ordinary polling ones may work but will use more
  battery, because every poll is answered with "there may be more". *Synchronized* sleepy devices (CSL) do
  not work.
- **No onboard Wi-Fi**, and Bluetooth shares the antenna, so it gets slower.
- One network, one radio: while it transmits or tests itself, it hears nothing.

### Tested with

| | |
|---|---|
| Raspberry Pi 4B Rev 1.4, kernel 6.1.21 (64-bit), Debian 11 | runs |
| Raspberry Pi OS Bookworm, kernel 6.12.119 | driver compiles; not run on hardware yet |
| Raspberry Pi OS Trixie, kernel 6.18.65 | driver compiles; not run on hardware yet |
| Raspberry Pi 5 Model B Rev 1.1 | script support added; not run on hardware yet |

A kernel update needs a newly compiled driver. That happens by itself at the next start, as long as the
kernel headers are updated too (the installer sets that up). It takes a few minutes.

## Safety

- A patched kernel driver can crash the Pi. The service remembers on disk when a start did not finish and
  gives up after two in a row, so you do not end up in a boot loop.
- Your normal Wi-Fi driver and firmware are not modified; ours live beside them.
- `rpithread dataset`, the REST interface and `/var/lib/rpithread/otbr` contain the key to your Thread
  network. Do not post them. `rpithread doctor` prints no secrets.

## How it works

- [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md): the ideas, from radio waves to IPv6
- [docs/HARDWARE-NOTES.md](docs/HARDWARE-NOTES.md): what we measured about the BCM43455, most of which
  is documented nowhere else
- [firmware/README.md](firmware/README.md): changing and building the firmware
- [CLAUDE.md](CLAUDE.md): for AI coding agents, and a good map for humans

## License and thanks

GPL-3.0, except the kernel driver parts in `driver/`, which are GPL-2.0 like the kernel. See
[LICENSE](LICENSE) and [NOTICE.md](NOTICE.md). Broadcom's firmware is not part of this repository; the
installer downloads it from the Nexmon project and patches it on your Pi.

This stands on the shoulders of [Nexmon](https://github.com/seemoo-lab/nexmon) by the Secure Mobile
Networking Lab at TU Darmstadt, and of [OpenThread](https://openthread.io).
