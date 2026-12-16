# Third-party notices

| Part | Origin | License |
|---|---|---|
| `firmware/ioctl.c` and the code in `firmware/rpithread.fwpatch` | built on the patching framework, headers and firmware function addresses of [Nexmon](https://github.com/seemoo-lab/nexmon) | GPL-3.0 |
| `driver/brcmfmac.patch` | changes the Linux kernel's `brcmfmac` driver, which is fetched from the kernel's repository at build time | GPL-2.0-only for our part (the driver itself: ISC) |
| `driver/rpithread.c`, `driver/rpithread.h` | this project; the message layout follows Nexmon's tools | GPL-2.0-only |
| everything else | this project | GPL-3.0-only |

Not included, but downloaded by the installer:

- the original Broadcom/Cypress firmware 7.45.189 for the BCM43455c0, from the Nexmon repository. It is
  proprietary. `firmware/rpithread.fwpatch` only holds our additions and refers to the original by
  position, so this repository contains none of it.
- the `openthread/border-router` container image (BSD-3-Clause and others)

Thread is a trademark of the Thread Group, Matter of the Connectivity Standards Alliance, Raspberry Pi of
Raspberry Pi Ltd. This project has no connection with any of them, nor with Broadcom or Infineon.

If you publish research that uses the Nexmon framework, its authors ask for a citation; see their README.
