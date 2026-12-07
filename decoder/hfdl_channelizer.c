/*
 * hfdl_channelizer.c - Overlap-save FFT wideband channelizer + RRC + noise floor
 *
 * Converts wideband IQ at arbitrary sample_rate to N narrowband complex streams
 * at exact 7200 Hz (4x 1800 baud) with Root-Raised-Cosine (alpha=0.31) matched
 * filtering and continuous per-channel noise-floor / RSSI tracking.
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#include "hfdl_channelizer.h"
#include "hfdl_tables.h"

#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <fftw3.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define N_CH_FFT     256
#define N_CH_OVERLAP 64
#define N_CH_HOP     (N_CH_FFT - N_CH_OVERLAP) /* 192 */
#define RESAMP_TAPS  16
#define RESAMP_HALF  (RESAMP_TAPS / 2)
#define NOISE_HIST   512

typedef struct {
    double freq_hz;
    int bin_center;             /* signed FFT bin offset in wideband FFT */
    double f_res_hz;            /* residual offset after bin shift */
    double bin_phase;           /* per-block phase correction for FFT bin shift */
    double bin_phase_inc;       /* -2*pi * (bin_center * n_hop) / n_in */
    double nco_phase;           /* continuous NCO phase (rad) */
    double nco_inc;             /* rad per narrowband sample */

    fftwf_complex *spec_buf;    /* N_CH_FFT */
    fftwf_complex *time_buf;    /* N_CH_FFT */
    fftwf_plan ifft_plan;

    /* Fractional resampler from fs_ch -> 7200 Hz */
    float complex hist[N_CH_HOP + RESAMP_TAPS];
    double resamp_pos;          /* fractional index into valid region */
    float complex out_buf[N_CH_HOP + 16];

    /* Power & noise floor tracker (20th percentile of recent blocks) */
    double blk_pwr_ring[NOISE_HIST];
    int blk_pwr_pos;
    int blk_pwr_count;
    double noise_dbfs;
    double power_dbfs;
    double peak_dbfs;
} chan_state_t;

struct hfdl_channelizer {
    double sample_rate;
    double centre_hz;
    double fs_ch;               /* intermediate narrowband rate = fs * N_CH_FFT / n_in */
    double resamp_step;         /* fs_ch / 7200.0 */

    int n_in;                   /* wideband FFT size (power of 2) */
    int n_overlap;              /* n_in / 4 */
    int n_hop;                  /* 3 * n_in / 4 */

    fftwf_complex *in_ring;     /* n_in */
    fftwf_complex *in_spec;     /* n_in */
    fftwf_plan fft_plan;
    int fill;                   /* samples currently buffered in hop region [0..n_hop) */

    float rrc_win[N_CH_FFT];    /* frequency-domain RRC response on N_CH_FFT grid */

    int n_chans;
    chan_state_t chans[HFDL_MAX_CHANNELS];

    hfdl_chan_cb_t cb;
    void *user_ctx;
    uint64_t total_in_samples;
};

static void build_rrc_freq_response(float *win, int n_fft, double fs_ch) {
    /*
     * Exact frequency-domain Root-Raised-Cosine filter:
     *   passband |f| <= (1 - alpha) * Rs / 2  -> 1.0
     *   rolloff  (1 - alpha) * Rs / 2 < |f| < (1 + alpha) * Rs / 2 -> sqrt(0.5*(1 + cos(...)))
     *   stopband |f| >= (1 + alpha) * Rs / 2  -> 0.0
     * Slightly widened by +15 Hz to accommodate HF Doppler before carrier tracking.
     */
    const double rs = (double)HFDL_SYM_RATE;
    const double alpha = HFDL_RRC_ALPHA;
    const double f1 = 0.5 * rs * (1.0 - alpha) + 15.0;
    const double f2 = 0.5 * rs * (1.0 + alpha) + 15.0;
    const double scale = 1.0 / (double)n_fft; /* IFFT normalization */

    for (int k = 0; k < n_fft; k++) {
        int sk = (k <= n_fft / 2) ? k : (k - n_fft);
        double f = fabs((double)sk * fs_ch / (double)n_fft);
        double g;
        if (f <= f1) {
            g = 1.0;
        } else if (f >= f2) {
            g = 0.0;
        } else {
            double u = (f - f1) / (f2 - f1);
            g = sqrt(0.5 * (1.0 + cos(M_PI * u)));
        }
        win[k] = (float)(g * scale);
    }
}

