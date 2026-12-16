// SPDX-License-Identifier: GPL-3.0-only
/* 802.15.4 receiver for the BCM43455's SampleCollect stream (tap 0x21).
 * Portable: the firmware and tests/rx154_sim.c both compile this file.
 *
 * The collector records 40 MS/s in one of two formats, decided by the clock phase in which the
 * last transmission happened to end:
 *
 *   plain    one sample per word, the same in both halves.  40 Mwords/s.
 *   packed   data and flag words take turns: D F0 D F1 D F2 D F3 ...  D = two 8-bit I/Q samples,
 *            F = counter << 30 | overflow bits << 21.
 *
 * The collector silently leaves out every word that is zero.  In the packed format that is F0,
 * unless the signal is so strong that it overflows 8 bits.  So packed data has two layouts:
 *
 *   weak     F1 D F2 D F3 D D     7 words for 8 samples, 35 Mwords/s
 *   strong   F1 D F2 D F3 D F0 D  8 words for 8 samples, 40 Mwords/s ("wide", like plain)
 *
 * and changes from one to the other when a strong signal begins or ends.
 *
 * Position is kept in "data words" (1 dw = 2 samples, 1 chip = 10 dw).
 * The signal sits at -2 MHz; stepping exactly one chip (0.5 us) aliases it to DC.
 *
 * Clock quirk (measured against 802.11b beacons): the writer's clock is 961/960 of the
 * sample clock, so every 15376 samples its FIFO runs dry and 16 samples are repeated.
 * Timing is steady in between, so from the jump on every chip is found 8 dw later.  The first
 * jump of a listening window has to be searched for, which is slow (20 us, and decoding has
 * next to no time to spare).  All others follow at a fixed distance and cost nothing.
 */
#ifndef RX154_H
#define RX154_H

/* MAC FIFO writes were seen in words 6528..7195, so stay above 8192 */
#define RXW_START 8192u
#define RXW_LEN   40950u              /* 7 * 5850, and even */
#define RXD_WEAK  23400u              /* ring length in data words: 4 * 5850 ... */
#define RXD_WIDE  20475u              /* ... or 40950 / 2 */
#define RX_SLIP_PERIOD 7688u          /* 15376 samples */
#define RX_SLIP_STEP   8              /* 16 samples */
#define RX_BACKLOG 1000u              /* 50 us */
#define RX_E_ON   28                  /* |I|+|Q| over 2 samples that counts as signal */

struct rx154 {
    uint32 d;                         /* next chip position */
    uint32 at;                        /* the same, but counted on instead of wrapping round */
    uint32 slip_at, slip_known;       /* where (in terms of `at`) the next jump is */
    uint32 poor;                      /* symbols in a row that matched badly */
    uint32 packed;                    /* stream format: has flag words */
    uint32 wide;                      /* 2 words per data word: plain, or packed and strong */
    uint32 ph;                        /* weak: where groups start, 0..6; wide: first data word */
    uint32 dlen;                      /* RXD_WEAK or RXD_WIDE */
    int32 pi, pq;                     /* previous chip */
    uint32 inv;                       /* spectrum seen inverted (symbols ^ 8) */
    uint32 pos;                       /* chips processed (statistics) */
    uint32 e_sum, e_n;                /* signal strength */
    uint32 m_sum, m_n;                /* chip matches, for LQI */
    uint32 locks, sfds, crc_bad, slips, resync, overruns;
    uint32 len;
    uint32 bad_len;
    uint8 buf[128];
    uint8 bad[128];
};

/* A single flag word may be left out or kept against the rule.  Landing on one instead of data
 * is harmless if we take the next word (the pointer auto-increments): 2 samples off at most. */
#define RX_IS_FLAG(a) (((a) & 0x1FFFFFu) == 0u)

static inline int32 rx_s8(uint32 v) { return (int32)(signed char)(v & 0xFFu); }

static inline uint32
rx_word(struct rx154 *r, uint32 d)
{
    static const uint8 off[4] = { 1, 3, 5, 6 };
    uint32 w = r->ph + (r->wide ? d * 2u : (d >> 2) * 7u + off[d & 3u]);
    return (w >= RXW_LEN) ? (w - RXW_LEN) : w;
}

