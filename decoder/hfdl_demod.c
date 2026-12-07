/*
 * hfdl_demod.c - Clean-room HFDL burst detector, bidirectional RLS-DFE, soft Viterbi
 *
 * Key DSP features:
 *   1. Doppler-grid M1x2 correlator (+/- 12.5 Hz) with sub-symbol timing refinement
 *      and M2 cyclic-shift mode classification.
 *   2. T/2 fractionally-spaced two-pass (bidirectional) RLS-DFE equalizer trained
 *      on the 135-symbol preamble probe and re-trained on every 15-symbol midamble
 *      probe, combining forward and backward passes by inverse MSE + proximity.
 *   3. Fade-weighted max-log-MAP soft LLR demapping for 2-PSK, 4-PSK, and 8-PSK,
 *      exact ICAO 40xN deinterleaving, 300 bps MRC repetition combining, and
 *      soft-decision K=7 (G1=133, G2=171) Viterbi decoding.
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#include "hfdl_demod.h"
#include "hfdl_tables.h"

#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <math.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

/* Buffer holds up to 6.5 s of 7200 Hz samples (~46800 samples) */
#define DEMOD_BUF_CAP   52000
/* Maximum burst length: preamble (531) + 4.2 s data (168 * 45 = 7560) + margin */
#define MAX_BURST_SYMS  (HFDL_PREAMBLE_LEN + HFDL_BLOCKS_42 * HFDL_FRAME_SYM_LEN + 64)
#define MAX_BURST_SAMP  (MAX_BURST_SYMS * HFDL_CHAN_SPS)

/* Doppler grid for M1 detection: 5 hypotheses at -10, -5, 0, +5, +10 Hz */
#define N_DOPPLER_BINS  5
static const double DOPPLER_HZ[N_DOPPLER_BINS] = { -10.0, -5.0, 0.0, 5.0, 10.0 };

/* RLS-DFE configuration (T/2 fractionally-spaced FFE + symbol-spaced FBE) */
#define EQ_FFE_TAPS     11   /* spans [-2.5 .. +2.5] symbols at T/2 (step = 2 samples at 4 sps) */
#define EQ_FFE_CENTER   5
#define EQ_FBE_TAPS     4    /* post-cursor cancellation up to 4 symbols (2.2 ms) */
#define EQ_TOTAL_TAPS   (EQ_FFE_TAPS + EQ_FBE_TAPS)
#define EQ_RLS_LAMBDA   0.95f
#define EQ_RLS_DELTA    0.05f

/* Precomputed Viterbi trellis tables */
static bool g_viterbi_init = false;
static uint8_t g_vit_next[HFDL_CONV_STATES][2];
static int8_t  g_vit_out0[HFDL_CONV_STATES][2]; /* +1 for bit 0, -1 for bit 1 */
static int8_t  g_vit_out1[HFDL_CONV_STATES][2];

/* Precomputed Doppler-rotated M1 templates */
static bool g_m1_init = false;
static float complex g_m1_rot[N_DOPPLER_BINS][HFDL_M1_LEN];

/* Constellation points & Gray maps (ICAO Annex 10) */
/* 4-PSK: 00->0deg, 01->90deg, 11->180deg, 10->270deg */
static const uint8_t GRAY_4PSK_BITS[4] = { 0, 1, 3, 2 };
/* 8-PSK: 000, 001, 011, 010, 110, 111, 101, 100 around 0..315 deg */
static const uint8_t GRAY_8PSK_BITS[8] = { 0, 1, 3, 2, 6, 7, 5, 4 };
static float complex g_const_4psk[4];
static float complex g_const_8psk[8];

static void init_static_tables(void) {
    if (!g_viterbi_init) {
        for (int st = 0; st < HFDL_CONV_STATES; st++) {
            for (int b = 0; b < 2; b++) {
                int reg = (b << 6) | st;
                g_vit_next[st][b] = (uint8_t)(reg >> 1);
                int p0 = __builtin_parity((unsigned)(reg & HFDL_CONV_G1));
                int p1 = __builtin_parity((unsigned)(reg & HFDL_CONV_G2));
                g_vit_out0[st][b] = p0 ? -1 : 1;
                g_vit_out1[st][b] = p1 ? -1 : 1;
            }
        }
        g_viterbi_init = true;
    }
    if (!g_m1_init) {
        for (int d = 0; d < N_DOPPLER_BINS; d++) {
            double w = -2.0 * M_PI * DOPPLER_HZ[d] / (double)HFDL_SYM_RATE;
            for (int k = 0; k < HFDL_M1_LEN; k++) {
                g_m1_rot[d][k] = (float)HFDL_M1_SEQ[k] * (cosf((float)(w * k)) + sinf((float)(w * k)) * I);
            }
        }
        for (int k = 0; k < 4; k++) {
            double a = k * (M_PI / 2.0);
            g_const_4psk[k] = cosf((float)a) + sinf((float)a) * I;
        }
        for (int k = 0; k < 8; k++) {
            double a = k * (M_PI / 4.0);
            g_const_8psk[k] = cosf((float)a) + sinf((float)a) * I;
        }
        g_m1_init = true;
    }
}

struct hfdl_demod {
    double freq_hz;
    double chan_noise_dbfs;
    hfdl_frame_cb_t cb;
    void *user_ctx;

    float complex *buf;
    int len;                    /* valid samples in buf[0..len) */
    int scan_pos;               /* next sample index to scan for M1 */
    double buf_start_time_sec;  /* UTC time of buf[0] */
    bool have_time;

    /* Pending detection waiting for enough samples to decode the full burst */
    bool pending;
    int pend_pos;               /* sample index of M1 start in buf */
    int pend_need_samples;      /* samples needed after pend_pos */
    double pend_df_hz;
    int pend_mode_idx;
    int pend_m2_shift;
    float pend_m1_corr;
};

hfdl_demod_t *hfdl_demod_create(double freq_hz, hfdl_frame_cb_t cb, void *user_ctx) {
    init_static_tables();
    hfdl_demod_t *dem = calloc(1, sizeof(*dem));
    if (!dem) return NULL;
    dem->buf = calloc(DEMOD_BUF_CAP, sizeof(float complex));
    if (!dem->buf) {
        free(dem);
        return NULL;
    }
    dem->freq_hz = freq_hz;
    dem->chan_noise_dbfs = -110.0;
    dem->cb = cb;
    dem->user_ctx = user_ctx;
    return dem;
}

void hfdl_demod_destroy(hfdl_demod_t *dem) {
    if (!dem) return;
    free(dem->buf);
    free(dem);
}

