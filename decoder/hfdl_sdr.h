/*
 * hfdl_sdr.h - IQ input sources: direct libairspyhf + file/stdin (CF32, CS16, CU8)
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#ifndef HFDL_SDR_H
#define HFDL_SDR_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <complex.h>
#include <stdio.h>

typedef enum {
    HFDL_FMT_CF32 = 0,
    HFDL_FMT_CS16 = 1,
    HFDL_FMT_CU8  = 2
} hfdl_iq_fmt_t;

typedef struct {
    bool use_airspyhf;
    uint64_t serial;
    bool has_serial;
    bool lna;
    int agc;                    /* -1 = default, 0 = off, 1 = on */
    int att;                    /* -1 = default, 0..8 (6 dB steps) */
    double sample_rate;
    double centre_hz;

    /* SoapySDR backend (SDRplay RSP1A via SoapySDRPlay3, RSP1 via SoapyMiri, etc.) */
    const char *soapy_args;     /* e.g. "driver=sdrplay" or "driver=miri" */
    const char *antenna;        /* optional RX antenna name */
    double gain_db;             /* overall gain in dB (when has_gain is true) */
    bool has_gain;
    const char *gain_elements;  /* comma-separated NAME=VAL, e.g. "RFGR=0,IFGR=40" */
    double bandwidth_hz;        /* 0 = driver default */
    double ppm;                 /* frequency correction in ppm (0 = default) */
    const char *soapy_settings; /* comma-separated KEY=VAL, e.g. "rfnotch_ctrl=true,dabnotch_ctrl=true" */
    bool verbose;

    const char *iq_file;        /* path or "-" for stdin */
    hfdl_iq_fmt_t fmt;

    /*
     * Retuning in place (hfdl-rx --control-stdin); NULL pointers: none. The IQ
     * callback sets *tune_hz and raises *tune_req; the capture loop tunes the
     * radio between blocks, sets *tune_ok to 1 or 0 and copies *tune_req to
     * *tune_done. Read and written with __atomic builtins: on the Airspy HF+
     * the callback and the loop run on different threads.
     */
    int *tune_req;
    int *tune_done;
    int *tune_ok;
    double *tune_hz;
} hfdl_sdr_cfg_t;

typedef void (*hfdl_iq_cb_t)(const float complex *iq, size_t n_samples,
                             double start_time_sec, void *user_ctx);

/* Run blocking IQ capture/read loop until EOF or *stop_flag becomes non-zero. Returns 0 on clean exit. */
int hfdl_sdr_run(const hfdl_sdr_cfg_t *cfg, volatile int *stop_flag,
                 hfdl_iq_cb_t cb, void *user_ctx);

/*
 * SoapySDR device discovery. hfdl_soapy_list prints one line per device found
 * (its enumeration args, "key=value,key=value") and returns how many, or -1 when
 * built without SoapySDR. hfdl_soapy_probe opens each device matching args (all
 * devices when args is empty) and prints what it offers; returns 0 if at least
 * one opened. Probing opens the radio: not while another program streams from it.
 */
int hfdl_soapy_list(const char *args, FILE *out);
int hfdl_soapy_probe(const char *args, FILE *out);

#endif /* HFDL_SDR_H */
