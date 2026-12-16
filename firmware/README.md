# Firmware

| | |
|---|---|
| `ioctl.c` | commands for the host, transmitter, acknowledgements |
| `rx154.h` | receiver; also compiled by `tests/rx154_sim.c` |
| `ieee802154_lut.h` | waveform and chip tables, made by `tools/gen_lut.py` |
| `rpithread.fwpatch` | **the compiled result**, as a patch to the original firmware |

Installing uses only `rpithread.fwpatch`. After changing a source file, renew it:

```sh
sudo scripts/build-firmware.sh      # once as root; it installs 32-bit libraries for the compiler
scripts/build-firmware.sh           # afterwards
sudo scripts/get-firmware.sh && sudo rpithread restart
```

This downloads Nexmon (600 MB) to `~/.cache/rpithread/nexmon` and runs on a Raspberry Pi, because Nexmon's
compiler is a 32-bit ARM program. On a 64-bit system it needs `libc6:armhf`, `libstdc++6:armhf`,
`zlib1g:armhf`, `libgmp10:armhf`, `libisl23:armhf` and `libmpfr6:armhf`, and the last two under their old names
`libisl.so.10` and `libmpfr.so.4`. The script does all that.

**Commit the sources and `rpithread.fwpatch` together.** Nothing checks that they match.

Before trying a receiver change on the chip, run `python3 -m unittest discover -s tests`. The simulator counts
bus accesses and fails if decoding becomes too slow. That is calibrated but not exact, so look at
`rx_overruns` in `rpithread test` afterwards.

## Commands

Sent through the driver's netlink socket (`src/bcm43455.py`); the layouts are in the comments in `ioctl.c`.

| | |
|---|---|
| 435 | transmit a frame, optionally wait for the acknowledgement or watch the transmitter |
| 438 | listen, optionally acknowledge |
| 431, 432, 433 | PHY register, MAC register, channel (diagnostics; read [the warnings](../docs/HARDWARE-NOTES.md#never-do-this)) |
| 426, 429 | write and read template RAM (diagnostics) |
| 510 | firmware name |