/* Bus cost on the chip: pointer write 66 ns, read 150 ns, write+read 291 ns.  One chip
 * must take well under 500 ns, so read one data word (2 samples) per chip. */
static inline void
rx_pair(struct rx154 *r, uint32 d, int32 *bi, int32 *bq)
{
    uint32 a;
    RX_PTR(RXW_START + rx_word(r, d));
    a = RX_DATA();
    if (RX_IS_FLAG(a)) a = RX_DATA();
    *bi = rx_s8(a) + rx_s8(a >> 16);
    *bq = rx_s8(a >> 8) + rx_s8(a >> 24);
}

static inline uint32
rx_add(const struct rx154 *r, uint32 d, int32 n)
{
    int32 x = (int32)d + n;
    if (x >= (int32)r->dlen) x -= (int32)r->dlen;
    if (x < 0) x += (int32)r->dlen;
    return (uint32)x;
}

/* move the position by n data words */
static inline void
rx_move(struct rx154 *r, int32 n)
{
    r->d = rx_add(r, r->d, n);
    r->at += (uint32)n;
}

static inline int32
rx_energy(const struct rx154 *r)
{
    return (r->pi < 0 ? -r->pi : r->pi) + (r->pq < 0 ? -r->pq : r->pq);
}

/* next n (<= 32) chips as phase-rotation bits, oldest in the lowest used bit, newest in bit 31 */
static uint32
rx_chips(struct rx154 *r, uint32 n, uint32 sr)
{
    static const uint8 step[4] = { 18, 17, 17, 18 };     /* words per chip alternate 17/18 */
    const uint32 s0 = r->wide ? 20u : step[r->d & 3u], s1 = r->wide ? 20u : 35u - s0;
    uint32 w = rx_word(r, r->d), i;
    int32 pi = r->pi, pq = r->pq;
    RX_LOCALS;

    if (w + n * 20u + 20u < RXW_LEN) {
        /* send the next address right after each read: the bus works while we compute */
        RXL_PTR(RXW_START + w);
        for (i = 0; i < n; i++) {
            uint32 a = RXL_DATA();
            int32 bi, bq;
            if (RX_IS_FLAG(a)) a = RXL_DATA();
            w += (i & 1u) ? s1 : s0;
            RXL_PTR(RXW_START + w);
            bi = rx_s8(a) + rx_s8(a >> 16);
            bq = rx_s8(a >> 8) + rx_s8(a >> 24);
            sr = (sr >> 1) | ((bq * pi - bi * pq > 0) ? 0x80000000u : 0u);
            pi = bi; pq = bq;
        }
    } else {
        uint32 d = r->d;
        for (i = 0; i < n; i++) {
            int32 bi, bq;
            rx_pair(r, d, &bi, &bq);
            d = rx_add(r, d, 10);
            sr = (sr >> 1) | ((bq * pi - bi * pq > 0) ? 0x80000000u : 0u);
            pi = bi; pq = bq;
        }
    }
    r->pi = pi; r->pq = pq;
    rx_move(r, (int32)(n * 10u));
    return sr;
}

/* the writer's position in data words */
static inline uint32
rx_wpos(const struct rx154 *r)
{
    uint32 wr = RX_CUR() - RXW_START;
    if (wr >= RXW_LEN) wr = 0;
    wr = (wr >= r->ph) ? wr - r->ph : wr + RXW_LEN - r->ph;
    return r->wide ? (wr >> 1) : (wr / 7u) * 4u;
}

/* Wait until `need` data words are buffered; 0 = deadline passed.  While there is plenty to
 * do the clock is not even looked at (a bus access), so endless loops must do it themselves. */
static uint32
rx_wait(struct rx154 *r, uint32 need, uint32 t0, uint32 limit_us)
{
    while (1) {
        uint32 wd = rx_wpos(r), av;
        av = (wd >= r->d) ? wd - r->d : wd + r->dlen - r->d;
        if (av > r->dlen - 900u) {     /* we are just ahead of, or lapped by, the writer */
            if (av > r->dlen - 450u) av = 0;      /* locking on may step 350 ahead */
            else { r->overruns++; rx_move(r, (int32)av - 400); return r->dlen; }
        }
        if (av >= need) return av;
        if (RX_NOW() - t0 >= limit_us) return 0;
    }
}

