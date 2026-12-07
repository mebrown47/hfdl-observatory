/*
 * hfdl_proto.h - Clean-room ARINC 635 / ICAO Annex 10 HFDL protocol decoder + libacars-2
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#ifndef HFDL_PROTO_H
#define HFDL_PROTO_H

#include "hfdl_demod.h"
#include <stdio.h>
#include <stdbool.h>

#define HFDL_MAX_GS      128
#define HFDL_MAX_GS_FREQ 20

typedef struct {
    int id;
    char name[96];
    double lat;
    double lon;
    bool has_pos;
    double freqs_khz[HFDL_MAX_GS_FREQ];
    int n_freqs;
} hfdl_gs_info_t;

typedef struct {
    int version;
    hfdl_gs_info_t gs[HFDL_MAX_GS];
    bool valid[HFDL_MAX_GS];
} hfdl_systable_t;

typedef struct hfdl_proto hfdl_proto_t;

/* Load system table from clean-room JSON or legacy libconfig systable.conf */
bool hfdl_systable_load(hfdl_systable_t *st, const char *path);

hfdl_proto_t *hfdl_proto_create(const hfdl_systable_t *st, const char *station_id,
                                bool output_corrupted, bool output_mpdus, FILE *out_fp);
void hfdl_proto_destroy(hfdl_proto_t *pr);

/* Decode a demodulated HFDL frame and emit JSONL lines to out_fp */
void hfdl_proto_process_frame(hfdl_proto_t *pr, const hfdl_frame_t *frame);

#endif /* HFDL_PROTO_H */