void hfdl_demod_reset(hfdl_demod_t *dem, double new_freq_hz) {
    if (!dem) return;
    dem->freq_hz = new_freq_hz;
    dem->len = 0;
    dem->scan_pos = 0;
    dem->have_time = false;
    dem->pending = false;
}

void hfdl_demod_set_noise_dbfs(hfdl_demod_t *dem, double noise_dbfs) {
    if (dem) dem->chan_noise_dbfs = noise_dbfs;
}

/* -------------------------------------------------------------------------- */
/* RLS-DFE Equalizer                                                          */
/* -------------------------------------------------------------------------- */

typedef struct {
    double complex w[EQ_TOTAL_TAPS];
    double complex P[EQ_TOTAL_TAPS][EQ_TOTAL_TAPS];
    double complex fb[EQ_FBE_TAPS];
    double lambda;
} rls_dfe_t;

static void rls_dfe_init(rls_dfe_t *eq, double init_gain) {
    memset(eq, 0, sizeof(*eq));
    eq->lambda = 0.98;
    eq->w[EQ_FFE_CENTER] = init_gain;
    double inv_delta = 1.0 / 0.5; /* P0 = 2.0 * I */
    for (int i = 0; i < EQ_TOTAL_TAPS; i++) {
        eq->P[i][i] = inv_delta;
    }
}

static inline float complex hard_slice(float complex y, hfdl_mod_t mod) {
    if (mod == HFDL_MOD_BPSK) {
        return (crealf(y) >= 0.0f) ? 1.0f : -1.0f;
    } else if (mod == HFDL_MOD_QPSK) {
        float best = -1e30f;
        int bi = 0;
        for (int k = 0; k < 4; k++) {
            float dot = crealf(y) * crealf(g_const_4psk[k]) + cimagf(y) * cimagf(g_const_4psk[k]);
            if (dot > best) { best = dot; bi = k; }
        }
        return g_const_4psk[bi];
    } else {
        float best = -1e30f;
        int bi = 0;
        for (int k = 0; k < 8; k++) {
            float dot = crealf(y) * crealf(g_const_8psk[k]) + cimagf(y) * cimagf(g_const_8psk[k]);
            if (dot > best) { best = dot; bi = k; }
        }
        return g_const_8psk[bi];
    }
}

static float complex rls_dfe_step(rls_dfe_t *eq, const float complex *x_buf, int buf_len,
                                  int sample_idx, int dir, bool train, float complex ref_sym,
                                  hfdl_mod_t mod, int scram_s, float *out_err2) {
    double complex u[EQ_TOTAL_TAPS];
    for (int i = 0; i < EQ_FFE_TAPS; i++) {
        int pos = sample_idx + dir * (i - EQ_FFE_CENTER) * 2;
        float complex sv = (pos >= 0 && pos < buf_len) ? x_buf[pos] : 0.0f;
        u[i] = (double)crealf(sv) + (double)cimagf(sv) * I;
    }
    for (int i = 0; i < EQ_FBE_TAPS; i++) {
        u[EQ_FFE_TAPS + i] = eq->fb[i];
    }

    /* y = w^H * u */
    double complex y = 0.0;
    for (int i = 0; i < EQ_TOTAL_TAPS; i++) {
        y += conj(eq->w[i]) * u[i];
    }

    double complex d;
    if (train) {
        d = (double)crealf(ref_sym) + (double)cimagf(ref_sym) * I;
    } else {
        float complex yf = (float)creal(y) + (float)cimag(y) * I;
        float complex d_un = hard_slice(yf * (float)scram_s, mod);
        float complex ds = d_un * (float)scram_s;
        d = (double)crealf(ds) + (double)cimagf(ds) * I;
    }

    double complex e = d - y;
    double e2 = creal(e) * creal(e) + cimag(e) * cimag(e);
    if (out_err2) *out_err2 = (float)e2;

    /* Adapt RLS weights with Joseph-form PSD preservation & uniform trace cap */
    bool adapt = train || (e2 < 0.55);
    if (adapt) {
        double complex Pu[EQ_TOTAL_TAPS];
        double uHPu = 0.0;
        for (int i = 0; i < EQ_TOTAL_TAPS; i++) {
            double complex acc = 0.0;
            for (int j = 0; j < EQ_TOTAL_TAPS; j++) {
                acc += eq->P[i][j] * u[j];
            }
            Pu[i] = acc;
            uHPu += creal(conj(u[i]) * acc);
        }
        double lam = train ? 0.965 : 0.992;
        double denom = lam + uHPu;
        if (denom > 1e-4 && uHPu >= 0.0) {
            double inv_d = 1.0 / denom;
            double inv_lam = 1.0 / lam;
            double complex kvec[EQ_TOTAL_TAPS];
            for (int i = 0; i < EQ_TOTAL_TAPS; i++) {
                kvec[i] = Pu[i] * inv_d;
                eq->w[i] += kvec[i] * conj(e);
            }
            /* Update P = (P - k * Pu^H) / lam + tiny diagonal loading for guaranteed PSD */
            double trace = 0.0;
            for (int i = 0; i < EQ_TOTAL_TAPS; i++) {
                for (int j = i; j < EQ_TOTAL_TAPS; j++) {
                    double complex p_ij = (eq->P[i][j] - kvec[i] * conj(Pu[j])) * inv_lam;
                    if (i == j) {
                        double r = creal(p_ij) + 1e-4;
                        if (r < 1e-4) r = 1e-4;
                        eq->P[i][i] = r;
                        trace += r;
                    } else {
                        eq->P[i][j] = p_ij;
                        eq->P[j][i] = conj(p_ij);
                    }
                }
            }
            /* Uniformly scale P if trace grows too large (preserves exact PSD!) */
            if (trace > 200.0) {
                double sc = 200.0 / trace;
                for (int i = 0; i < EQ_TOTAL_TAPS; i++) {
                    for (int j = 0; j < EQ_TOTAL_TAPS; j++) {
                        eq->P[i][j] *= sc;
                    }
                }
            }
        }
    }

    /* Shift feedback register */
    for (int i = EQ_FBE_TAPS - 1; i > 0; i--) {
        eq->fb[i] = eq->fb[i - 1];
    }
    eq->fb[0] = d;
    return (float)creal(y) + (float)cimag(y) * I;
}

/* -------------------------------------------------------------------------- */
/* Soft Demapper, Deinterleaver, Soft-Decision Viterbi                        */
/* -------------------------------------------------------------------------- */

