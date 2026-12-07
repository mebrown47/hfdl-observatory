/*
 * hfdl_channelizer.h - Overlap-save FFT wideband channelizer + RRC + noise floor
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#ifndef HFDL_CHANNELIZER_H
#define HFDL_CHANNELIZER_H

#include <stdint.h>
#include <stddef.h>
#include <complex.h>

#define HFDL_MAX_CHANNELS 32

typedef struct hfdl_channelizer hfdl_channelizer_t;

typedef void (*hfdl_chan_cb_t)(int ch_idx, const float complex *samples, int n_samples,
                               double block_time_sec, void *user_ctx);

typedef struct {
    double freq_hz;         /* assigned HFDL frequency in Hz */
    double noise_dbfs;      /* estimated channel noise floor (dBFS) */
    double power_dbfs;      /* recent channel total power (dBFS) */
    double peak_dbfs;       /* recent peak block power (dBFS) */
} hfdl_chan_stats_t;

hfdl_channelizer_t *hfdl_channelizer_create(double sample_rate, double centre_hz,
                                            const double *chan_freqs_hz, int n_chans,
                                            hfdl_chan_cb_t cb, void *user_ctx);

void hfdl_channelizer_destroy(hfdl_channelizer_t *chz);

/* Retune centre frequency and channel list cleanly without reallocating FFT plans if same rate */
int hfdl_channelizer_retune(hfdl_channelizer_t *chz, double centre_hz,
                            const double *chan_freqs_hz, int n_chans);

/* Feed wideband complex float samples (normalized to [-1, 1]) */
void hfdl_channelizer_feed(hfdl_channelizer_t *chz, const float complex *iq,
                           size_t n_samples, double start_time_sec);

/* Flush trailing samples at EOF of an IQ file */
void hfdl_channelizer_flush(hfdl_channelizer_t *chz, double end_time_sec);

int hfdl_channelizer_num_channels(const hfdl_channelizer_t *chz);
void hfdl_channelizer_get_stats(const hfdl_channelizer_t *chz, int ch_idx, hfdl_chan_stats_t *out);

#endif /* HFDL_CHANNELIZER_H */