static int cmp_double(const void *a, const void *b) {
    double da = *(const double *)a;
    double db = *(const double *)b;
    return (da > db) - (da < db);
}

static void update_chan_power(chan_state_t *c, const float complex *buf, int n) {
    double sum = 0.0;
    for (int i = 0; i < n; i++) {
        double re = crealf(buf[i]);
        double im = cimagf(buf[i]);
        sum += re * re + im * im;
    }
    double p = sum / (double)(n > 0 ? n : 1);
    double db = 10.0 * log10(p + 1e-20);
    c->power_dbfs = (c->blk_pwr_count == 0) ? db : (0.85 * c->power_dbfs + 0.15 * db);
    if (c->blk_pwr_count == 0 || db > c->peak_dbfs) {
        c->peak_dbfs = db;
    } else {
        c->peak_dbfs = 0.995 * c->peak_dbfs + 0.005 * db;
    }

    c->blk_pwr_ring[c->blk_pwr_pos] = p;
    c->blk_pwr_pos = (c->blk_pwr_pos + 1) % NOISE_HIST;
    if (c->blk_pwr_count < NOISE_HIST) c->blk_pwr_count++;

    /* 20th percentile of recent block powers = quiet-slot noise floor */
    if ((c->blk_pwr_pos & 7) == 0 || c->blk_pwr_count < 8) {
        double tmp[NOISE_HIST];
        memcpy(tmp, c->blk_pwr_ring, (size_t)c->blk_pwr_count * sizeof(double));
        qsort(tmp, (size_t)c->blk_pwr_count, sizeof(double), cmp_double);
        int idx = c->blk_pwr_count / 5;
        if (idx >= c->blk_pwr_count) idx = c->blk_pwr_count - 1;
        c->noise_dbfs = 10.0 * log10(tmp[idx] + 1e-20);
    }
}

static void init_channel(hfdl_channelizer_t *chz, int idx, double freq_hz) {
    chan_state_t *c = &chz->chans[idx];
    memset(c, 0, sizeof(*c));
    c->freq_hz = freq_hz;

    double f_off = (freq_hz + HFDL_CARRIER_OFFSET_HZ) - chz->centre_hz;
    double bin_f = f_off * (double)chz->n_in / chz->sample_rate;
    c->bin_center = (int)llround(bin_f);
    c->f_res_hz = f_off - (double)c->bin_center * (chz->sample_rate / (double)chz->n_in);
    c->bin_phase = 0.0;
    c->bin_phase_inc = -2.0 * M_PI * (double)((int64_t)c->bin_center * chz->n_hop % chz->n_in) / (double)chz->n_in;
    c->nco_phase = 0.0;
    c->nco_inc = -2.0 * M_PI * c->f_res_hz / chz->fs_ch;

    c->spec_buf = fftwf_alloc_complex(N_CH_FFT);
    c->time_buf = fftwf_alloc_complex(N_CH_FFT);
    c->ifft_plan = fftwf_plan_dft_1d(N_CH_FFT, c->spec_buf, c->time_buf, FFTW_BACKWARD, FFTW_ESTIMATE);
    c->resamp_pos = (double)RESAMP_HALF;
    c->noise_dbfs = -120.0;
    c->power_dbfs = -120.0;
    c->peak_dbfs = -120.0;
}

static void free_channel(chan_state_t *c) {
    if (c->ifft_plan) fftwf_destroy_plan(c->ifft_plan);
    if (c->spec_buf) fftwf_free(c->spec_buf);
    if (c->time_buf) fftwf_free(c->time_buf);
    memset(c, 0, sizeof(*c));
}