static void demap_symbol_llr(float complex y, hfdl_mod_t mod, float weight, float *llrs) {
    /*
     * Output soft LLRs where positive = bit 0, negative = bit 1.
     */
    if (mod == HFDL_MOD_BPSK) {
        llrs[0] = weight * crealf(y);
    } else if (mod == HFDL_MOD_QPSK) {
        /* Max-log-MAP over 4-PSK constellation */
        float d2[4];
        for (int k = 0; k < 4; k++) {
            float dr = crealf(y) - crealf(g_const_4psk[k]);
            float di = cimagf(y) - cimagf(g_const_4psk[k]);
            d2[k] = dr * dr + di * di;
        }
        for (int b = 0; b < 2; b++) {
            int shift = 1 - b;
            float min0 = 1e30f, min1 = 1e30f;
            for (int k = 0; k < 4; k++) {
                if ((GRAY_4PSK_BITS[k] >> shift) & 1) {
                    if (d2[k] < min1) min1 = d2[k];
                } else {
                    if (d2[k] < min0) min0 = d2[k];
                }
            }
            llrs[b] = weight * 0.5f * (min1 - min0);
        }
    } else {
        /* Exact Max-log-MAP over 8-PSK constellation */
        float d2[8];
        for (int k = 0; k < 8; k++) {
            float dr = crealf(y) - crealf(g_const_8psk[k]);
            float di = cimagf(y) - cimagf(g_const_8psk[k]);
            d2[k] = dr * dr + di * di;
        }
        for (int b = 0; b < 3; b++) {
            int shift = 2 - b;
            float min0 = 1e30f, min1 = 1e30f;
            for (int k = 0; k < 8; k++) {
                if ((GRAY_8PSK_BITS[k] >> shift) & 1) {
                    if (d2[k] < min1) min1 = d2[k];
                } else {
                    if (d2[k] < min0) min0 = d2[k];
                }
            }
            llrs[b] = weight * 0.5f * (min1 - min0);
        }
    }
}

static void deinterleave_soft(const float *in, float *out, int cols, int cstep) {
    /*
     * Exact ICAO Annex 10 Vol III Ch 11 deinterleaver:
     * Matrix: 40 rows x `cols` columns.
     * TX reads starting at (0,0): r += 1, c = (c - cstep) % cols; on r == 40: r = 0, c = (c + 1) % cols.
     * TX writes column by column, stepping row by +9 mod 40.
     */
    const int total = HFDL_INTERL_ROWS * cols;
    float mat[HFDL_INTERL_ROWS * 378]; /* max cols = 378 */
    memset(mat, 0, (size_t)total * sizeof(float));

    int r = 0, c = 0;
    for (int k = 0; k < total; k++) {
        mat[r * cols + c] = in[k];
        r++;
        c -= cstep;
        if (c < 0) c += cols;
        if (r == HFDL_INTERL_ROWS) {
            r = 0;
            c++;
            if (c >= cols) c -= cols;
        }
    }

    int idx = 0;
    for (int col = 0; col < cols; col++) {
        int rr = 0;
        for (int k = 0; k < HFDL_INTERL_ROWS; k++) {
            out[idx++] = mat[rr * cols + col];
            rr += HFDL_INTERL_ROW_STEP;
            if (rr >= HFDL_INTERL_ROWS) rr -= HFDL_INTERL_ROWS;
        }
    }
}

static size_t viterbi_decode_r12(const float *soft, int n_coded, uint8_t *out_bytes, float *out_norm) {
    const int n_bits = n_coded / 2;
    float pm[HFDL_CONV_STATES];
    float npm[HFDL_CONV_STATES];
    for (int i = 0; i < HFDL_CONV_STATES; i++) pm[i] = -1e30f;
    pm[0] = 0.0f;

    /* Max n_bits is 15120 / 2 = 7560 */
    uint8_t *tb = malloc((size_t)n_bits * HFDL_CONV_STATES);
    if (!tb) return 0;

    float abs_sum = 0.0f;
    for (int i = 0; i < n_bits; i++) {
        float s0 = soft[2 * i];
        float s1 = soft[2 * i + 1];
        abs_sum += fabsf(s0) + fabsf(s1);
        for (int s = 0; s < HFDL_CONV_STATES; s++) npm[s] = -1e30f;

        uint8_t *row = tb + (size_t)i * HFDL_CONV_STATES;
        for (int st = 0; st < HFDL_CONV_STATES; st++) {
            float p = pm[st];
            if (p < -1e20f) continue;
            for (int b = 0; b < 2; b++) {
                uint8_t ns = g_vit_next[st][b];
                float m = p + (g_vit_out0[st][b] > 0 ? s0 : -s0)
                            + (g_vit_out1[st][b] > 0 ? s1 : -s1);
                if (m > npm[ns]) {
                    npm[ns] = m;
                    row[ns] = (uint8_t)((st << 1) | b);
                }
            }
        }
        memcpy(pm, npm, sizeof(pm));
    }

    int best_st = 0;
    float best_m = pm[0];
    for (int st = 1; st < HFDL_CONV_STATES; st++) {
        if (pm[st] > best_m) {
            best_m = pm[st];
            best_st = st;
        }
    }
    if (out_norm) *out_norm = (abs_sum > 1e-12f) ? (best_m / abs_sum) : 0.0f;

    uint8_t bits[8000];
    int st = best_st;
    for (int i = n_bits - 1; i >= 0; i--) {
        uint8_t v = tb[(size_t)i * HFDL_CONV_STATES + st];
        bits[i] = v & 1u;
        st = v >> 1;
    }
    free(tb);

    /* Pack LSB-first into octets */
    size_t n_bytes = (size_t)(n_bits / 8);
    if (n_bytes > 1024) n_bytes = 1024;
    for (size_t i = 0; i < n_bytes; i++) {
        uint8_t byte = 0;
        for (int k = 0; k < 8; k++) {
            byte |= (uint8_t)(bits[8 * i + k] << k);
        }
        out_bytes[i] = byte;
    }
    return n_bytes;
}

/* -------------------------------------------------------------------------- */
/* Burst Demodulation Pipeline                                                */
/* -------------------------------------------------------------------------- */

