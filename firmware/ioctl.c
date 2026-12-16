// SPDX-License-Identifier: GPL-3.0-only
/*
 * RPIThread firmware for the BCM43455c0 (firmware 7.45.189), built with Nexmon.
 *
 * Adds IEEE 802.15.4 to the Wi-Fi firmware as a handful of ioctls: the host sends complete
 * frames and listening requests, and everything that has to happen within microseconds
 * (modulation, demodulation, acknowledgements) happens here.  docs/HOW-IT-WORKS.md explains
 * the ideas and docs/HARDWARE-NOTES.md the measured behaviour this code relies on.
 */
#pragma NEXMON targetregion "patch"

#include <firmware_version.h>
#include <debug.h>
#include <wrapper.h>
#include <structs.h>
#include <helper.h>
#include <patcher.h>
#include <rates.h>
#include <nexioctls.h>
#include <sendframe.h>
#include <version.h>
#include <argprintf.h>
#include <channels.h>
#include "ieee802154_lut.h"

#define NULL 0

#define NEX_READ_TEMPLATE_RAM       429
#define NEX_SDR_PHYREG_RW           431
#define NEX_SDR_D11REG_RW           432
#define NEX_SDR_SET_CHANSPEC        433
#define NEX_SDR_TX_802154           435
#define NEX_SDR_RX_STREAM           438
#ifndef NEX_TEST_HOOK
#define NEX_TEST_HOOK               510
#endif

#define PHYREF_SampleCollectStartPtr    u.d11acregs.SampleCollectStartPtr
#define PHYREF_SampleCollectStopPtr     u.d11acregs.SampleCollectStopPtr
#define PHYREF_SampleCollectCurPtr      u.d11acregs.SampleCollectCurPtr
#define PHYREF_SamplePlayStartPtr       u.d11acregs.SamplePlayStartPtr
#define PHYREF_SamplePlayStopPtr        u.d11acregs.SamplePlayStopPtr
#define PHYREF_SampleCollectPlayCtrl    u.d11acregs.SampleCollectPlayCtrl
#define PHYREF_SampleCollectPlayPtrHigh u.d11acregs.SampleCollectPlayPtrHigh

static inline void wreg32(volatile void *r, uint32 v) { *(volatile uint32 *)r = v; }
static inline uint32 rreg32(volatile void *r) { return *(volatile uint32 *)r; }
static inline void wreg16(volatile void *r, uint16 v) { *(volatile uint16 *)r = v; }
static inline uint16 rreg16(volatile void *r) { return *(volatile uint16 *)r; }
static inline void wreg8(volatile void *r, uint8 v) { *(volatile uint8 *)r = v; }
static inline uint8 rreg8(volatile void *r) { return *(volatile uint8 *)r; }

#define BCM_REFERENCE(data) ((void)(data))

#define W_REG(osh, r, v) do { \
    BCM_REFERENCE(osh); \
    switch (sizeof(*(r))) { \
    case sizeof(uint8):  wreg8((volatile void *)(r), (uint8)(v)); break; \
    case sizeof(uint16): wreg16((volatile void *)(r), (uint16)(v)); break; \
    case sizeof(uint32): wreg32((volatile void *)(r), (uint32)(v)); break; \
    } \
} while (0)

#define R_REG(osh, r) ({ \
    __typeof(*(r)) __osl_v; \
    BCM_REFERENCE(osh); \
    switch (sizeof(*(r))) { \
    case sizeof(uint8):  __osl_v = rreg8((volatile void *)(r)); break; \
    case sizeof(uint16): __osl_v = rreg16((volatile void *)(r)); break; \
    case sizeof(uint32): __osl_v = rreg32((volatile void *)(r)); break; \
    } \
    __osl_v; \
})

static inline uint32
popcnt32(uint32 x)
{
    x = x - ((x >> 1) & 0x55555555u);
    x = (x & 0x33333333u) + ((x >> 2) & 0x33333333u);
    return (((x + (x >> 4)) & 0x0F0F0F0Fu) * 0x01010101u) >> 24;
}

