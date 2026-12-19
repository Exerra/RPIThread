# BCM43455c0 hardware notes

What we measured on a Raspberry Pi 4B with firmware 7.45.189. Almost none of this is documented, so names
are ours or borrowed from Nexmon and Broadcom's older open drivers. "dw" is a data word of two samples.

## Never do this

- **Do not scan PHY registers or PHY tables.** Reading registers 0x000 to 0x7a0 in a loop, and then the table
  port (0x0d to 0x10), hung the chip. Read only registers that are named here or in Nexmon.
- **Do not unbind the driver, or cut the chip's power, while the kernel is still starting the chip.** The result
  was a crash in `brcmf_sdio_isr` and a system that could not even shut down any more. `chip_busy` in
  `scripts/common.sh` checks for it.
- **Do not write 0 to `psm_phy_hdr_param`.** It kills reception until the next `WLC_DOWN`/`WLC_UP`.
- **Do not let the SDIO bus go idle** (`bus->idletime = 0` in our driver patch): the stock driver then puts the
  chip to sleep, and with the patched firmware it does not wake up reliably.

## Template RAM

- 48K words of 32 bits (0x0000 to 0xBFFF); higher addresses alias. Shared by player, collector and the MAC.
- The MAC writes to words 6528 to 7195 now and then.
- Access from the chip's processor: setting the pointer takes 66 ns, reading 150 ns. The pointer advances by
  itself.
- Host writes through the driver must stay below 1.5 KB per command, or they get lost silently.

## Playing samples

Order matters. What works (`play_on`, `play_go`, `play_off` in `firmware/ioctl.c`):

1. Suspend the MAC. Switch Bluetooth coexistence to "override" (firmware functions 0x1e5f0c / 0x1e5f4e);
   getting the antenna can take up to 5 ms, so do it ahead of time.
2. Stay in carrier search, power control off, power by index (0x1d76f6), load the "cal" RF-sequencer tables
   (0x1d36cc). With the normal tables the power amplifier never switches on.
3. `SamplePlayStartPtr`, `SamplePlayStopPtr`, `SampleCollectPlayCtrl = 0x200`, and *then*
   `wlc_phy_runsamples_acphy`. In the opposite order nothing comes out.
4. PHY register 0x471: 1 plays 20 MS/s, 3 plays 40 MS/s. Setting it before step 3: nothing comes out.

A word is I << 16 | Q. Starting takes about 54 µs, and we can receive again about 45 µs after the end.

## Good and bad radio starts

After each `WLC_UP` the radio is in one of three conditions, which last until the next one:

| of 45 starts | transmissions that get out |
|---|---|
| 27 | nearly all |
| 7 | about one in three |
| 11 | none |

It concerns whole transmissions, regardless of their length, power, or the way they are started. Reception is
usually fine, though in one bad start that slipped past the test, most received frames were damaged too. Changing the channel does not help, another `WLC_DOWN`/`WLC_UP` (20 ms) rolls the dice again.

How to tell them apart without a second device: run the collector *during* the transmission
(`SampleCollectPlayCtrl = 0x301`). The receiver is overdriven, and Q sits at one of its limits:

- good start: at +127, always (0 exceptions in more than 2,500 transmissions),
- bad start: at −128 in 30 to 100 % of the transmissions.

Conditions for this to work, found the hard way: the transmission must contain a signal (with silence, or a
few microseconds after the start, the level says nothing), and the receiver must have been on normally since
the previous one. A bad start is sometimes overlooked, hence the repeated
tests and, behind them, the count of acknowledgements (`LinkWatch` in `src/rcp.py`), which needs about half a minute.

## Collecting samples

PHY registers 0x19e |= 2, 0x16b |= 0x2000, 0x467 = 0x21, then `SampleCollectPlayCtrl = 0x101`.
`SampleCollectStopPtr` is inclusive. With the MAC suspended, about every thousandth word is lost.

### Two formats

Which one you get depends on the clock phase in which the last play happened to end. It does not change until
the next play; restarting the collector makes no difference.

**Plain**: one sample per word, I and Q as signed bytes, the same in both halves. 40 Mwords/s.

**Packed**: data words (two samples) and flag words take turns.

```
D F0 D F1 D F2 D F3 ...      F = counter (2 bits) << 30 | overflow bits << 21
```

### Zeros vanish

The collector **leaves out words that are zero**. In packed format this hits F0, whose counter is 0, unless
the signal overflows 8 bits. So there are two layouts:

| signal | words | rate |
|---|---|---|
| weak | `F1 D F2 D F3 D D` | 35 Mwords/s |
| strong (\|I\|+\|Q\| over two samples above about 290) | `F1 D F2 D F3 D F0 D` | 40 Mwords/s |

and the layout changes within the stream when a strong frame begins. A decoder that only knows the first one
hears distant devices and is deaf for near ones. In a range of about 3 dB around the limit the two mix at
random and decoding is hopeless. That is why the firmware prefers plain: before a long receive window it
plays 16 µs of silence until it gets it. After a transmission there is no time for that.

### The clock quirk

The clock that writes the samples runs 961/960 as fast as the one that takes them. Every 15,376 samples the
FIFO between them runs dry and 16 samples are repeated: the signal jumps by 0.4 µs, almost a chip. The
distance is constant, so after finding the first jump the receiver knows the others in advance. Searching for
each of them made acknowledgements up to 900 µs late.

## Timing of an acknowledgement

| | µs after the end of the frame |
|---|---|
| frame decoded (typical / limit) | 23 / 60 |
| checksum, address, transmitter on | ~60 |
| playing starts (3 symbols of silence) | 144 |
| preamble starts | 192 |

The receiver can just keep up, so the sender's clock matters. In the simulator, with frames of full length, the decoder
is done 45 µs after the end or earlier on average with clocks up to 40 ppm apart. At +80 ppm, the worst that the standard
allows for two devices together, up to 2 of 20 frames are lost and the rest is done after 70 to 90 µs, too late for many
acknowledgements. Real pairs are usually much closer. Short frames are not affected.

## Chip power

On a Pi 4, WL_ON is line 1 of the GPIO expander (label `raspberrypi-exp-gpio`); its Linux number differs
between kernels. The SDIO host is `fe300000.mmcnr`, driver `mmc-bcm2835`.

On a Pi 5, the SDIO host is `1001100000.mmc`, driver `sdhci-brcmstb`. WL_ON is GPIO 28 of the BCM2712
GIO controller and is owned by the fixed `wl-on-regulator` that supplies `vmmc` to that host. The line is
not exportable through `/sys/class/gpio`; unbinding `1001100000.mmc` releases the regulator and switches
the chip off, and binding it switches the chip on again. `scripts/common.sh` does this through
`chip_off`/`chip_on`. A Pi 5 whose chip is already stuck in an HT-clock timeout may still need a real
power cut; a rail toggle alone did not recover that state in reports.