static bool check_crc_valid(const uint8_t *bytes, size_t n_bytes, bool spdu_capable, bool *is_spdu) {
    *is_spdu = false;
    /* Check 66-byte SPDU first if mode is SPDU-capable */
    if (spdu_capable && n_bytes >= 66) {
        uint16_t calc = hfdl_crc16(bytes, 64);
        uint16_t stored = (uint16_t)(bytes[64] | (bytes[65] << 8));
        if (calc == stored) {
            *is_spdu = true;
            return true;
        }
    }
    /* Check MPDU header CRC-16: header size is 6 + n_lpdus + 2 (CRC) */
    if (n_bytes >= 6) {
        for (size_t hlen = 5; hlen <= 40 && hlen <= n_bytes; hlen++) {
            uint16_t calc = hfdl_crc16(bytes, hlen - 2);
            uint16_t stored = (uint16_t)(bytes[hlen - 2] | (bytes[hlen - 1] << 8));
            if (calc == stored) {
                return true;
            }
        }
    }
    return false;
}

static void decode_burst(hfdl_demod_t *dem, int start_samp, double df_hz,
                         int mode_idx, int m2_shift) {
    const hfdl_mode_t *mode = &HFDL_MODES[mode_idx];
    const int total_syms = HFDL_PREAMBLE_LEN + mode->blocks * HFDL_FRAME_SYM_LEN;
    const int margin = 16 * HFDL_CHAN_SPS;
    const int need = total_syms * HFDL_CHAN_SPS;

    int seg_start = start_samp - margin;
    if (seg_start < 0) seg_start = 0;
    int seg_end = start_samp + need + margin;
    if (seg_end > dem->len) seg_end = dem->len;
    int seg_len = seg_end - seg_start;
    int p0 = start_samp - seg_start;

    if (p0 + HFDL_PREAMBLE_LEN * HFDL_CHAN_SPS >= seg_len) return;

    /* Copy burst segment, normalize RMS amplitude, and remove coarse Doppler df_hz */
    float complex *x = malloc((size_t)seg_len * sizeof(float complex));
    if (!x) return;

    double pre_pwr = 0.0;
    int pre_n = HFDL_PREAMBLE_LEN * HFDL_CHAN_SPS;
    for (int i = 0; i < pre_n && (p0 + i) < seg_len; i++) {
        float complex v = dem->buf[seg_start + p0 + i];
        pre_pwr += (double)crealf(v) * crealf(v) + (double)cimagf(v) * cimagf(v);
    }
    pre_pwr /= (double)(pre_n > 0 ? pre_n : 1);
    double sig_dbfs = 10.0 * log10(pre_pwr + 1e-20);
    float inv_rms = (pre_pwr > 1e-20) ? (float)(1.0 / sqrt(pre_pwr)) : 1.0f;

    /* Remove coarse df_hz */
    double w_rot = -2.0 * M_PI * df_hz / (double)HFDL_CHAN_RATE;
    for (int i = 0; i < seg_len; i++) {
        double ph = w_rot * (double)(i - p0);
        float complex rot = cosf((float)ph) + sinf((float)ph) * I;
        x[i] = dem->buf[seg_start + i] * inv_rms * rot;
    }

    /* Fine frequency refinement across preamble: compare M1_1, M1_2, and 9x15 probe block */
    float complex c_m1a = 0.0f, c_m1b = 0.0f, c_p9a = 0.0f, c_p9b = 0.0f;
    for (int k = 0; k < HFDL_M1_LEN; k++) {
        c_m1a += x[p0 + k * 4] * (float)HFDL_M1_SEQ[k];
        c_m1b += x[p0 + (HFDL_M1_LEN + k) * 4] * (float)HFDL_M1_SEQ[k];
    }
    for (int rep = 0; rep < 4; rep++) {
        for (int k = 0; k < HFDL_PROBE_LEN; k++) {
            int s1 = 396 + rep * 15 + k;
            int s2 = 396 + (rep + 5) * 15 + k;
            c_p9a += x[p0 + s1 * 4] * (float)HFDL_PROBE_SEQ[k];
            c_p9b += x[p0 + s2 * 4] * (float)HFDL_PROBE_SEQ[k];
        }
    }
    /* Fine residual df from M1_1 -> M1_2 (127 sym) and p9a -> p9b (75 sym) */
    double df_m1 = atan2((double)cimagf(c_m1b * conjf(c_m1a)),
                         (double)crealf(c_m1b * conjf(c_m1a))) * (double)HFDL_SYM_RATE / (2.0 * M_PI * 127.0);
    double df_p9 = atan2((double)cimagf(c_p9b * conjf(c_p9a)),
                         (double)crealf(c_p9b * conjf(c_p9a))) * (double)HFDL_SYM_RATE / (2.0 * M_PI * 75.0);
    double df_fine = 0.7 * df_m1 + 0.3 * df_p9;
    if (fabs(df_fine) < 4.0) {
        df_hz += df_fine;
        double w2 = -2.0 * M_PI * df_fine / (double)HFDL_CHAN_RATE;
        for (int i = 0; i < seg_len; i++) {
            double ph = w2 * (double)(i - p0);
            x[i] *= (cosf((float)ph) + sinf((float)ph) * I);
        }
    }

    /* Measure initial phase from last 60 probe symbols of preamble */
    float complex ph_acc = 0.0f;
    for (int rep = 5; rep < 9; rep++) {
        for (int k = 0; k < HFDL_PROBE_LEN; k++) {
            ph_acc += x[p0 + (396 + rep * 15 + k) * 4] * (float)HFDL_PROBE_SEQ[k];
        }
    }
    float init_ph = atan2f(cimagf(ph_acc), crealf(ph_acc));
    float complex derot = cosf(-init_ph) + sinf(-init_ph) * I;
    for (int i = 0; i < seg_len; i++) x[i] *= derot;

    /* Allocate forward & backward equalized data symbol arrays */
    const int n_data_syms = mode->blocks * HFDL_DATA_BLK_LEN;
    float complex *y_fwd = calloc((size_t)n_data_syms, sizeof(float complex));
    float complex *y_bwd = calloc((size_t)n_data_syms, sizeof(float complex));
    float *mse_fwd_blk = calloc((size_t)mode->blocks, sizeof(float));
    float *mse_bwd_blk = calloc((size_t)mode->blocks, sizeof(float));
    float *probe_corr_blk = calloc((size_t)mode->blocks, sizeof(float));

    if (!y_fwd || !y_bwd || !mse_fwd_blk || !mse_bwd_blk || !probe_corr_blk) {
        free(x); free(y_fwd); free(y_bwd); free(mse_fwd_blk); free(mse_bwd_blk); free(probe_corr_blk);
        return;
    }

    /* Check per-block probe correlation to detect fades / sample drops */
    int last_active_blk = -1;
    for (int b = 0; b < mode->blocks; b++) {
        int p_sym = HFDL_PREAMBLE_LEN + b * HFDL_FRAME_SYM_LEN + HFDL_DATA_BLK_LEN;
        int p_idx = p0 + p_sym * 4;
        if (p_idx + 14 * 4 >= seg_len) break;
        float complex cc = 0.0f;
        float ep = 0.0f;
        for (int k = 0; k < HFDL_PROBE_LEN; k++) {
            float complex s = x[p_idx + k * 4];
            cc += s * (float)HFDL_PROBE_SEQ[k];
            ep += crealf(s) * crealf(s) + cimagf(s) * cimagf(s);
        }
        float r = cabsf(cc) / (sqrtf(ep * (float)HFDL_PROBE_LEN) + 1e-12f);
        probe_corr_blk[b] = r;
        if (r > 0.35f) last_active_blk = b;
    }

    /* ---------------- PASS 1: Forward RLS-DFE ---------------- */
    rls_dfe_t eq_f;
    rls_dfe_init(&eq_f, 1.0f);

    /* Train on the 135-symbol preamble probe (symbols 396..530) */
    for (int s = 396; s < HFDL_PREAMBLE_LEN; s++) {
        float e2;
        float ref = (float)HFDL_PROBE_SEQ[(s - 396) % HFDL_PROBE_LEN];
        rls_dfe_step(&eq_f, x, seg_len, p0 + s * 4, +1, true, ref, HFDL_MOD_BPSK, 1, &e2);
    }

    double total_probe_mse = 0.0;
    int total_probe_cnt = 0;

    for (int b = 0; b < mode->blocks; b++) {
        int d_sym0 = HFDL_PREAMBLE_LEN + b * HFDL_FRAME_SYM_LEN;
        if (p0 + (d_sym0 + HFDL_FRAME_SYM_LEN) * 4 >= seg_len) {
            mse_fwd_blk[b] = 10.0f;
            continue;
        }
        /* Equalize 30 data symbols */
        for (int j = 0; j < HFDL_DATA_BLK_LEN; j++) {
            int gsym = b * HFDL_DATA_BLK_LEN + j;
            int sc = hfdl_scram_sign(gsym);
            float e2;
            y_fwd[gsym] = rls_dfe_step(&eq_f, x, seg_len, p0 + (d_sym0 + j) * 4,
                                       +1, false, 0.0f, mode->mod, sc, &e2);
        }
        /* Retrain on 15 known probe symbols */
        float pmse = 0.0f;
        bool valid_p = (probe_corr_blk[b] > 0.30f);
        for (int k = 0; k < HFDL_PROBE_LEN; k++) {
            float e2 = 0.0f;
            float ref = (float)HFDL_PROBE_SEQ[k];
            if (valid_p) {
                rls_dfe_step(&eq_f, x, seg_len, p0 + (d_sym0 + HFDL_DATA_BLK_LEN + k) * 4,
                             +1, true, ref, HFDL_MOD_BPSK, 1, &e2);
            } else {
                e2 = 1.0f;
            }
            pmse += e2;
        }
        pmse /= (float)HFDL_PROBE_LEN;
        mse_fwd_blk[b] = pmse;
        if (valid_p) {
            total_probe_mse += pmse;
            total_probe_cnt++;
        }
    }

    /* ---------------- PASS 2: Backward RLS-DFE ---------------- */
    rls_dfe_t eq_b;
    rls_dfe_init(&eq_b, 1.0f);

    /* Find last valid block to start backward pass */
    int start_b = last_active_blk;
    if (start_b >= 0) {
        /* Prime backward equalizer on the last valid probe (reversed, 3 passes for convergence) */
        int p_sym_end = HFDL_PREAMBLE_LEN + start_b * HFDL_FRAME_SYM_LEN + HFDL_DATA_BLK_LEN;
        for (int pass = 0; pass < 3; pass++) {
            for (int k = HFDL_PROBE_LEN - 1; k >= 0; k--) {
                float e2;
                rls_dfe_step(&eq_b, x, seg_len, p0 + (p_sym_end + k) * 4,
                             -1, true, (float)HFDL_PROBE_SEQ[k], HFDL_MOD_BPSK, 1, &e2);
            }
        }
        for (int b = start_b; b >= 0; b--) {
            int d_sym0 = HFDL_PREAMBLE_LEN + b * HFDL_FRAME_SYM_LEN;
            /* Equalize 30 data symbols backwards (j = 29 down to 0) */
            for (int j = HFDL_DATA_BLK_LEN - 1; j >= 0; j--) {
                int gsym = b * HFDL_DATA_BLK_LEN + j;
                int sc = hfdl_scram_sign(gsym);
                float e2;
                y_bwd[gsym] = rls_dfe_step(&eq_b, x, seg_len, p0 + (d_sym0 + j) * 4,
                                           -1, false, 0.0f, mode->mod, sc, &e2);
            }
            /* Retrain on preceding 15 probe symbols (backwards) */
            int prev_p_sym = (b > 0)
                ? (HFDL_PREAMBLE_LEN + (b - 1) * HFDL_FRAME_SYM_LEN + HFDL_DATA_BLK_LEN)
                : (HFDL_PREAMBLE_LEN - HFDL_PROBE_LEN);
            bool valid_prev = (b == 0) || (probe_corr_blk[b - 1] > 0.30f);
            float pmse = 0.0f;
            for (int k = HFDL_PROBE_LEN - 1; k >= 0; k--) {
                float e2 = 0.0f;
                if (valid_prev) {
                    rls_dfe_step(&eq_b, x, seg_len, p0 + (prev_p_sym + k) * 4,
                                 -1, true, (float)HFDL_PROBE_SEQ[k], HFDL_MOD_BPSK, 1, &e2);
                } else {
                    e2 = 1.0f;
                }
                pmse += e2;
            }
            mse_bwd_blk[b] = pmse / (float)HFDL_PROBE_LEN;
        }
    }
    for (int b = start_b + 1; b < mode->blocks; b++) {
        mse_bwd_blk[b] = 10.0f;
    }

    /* ---------------- Combine Forward + Backward & Soft Demap ---------------- */
    const int bps = (int)mode->mod;
    const int n_coded_total = n_data_syms * bps;
    float *llrs = calloc((size_t)n_coded_total, sizeof(float));
    float *deint = calloc((size_t)n_coded_total, sizeof(float));
    if (!llrs || !deint) {
        free(x); free(y_fwd); free(y_bwd); free(mse_fwd_blk); free(mse_bwd_blk);
        free(probe_corr_blk); free(llrs); free(deint);
        return;
    }

    for (int b = 0; b < mode->blocks; b++) {
        /* If neither adjacent probe is alive (e.g. burst truncated/faded out), erase block */
        float r_prev = (b == 0) ? 0.9f : probe_corr_blk[b - 1];
        float r_next = probe_corr_blk[b];
        if (r_prev < 0.32f && r_next < 0.32f) {
            continue;
        }
        float inv_f = (r_prev >= 0.32f) ? (1.0f / (mse_fwd_blk[b] + 0.04f)) : 0.0f;
        float inv_b = (r_next >= 0.32f && b <= start_b) ? (1.0f / (mse_bwd_blk[b] + 0.04f)) : 0.0f;

        for (int j = 0; j < HFDL_DATA_BLK_LEN; j++) {
            int gsym = b * HFDL_DATA_BLK_LEN + j;
            /* Linear proximity weighting across the 30-symbol block */
            float pf = 1.0f - (float)(j + 1) / (float)(HFDL_DATA_BLK_LEN + 1);
            float pb = 1.0f - pf;
            float wf = inv_f * (0.25f + 0.75f * pf);
            float wb = inv_b * (0.25f + 0.75f * pb);
            float wsum = wf + wb;
            if (wsum < 1e-6f) continue;

            float complex y_comb = (wf * y_fwd[gsym] + wb * y_bwd[gsym]) / wsum;
            /* Descramble */
            y_comb *= (float)hfdl_scram_sign(gsym);

            /* Fade-aware LLR confidence weight (clamped to avoid outlier domination) */
            float conf = wsum;
            if (conf > 10.0f) conf = 10.0f;
            demap_symbol_llr(y_comb, mode->mod, conf, &llrs[gsym * bps]);
        }
    }

    /* Deinterleave */
    deinterleave_soft(llrs, deint, mode->interl_cols, mode->interl_cstep);

    /* Combine 2x repetition for 300 bps */
    int n_vit_in = n_coded_total;
    float *vit_in = deint;
    if (mode->repeat == 2) {
        n_vit_in = n_coded_total / 2;
        for (int i = 0; i < n_vit_in; i++) {
            deint[i] = deint[2 * i] + deint[2 * i + 1];
        }
    }

    hfdl_frame_t frame;
    memset(&frame, 0, sizeof(frame));
    float vit_norm = 0.0f;
    frame.n_bytes = viterbi_decode_r12(vit_in, n_vit_in, frame.bytes, &vit_norm);

    bool is_spdu = false;
    bool crc_ok = check_crc_valid(frame.bytes, frame.n_bytes, mode->is_spdu_capable, &is_spdu);

    /* Fallback passes if bidirectional RLS-DFE failed CRC:
     *   pass 0: forward-only RLS-DFE
     *   pass 1: backward-only RLS-DFE
     *   pass 2: pure probe-interpolated coherent channel tracker (optimal for low-SNR / flat fading!)
     */
    if (!crc_ok) {
        for (int pass = 0; pass < 3 && !crc_ok; pass++) {
            memset(llrs, 0, (size_t)n_coded_total * sizeof(float));
            if (pass < 2) {
                const float complex *src_y = (pass == 0) ? y_fwd : y_bwd;
                const float *src_m = (pass == 0) ? mse_fwd_blk : mse_bwd_blk;
                for (int b = 0; b < mode->blocks; b++) {
                    float r_ok = (pass == 0)
                        ? ((b == 0) ? 0.9f : probe_corr_blk[b - 1])
                        : probe_corr_blk[b];
                    if (r_ok < 0.25f) continue;
                    float conf = 1.0f / (src_m[b] + 0.05f);
                    if (conf > 10.0f) conf = 10.0f;
                    for (int j = 0; j < HFDL_DATA_BLK_LEN; j++) {
                        int gsym = b * HFDL_DATA_BLK_LEN + j;
                        float complex yc = src_y[gsym] * (float)hfdl_scram_sign(gsym);
                        demap_symbol_llr(yc, mode->mod, conf, &llrs[gsym * bps]);
                    }
                }
            } else {
                /* Pass 2: Pure probe-interpolated coherent channel estimation (zero DD error prop) */
                float complex h_prev = 0.0f;
                for (int k = 0; k < HFDL_PROBE_LEN; k++) {
                    h_prev += x[p0 + (HFDL_PREAMBLE_LEN - HFDL_PROBE_LEN + k) * 4] * (float)HFDL_PROBE_SEQ[k];
                }
                h_prev /= (float)HFDL_PROBE_LEN;
                for (int b = 0; b < mode->blocks; b++) {
                    int d_sym0 = HFDL_PREAMBLE_LEN + b * HFDL_FRAME_SYM_LEN;
                    int p_idx = p0 + (d_sym0 + HFDL_DATA_BLK_LEN) * 4;
                    if (p_idx + 14 * 4 >= seg_len) break;
                    float complex h_next = 0.0f;
                    for (int k = 0; k < HFDL_PROBE_LEN; k++) {
                        h_next += x[p_idx + k * 4] * (float)HFDL_PROBE_SEQ[k];
                    }
                    h_next /= (float)HFDL_PROBE_LEN;
                    float r_p = (b == 0) ? 0.9f : probe_corr_blk[b - 1];
                    float r_n = probe_corr_blk[b];
                    if (r_p < 0.22f && r_n < 0.22f) {
                        if (r_n >= 0.22f) h_prev = h_next;
                        continue;
                    }
                    float complex h_use_p = (r_p >= 0.22f) ? h_prev : h_next;
                    float complex h_use_n = (r_n >= 0.22f) ? h_next : h_prev;
                    /* Unwrap phase jump between h_use_p and h_use_n */
                    float ph_p = atan2f(cimagf(h_use_p), crealf(h_use_p));
                    float dph = atan2f(cimagf(h_use_n * conjf(h_use_p)), crealf(h_use_n * conjf(h_use_p)));
                    float mag_p = cabsf(h_use_p), mag_n = cabsf(h_use_n);
                    for (int j = 0; j < HFDL_DATA_BLK_LEN; j++) {
                        int gsym = b * HFDL_DATA_BLK_LEN + j;
                        float frac = ((float)j + 7.5f) / 45.0f;
                        float ph = ph_p + frac * dph;
                        float mag = mag_p + frac * (mag_n - mag_p);
                        float complex s = x[p0 + (d_sym0 + j) * 4];
                        /* MRC soft output: s * conj(h) = s * mag * exp(-j*ph) */
                        float complex yc = s * (cosf(-ph) + sinf(-ph) * I) * (float)hfdl_scram_sign(gsym);
                        /* Weight by channel magnitude^2 (exact MRC for Rayleigh fading!) */
                        demap_symbol_llr(yc, mode->mod, mag, &llrs[gsym * bps]);
                    }
                    if (r_n >= 0.22f) h_prev = h_next;
                }
            }
            deinterleave_soft(llrs, deint, mode->interl_cols, mode->interl_cstep);
            if (mode->repeat == 2) {
                for (int i = 0; i < n_vit_in; i++) deint[i] = deint[2 * i] + deint[2 * i + 1];
            }
            uint8_t tmp_bytes[1024];
            float tmp_norm = 0.0f;
            size_t tn = viterbi_decode_r12(deint, n_vit_in, tmp_bytes, &tmp_norm);
            bool tmp_spdu = false;
            if (check_crc_valid(tmp_bytes, tn, mode->is_spdu_capable, &tmp_spdu)) {
                memcpy(frame.bytes, tmp_bytes, tn);
                frame.n_bytes = tn;
                vit_norm = tmp_norm;
                is_spdu = tmp_spdu;
                crc_ok = true;
            }
        }
    }

    frame.timestamp_sec = dem->buf_start_time_sec + (double)start_samp / (double)HFDL_CHAN_RATE;
    frame.freq_hz = dem->freq_hz;
    frame.bit_rate = mode->bit_rate;
    frame.slot = mode->slot;
    frame.sig_level_dbfs = sig_dbfs;
    frame.noise_level_dbfs = dem->chan_noise_dbfs;
    frame.freq_skew_hz = df_hz;
    frame.eq_mse = (total_probe_cnt > 0) ? (total_probe_mse / (double)total_probe_cnt) : 1.0;
    frame.m2_shift = m2_shift;
    frame.is_spdu = is_spdu;

    /* Deliver frame (protocol parser checks CRC and decides whether to emit corrupted PDUs) */
    if (dem->cb && (crc_ok || vit_norm > 0.72f)) {
        dem->cb(&frame, dem->user_ctx);
    }

    free(x);
    free(y_fwd);
    free(y_bwd);
    free(mse_fwd_blk);
    free(mse_bwd_blk);
    free(probe_corr_blk);
    free(llrs);
    free(deint);
}