static uint16
crc16_802154(const uint8 *data, uint32 len)
{
    /* four bits at a time: an acknowledgement has to wait for this */
    static const uint16 t[16] = {
        0x0000, 0x1081, 0x2102, 0x3183, 0x4204, 0x5285, 0x6306, 0x7387,
        0x8408, 0x9489, 0xa50a, 0xb58b, 0xc60c, 0xd68d, 0xe70e, 0xf78f,
    };
    uint32 crc = 0, i;
    for (i = 0; i < len; i++) {
        crc ^= data[i];
        crc = (crc >> 4) ^ t[crc & 15u];
        crc = (crc >> 4) ^ t[crc & 15u];
    }
    return (uint16)crc;
}

static uint16
sdr_read_phyreg(struct phy_info *pi, uint16 reg)
{
    uint16 val;
    wlc_phyreg_enter(pi);
    W_REG(pi->sh->osh, &pi->regs->phyregaddr, reg);
    val = R_REG(pi->sh->osh, &pi->regs->phyregdata);
    wlc_phyreg_exit(pi);
    return val;
}

static void
sdr_write_phyreg(struct phy_info *pi, uint16 reg, uint16 val)
{
    wlc_phyreg_enter(pi);
    W_REG(pi->sh->osh, &pi->regs->phyregaddr, reg);
    W_REG(pi->sh->osh, &pi->regs->phyregdata, val);
    wlc_phyreg_exit(pi);
}

/* Trigger AC-PHY RF sequencer (0x0001=RX2TX, 0x0002=TX2RX, 0x0004=RESET2RX) */
static void
sdr_force_rfseq(struct phy_info *pi, uint16 trigger_bit)
{
    uint16 orig_400 = sdr_read_phyreg(pi, 0x400);
    uint16 orig_19e = sdr_read_phyreg(pi, 0x19e);
    uint32 guard = 200u;

    sdr_write_phyreg(pi, 0x19e, orig_19e | 0x0001u);
    sdr_write_phyreg(pi, 0x400, orig_400 | 0x0003u);
    sdr_write_phyreg(pi, 0x402, trigger_bit);
    while (guard-- && (sdr_read_phyreg(pi, 0x403) & trigger_bit)) {
        udelay(5);
    }
    sdr_write_phyreg(pi, 0x400, orig_400);
    sdr_write_phyreg(pi, 0x19e, orig_19e);
}

/* ------------------------------------------------------------------------
 * Verified raw-IQ transmit sequence (checked with the chip's own TSSI power
 * detector and with real over-the-air replies).  What matters:
 *   - MAC suspended and BT-coex override held, like the vendor's tone code
 *   - the "cal" RX2TX/TX2RX RF-sequencer tables must be loaded (0x1d36cc);
 *     with the normal tables a forced RX2TX never enables the PA
 *   - SamplePlay must be running BEFORE the PHY's MAC-based DAC play is
 *     enabled, otherwise the sample path wedges silently at random
 *   - never write 0 to psm_phy_hdr_param (kills RX until WLC_DOWN/UP)
 * ---------------------------------------------------------------------- */
#define FW_SET_CAL_RFSEQ(pi, on)  ((void (*)(void *, uint32))(0x1d36cc | 1))((pi), (on))
#define FW_TXPWR_BY_INDEX(pi, i)  ((void (*)(void *, uint32, uint32))(0x1d76f6 | 1))((pi), 1, (i))
#define FW_BTCX_OVERRIDE_ON(pi)   ((void (*)(void *))(0x1e5f0c | 1))(pi)
#define FW_BTCX_OVERRIDE_OFF(pi)  ((void (*)(void *))(0x1e5f4e | 1))(pi)

static void
sdr_play_start(struct phy_info *pi, uint32 start, uint32 n)
{
    W_REG(pi->sh->osh, &pi->regs->PHYREF_SamplePlayStartPtr, (uint16)start);
    W_REG(pi->sh->osh, &pi->regs->PHYREF_SamplePlayStopPtr, (uint16)(start + n));
    W_REG(pi->sh->osh, &pi->regs->PHYREF_SampleCollectPlayCtrl, (1u << 9));
    wlc_phy_runsamples_acphy(pi, (uint16)n, 1, 0, 0, 1);
}

static void
sdr_play_stop(struct phy_info *pi)
{
    W_REG(pi->sh->osh, &pi->regs->PHYREF_SampleCollectPlayCtrl, 0);
    sdr_write_phyreg(pi, 0x471, 0x0002u);
    sdr_force_rfseq(pi, 0x0002u);
}