hfdl_channelizer_t *hfdl_channelizer_create(double sample_rate, double centre_hz,
                                            const double *chan_freqs_hz, int n_chans,
                                            hfdl_chan_cb_t cb, void *user_ctx) {
    if (sample_rate < 7200.0 || n_chans < 0 || n_chans > HFDL_MAX_CHANNELS) return NULL;
    hfdl_channelizer_t *chz = calloc(1, sizeof(*chz));
    if (!chz) return NULL;

    chz->sample_rate = sample_rate;
    chz->centre_hz = centre_hz;
    chz->cb = cb;
    chz->user_ctx = user_ctx;

    /* Choose wideband FFT size (power of 2 >= N_CH_FFT) so fs_ch lands in [8000, 16000] Hz */
    int n_in = N_CH_FFT;
    while ((sample_rate * (double)N_CH_FFT / (double)n_in) > 16000.0 && n_in < 262144) {
        n_in *= 2;
    }
    chz->n_in = n_in;
    chz->n_overlap = n_in / 4;
    chz->n_hop = n_in - chz->n_overlap;
    chz->fs_ch = sample_rate * (double)N_CH_FFT / (double)n_in;
    chz->resamp_step = chz->fs_ch / (double)HFDL_CHAN_RATE;

    chz->in_ring = fftwf_alloc_complex((size_t)n_in);
    chz->in_spec = fftwf_alloc_complex((size_t)n_in);
    memset(chz->in_ring, 0, (size_t)n_in * sizeof(fftwf_complex));
    chz->fft_plan = fftwf_plan_dft_1d(n_in, chz->in_ring, chz->in_spec, FFTW_FORWARD, FFTW_ESTIMATE);
    chz->fill = 0;

    build_rrc_freq_response(chz->rrc_win, N_CH_FFT, chz->fs_ch);

    chz->n_chans = n_chans;
    for (int i = 0; i < n_chans; i++) {
        init_channel(chz, i, chan_freqs_hz[i]);
    }
    return chz;
}

void hfdl_channelizer_destroy(hfdl_channelizer_t *chz) {
    if (!chz) return;
    for (int i = 0; i < chz->n_chans; i++) {
        free_channel(&chz->chans[i]);
    }
    if (chz->fft_plan) fftwf_destroy_plan(chz->fft_plan);
    if (chz->in_ring) fftwf_free(chz->in_ring);
    if (chz->in_spec) fftwf_free(chz->in_spec);
    free(chz);
}

int hfdl_channelizer_retune(hfdl_channelizer_t *chz, double centre_hz,
                            const double *chan_freqs_hz, int n_chans) {
    if (!chz || n_chans < 0 || n_chans > HFDL_MAX_CHANNELS) return -1;
    for (int i = 0; i < chz->n_chans; i++) {
        free_channel(&chz->chans[i]);
    }
    chz->centre_hz = centre_hz;
    chz->n_chans = n_chans;
    memset(chz->in_ring, 0, (size_t)chz->n_in * sizeof(fftwf_complex));
    chz->fill = 0;
    for (int i = 0; i < n_chans; i++) {
        init_channel(chz, i, chan_freqs_hz[i]);
    }
    return 0;
}

static inline float complex sinc_interp(const float complex *buf, double pos) {
    int idx = (int)floor(pos);
    double frac = pos - (double)idx;
    double re = 0.0, im = 0.0;
    double wsum = 0.0;
    for (int k = -RESAMP_HALF + 1; k <= RESAMP_HALF; k++) {
        double x = (double)k - frac;
        double s;
        if (fabs(x) < 1e-9) {
            s = 1.0;
        } else {
            double px = M_PI * x;
            s = sin(px) / px;
        }
        /* Hann window over RESAMP_TAPS */
        double win = 0.5 * (1.0 + cos(M_PI * x / (double)RESAMP_HALF));
        double w = s * win;
        float complex v = buf[idx + k];
        re += crealf(v) * w;
        im += cimagf(v) * w;
        wsum += w;
    }
    if (wsum > 1e-9) {
        re /= wsum;
        im /= wsum;
    }
    return (float)re + (float)im * I;
}