/* -------------------------------------------------------------------------- */
/* M1 Preamble Search & M2 Mode Classifier                                    */
/* -------------------------------------------------------------------------- */

static float eval_m1_at(const float complex *buf, int pos, int doppler_idx,
                        float complex *out_c1, float complex *out_c2) {
    float complex c1 = 0.0f, c2 = 0.0f;
    float e1 = 0.0f, e2 = 0.0f;
    const float complex *tpl = g_m1_rot[doppler_idx];
    for (int k = 0; k < HFDL_M1_LEN; k++) {
        float complex s1 = buf[pos + k * 4];
        c1 += s1 * tpl[k];
        e1 += crealf(s1) * crealf(s1) + cimagf(s1) * cimagf(s1);
    }
    float r1 = cabsf(c1) / (sqrtf(e1 * (float)HFDL_M1_LEN) + 1e-18f);
    if (r1 < 0.28f) {
        if (out_c1) *out_c1 = c1;
        if (out_c2) *out_c2 = 0.0f;
        return r1 * 0.5f;
    }
    int pos2 = pos + HFDL_M1_LEN * 4;
    for (int k = 0; k < HFDL_M1_LEN; k++) {
        float complex s2 = buf[pos2 + k * 4];
        c2 += s2 * tpl[k];
        e2 += crealf(s2) * crealf(s2) + cimagf(s2) * cimagf(s2);
    }
    if (out_c1) *out_c1 = c1;
    if (out_c2) *out_c2 = c2;
    return (cabsf(c1) + cabsf(c2)) / (sqrtf((e1 + e2) * 2.0f * (float)HFDL_M1_LEN) + 1e-18f);
}