/* ------------------------------------------------------------------------
 * 802.15.4 on the raw sample path.  All helpers below run with the PHY register
 * lock held (sdr_hold / sdr_release).  The MAC is suspended only while transmitting:
 * with it suspended the sample collector drops a word about every thousand.
 *
 * Template RAM is 48K words (0x0000..0xBFFF; higher addresses alias):
 *     0 ..  8063  Imm-ACK waveform, 20 MS/s: 3 silent + 22 frame symbols.  Its first
 *                 15 symbols (4800 words) are prepared once; the rest is written
 *                 while it plays, so the MAC FIFO at 6528..7195 cannot spoil it.
 *  8192 .. 49148  receive ring, and (never at the same time) transmit ring
 * ---------------------------------------------------------------------- */
#define SYM_WORDS     320u            /* 16 us at 20 MS/s */
#define ACK_LEAD      3u
#define ACK_STATIC    (ACK_LEAD + 12u)
#define ACK_SYMS      (ACK_LEAD + 22u)
#define TXR_START     8192u
#define TXR_SYMS      128u            /* 40,960 words */
#define TX_LEAD       6u
#define RXT_PI        rx_pi
static struct phy_info *rx_pi;
static struct wlc_info *rx_wlc;
static uint8 ack_ready, ack_pq;

#define RX_PTR(w)  wreg32(&RXT_PI->regs->tplatewrptr, (w) << 2)
#define RX_DATA()  rreg32(&RXT_PI->regs->tplatewrdata)
#define RX_CUR()   ((uint32)rreg16(&RXT_PI->regs->PHYREF_SampleCollectCurPtr))
#define RX_LOCALS  volatile uint32 *rxl_p = (volatile uint32 *)&RXT_PI->regs->tplatewrptr; \
                   volatile uint32 *rxl_d = (volatile uint32 *)&RXT_PI->regs->tplatewrdata
#define RXL_PTR(w) (*rxl_p = (w) << 2)
#define RXL_DATA() (*rxl_d)
#define RX_NOW()   rreg32(&RXT_PI->regs->tsf_timerlow)
#include "rx154.h"
static struct rx154 rx;

static struct phy_info *
sdr_hold(struct wlc_info *wlc, uint32 chanspec)
{
    set_scansuppress(wlc, 1);
    set_mpc(wlc, 0);
    if (chanspec && (uint16)chanspec != (uint16)wlc->band->pi->radio_chanspec) set_chanspec(wlc, (uint16)chanspec);
    rx_pi = wlc->band->pi;
    rx_wlc = wlc;
    wlc_phyreg_enter(rx_pi);
    return rx_pi;
}

static void
sdr_release(struct wlc_info *wlc)
{
    (void)wlc;
    wlc_phyreg_exit(rx_pi);
}

/* one 802.15.4 symbol (or silence, sym > 15) at the current template RAM position */
static void
tx_symbol(uint32 sym, uint8 *pq)
{
    volatile uint32 *dr = (volatile uint32 *)&rx_pi->regs->tplatewrdata;
    uint32 k, j, chips;
    if (sym > 15u) {
        for (k = 0; k < SYM_WORDS; k++) *dr = 0;
        return;
    }
    chips = ieee802154_pn_chips[sym];
    for (k = 0; k < 16u; k++, chips >>= 2) {
        uint32 ci = chips & 1u, cq = (chips >> 1) & 1u;
        const uint32 *e = ieee802154_lut_even[((uint32)*pq << 1) | ci];
        const uint32 *o = ieee802154_lut_odd[(ci << 1) | cq];
        for (j = 0; j < 20u; j += 2u) *dr = e[j];
        for (j = 0; j < 20u; j += 2u) *dr = o[j];
        *pq = (uint8)cq;
    }
}

static uint32
ppdu_symbol(const uint8 *psdu, uint32 len, uint32 i)
{
    uint32 n = i >> 1, b;
    if (n >= len + 6u) return 16u;
    b = (n < 4u) ? 0u : (n == 4u) ? 0xA7u : (n == 5u) ? len : psdu[n - 6u];
    return (i & 1u) ? (b >> 4) : (b & 15u);
}

static void
ack_prepare(void)
{
    static const uint8 none[5] = { 0 };
    uint32 i;
    uint8 pq = 0;
    if (ack_ready) return;
    RX_PTR(0u);
    for (i = 0; i < ACK_STATIC; i++) tx_symbol(i < ACK_LEAD ? 16u : ppdu_symbol(none, 5u, i - ACK_LEAD), &pq);
    ack_pq = pq;
    ack_ready = 1;
}

