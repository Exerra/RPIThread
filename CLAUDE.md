# RPIThread: instructions for coding agents

This project turns the onboard Wi-Fi chip (BCM43455c0) of a Raspberry Pi 4B or Pi 5B into an IEEE
802.15.4 radio and runs a Thread border router on it. You are probably here for one of two reasons:

- **A user wants it running on their Pi** and `install.sh` was not enough → [Installing by hand](#installing-by-hand)
  and [Troubleshooting](#troubleshooting).
- **You are changing the code** → [Map](#map), [Rules that keep it working](#rules-that-keep-it-working),
  [Checking your work](#checking-your-work).

## Safety first

This runs a patched driver in the user's kernel. Some mistakes need the power plug to undo.

1. **The Pi must be reachable without its onboard Wi-Fi.** Check `ip route show default`. If it goes through the
   interface that `radio_if` in `scripts/common.sh` finds, stop: installing cuts the user (and maybe you) off.
2. **Never read or write ranges of PHY registers or tables "to see what is there".** It hangs the chip, and then
   the kernel. Use only the registers named in [docs/HARDWARE-NOTES.md](docs/HARDWARE-NOTES.md).
3. **Never unbind the driver, `rmmod` it or switch the chip's power by hand.** Use `scripts/load-radio.sh`,
   `rpithread restart` or `uninstall.sh`. They check first that the kernel is not in the middle of starting the
   chip; getting that wrong crashes the kernel.
4. **One user of the radio at a time.** Stop the service before you run anything else that uses
   `src/bcm43455.py`, and make sure that an earlier script of yours is really gone (`pgrep -af python3`).
   Never run a second Thread border router beside this one.
5. **After a kernel oops** (`dmesg | grep -E 'Oops|Internal error'`) do not try to repair the driver. Save the log,
   and ask the user whether you may reboot. Such a Pi may hang on a normal reboot.
6. **Ask before** rebooting, upgrading the system, or deleting anything in `/var/lib/rpithread/otbr`. That directory is
   the Thread network. Without it, every device has to be paired again.
7. **Secrets**: `rpithread dataset`, `ot dataset active`, the REST interface and `/var/lib/rpithread/otbr` contain the
   network key. Do not print, commit or upload them. `rpithread doctor` is safe to share.

## Map

| | |
|---|---|
| `install.sh`, `uninstall.sh` | copy to `/opt/rpithread`, packages, system settings |
| `rpithread.conf` | defaults for `/etc/rpithread.conf` |
| `bin/rpithread` | the user's command: status, test, doctor, logs, ot, pair, ... |
| `scripts/common.sh` | settings, paths, chip power; sourced by all scripts |
| `scripts/run.sh` | the service: radio, daemon, container; tears all down if one ends |
| `scripts/load-radio.sh` | power cycle the chip, load driver and firmware |
| `scripts/build-driver.sh` | fetch the kernel's own brcmfmac, patch, compile |
| `scripts/get-firmware.sh` | download the original firmware, apply `firmware/rpithread.fwpatch` |
| `scripts/build-firmware.sh` | compile `firmware/*.c`, renew `rpithread.fwpatch` (developers only) |
| `driver/` | netlink pass-through (`rpithread.c`) and a small patch that calls it |
| `firmware/` | the modem: transmitter, receiver, acknowledgements; see its README |
| `src/bcm43455.py` | talks to the firmware; tests each radio start |
| `src/rcp.py` | Spinel radio co-processor on a pseudo-terminal, for `otbr-agent` |
| `tools/pair.py` | pairs a Matter device through python-matter-server |
| `tests/` | run without hardware |

[docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md) explains how they fit together. Read it before changing anything.

Installed files: `/opt/rpithread` (a copy of this repository), `/etc/rpithread.conf`, `/lib/firmware/rpithread`,
`/var/lib/rpithread/driver/<kernel>/`, `/var/lib/rpithread/otbr`, `/run/rpithread` (`tty`, `stats.json`),
`/etc/systemd/system/rpithread.{service,timer}`, `/etc/modprobe.d/rpithread.conf`,
`/etc/NetworkManager/conf.d/rpithread.conf`, a marked block in `/etc/dhcpcd.conf`.

## Installing by hand

Start with the installer, and read its message if it stops. It is safe to run again.

```sh
sudo ./install.sh --yes
```

If it cannot work on this system, do its steps one by one. Each has a check; do not go on before it passes.

**1. Requirements**

```sh
tr -d '\0' < /proc/device-tree/model; echo     # Raspberry Pi 4 Model B or Raspberry Pi 5 Model B
uname -m; dpkg --print-architecture            # aarch64, arm64
ip -4 route show default                       # not through the onboard Wi-Fi
ls /sys/bus/platform/drivers/mmc-bcm2835/      # Pi 4: contains fe300000.mmcnr
ls /sys/bus/platform/drivers/sdhci-brcmstb/    # Pi 5: contains 1001100000.mmc
cat /sys/class/gpio/gpiochip*/label            # Pi 4: contains raspberrypi-exp-gpio
modinfo -n brcmfmac                            # a path, not "(builtin)"
ls -d /lib/modules/$(uname -r)/build/          # kernel headers
```

**2. Files**: copy the repository to `/opt/rpithread` and `rpithread.conf` to `/etc/`, and link
`/usr/local/bin/rpithread` to `/opt/rpithread/bin/rpithread`.

**3. Driver**

```sh
sudo /opt/rpithread/scripts/build-driver.sh
modinfo -F vermagic /var/lib/rpithread/driver/$(uname -r)/brcmfmac.ko      # begins with uname -r
```

**4. Firmware**

```sh
sudo /opt/rpithread/scripts/get-firmware.sh    # checks checksums before and after patching
ls -l /lib/firmware/rpithread/brcm/            # .bin, .txt, .clm_blob, none of them empty
```

Without access to GitHub: `ORIGINAL_FIRMWARE=file` with a copy of the file it names.

**5. Keep the stock driver away**: the files in `/etc/modprobe.d`, NetworkManager and dhcpcd, as at the end of
`install.sh`. Other network managers need the same: they must leave the onboard interface and `wpan0` alone.

**6. Load the radio** (the risky step; run `sync` first)

```sh
sudo /opt/rpithread/scripts/load-radio.sh
dmesg | grep brcmfmac | tail                   # "Firmware: BCM4345/6 ... 7.45.189", no errors after it
```

**7. Start**

```sh
sudo cp /opt/rpithread/systemd/rpithread.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo rpithread start
sudo rpithread doctor && sudo rpithread enable
```

**8. Prove it**: a role of "leader" only shows that the software runs; a lone router always becomes leader. The radio
works if `rpithread test` shows `rx_frames` and, once a device is attached, few `tx_no_ack`. Then ping the device:
`rpithread ot srp server host` lists its addresses, `ping -6 -i 2 <address>` should lose hardly anything.

### Without Docker

`run.sh` uses the container only for `otbr-agent`. A native one does as well: run `otbr-agent` with the arguments that
`run.sh` gives it, and replace the `docker` lines and the `ot` function in `common.sh` (`ot-ctl`). It needs an OTBR
that was built for radio co-processors (the normal case).

### Joining an existing network

Set `AUTO_FORM=no` before the first start, then
`rpithread ot dataset set active <hex>`, `rpithread ot ifconfig up`, `rpithread ot thread start`. The network must be
on one of the channels 12 to 24.

## Other kernels

`build-driver.sh` fetches the driver source of exactly the running version from the stable kernel tree.
[README.md](README.md#tested-with) lists what was tested. If it fails:

- **No headers**: `linux-headers-rpi-v8` (Pi 4, Bookworm and later), `linux-headers-rpi-2712` (Pi 5, the
  default 16K-page kernel), or `raspberrypi-kernel-headers` (Bullseye). They are for the newest kernel, so the running
  one may be too old: the user has to update and reboot. A kernel from `rpi-update` has no package; `rpi-source` can get
  its headers. Use `KDIR=` for headers elsewhere.  The headers must match the running flavour (`+rpt-rpi-2712` vs
  `+rpt-rpi-v8`), not just the version number.
- **The tag does not exist or the kernel is not a Raspberry Pi one**: get the matching
  `drivers/net/wireless/broadcom/brcm80211` yourself and pass it as `DRIVER_SRC=`.
- **The patch does not apply**: it is small. For each failed hunk, find where the code went. What it must achieve:
  1. `rpithread_attach()` is called once the firmware answers commands, `rpithread_detach()` before it is taken away.
  2. Nothing lets the SDIO bus go to sleep (`bus->idletime = 0`).

  The rest is the stock driver. Its own module parameter `alternative_fw_path` leads it to our firmware directory; if that
  is gone in some future version, the firmware needs another way in.
- **It does not compile**: the log is in `/var/tmp/rpithread-driver-build.log`. Usually an interface changed; compare with
  how the surrounding driver of the same version does it.
- **"disagrees about version of symbol"** when loading: the headers belong to another build of the kernel.

`tests/compile-driver.sh bookworm|trixie [v8|2712]` compiles against the current Raspberry Pi OS kernel in a
container (Pi 4 4K and Pi 5 16K flavours). Please keep the patch working for older kernels too.

## Other boards

Assume it does not work, and tell the user so before you spend their time.

| | chip | |
|---|---|---|
| Pi 400, CM4, 3B+, 3A+ | a BCM43455 or a close relative | untested. The chip must report `BCM4345/6`; look up how its WL_ON and SDIO host are wired and adapt `wl_on`, `MMC_DEV`, `MMC_DRV` and the check in `install.sh`. CM4 exists without Wi-Fi; the antenna differs. |
| Pi 5, 500 | BCM43455 too | the scripts select the BCM2712 SDIO host (`sdhci-brcmstb`, `1001100000.mmc`), whose `vmmc-supply` is the WL_ON regulator (BCM2712 GIO line 28), and the Pi 5 firmware NVRAM names. 16K-page kernels need `linux-headers-rpi-2712`. Not run on hardware yet. |
| Pi 3B, Zero W, Zero 2 W | BCM43430/43436 | no. Another chip: new firmware addresses, another PHY, probably not enough memory. |

The firmware patch fits exactly one firmware (BCM43455c0, 7.45.189). Do not force it onto another.

If the user just needs a Thread border router: a USB dongle with RCP firmware and the stock OTBR image work everywhere.

## Troubleshooting

First `sudo rpithread doctor` and `sudo rpithread logs | tail -n 50`.

| Symptom | Cause, and what to do |
|---|---|
| "the last 2 starts did not finish" | The Pi went down while the radio was loading: a crash, or just a power cut. Look for the reason (previous kernel log, if the journal is persistent) before you delete `/var/lib/rpithread/unfinished-starts` and start again. |
| "the kernel is stuck starting the Wi-Fi chip" | Nothing but a reboot helps. Ask. |
| `brcmf_sdio_download_firmware` errors in dmesg, and no "Firmware: BCM4345/6" line | Files missing or empty in `/lib/firmware/rpithread/brcm`: run `get-firmware.sh`. (A failed "Direct firmware load" of a board-specific name such as `raspberrypi,5-model-b` or `raspberrypi,4-model-b` is normal: the kernel tries that name first, then the generic files.) |
| Radio starts over and over | `rpithread test` counts `radio_restarts`. One now and then is normal, see "Good and bad radio starts" in the hardware notes. With "did not start properly in 60 attempts" in the log, some other program probably uses the chip; otherwise `sudo rpithread restart`. |
| `rx_frame_starts` grows, `rx_frames` does not | Wi-Fi traffic looks like the start of a frame. Wrong channel? `rpithread ot channel` must be that of the device. |
| Neither grows | No device is sending, or the firmware is not ours: `doctor` checks "our driver loaded". |
| Frames received, but every transmission unanswered | Give it a minute: the daemon notices and restarts the radio. Then check whether the device is still there. |
| Device attached before, now silent | Sensors give up after long interruptions and may wait many minutes. Power-cycle the device. |
| Bluetooth pairing fails | Bluetooth shares the antenna. Use `rpithread pair`, which takes turns. The device's pairing window is short; reopen it. |
| Pairing fails at the very end | Matter needs mDNS and IPv6 between controller and border router: same LAN, IPv6 enabled, the controller's host must accept route advertisements (`accept_ra_rt_info_max_plen=64`). |
| "Firewall - failed to update ipsets" | Harmless: the kernel has no ipset module. |
| Role "leader" and the device does not attach although its network is this one | Two border routers with the same network, or the device is on another partition. Stop the other one. |
| After a kernel update | The first start compiles the driver and takes minutes. If the headers were not updated, see "Other kernels". |
| Devices cannot be reached from the LAN, but can from the Pi | The other host ignores route advertisements, or a firewall blocks forwarding. |

More detail: set `VERBOSE=yes` in `/etc/rpithread.conf` to log every frame. Set it back, it wears out the SD card.

Judge the radio with some patience. One failed ping says nothing. Compare counters over a minute or more, and
do not block the radio for minutes with your own experiments: devices then leave the network, and the next
measurement shows a fault that you made.

## Rules that keep it working

**Firmware**
- An acknowledgement must start 192 µs after the frame ends. The receiver's inner loop uses nearly all the time there is:
  count every access to template RAM before adding one.
- Handle both storage formats of the collector and both layouts of the packed one. Weak and strong signals look different.
- The order in `play_on`/`play_go` is not a matter of taste. Neither is the "cal" RF-sequencer table.
- Commit sources and `rpithread.fwpatch` together.

**Daemon**
- A frame counter must never be used for two different frames with the same key. A retry repeats the identical frame,
  with the same counter and sequence number; a new frame gets a new counter; only the host may set the counter.
- Report a missing acknowledgement as `NO_ACK`, never as success: OpenThread's link quality and routing depend on it.
- Listening and transmitting take turns through one lock. Nothing may hold it longer than a listen window.
- The self-test in operation stays short (one stray acknowledgement every 5 s): while it runs, we are deaf.

**Scripts**
- Only an explicit `NotFound` from `ot dataset active` may lead to a new network.
- Stock driver and stock firmware files stay untouched.
- `uninstall.sh` undoes everything `install.sh` does. Change both.
- `doctor` never prints keys or addresses.

**Repository**
- No Broadcom firmware, no compiled drivers, no Thread datasets, no real device addresses or pairing codes.

## Checking your work

```sh
python3 -B -m unittest discover -s tests        # about a minute; needs gcc and python3-cryptography
shellcheck -x -S info install.sh uninstall.sh bin/rpithread scripts/*.sh tests/*.sh
tests/compile-driver.sh trixie                  # after driver changes; needs docker, slow on a Pi
```

Then on a real Pi: `sudo ./install.sh --yes`, `rpithread doctor`, `rpithread test 60`, pings to a real device, and once
`sudo rpithread restart` followed by the same again, since each radio start is different. Tell the user what you
tested on hardware and what you did not.