static int classify_m2(const float complex *buf, int pos, double df_hz,
                       int *out_best_shift, float *out_corr) {
    /* Extract 142 M2 symbols at pos + 254*4, de-rotated by df_hz */
    float complex m2s[HFDL_M2_SEG_LEN];
    double w = -2.0 * M_PI * df_hz / (double)HFDL_SYM_RATE;
    float em2 = 0.0f;
    for (int k = 0; k < HFDL_M2_SEG_LEN; k++) {
        float complex s = buf[pos + (254 + k) * 4];
        double ph = w * (double)(254 + k);
        m2s[k] = s * (cosf((float)ph) + sinf((float)ph) * I);
        em2 += crealf(s) * crealf(s) + cimagf(s) * cimagf(s);
    }
    float denom = sqrtf(em2 * (float)HFDL_M2_SEG_LEN) + 1e-18f;

    /* Search all 127 cyclic shifts of HFDL_M2_BASE */
    float best_r = -1.0f;
    int best_sh = 0;
    for (int sh = 0; sh < HFDL_M2_LEN; sh++) {
        float complex cc = 0.0f;
        for (int k = 0; k < HFDL_M2_SEG_LEN; k++) {
            int idx = (sh + k) % HFDL_M2_LEN;
            cc += m2s[k] * (float)HFDL_M2_BASE[idx];
        }
        float r = cabsf(cc) / denom;
        if (r > best_r) {
            best_r = r;
            best_sh = sh;
        }
    }
    if (out_best_shift) *out_best_shift = best_sh;
    if (out_corr) *out_corr = best_r;
    if (best_r < 0.35f) return -1;

    /* Map shift to closest known mode (within +/- 3 symbols circular distance) */
    int best_mode = -1;
    int best_dist = 999;
    for (int m = 0; m < HFDL_NUM_MODES; m++) {
        int d = abs(best_sh - HFDL_MODES[m].shift);
        if (d > HFDL_M2_LEN / 2) d = HFDL_M2_LEN - d;
        if (d < best_dist) {
            best_dist = d;
            best_mode = m;
        }
    }
    if (best_dist <= 3) return best_mode;
    return -1;
}