static uint8 ant_held;

/* Bluetooth shares the antenna; taking it can wait 3.5-5 ms for BT to finish.  Far too slow
 * for an ACK, so it is taken once per ioctl and held. */
static void
ant_take(void)
{
    if (ant_held) return;
    wlc_suspend_mac_and_wait(rx_wlc);
    FW_BTCX_OVERRIDE_ON(rx_pi);
    wlc_enable_mac(rx_wlc);
    ant_held = 1;
}

static void
ant_give(void)
{
    if (ant_held) FW_BTCX_OVERRIDE_OFF(rx_pi);
    ant_held = 0;
}

static void
play_on(uint32 power)
{
    wlc_suspend_mac_and_wait(rx_wlc);
    wlc_phy_stay_in_carriersearch_acphy(rx_pi, 1);
    wlc_phy_txpwrctrl_enable_acphy(rx_pi, 0);
    FW_TXPWR_BY_INDEX(rx_pi, power);
    FW_SET_CAL_RFSEQ(rx_pi, 1);
}

static void
play_off(void)
{
    sdr_play_stop(rx_pi);
    wlc_phy_stopplayback_acphy(rx_pi);
    FW_SET_CAL_RFSEQ(rx_pi, 0);
    wlc_phy_txpwrctrl_enable_acphy(rx_pi, 1);
    wlc_phy_stay_in_carriersearch_acphy(rx_pi, 0);
    wlc_enable_mac(rx_wlc);
}

/* start a 20 MS/s play; returns the TSF time the first sample left */
static uint32
play_go(uint32 start, uint32 n)
{
    uint32 t = RX_NOW();
    sdr_play_start(rx_pi, start, n);
    sdr_write_phyreg(rx_pi, 0x471, 0x0001u);
    return t;
}

static void
wait_until(uint32 t)
{
    while ((int32)(RX_NOW() - t) < 0) { }
}

/* Does this transmission get out?
 *
 * Every WLC_UP leaves the transmitter's clocks in a random relation to each other.  In about half
 * of the cases all frames get out; in the others a third or none of them, and nothing reports it.
 * But it can be seen: what leaks into the receiver while transmitting pins the samples to the
 * positive limit (Q = 127) in a good radio start.  In a bad one it is the negative limit in most
 * transmissions.  (Measured with a device that acknowledges; see docs/HARDWARE-NOTES.md.)
 * The collector can run at the same time as the player, so record a little and look. */
#define WATCH_RAM   30000u              /* behind the waveform of a short frame */
static uint16 watch_a, watch_b;

static void
watch_start(void)
{
    watch_a = sdr_read_phyreg(rx_pi, 0x19e);
    watch_b = sdr_read_phyreg(rx_pi, 0x16b);
    sdr_write_phyreg(rx_pi, 0x19e, watch_a | 0x0002u);
    sdr_write_phyreg(rx_pi, 0x16b, watch_b | 0x2000u);
    wreg16(&rx_pi->regs->PHYREF_SampleCollectPlayPtrHigh, 0);
    wreg16(&rx_pi->regs->PHYREF_SampleCollectStartPtr, WATCH_RAM);
    wreg16(&rx_pi->regs->PHYREF_SampleCollectStopPtr, WATCH_RAM + 15999u);
    sdr_write_phyreg(rx_pi, 0x467, 0x0021u);
    wreg16(&rx_pi->regs->PHYREF_SampleCollectPlayCtrl, 0x0301u);
}

static int32                                     /* average Q, about 200 us after the start */
watch_end(void)
{
    int32 q = 0, n = 0;
    uint32 i, w;
    sdr_write_phyreg(rx_pi, 0x467, 0);
    sdr_write_phyreg(rx_pi, 0x16b, watch_b);
    sdr_write_phyreg(rx_pi, 0x19e, watch_a);
    RX_PTR(WATCH_RAM + 6000u);
    for (i = 0; i < 40u; i++) {
        w = RX_DATA();
        if (RX_IS_FLAG(w)) continue;
        q += rx_s8(w >> 8);
        n++;
    }
    return n ? q / n : 0;
}

