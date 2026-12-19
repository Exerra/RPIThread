# How it works

## The trick

Thread radios use IEEE 802.15.4: 250 kbit/s in the 2.4 GHz band, modulated as O-QPSK with half-sine
pulses, which is the same thing as MSK. The Wi-Fi chip's modem cannot do that. But for its own factory
tests the chip can

- **play** samples from a memory straight to the transmitter, and
- **collect** samples straight from the receiver into the same memory,

and it has a processor (ARM Cortex-R4) next to it. So the modem is written in software and runs on the
chip itself, as a patch to the Wi-Fi firmware. It has to run there: a receiver must acknowledge a frame
192 µs after its end, and a round trip to the Pi's own processor takes longer than that.

802.15.4 channels are 5 MHz apart, as Wi-Fi's are, but shifted. Thread channel *n* lies exactly 2 MHz below
Wi-Fi channel *n* − 11. The chip is tuned to the Wi-Fi channel and the modem works 2 MHz beside its
centre. That is why channels 11, 25 and 26 are out of reach.

## Transmitting (`sdr_tx154` in `firmware/ioctl.c`)

Each 4-bit symbol becomes 32 chips, and 16 µs or 320 samples at 20 MS/s. A table of pulse shapes, already
shifted by −2 MHz (`tools/gen_lut.py`), makes that a matter of copying. The memory holds only a part of a
long frame, so it is used as a ring: half of the frame is written up front and the rest while it plays.

## Receiving (`firmware/rx154.h`)

The collector fills a ring with 40 million samples per second. The processor cannot even read all of
them: one memory access costs 66 to 150 ns, and a chip lasts 500 ns. It gets by with one access per chip:

1. **Wait for energy.** Look at a sample every 2 µs.
2. **Differentiate.** In MSK, a chip turns the phase by +90° or −90°. Comparing two samples exactly one
   chip apart gives the direction, with no need to recover the carrier. And because 2 MHz × 0.5 µs is a
   whole number, the −2 MHz offset cancels itself out.
3. **Lock.** The preamble repeats symbol 0. Try all 32 rotations of its pattern, then fine-tune the timing.
4. **Decode.** Compare the 32 chip directions with the 16 possible patterns and take the closest. They
   differ in at least 12 places, so several wrong chips do no harm.
5. **Check** address and checksum and, if asked to, acknowledge. The first part of the acknowledgement's
   waveform is always the same and already waits in memory; the rest is written while it plays.

Decoding a symbol takes about 15.8 of the 16 µs it lasts. Everything unusual (the chip's clock quirk, the
two storage formats; see [HARDWARE-NOTES.md](HARDWARE-NOTES.md)) has to fit into what little remains, or the
acknowledgement comes too late and the sender repeats a frame that had long arrived.

`tests/rx154_sim.c` compiles the same file on a PC, against a simulated chip on which each memory access
costs time.

## Finding a radio start that works (`src/bcm43455.py`)

Each time the Wi-Fi core is started, its internal clocks end up in a random relation to each other. With
about half of the starts, most transmissions never get out, and nothing reports it. But the collector can
run during a transmission, and what leaks into the receiver looks different in a bad start. So the daemon
sends a few stray acknowledgements at the beginning, which everybody ignores, and restarts the radio until
they look right. That usually takes less than a second. It repeats the test every five seconds and, as a last resort, also
watches how many transmissions are acknowledged.

## From frames to Thread (`src/rcp.py`)

OpenThread supports "radio co-processors": a dongle that only sends and receives frames, and talks a
protocol called Spinel over a serial line, while the Thread stack runs on the host. `rcp.py` opens a
pseudo-terminal and behaves like such a dongle. It also

- encrypts frames (AES-CCM) and counts them, which OpenThread leaves to radios that can do it,
- repeats frames that were not acknowledged, after a random pause,
- pretends to have features that OpenThread insists on (see "Limits" in the README).

`otbr-agent` in the unmodified `openthread/border-router` image connects to it and does all the rest:
mesh, routing to your LAN, service discovery, the REST interface for Home Assistant.

## The driver (`driver/`)

The stock `brcmfmac` driver stays in charge of the chip, with two changes: it passes commands from a
netlink socket to the firmware (for programs with `CAP_NET_ADMIN` only), and it does not put the chip to sleep.
One of its own options makes it look for the firmware in a directory of ours. `scripts/build-driver.sh` takes the driver's source
of exactly the running kernel version, so there is no copy of it in this repository.

## Starting up (`scripts/run.sh`)

`rpithread.timer` starts `rpithread.service` a minute after boot. It

1. switches the chip off and on again (on a Pi 4 through the GPIO expander; on a Pi 5 by unbinding
   and binding the SDIO host, whose regulator drives WL_ON),
2. loads our driver, which loads our firmware,
3. starts `rcp.py`, waits for the pseudo-terminal, and
4. starts the border router container.

If one part ends, all of it is torn down and started anew.
