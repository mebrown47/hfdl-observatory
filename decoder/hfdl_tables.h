/*
 * hfdl_tables.h - Clean-room ICAO Annex 10 Vol III Ch 11 / ARINC 635 constants
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#ifndef HFDL_TABLES_H
#define HFDL_TABLES_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#define HFDL_SYM_RATE          1800
#define HFDL_CHAN_SPS          4                         /* 4 samples/symbol = 7200 Hz */
#define HFDL_CHAN_RATE         (HFDL_SYM_RATE * HFDL_CHAN_SPS)
#define HFDL_CARRIER_OFFSET_HZ 1440.0                    /* USB subcarrier centre */
#define HFDL_RRC_ALPHA         0.31

#define HFDL_M1_LEN            127
#define HFDL_M2_LEN            127
#define HFDL_M2_WRAP           15
#define HFDL_M2_SEG_LEN        (HFDL_M2_LEN + HFDL_M2_WRAP)  /* 142 */
#define HFDL_PROBE_LEN         15
#define HFDL_PREAMBLE_PROBES   9
#define HFDL_PREAMBLE_LEN      (2 * HFDL_M1_LEN + HFDL_M2_SEG_LEN + HFDL_PREAMBLE_PROBES * HFDL_PROBE_LEN) /* 531 */

#define HFDL_DATA_BLK_LEN      30
#define HFDL_FRAME_SYM_LEN     (HFDL_DATA_BLK_LEN + HFDL_PROBE_LEN) /* 45 */

#define HFDL_BLOCKS_18         72     /* 1.8 s interleaver: 72 * 30 = 2160 data syms */
#define HFDL_BLOCKS_42         168    /* 4.2 s interleaver: 168 * 30 = 5040 data syms */

#define HFDL_SCRAM_LEN         120
#define HFDL_INTERL_ROWS       40
#define HFDL_INTERL_ROW_STEP   9
#define HFDL_INTERL_COL_STEP_18 17
#define HFDL_INTERL_COL_STEP_42 23

/* K=7 rate-1/2 convolutional encoder polynomials (octal 133, 171) */
#define HFDL_CONV_K            7
#define HFDL_CONV_STATES       64
#define HFDL_CONV_G1           0133   /* 0x5B */
#define HFDL_CONV_G2           0171   /* 0x79 */

/*
 * M1: 127-symbol BPSK synchronization sequence (ICAO Annex 10 Vol III Ch 11)
 * +1 = bit 0 (0 deg), -1 = bit 1 (180 deg)
 */
static const int8_t HFDL_M1_SEQ[HFDL_M1_LEN] = {
     1,-1, 1,-1,-1, 1,-1,-1,-1, 1,-1,-1,-1,-1, 1, 1,
     1,-1,-1,-1, 1,-1, 1, 1, 1,-1, 1,-1, 1,-1,-1,-1,
     1, 1, 1, 1, 1, 1,-1,-1,-1,-1, 1,-1,-1, 1, 1,-1,
    -1, 1, 1, 1,-1, 1, 1,-1, 1, 1,-1,-1,-1, 1, 1,-1,
    -1,-1,-1,-1, 1, 1,-1, 1, 1, 1, 1, 1,-1, 1, 1, 1,
    -1,-1, 1,-1, 1,-1, 1,-1, 1, 1,-1,-1, 1,-1,-1, 1,
    -1, 1, 1,-1, 1,-1, 1, 1, 1, 1,-1, 1,-1,-1, 1, 1,
     1, 1,-1,-1, 1, 1,-1, 1,-1,-1,-1,-1,-1,-1,-1
};

/*
 * M2 base: 127-symbol BPSK mode-encoding sequence (ICAO Annex 10 Vol III Ch 11)
 * Transmitted cyclically left-shifted by m2_shift depending on (bitrate, interleaver, slot).
 */
static const int8_t HFDL_M2_BASE[HFDL_M2_LEN] = {
     1,-1,-1,-1, 1,-1,-1, 1,-1,-1,-1,-1, 1,-1, 1, 1,
     1,-1, 1,-1,-1, 1, 1,-1, 1,-1,-1,-1,-1,-1, 1, 1,
     1,-1, 1, 1, 1, 1, 1, 1,-1,-1, 1, 1,-1,-1, 1,-1,
    -1, 1, 1, 1,-1,-1,-1, 1, 1,-1,-1,-1, 1,-1, 1,-1,
    -1,-1, 1, 1, 1, 1,-1, 1, 1,-1,-1, 1, 1, 1, 1, 1,
    -1, 1,-1, 1,-1, 1,-1,-1, 1,-1, 1, 1,-1, 1, 1,-1,
     1,-1, 1, 1,-1,-1,-1,-1, 1, 1,-1, 1, 1, 1,-1,-1,
     1,-1, 1,-1, 1, 1, 1, 1,-1,-1,-1,-1,-1,-1,-1
};