/* The flag words are not where they should be.  Find out where they are and follow. */
static void
rx_align(struct rx154 *r)
{
    static const uint8 idx[7] = { 0, 0, 0, 1, 1, 2, 3 };
    uint32 w = rx_word(r, r->d), from, m, i, flags = 0;

    if (w < 8u || w + 24u > RXW_LEN) return;             /* next time */
    from = w - 4u;
    RX_PTR(RXW_START + from);
    for (i = 0; i < 18u; i++) {
        m = RX_DATA();
        if (RX_IS_FLAG(m)) flags |= 1u << i;
    }
    m = flags & 0xFFFFu;
    if (m == 0x5555u || m == 0xAAAAu) {                  /* every other word: wide */
        uint32 on_flag = (flags >> 4) & 1u;
        if (!r->wide) {
            r->wide = 1; r->dlen = RXD_WIDE;
            r->d = w >> 1; r->ph = w & 1u;
            if (on_flag) r->ph ^= 1u;
        } else if (on_flag) {                            /* one was left out: the rest moved up */
            r->ph = r->ph ? r->ph - 1u : RXW_LEN - 1u;
        }
        r->resync++;
        return;
    }
    for (i = 0; i < 7u; i++) {                           /* groups of seven: weak */
        if (((flags >> i) & 0x6FFu) != 0x295u) continue; /* 1 0 1 0 1 0 0 1 (?) 1 0 ... */
        if (r->wide) {
            r->wide = 0; r->dlen = RXD_WEAK;
            r->ph = (from + i) % 7u;
            w = (w >= r->ph) ? w - r->ph : w + RXW_LEN - r->ph;
            r->d = (w / 7u) * 4u + idx[w % 7u];
        } else {
            uint32 ph = (from + i) % 7u;                 /* to the nearest phase */
            int32 by = (int32)ph - (int32)r->ph;
            if (by > 3) r->d = rx_add(r, r->d, -4);
            if (by < -3) r->d = rx_add(r, r->d, 4);
            r->ph = ph;
        }
        r->resync++;
        return;
    }
}

/* Cheap test whether we still know the layout.  `odd` should alternate between calls:
 * looking at one fixed place would never notice a change whose period divides the distance. */
static void
rx_check_phase(struct rx154 *r, uint32 odd)
{
    uint32 w, m;
    if (!r->packed) return;
    if (r->wide) {
        w = rx_word(r, r->d) + 1u;                       /* a flag, whatever its number */
    } else {
        w = ((r->d >> 2) + (odd ? 1u : 0u)) * 7u + r->ph;         /* F1 */
    }
    if (w >= RXW_LEN) w -= RXW_LEN;
    RX_PTR(RXW_START + w);
    m = RX_DATA();
    if (!RX_IS_FLAG(m) || (!r->wide && (m >> 30) != 1u)) rx_align(r);
}

static inline uint32
rx_match(uint32 a, uint32 b)
{
    return 32u - popcnt32(a ^ b);
}

static uint8
rx_best(uint32 chips, uint32 *m_out)
{
    uint32 s, bm = 0;
    uint8 bs = 0;
    for (s = 0; s < 8u; s++) {         /* symbols 8..15 are the complements of 0..7 */
        uint32 m = rx_match(chips, ieee802154_msk_dphi[s]);
        if (m > bm) { bm = m; bs = (uint8)s; }
        if (32u - m > bm) { bm = 32u - m; bs = (uint8)(s + 8u); }
        if (bm >= 27u) break;          /* other symbols are at least 12 chips away */
    }
    *m_out = bm;
    return bs;
}

/* the next 32 chips, stepping over the jump if it is known to be among them */
static uint32
rx_symbol_chips(struct rx154 *r)
{
    uint32 k, sr;
    if (!r->slip_known) return rx_chips(r, 32u, 0u);
    while ((int32)(r->slip_at - r->at) < 0) r->slip_at += RX_SLIP_PERIOD;
    k = r->slip_at - r->at;
    if (k >= 320u) return rx_chips(r, 32u, 0u);
    k = (k + 9u) / 10u;
    sr = rx_chips(r, k, 0u);
    rx_move(r, RX_SLIP_STEP);
    r->slips++;
    return rx_chips(r, 32u - k, sr);
}

