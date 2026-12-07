/*
 * hfdl_demod.h - Clean-room HFDL burst detector, bidirectional RLS-DFE, soft Viterbi
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#ifndef HFDL_DEMOD_H
#define HFDL_DEMOD_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <complex.h>

typedef struct {
    double timestamp_sec;   /* UTC epoch seconds of burst start */
    double freq_hz;         /* assigned HFDL channel frequency in Hz */
    int bit_rate;           /* 300, 600, 1200, 1800 */
    char slot;              /* 'S' or 'D' */
    double sig_level_dbfs;  /* signal level in dBFS */
    double noise_level_dbfs;/* noise level in dBFS */
    double freq_skew_hz;    /* measured carrier offset from assigned + 1440 Hz */
    double eq_mse;          /* equalizer mean-squared error (diagnostic) */
    int m2_shift;           /* detected M2 cyclic shift */
    bool is_spdu;           /* true if burst decoded as valid SPDU */
    uint8_t bytes[1024];    /* decoded octets (LSB-first packed) */
    size_t n_bytes;
} hfdl_frame_t;

typedef void (*hfdl_frame_cb_t)(const hfdl_frame_t *frame, void *user_ctx);

typedef struct hfdl_demod hfdl_demod_t;

hfdl_demod_t *hfdl_demod_create(double freq_hz, hfdl_frame_cb_t cb, void *user_ctx);
void hfdl_demod_destroy(hfdl_demod_t *dem);
void hfdl_demod_reset(hfdl_demod_t *dem, double new_freq_hz);
void hfdl_demod_set_noise_dbfs(hfdl_demod_t *dem, double noise_dbfs);

/* Feed 7200 Hz (4 samples/symbol) RRC-filtered complex baseband samples */
void hfdl_demod_feed(hfdl_demod_t *dem, const float complex *samples, int n_samples,
                     double block_end_time_sec);

/* Flush any pending burst at end of stream */
void hfdl_demod_flush(hfdl_demod_t *dem);

#endif /* HFDL_DEMOD_H */