static void process_block(hfdl_channelizer_t *chz, double block_time_sec) {
    fftwf_execute(chz->fft_plan);

    const int n_in = chz->n_in;
    const float norm_in = 1.0f / (float)n_in * (float)N_CH_FFT; /* keep power scale consistent */
    (void)norm_in;

    for (int ch = 0; ch < chz->n_chans; ch++) {
        chan_state_t *c = &chz->chans[ch];

        /* Extract N_CH_FFT bins around c->bin_center and apply RRC response */
        for (int k = 0; k < N_CH_FFT; k++) {
            int sk = (k <= N_CH_FFT / 2) ? k : (k - N_CH_FFT);
            int src_bin = c->bin_center + sk;
            /* Wrap modulo n_in */
            src_bin %= n_in;
            if (src_bin < 0) src_bin += n_in;

            float g = chz->rrc_win[k];
            c->spec_buf[k] = chz->in_spec[src_bin] * g;
        }

        fftwf_execute(c->ifft_plan);

        /*
         * Overlap-save: discard first N_CH_OVERLAP/2 and last N_CH_OVERLAP/2 samples
         * (symmetric linear-phase RRC response means equal pre/post ringing!).
         * Valid hop samples are indices [N_CH_OVERLAP/2 .. N_CH_OVERLAP/2 + N_CH_HOP).
         */
        const int off = N_CH_OVERLAP / 2;
        const float amp_scale = (float)(1.0 / ((double)n_in / (double)N_CH_FFT));

        /* Shift history tail and append N_CH_HOP NCO-rotated samples */
        memmove(c->hist, c->hist + N_CH_HOP, RESAMP_TAPS * sizeof(float complex));
        double ph = c->nco_phase + c->bin_phase;
        double inc = c->nco_inc;
        for (int i = 0; i < N_CH_HOP; i++) {
            float re = crealf(c->time_buf[off + i]) * amp_scale;
            float im = cimagf(c->time_buf[off + i]) * amp_scale;
            float cr = (float)cos(ph);
            float ci = (float)sin(ph);
            c->hist[RESAMP_TAPS + i] = (re * cr - im * ci) + (re * ci + im * cr) * I;
            ph += inc;
        }
        c->nco_phase = fmod(c->nco_phase + inc * (double)N_CH_HOP, 2.0 * M_PI);
        c->bin_phase = fmod(c->bin_phase + c->bin_phase_inc, 2.0 * M_PI);

        /* Update per-channel power & noise floor on narrowband samples */
        update_chan_power(c, c->hist + RESAMP_TAPS, N_CH_HOP);

        /* Resample from fs_ch -> 7200 Hz */
        int n_out = 0;
        double pos = c->resamp_pos;
        const double limit = (double)(N_CH_HOP + RESAMP_HALF);
        while (pos < limit) {
            c->out_buf[n_out++] = sinc_interp(c->hist, pos);
            pos += chz->resamp_step;
        }
        c->resamp_pos = pos - (double)N_CH_HOP;

        if (n_out > 0 && chz->cb) {
            chz->cb(ch, c->out_buf, n_out, block_time_sec, chz->user_ctx);
        }
    }
}

void hfdl_channelizer_feed(hfdl_channelizer_t *chz, const float complex *iq,
                           size_t n_samples, double start_time_sec) {
    size_t consumed = 0;
    while (consumed < n_samples) {
        size_t need = (size_t)(chz->n_hop - chz->fill);
        size_t take = n_samples - consumed;
        if (take > need) take = need;

        fftwf_complex *dst = chz->in_ring + chz->n_overlap + chz->fill;
        memcpy(dst, iq + consumed, take * sizeof(float complex));
        chz->fill += (int)take;
        consumed += take;
        chz->total_in_samples += take;

        if (chz->fill == chz->n_hop) {
            double blk_t = start_time_sec + (double)consumed / chz->sample_rate;
            process_block(chz, blk_t);
            /* Shift overlap tail to front */
            memmove(chz->in_ring, chz->in_ring + chz->n_hop,
                    (size_t)chz->n_overlap * sizeof(fftwf_complex));
            chz->fill = 0;
        }
    }
}

void hfdl_channelizer_flush(hfdl_channelizer_t *chz, double end_time_sec) {
    float complex zeros[4096];
    memset(zeros, 0, sizeof(zeros));
    size_t pad = (size_t)(chz->n_in * 2);
    while (pad > 0) {
        size_t n = pad > 4096 ? 4096 : pad;
        hfdl_channelizer_feed(chz, zeros, n, end_time_sec);
        pad -= n;
    }
}

int hfdl_channelizer_num_channels(const hfdl_channelizer_t *chz) {
    return chz ? chz->n_chans : 0;
}

void hfdl_channelizer_get_stats(const hfdl_channelizer_t *chz, int ch_idx, hfdl_chan_stats_t *out) {
    if (!chz || !out || ch_idx < 0 || ch_idx >= chz->n_chans) return;
    const chan_state_t *c = &chz->chans[ch_idx];
    out->freq_hz = c->freq_hz;
    out->noise_dbfs = c->noise_dbfs;
    out->power_dbfs = c->power_dbfs;
    out->peak_dbfs = c->peak_dbfs;
}