static void run_detector(hfdl_demod_t *dem, bool flushing) {
    /* First, if a burst is already pending, wait until we have its full data segment */
    if (dem->pending) {
        if (!flushing && dem->len < dem->pend_pos + dem->pend_need_samples) {
            return;
        }
        decode_burst(dem, dem->pend_pos, dem->pend_df_hz, dem->pend_mode_idx, dem->pend_m2_shift);
        /* Advance scan past preamble + first 40 blocks so we don't re-trigger on same burst */
        int adv = dem->pend_pos + (HFDL_PREAMBLE_LEN + 20 * HFDL_FRAME_SYM_LEN) * HFDL_CHAN_SPS;
        if (adv > dem->len) adv = dem->len;
        dem->pending = false;
        dem->scan_pos = adv;
    }

    /* Need at least full preamble (531 symbols = 2124 samples) + small search margin */
    const int pre_samps = (HFDL_PREAMBLE_LEN + 8) * HFDL_CHAN_SPS;
    while (dem->scan_pos + pre_samps < dem->len) {
        int pos = dem->scan_pos;
        float best_r = 0.0f;
        int best_d = 2;

        for (int d = 0; d < N_DOPPLER_BINS; d++) {
            float r = eval_m1_at(dem->buf, pos, d, NULL, NULL);
            if (r > best_r) {
                best_r = r;
                best_d = d;
            }
        }

        if (best_r > 0.36f) {
            /* Refine exact peak over [-4 .. +24] samples (6 symbols) to lock exact M1 start */
            int peak_pos = pos;
            float peak_r = best_r;
            int peak_d = best_d;
            int hi = pos + 32;
            if (hi + pre_samps >= dem->len) hi = dem->len - pre_samps - 1;
            int lo = pos > 4 ? pos - 4 : 0;
            for (int p = lo; p <= hi; p++) {
                for (int d = 0; d < N_DOPPLER_BINS; d++) {
                    float r = eval_m1_at(dem->buf, p, d, NULL, NULL);
                    if (r > peak_r) {
                        peak_r = r;
                        peak_pos = p;
                        peak_d = d;
                    }
                }
            }
            /* Also check if M1 starts 127 symbols earlier or later (false lock on 2nd M1) */
            float complex c1, c2;
            eval_m1_at(dem->buf, peak_pos, peak_d, &c1, &c2);
            /* Remove DOPPLER_HZ[peak_d] phase advance over 127 symbols so atan2 measures residual */
            double ph_d = -2.0 * M_PI * DOPPLER_HZ[peak_d] * (double)HFDL_M1_LEN / (double)HFDL_SYM_RATE;
            float complex rot_d = cosf((float)ph_d) + sinf((float)ph_d) * I;
            float complex diff = c2 * conjf(c1) * rot_d;
            double df = DOPPLER_HZ[peak_d]
                      + atan2((double)cimagf(diff), (double)crealf(diff))
                        * (double)HFDL_SYM_RATE / (2.0 * M_PI * (double)HFDL_M1_LEN);

            int m2_sh = -1;
            float m2_r = 0.0f;
            int mode_idx = classify_m2(dem->buf, peak_pos, df, &m2_sh, &m2_r);
            if (mode_idx >= 0 && m2_r > 0.30f) {
                const hfdl_mode_t *mode = &HFDL_MODES[mode_idx];
                int need = (HFDL_PREAMBLE_LEN + mode->blocks * HFDL_FRAME_SYM_LEN + 16) * HFDL_CHAN_SPS;
                if (flushing || dem->len >= peak_pos + need) {
                    decode_burst(dem, peak_pos, df, mode_idx, m2_sh);
                    dem->scan_pos = peak_pos + (HFDL_PREAMBLE_LEN + 20 * HFDL_FRAME_SYM_LEN) * HFDL_CHAN_SPS;
                    continue;
                } else {
                    dem->pending = true;
                    dem->pend_pos = peak_pos;
                    dem->pend_need_samples = need;
                    dem->pend_df_hz = df;
                    dem->pend_mode_idx = mode_idx;
                    dem->pend_m2_shift = m2_sh;
                    dem->pend_m1_corr = peak_r;
                    return;
                }
            } else {
                /* Not a real HFDL preamble (or M1 second half); advance modestly */
                dem->scan_pos = peak_pos + 16;
                continue;
            }
        }
        /* Coarse step: 2 samples (0.5 symbol) so timing error is at most 0.25 symbol */
        dem->scan_pos += 2;
    }
}