static void
sdr_tx154(const uint8 *psdu, uint32 len, uint32 power, int watch, uint32 *out)
{
    uint32 n = TX_LEAD + (6u + len) * 2u + 1u, i, pre, t0, t1, late = 0;
    uint8 pq = 0;

    t0 = RX_NOW();
    /* writing a symbol takes ~24 us and playing it 16 us, so half up front is plenty */
    pre = n / 2u + 8u;
    if (pre > n) pre = n;
    if (pre > TXR_SYMS) pre = TXR_SYMS;
    RX_PTR(TXR_START);
    for (i = 0; i < pre; i++) tx_symbol(i < TX_LEAD ? 16u : ppdu_symbol(psdu, len, i - TX_LEAD), &pq);
    play_on(power);
    t1 = play_go(TXR_START, TXR_SYMS * SYM_WORDS);
    if (watch) watch_start();
    RX_PTR(TXR_START + (pre % TXR_SYMS) * SYM_WORDS);
    for (; i < n; i++) {
        if (i >= TXR_SYMS) {
            if ((i % TXR_SYMS) == 0u) RX_PTR(TXR_START);
            wait_until(t1 + (i - TXR_SYMS + 5u) * 16u);      /* slot must have been played */
        }
        tx_symbol(i < TX_LEAD ? 16u : ppdu_symbol(psdu, len, i - TX_LEAD), &pq);
        if ((int32)(RX_NOW() - (t1 + i * 16u)) > 0) late++;
    }
    wait_until(t1 + n * 16u);
    out[5] = watch ? (uint32)watch_end() : 0u;
    play_off();
    out[0] = RX_NOW() - t1;
    out[1] = t1 - t0;
    out[2] = late;
    out[3] = n * SYM_WORDS;
}

/* Imm-ACK; t_end = when the received frame ended.  Returns us from then to our preamble. */
static uint32
sdr_ack154(uint8 fcf0, uint8 seq, uint32 power, uint32 t_end)
{
    uint8 a[5], pq = ack_pq;
    uint16 crc;
    uint32 i, t1;
    a[0] = fcf0; a[1] = 0; a[2] = seq;
    crc = crc16_802154(a, 3u);
    a[3] = (uint8)crc; a[4] = (uint8)(crc >> 8);
    play_on(power);
    wait_until(t_end + 192u - ACK_LEAD * 16u);
    t1 = play_go(0u, ACK_SYMS * SYM_WORDS);
    RX_PTR(ACK_STATIC * SYM_WORDS);
    for (i = 12u; i < 22u; i++) tx_symbol(ppdu_symbol(a, 5u, i), &pq);
    wait_until(t1 + ACK_SYMS * 16u - 2u);
    play_off();
    return t1 + ACK_LEAD * 16u - t_end;
}

static void
rx_stop(uint16 a, uint16 b)
{
    wreg16(&rx_pi->regs->PHYREF_SampleCollectPlayCtrl, 0);
    sdr_write_phyreg(rx_pi, 0x467, 0);
    sdr_write_phyreg(rx_pi, 0x16b, b);
    sdr_write_phyreg(rx_pi, 0x19e, a);
    wlc_phy_stay_in_carriersearch_acphy(rx_pi, 0);
}

/* A silent play.  Afterwards the collector may well use its other format.  160 us. */
static void
rx_flip(void)
{
    if (!ack_ready) {                            /* (the ACK waveform begins with silence) */
        uint8 pq = 0;
        RX_PTR(0u);
        tx_symbol(16u, &pq);
    }
    play_on(127u);
    play_go(0u, SYM_WORDS);
    udelay(2);
    play_off();
}

/* Start collecting and find out in which format the samples arrive (see rx154.h).
 * If there is time, the plain format is preferred: it has no difficult cases.
 * Returns the number of attempts; 0 = no samples at all, the host must restart the radio. */