/* Symbol `s` matched only `m` chips: did the signal jump within it?  Try the chips from each
 * position on one chip later (that is the known jump), then one earlier (a wrong guess the
 * other way).  On success the position is corrected and *s, *m are improved. */
static void
rx_find_slip(struct rx154 *r, uint32 sr, uint8 *s, uint32 *m)
{
    const uint32 d0 = r->d, at0 = r->at;
    const int32 pi0 = r->pi, pq0 = r->pq;
    uint32 alt, j, m2, way = 0, where = 0, bm = *m, dir;
    uint8 bs = *s;

    alt = rx_chips(r, 1u, sr);                           /* signal one chip later */
    for (dir = 1u; dir <= 2u && bm < 29u; dir++) {
        /* a jump in the middle fits best with the right symbol even if it is elsewhere */
        uint8 s2 = rx_best((sr & 0xFFFFu) | (alt & 0xFFFF0000u), &m2);
        uint32 ref = ieee802154_msk_dphi[s2];
        if (m2 > bm + 2u) { bm = m2; bs = s2; way = dir; where = 16u; }
        for (j = 0; j < 32u && bm < 29u; j += 4u) {
            uint32 lo = (1u << j) - 1u;
            m2 = rx_match((sr & lo) | (alt & ~lo), ref);
            if (m2 > bm + (way == dir ? 0u : 2u)) { bm = m2; bs = s2; way = dir; where = j; }
        }
        alt = sr << 1;                                   /* or one chip earlier */
    }
    r->d = d0; r->at = at0; r->pi = pi0; r->pq = pq0;
    if (way == 0u) return;
    if (!r->slip_known || *m < 22u) {
        r->slip_known = (way == 1u && bm >= 28u);
        r->slip_at = at0 - 320u + where * 10u + RX_SLIP_PERIOD;
    }
    r->slips++;
    r->poor = 0;
    *s = bs; *m = bm;
    rx_move(r, (way == 1u) ? RX_SLIP_STEP : -RX_SLIP_STEP);
    rx_pair(r, rx_add(r, r->d, -10), &r->pi, &r->pq);
}

/* decode one symbol; 0x100 = ran out of time */
static uint32
rx_symbol(struct rx154 *r, uint32 t0, uint32 limit_us)
{
    uint32 sr, m;
    uint8 s;

    if (!rx_wait(r, 345u, t0, limit_us)) return 0x100u;
    if (!(r->pos & 32u)) rx_check_phase(r, r->pos & 64u);              /* every other symbol is enough */
    sr = rx_symbol_chips(r);
    s = rx_best(sr, &m);
    /* Once we know where the jumps are, a single poor match is just noise.  Two in a row mean
     * that the sender's clock has drifted away from ours, which the same step corrects. */
    r->poor = (m < 28u) ? r->poor + 1u : 0u;
    if (m < 22u || (m < 28u && (!r->slip_known || r->poor >= 2u))) rx_find_slip(r, sr, &s, &m);
    r->e_sum += (uint32)rx_energy(r); r->e_n++;
    r->m_sum += m; r->m_n++;
    r->pos += 32u;
    return (uint32)(r->inv ? (s ^ 8u) : s);
}

/* The last 32 chips matched `ref`; find the best sampling instant around them. */
static uint32
rx_refine(struct rx154 *r, uint32 ref)
{
    const uint32 end = r->d;
    uint32 best_m = 0;
    int32 best = 0, best_off = 0, off, bi, bq;
    for (off = -4; off <= 4; off += 2) {
        uint32 d = rx_add(r, end, off - 170), i, m = 0;
        int32 pi, pq, acc = 0;
        rx_pair(r, d, &pi, &pq);
        for (i = 16u; i < 32u; i++) {
            int32 c;
            d = rx_add(r, d, 10);
            rx_pair(r, d, &bi, &bq);
            c = bq * pi - bi * pq;
            pi = bi; pq = bq;
            if (!((ref >> i) & 1u)) c = -c;
            acc += c >> 2;
            if (c > 0) m++;
        }
        if (acc > best) { best = acc; best_off = off; best_m = m; }
    }
    rx_move(r, best_off);
    return best_m;
}