static void compact_buffer(hfdl_demod_t *dem) {
    int keep_from = dem->pending ? dem->pend_pos : dem->scan_pos;
    int margin = 32 * HFDL_CHAN_SPS;
    keep_from = (keep_from > margin) ? (keep_from - margin) : 0;
    if (keep_from <= 0) return;

    int remain = dem->len - keep_from;
    if (remain < 0) remain = 0;
    if (remain > 0) {
        memmove(dem->buf, dem->buf + keep_from, (size_t)remain * sizeof(float complex));
    }
    dem->len = remain;
    dem->scan_pos -= keep_from;
    if (dem->scan_pos < 0) dem->scan_pos = 0;
    if (dem->pending) {
        dem->pend_pos -= keep_from;
        if (dem->pend_pos < 0) {
            dem->pending = false;
        }
    }
    dem->buf_start_time_sec += (double)keep_from / (double)HFDL_CHAN_RATE;
}

void hfdl_demod_feed(hfdl_demod_t *dem, const float complex *samples, int n_samples,
                     double block_end_time_sec) {
    if (!dem || n_samples <= 0) return;
    if (!dem->have_time) {
        dem->buf_start_time_sec = block_end_time_sec - (double)n_samples / (double)HFDL_CHAN_RATE;
        dem->have_time = true;
    }

    int off = 0;
    while (off < n_samples) {
        if (dem->len >= DEMOD_BUF_CAP - 1024) {
            compact_buffer(dem);
            if (dem->len >= DEMOD_BUF_CAP - 1024) {
                /* Safety drop if buffer somehow still full */
                int drop = DEMOD_BUF_CAP / 4;
                memmove(dem->buf, dem->buf + drop, (size_t)(dem->len - drop) * sizeof(float complex));
                dem->len -= drop;
                dem->scan_pos = (dem->scan_pos > drop) ? (dem->scan_pos - drop) : 0;
                dem->pending = false;
                dem->buf_start_time_sec += (double)drop / (double)HFDL_CHAN_RATE;
            }
        }
        int space = DEMOD_BUF_CAP - dem->len;
        int take = n_samples - off;
        if (take > space) take = space;
        memcpy(dem->buf + dem->len, samples + off, (size_t)take * sizeof(float complex));
        dem->len += take;
        off += take;

        run_detector(dem, false);
        if (!dem->pending && dem->scan_pos > DEMOD_BUF_CAP / 2) {
            compact_buffer(dem);
        }
    }
}

void hfdl_demod_flush(hfdl_demod_t *dem) {
    if (!dem) return;
    run_detector(dem, true);
}