static int
rx_start(uint16 *a, uint16 *b, int hurry)
{
    uint32 k, i, m, flags, same;
    for (k = 1u; k <= 8u; k++) {
        wlc_phy_stay_in_carriersearch_acphy(rx_pi, 1);
        *a = sdr_read_phyreg(rx_pi, 0x19e);
        *b = sdr_read_phyreg(rx_pi, 0x16b);
        sdr_write_phyreg(rx_pi, 0x19e, *a | 0x0002u);
        sdr_write_phyreg(rx_pi, 0x16b, *b | 0x2000u);
        wreg16(&rx_pi->regs->PHYREF_SampleCollectPlayPtrHigh, 0);
        wreg16(&rx_pi->regs->PHYREF_SampleCollectStartPtr, RXW_START);
        wreg16(&rx_pi->regs->PHYREF_SampleCollectStopPtr, RXW_START + RXW_LEN - 1u);   /* inclusive */
        sdr_write_phyreg(rx_pi, 0x467, 0x0021u);
        wreg16(&rx_pi->regs->PHYREF_SampleCollectPlayCtrl, 0x0101u);
        udelay(4);
        RX_PTR(RXW_START + 4u);
        for (i = 0, flags = 0, same = 0; i < 16u; i++) {
            m = RX_DATA();
            if ((m >> 16) == (m & 0xFFFFu)) same++;
            if (m != 0u && RX_IS_FLAG(m)) flags++;
        }
        m = RX_CUR() - RXW_START;
        if (m - 60u < 2000u) {                   /* it is moving */
            rx.ph = 0;
            rx.packed = (same < 16u);
            rx.wide = !rx.packed;                /* a guess if packed; the receiver will see */
            rx.dlen = rx.wide ? RXD_WIDE : RXD_WEAK;
            if (!rx.packed || (flags >= 4u && (hurry || k > 4u))) return (int)k;
        }
        rx_stop(*a, *b);
        rx_flip();
    }
    return 0;
}

/* ours = {panid | short << 16, ext addr as on air (2 words)} */
static int
rx_for_us(const uint8 *f, uint32 len, const uint32 *ours, int *unicast)
{
    uint32 dm = (f[1] >> 2) & 3u, i;
    const uint8 *x = (const uint8 *)&ours[1];
    *unicast = 0;
    if (dm == 0u) return (f[0] & 7u) != 2u;
    if (len < 9u) return 0;
    if (!(f[3] == 0xFFu && f[4] == 0xFFu) &&
        (f[3] != (uint8)ours[0] || f[4] != (uint8)(ours[0] >> 8))) return 0;
    if (dm == 2u) {
        if (f[5] == 0xFFu && f[6] == 0xFFu) return 1;
        *unicast = 1;
        return f[5] == (uint8)(ours[0] >> 16) && f[6] == (uint8)(ours[0] >> 24);
    }
    if (len < 15u) return 0;
    for (i = 0; i < 8u; i++) if (f[5u + i] != x[i]) return 0;
    *unicast = 1;
    return 1;
}

#define RXF_AUTOACK  1u
#define RXF_ALL      2u               /* no address filter */
#define RXF_WANTACK  4u               /* only return an ACK with sequence flags >> 24 */
#define RXF_COLLECT  8u               /* diagnostics: record samples, decode nothing */
#define TXF_WATCH    16u              /* transmit: report what leaks into the receiver */

/* 1 = frame in rx.buf, 0 = nothing, -1 = radio needs a restart.  info = {ack us, start tries, elapsed} */
static uint32 rx_t_start;
static int
sdr_rx154(uint32 listen_us, uint32 flags, const uint32 *ours, uint32 *info)
{
    uint16 a, b;
    uint32 t0, i;
    int got = 0, uni = 0;

    info[0] = 0;
    for (i = 0; i < sizeof(rx) / 4u; i++) ((uint32 *)&rx)[i] = 0;
    if (flags & RXF_AUTOACK) ack_prepare();
    info[1] = (uint32)rx_start(&a, &b, (flags & RXF_WANTACK) != 0u);
    if (info[1] == 0u) { info[2] = 0; return -1; }
    t0 = RX_NOW();
    rx_t_start = t0;
    if (flags & RXF_COLLECT) { udelay(listen_us); rx_stop(a, b); return 0; }        /* diagnostics: collect only */
    while (rx154_run(&rx, t0, listen_us)) {
        if (flags & RXF_WANTACK) {
            if ((rx.buf[0] & 7u) == 2u && rx.buf[2] == (uint8)(flags >> 24)) { got = 1; break; }
            continue;
        }
        if (rx_for_us(rx.buf, rx.len, ours, &uni) || (flags & RXF_ALL)) { got = 1; break; }
    }
    if (got && (flags & RXF_AUTOACK) && uni && (rx.buf[0] & 0x20u) && ((rx.buf[1] >> 4) & 3u) < 2u) {
        uint32 wr = rx_wpos(&rx);
        uint32 lag = (wr >= rx.d) ? wr - rx.d : wr + rx.dlen - rx.d;
        uint32 t_end = RX_NOW() - lag / 20u;
        rx_stop(a, b);
        /* MAC commands (data polls) get "frame pending": stay awake, we may have data */
        info[0] = sdr_ack154((uint8)(((rx.buf[0] & 7u) == 3u) ? 0x12u : 0x02u), rx.buf[2], (flags >> 8) & 0x7Fu, t_end);
    } else {
        rx_stop(a, b);
    }
    info[2] = RX_NOW() - t0;
    return got;
}