/*
 * 15-symbol known 2-PSK probe sequence: 000 100 110 101 111
 */
static const int8_t HFDL_PROBE_SEQ[HFDL_PROBE_LEN] = {
     1, 1, 1, -1, 1, 1, -1, -1, 1, -1, 1, -1, -1, -1, -1
};

/*
 * 120-bit repeating M-PSK symbol scrambler: 0x131BC4250F8C15EFCD6AEC996E2368
 * MSB first: 0 -> +1 (0 deg), 1 -> -1 (180 deg phase reversal)
 */
static const uint8_t HFDL_SCRAM_HEX[15] = {
    0x13, 0x1B, 0xC4, 0x25, 0x0F, 0x8C, 0x15, 0xEF,
    0xCD, 0x6A, 0xEC, 0x99, 0x6E, 0x23, 0x68
};

typedef enum {
    HFDL_MOD_BPSK = 1,
    HFDL_MOD_QPSK = 2,
    HFDL_MOD_8PSK = 3
} hfdl_mod_t;

typedef struct {
    int shift;          /* cyclic left-shift of HFDL_M2_BASE (0..126) */
    int bit_rate;       /* 300, 600, 1200, 1800 */
    hfdl_mod_t mod;     /* bits per symbol: 1, 2, 3 */
    int repeat;         /* 2 for 300 bps, 1 otherwise */
    int blocks;         /* 72 (1.8 s) or 168 (4.2 s) */
    int interl_cols;    /* 54, 108, 162, 126, 252, 378 */
    int interl_cstep;   /* 17 (1.8 s) or 23 (4.2 s) */
    char slot;          /* 'S' or 'D' */
    bool is_spdu_capable;
} hfdl_mode_t;

/*
 * Mode table indexed by M2 cyclic left-shift (ICAO Annex 10 Vol III Ch 11).
 * Shifts are spaced ~12-13 symbols apart around the 127-symbol circle so
 * multipath delay spreads cannot alias between modes.
 * Verified empirically: shift 72 = 300 bps / 1.8 s / Single slot (and SPDU).
 */
#define HFDL_NUM_MODES 8
static const hfdl_mode_t HFDL_MODES[HFDL_NUM_MODES] = {
    /* 1.8 s single-slot modes */
    {  72,  300, HFDL_MOD_BPSK, 2,  72,  54, 17, 'S', true  },
    {  85,  600, HFDL_MOD_BPSK, 1,  72,  54, 17, 'S', false },
    {  97, 1200, HFDL_MOD_QPSK, 1,  72, 108, 17, 'S', false },
    { 110, 1800, HFDL_MOD_8PSK, 1,  72, 162, 17, 'S', false },
    /* 4.2 s double-slot modes */
    {  21,  300, HFDL_MOD_BPSK, 2, 168, 126, 23, 'D', false },
    {  34,  600, HFDL_MOD_BPSK, 1, 168, 126, 23, 'D', false },
    {  46, 1200, HFDL_MOD_QPSK, 1, 168, 252, 23, 'D', false },
    {  59, 1800, HFDL_MOD_8PSK, 1, 168, 378, 23, 'D', false },
};

/* ITU-T / X.25 CRC-16 (poly 0x8408 reflected, init 0xFFFF, final ~crc) */
static inline uint16_t hfdl_crc16(const uint8_t *buf, size_t len) {
    uint16_t crc = 0xFFFFu;
    for (size_t i = 0; i < len; i++) {
        crc ^= buf[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc & 1u) ? (uint16_t)((crc >> 1) ^ 0x8408u) : (uint16_t)(crc >> 1);
        }
    }
    return (uint16_t)(crc ^ 0xFFFFu);
}

static inline int8_t hfdl_scram_sign(int sym_idx) {
    int k = sym_idx % HFDL_SCRAM_LEN;
    uint8_t bit = (HFDL_SCRAM_HEX[k >> 3] >> (7 - (k & 7))) & 1u;
    return bit ? -1 : 1;
}

#endif /* HFDL_TABLES_H */
