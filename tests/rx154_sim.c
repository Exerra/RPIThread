// SPDX-License-Identifier: GPL-3.0-only
/*
 * Desktop simulator for the receiver in firmware/rx154.h.
 *
 * Creates random frames as the chip's sample collector would record them: noise, frequency
 * offset, clock drift, the chip's clock quirk (16 samples repeated every 15,376), either of
 * the two storage formats, with words that are zero left out.  Every access to sample memory costs time while the writer keeps
 * going, so code that is too slow for the real chip fails here as well.
 *
 *   cc -O2 -o rx154_sim rx154_sim.c -lm
 *   ./rx154_sim [AMPLITUDE NOISE PPM COST LENGTH COUNT SIGN PLAIN]
 *
 * COST is the time of one bus access in ns (the real chip: 75), SIGN -1 mirrors the spectrum, PLAIN
 * 1 selects the "plain" format.  Exit code 0 if every frame was decoded.
 */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef unsigned int uint32;
typedef int int32;
typedef unsigned short uint16;
typedef unsigned char uint8;

#include "../firmware/ieee802154_lut.h"

static uint16 crc16_802154(const uint8 *d, uint32 n)
{
    uint16 c = 0;
    while (n--) {
        c ^= *d++;
        for (int b = 0; b < 8; b++) c = (c & 1) ? (c >> 1) ^ 0x8408 : c >> 1;
    }
    return c;
}

/* ---- the chip: a ring of RING words, filled as time goes by ---- */
#define RING_START 8192
#define RING       40950L
/* Calibrated on the chip, where one 16 us symbol takes about 15.8 us to decode, and a full
 * search for a chip slip (some 130 comparisons) another 20 us. */
#define LOOP_COST    0.31                /* us per pass of the innermost loop, without bus */
#define COMPARE_COST 0.15

static uint32 *stream;                   /* everything the collector will ever write */
static long stream_words;
static int *words_at;                    /* how many of them after n samples */
static long stream_samples;
static double now;                       /* us */
static double cost;                      /* us per bus access */
static long pointer;

static void spend(double us) { now += us; }

static uint32 popcnt32(uint32 x)
{
    spend(COMPARE_COST);
    return (uint32)__builtin_popcount(x);
}

static long written(void)
{
    long n = (long)(now * 40);
    return n < stream_samples ? words_at[n] : stream_words - 1;
}

static uint32 ring_read(void)
{
    spend(cost);
    long at = pointer++ - RING_START, last = written() - 1;
    if (at < 0 || at >= RING) return 0xdeadbeef;
    long word = last - (((last - at) % RING) + RING) % RING;       /* latest lap over `at` */
    return word < 0 ? 0 : stream[word];
}

#define RX_PTR(w)  (spend(cost), pointer = (long)(w))
#define RX_DATA()  ring_read()
#define RX_LOCALS
#define RXL_PTR    RX_PTR
#define RXL_DATA() (spend(LOOP_COST), ring_read())
#define RX_CUR()   (spend(cost), (uint32)(RING_START + written() % RING))
#define RX_NOW()   ((uint32)now)
#include "../firmware/rx154.h"

/* ---- the signal ---- */
static double uniform(void) { return rand() / (double)RAND_MAX; }

static double gauss(void)
{
    double u = (rand() + 1.0) / (RAND_MAX + 2.0), v = uniform();
    return sqrt(-2 * log(u)) * cos(2 * M_PI * v);
}

static uint8 to_s8(double v)
{
    v = rint(v);
    return (uint8)(int)(v > 127 ? 127 : v < -128 ? -128 : v);
}

static void rotate(double *i, double *q, double angle)
{
    double x = *i * cos(angle) - *q * sin(angle), y = *i * sin(angle) + *q * cos(angle);
    *i = x;
    *q = y;
}

struct options { double amp, noise, ppm; int sign; };

/* sample n of a frame whose first chip starts at `start`; both in 25 ns */
static void signal_at(double t, double start, const signed char *chip, int chips, double cfo,
                      double phase, const struct options *o, double *i, double *q)
{
    double u = (t - start) / (20.0 * (1 + o->ppm * 1e-6));
    *i = *q = 0;
    if (u < 0 || u >= chips + 1) return;
    for (int j = (int)u - 1; j <= (int)u; j++) {
        if (j < 0 || j >= chips) continue;
        double v = chip[j] * sin(M_PI * (u - j) / 2);
        if (j & 1) *q += v; else *i += v;
    }
    rotate(i, q, 2 * M_PI * (-2e6 + cfo) / 40e6 * t + phase);
    *i *= o->amp;
    *q *= o->amp * o->sign;
    if (o->sign < 0) rotate(i, q, 2 * M_PI * -4e6 / 40e6 * t);     /* mirrored, still at -2 MHz */
}