static int32
rx_dbm(void)
{
    uint32 e = rx.e_n ? rx.e_sum / rx.e_n : 0u, lg = 0;
    if (e < 8u) return -95;
    while (e >= 16u) { e >>= 1; lg++; }          /* e = 8..15 here: 6 dB per octave */
    return -90 + (int32)(lg * 6u) + (int32)(((e - 8u) * 3u) / 4u);
}

static uint32
rx_lqi(void)
{
    return rx.m_n ? (rx.m_sum * 255u) / (rx.m_n * 32u) : 0u;
}

int
wlc_ioctl_hook(struct wlc_info *wlc, int cmd, char *arg, int len, void *wlc_if)
{
    int ret = IOCTL_ERROR;
    argprintf_init(arg, len);

    switch (cmd) {
        case NEX_WRITE_TEMPLATE_RAM:
        {
            if (len >= 8) {
                uint32 *arg32 = (uint32 *) arg;
                uint32 offset = arg32[0];
                uint32 length = arg32[1];
                set_scansuppress(wlc, 1);
                set_mpc(wlc, 0);
                if (len >= 8 && length <= (uint32)len - 8u) {
                    wlc_bmac_write_template_ram(wlc->hw, offset, length, &arg32[2]);
                    ret = IOCTL_SUCCESS;
                }
            }
            break;
        }

        case NEX_READ_TEMPLATE_RAM:
        {
            if (len >= 8) {
                uint32 *arg32 = (uint32 *) arg;
                uint32 offset = arg32[0];
                uint32 length = arg32[1];
                uint32 words = length / 4u;
                uint32 i;
                struct phy_info *pi = wlc->band->pi;

                if (length <= (uint32)len) {
                    set_scansuppress(wlc, 1);
                    set_mpc(wlc, 0);
                    wlc_phyreg_enter(pi);
                    W_REG(pi->sh->osh, &pi->regs->tplatewrptr, offset);
                    for (i = 0; i < words; i++) {
                        arg32[i] = R_REG(pi->sh->osh, &pi->regs->tplatewrdata);
                    }
                    wlc_phyreg_exit(pi);
                    ret = IOCTL_SUCCESS;
                }
            }
            break;
        }

        case NEX_SDR_PHYREG_RW:
        {
            if (len >= 12) {
                uint32 *p = (uint32 *) arg;
                struct phy_info *pi = wlc->band->pi;
                set_scansuppress(wlc, 1);
                set_mpc(wlc, 0);
                if (p[0]) sdr_write_phyreg(pi, (uint16)p[1], (uint16)p[2]);
                p[0] = sdr_read_phyreg(pi, (uint16)p[1]);
                ret = IOCTL_SUCCESS;
            }
            break;
        }

        case NEX_SDR_D11REG_RW:
        {
            if (len >= 16) {
                uint32 *p = (uint32 *) arg;
                struct phy_info *pi = wlc->band->pi;
                uint8 *base = (uint8 *)pi->regs;
                set_scansuppress(wlc, 1);
                set_mpc(wlc, 0);
                wlc_phyreg_enter(pi);
                if (p[1] == 4u) {
                    if (p[0]) wreg32(base + p[2], p[3]);
                    p[0] = rreg32(base + p[2]);
                } else {
                    if (p[0]) wreg16(base + p[2], (uint16)p[3]);
                    p[0] = rreg16(base + p[2]);
                }
                wlc_phyreg_exit(pi);
                ret = IOCTL_SUCCESS;
            }
            break;
        }

        case NEX_SDR_SET_CHANSPEC:
        {
            if (len >= 8) {
                uint32 *p = (uint32 *) arg;
                struct phy_info *pi;
                set_scansuppress(wlc, 1);
                set_mpc(wlc, 0);
                if (p[0] != 0u) set_chanspec(wlc, (uint16)p[0]);
                pi = wlc->band->pi;
                wlc_phy_stay_in_carriersearch_acphy(pi, (int)p[1]);
                p[0] = (uint32)(uint16)pi->radio_chanspec;
                ret = IOCTL_SUCCESS;
            }
            break;
        }

        case NEX_SDR_TX_802154:
        /* in:  {chanspec, power, flags, len, ack_us, psdu[127]}; ack_us > 0: then wait for the ACK
         * out: {air us, prepare us, late symbols, samples, start tries | packed << 4 | us until
         *       listening << 8, got ACK, rssi, lqi, ack len, ack[]}
         * With TXF_WATCH (frames up to 15 bytes) "got ACK" is the average Q instead. */
        {
            uint32 *p = (uint32 *) arg;
            if (len >= 148 && p[3] >= 3u && p[3] <= 127u) {
                static uint8 f[128];
                uint32 n = p[3], ack_us = p[4], power = p[1], flags = p[2], info[3], i;
                int got = 0;
                for (i = 0; i < n; i++) f[i] = ((uint8 *)&p[5])[i];
                sdr_hold(wlc, p[0]);
                ant_take();
                sdr_tx154(f, n, power, (flags & TXF_WATCH) && n <= 15u, p);
                { uint32 te = RX_NOW();
                info[1] = 0;
                if (ack_us) got = sdr_rx154(ack_us, RXF_WANTACK | ((uint32)f[2] << 24) | (flags & RXF_COLLECT), NULL, info);
                p[4] = info[1] | (rx.packed << 4) | ((rx_t_start - te) << 8); }
                ant_give();
                sdr_release(wlc);
                if (!(flags & TXF_WATCH)) p[5] = (uint32)got;
                p[6] = (uint32)rx_dbm(); p[7] = rx_lqi(); p[8] = (got > 0) ? rx.len : 0u;
                for (i = 0; i < p[8]; i++) ((uint8 *)&p[9])[i] = rx.buf[i];
                ret = IOCTL_SUCCESS;
            }
            break;
        }

        case NEX_SDR_RX_STREAM:
        /* in:  {chanspec, listen_us, flags | ack power << 8, pan | short << 16, ext addr (2)}
         * out: {found, len, rssi, lqi, ack us, start tries, elapsed, overruns, chips,
         *       locks | sfds << 16, crc_bad | slips << 16, resync, bad_len, frame[128], bad frame[128]} */
        {
            uint32 *p = (uint32 *) arg;
            if (len >= 308) {
                uint32 ours[3], info[3], us = p[1], fl = p[2], i;
                int got;
                ours[0] = p[3]; ours[1] = p[4]; ours[2] = p[5];
                if (us > 100000u) us = 100000u;
                sdr_hold(wlc, p[0]);
                ant_take();
                got = sdr_rx154(us, fl, ours, info);
                ant_give();
                sdr_release(wlc);
                p[0] = (uint32)got; p[1] = (got > 0) ? rx.len : 0u; p[2] = (uint32)rx_dbm(); p[3] = rx_lqi();
                p[4] = info[0]; p[5] = info[1]; p[6] = info[2]; p[7] = rx.overruns; p[8] = rx.pos;
                p[9] = rx.locks | (rx.sfds << 16); p[10] = rx.crc_bad | (rx.slips << 16);
                p[11] = rx.resync; p[12] = rx.bad_len;
                for (i = 0; i < 128u; i++) { ((uint8 *)&p[13])[i] = rx.buf[i]; ((uint8 *)&p[45])[i] = rx.bad[i]; }
                ret = IOCTL_SUCCESS;
            }
            break;
        }

        case NEX_TEST_HOOK:               /* which firmware is this? */
        {
            argprintf("rpithread-1.0\n");
            ret = IOCTL_SUCCESS;
            break;
        }

        default:
            ret = wlc_ioctl(wlc, cmd, arg, len, wlc_if);
    }

    return ret;
}

__attribute__((at(0x20CD80, "", CHIP_VER_BCM43455c0, FW_VER_7_45_189)))
GenericPatch4(wlc_ioctl_hook, wlc_ioctl_hook + 1);