/* returns 1 with a CRC-valid frame in r->buf/r->len, 0 at the deadline */
static int
rx154_run(struct rx154 *r, uint32 t0, uint32 limit_us)
{
    const uint32 p0 = ieee802154_msk_dphi[0];
    uint32 cur, old, quiet, i, s, av, odd = 0;

idle:
    while (1) {
        if (RX_NOW() - t0 >= limit_us) return 0;
        av = rx_wait(r, 120u, t0, limit_us);
        if (!av) return 0;
        rx_check_phase(r, odd ^= 1u);
        for (i = 0; av >= 120u && i < 100u; av -= 40u, i++) {
            rx_pair(r, r->d, &r->pi, &r->pq);
            rx_move(r, 40);
            if (rx_energy(r) >= RX_E_ON) goto active;
        }
    }

active:
    quiet = 0; cur = 0;
    for (i = 0; ; i = 1) {
        uint32 k, m, m1;
        if (RX_NOW() - t0 >= limit_us) return 0;
        av = rx_wait(r, 345u, t0, limit_us);
        if (!av) return 0;
        if (av > 345u + RX_BACKLOG) {
            /* Whatever kept us busy, a frame we start on this late is acknowledged too late.
             * Skip to the present; a preamble is long enough to miss its beginning. */
            rx_move(r, (int32)av - 345);
            i = 0;
        }
        rx_check_phase(r, odd ^= 1u);
        old = cur;
        cur = rx_chips(r, 32u, 0u);
        if (rx_energy(r) >= RX_E_ON) quiet = 0;
        else if (++quiet >= 3u) goto idle;
        if (i == 0u) continue;
        if (rx_match(cur, old) < 18u) continue;      /* noise does not repeat itself */
        /* the preamble repeats symbol 0: try all 32 rotations, normal and mirrored */
        for (k = 0; k < 32u; k++) {
            uint32 pat = (k == 0u) ? p0 : ((p0 << k) | (p0 >> (32u - k)));
            m = rx_match(cur, pat);
            if (m < 22u && m > 10u) continue;
            m1 = rx_match(old, pat);
            if (m >= 22u && m + m1 >= 46u) r->inv = 0;
            else if (m <= 10u && m + m1 <= 18u) { r->inv = 1; pat = ~pat; }
            else continue;
            r->locks++;
            if (rx_refine(r, pat) < 13u) break;
            rx_move(r, (int32)(k * 10u));                   /* next symbol starts k chips on */
            goto locked;
        }
    }

locked:
    if (!rx_wait(r, 345u, t0, limit_us)) return 0;
    rx_pair(r, rx_add(r, r->d, -10), &r->pi, &r->pq);
    r->e_sum = r->e_n = r->m_sum = r->m_n = 0;
    for (i = 0; i < 9u; i++) {
        s = rx_symbol(r, t0, limit_us);
        if (s == 0x100u) return 0;
        if (s == 7u) break;
        if (s != 0u) goto active;
    }
    if (i == 9u) goto active;
    s = rx_symbol(r, t0, limit_us);
    if (s == 0x100u) return 0;
    if (s != 0xAu) goto active;
    r->sfds++;
    s = rx_symbol(r, t0, limit_us);
    if (s == 0x100u) return 0;
    i = rx_symbol(r, t0, limit_us);
    if (i == 0x100u) return 0;
    r->len = (s | (i << 4)) & 0x7Fu;
    if (r->len < 5u) goto active;
    for (i = 0; i < r->len; i++) {
        uint32 hi;
        /* a frame in progress may run past the listening deadline */
        s = rx_symbol(r, t0, limit_us + 5000u);
        if (s == 0x100u) return 0;
        hi = rx_symbol(r, t0, limit_us + 5000u);
        if (hi == 0x100u) return 0;
        r->buf[i] = (uint8)(s | (hi << 4));
    }
    {
        uint16 c = crc16_802154(r->buf, r->len - 2u);
        if (r->buf[r->len - 2u] == (uint8)c && r->buf[r->len - 1u] == (uint8)(c >> 8)) return 1;
    }
    r->crc_bad++;
    r->bad_len = r->len;
    for (i = 0; i < r->len; i++) r->bad[i] = r->buf[i];
    goto active;
}

#endif