static uint32 word_of(uint8 (*s)[2])
{
    return s[0][0] | s[0][1] << 8 | s[1][0] << 16 | (uint32)s[1][1] << 24;
}

static void put(uint32 word)
{
    if (word) stream[stream_words++] = word;                       /* zeros are left out */
}

static void store(uint8 (*iq)[2], long samples, int plain)
{
    stream_words = 0;
    for (long n = 0; n < samples; n++) {
        words_at[n] = (int)stream_words;
        if (plain) {
            put((iq[n][0] | iq[n][1] << 8) * 0x10001u);
        } else if (n & 1) {
            uint32 w = word_of(iq + n - 1), flags = (uint32)((n >> 1) & 3) << 30;
            for (int k = 0; k < 32; k += 8) {
                int v = (signed char)(w >> k);
                if (v == 127 || v == -128) flags |= 1u << (21 + k / 8);
            }
            put(w);
            put(flags);
        }
    }
}

int main(int argc, char **argv)
{
    double arg[8] = { 40, 3, 0, 75, 127, 60, 1, 0 };
    for (int k = 1; k < argc && k <= 8; k++) arg[k - 1] = atof(argv[k]);
    struct options o = { arg[0], arg[1], arg[2], (int)arg[6] };
    int length = (int)arg[4], count = (int)arg[5], plain = (int)arg[7], ok = 0;
    uint32 slips = 0, resyncs = 0, overruns = 0;
    double lag = 0, worst = 0;
    cost = arg[3] / 1000;

    for (int f = 0; f < count; f++) {
        uint8 ppdu[140] = { 0, 0, 0, 0, 0xA7, (uint8)length };
        static signed char chip[140 * 64];
        srand(100 + f);
        for (int i = 0; i < length - 2; i++) ppdu[6 + i] = (uint8)rand();
        uint16 crc = crc16_802154(ppdu + 6, length - 2);
        ppdu[4 + length] = (uint8)crc;
        ppdu[5 + length] = crc >> 8;
        int chips = (6 + length) * 64;
        for (int i = 0; i < chips; i++) {
            int byte = ppdu[i / 64], sym = (i / 32) & 1 ? byte >> 4 : byte & 15;
            chip[i] = (ieee802154_pn_chips[sym] >> (i % 32)) & 1 ? 1 : -1;
        }

        double start = 8000 + 40000 * uniform(), cfo = (uniform() - 0.5) * 160e3, phase = 2 * M_PI * uniform();
        long samples = ((long)(start + chips * 20.02 + 60000)) & ~7L;
        long repeat = 4600 + rand() % 700;                         /* the chip's clock quirk */
        double behind = 0;
        uint8 (*iq)[2] = malloc(samples * 2);
        for (long n = 0; n < samples; n++) {
            double i, q;
            if (n == repeat) { behind += 16; repeat += 15376; }
            signal_at(n - behind, start, chip, chips, cfo, phase, &o, &i, &q);
            iq[n][0] = to_s8(i + o.noise * gauss());
            iq[n][1] = to_s8(q + o.noise * gauss());
        }
        stream_samples = samples;
        stream = malloc((samples + 8) * 4);
        words_at = malloc(samples * sizeof *words_at);
        store(iq, samples, plain);

        struct rx154 r;
        memset(&r, 0, sizeof r);
        r.packed = !plain;
        r.wide = plain;
        r.dlen = plain ? RXD_WIDE : RXD_WEAK;
        now = 6;
        if (rx154_run(&r, 0, (uint32)(samples / 40) - 60) && (int)r.len == length &&
            !memcmp(r.buf, ppdu + 6, length)) {
            ok++;
            double late = now - (start + chips * 20.0 * (1 + o.ppm * 1e-6)) / 40.0;
            lag += late;
            if (late > worst) worst = late;
        }
        slips += r.slips;
        resyncs += r.resync;
        overruns += r.overruns;
        free(stream);
        free(words_at);
        free(iq);
    }
    printf("%-6s amplitude %3.0f noise %3.0f %+4.0f ppm, bus %2.0f ns, length %3d sign %+d: %d/%d decoded, "
           "%u slips, %u resyncs, %u overruns, done %.0f us after the frame (worst %.0f)\n",
           plain ? "plain" : "packed", o.amp, o.noise, o.ppm, cost * 1000, length, o.sign, ok, count,
           slips, resyncs, overruns, ok ? lag / ok : 0, worst);
    return ok != count;
}
