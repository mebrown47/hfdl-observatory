/*
 * hfdl_proto.c - Clean-room ARINC 635 / ICAO Annex 10 HFDL protocol decoder + libacars-2
 *
 * Parses SPDUs, MPDUs, LPDUs, and HFNPDUs (Performance Data, Frequency Data,
 * Enveloped Data -> libacars-2, System Table Broadcasts), emitting observatory-
 * compatible JSON lines.
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#include "hfdl_proto.h"
#include "hfdl_tables.h"

#include <stdlib.h>
#include <string.h>
#include <ctype.h>
#include <math.h>
#include <sys/time.h>

#include <libacars/libacars.h>
#include <libacars/acars.h>
#include <libacars/json.h>
#include <libacars/reassembly.h>
#include <libacars/vstring.h>

#define HFDL_RX_APP_NAME "hfdl-rx"
#define HFDL_RX_APP_VER  "0.2.0"

struct hfdl_proto {
    hfdl_systable_t st;
    char station_id[64];
    bool output_corrupted;
    bool output_mpdus;
    FILE *out_fp;
    la_reasm_ctx *reasm;
};

/* -------------------------------------------------------------------------- */
/* Clean-room System Table Reader (supports both JSON and legacy systable.conf) */
/* -------------------------------------------------------------------------- */

static const char *skip_ws(const char *p) {
    while (*p && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) p++;
    return p;
}

static bool parse_systable_json(hfdl_systable_t *st, const char *text) {
    const char *v = strstr(text, "\"version\"");
    if (v) {
        const char *c = strchr(v, ':');
        if (c) st->version = atoi(c + 1);
    }
    const char *p = strstr(text, "\"stations\"");
    if (!p) return false;
    p = strchr(p, '[');
    if (!p) return false;
    while ((p = strchr(p, '{')) != NULL) {
        const char *end = strchr(p, '}');
        if (!end) break;
        size_t blen = (size_t)(end - p);
        char *blk = malloc(blen + 1);
        if (!blk) break;
        memcpy(blk, p, blen);
        blk[blen] = '\0';

        hfdl_gs_info_t g;
        memset(&g, 0, sizeof(g));
        g.id = -1;

        char *k;
        if ((k = strstr(blk, "\"id\"")) != NULL && (k = strchr(k, ':')) != NULL) {
            g.id = atoi(k + 1);
        }
        if ((k = strstr(blk, "\"name\"")) != NULL && (k = strchr(k, ':')) != NULL) {
            k = strchr(k, '"');
            if (k) {
                k++;
                char *q = strchr(k, '"');
                if (q) {
                    size_t nl = (size_t)(q - k);
                    if (nl >= sizeof(g.name)) nl = sizeof(g.name) - 1;
                    memcpy(g.name, k, nl);
                    g.name[nl] = '\0';
                }
            }
        }
        if ((k = strstr(blk, "\"lat\"")) != NULL && (k = strchr(k, ':')) != NULL) {
            g.lat = strtod(k + 1, NULL);
            g.has_pos = true;
        }
        if ((k = strstr(blk, "\"lon\"")) != NULL && (k = strchr(k, ':')) != NULL) {
            g.lon = strtod(k + 1, NULL);
        }
        if ((k = strstr(blk, "\"freqs\"")) != NULL || (k = strstr(blk, "\"frequencies\"")) != NULL) {
            k = strchr(k, '[');
            if (k) {
                k++;
                while (*k && *k != ']' && g.n_freqs < HFDL_MAX_GS_FREQ) {
                    while (*k && (*k == ' ' || *k == ',' || *k == '\n' || *k == '\r' || *k == '\t')) k++;
                    if (*k == ']' || !*k) break;
                    char *ep = NULL;
                    double f = strtod(k, &ep);
                    if (ep == k) break;
                    g.freqs_khz[g.n_freqs++] = f;
                    k = ep;
                }
            }
        }

        if (g.id >= 0 && g.id < HFDL_MAX_GS) {
            st->gs[g.id] = g;
            st->valid[g.id] = true;
        }
        free(blk);
        p = end + 1;
    }
    return true;
}

static bool parse_systable_conf(hfdl_systable_t *st, const char *text) {
    const char *v = strstr(text, "version");
    if (v) {
        const char *eq = strchr(v, '=');
        if (eq) st->version = atoi(eq + 1);
    }
    const char *p = text;
    while ((p = strchr(p, '{')) != NULL) {
        const char *end = strchr(p, '}');
        if (!end) break;
        size_t blen = (size_t)(end - p);
        char *blk = malloc(blen + 1);
        if (!blk) break;
        memcpy(blk, p, blen);
        blk[blen] = '\0';

        hfdl_gs_info_t g;
        memset(&g, 0, sizeof(g));
        g.id = -1;

        char *k;
        if ((k = strstr(blk, "id")) != NULL && (k = strchr(k, '=')) != NULL) {
            g.id = atoi(k + 1);
        }
        if ((k = strstr(blk, "name")) != NULL && (k = strchr(k, '=')) != NULL) {
            k = strchr(k, '"');
            if (k) {
                k++;
                char *q = strchr(k, '"');
                if (q) {
                    size_t nl = (size_t)(q - k);
                    if (nl >= sizeof(g.name)) nl = sizeof(g.name) - 1;
                    memcpy(g.name, k, nl);
                    g.name[nl] = '\0';
                }
            }
        }
        if ((k = strstr(blk, "lat")) != NULL && (k = strchr(k, '=')) != NULL) {
            g.lat = strtod(k + 1, NULL);
            g.has_pos = true;
        }
        if ((k = strstr(blk, "lon")) != NULL && (k = strchr(k, '=')) != NULL) {
            g.lon = strtod(k + 1, NULL);
        }
        if ((k = strstr(blk, "frequencies")) != NULL && (k = strchr(k, '(')) != NULL) {
            k++;
            while (*k && *k != ')' && g.n_freqs < HFDL_MAX_GS_FREQ) {
                while (*k && (*k == ' ' || *k == ',' || *k == '\n' || *k == '\r' || *k == '\t')) k++;
                if (*k == ')' || !*k) break;
                char *ep = NULL;
                double f = strtod(k, &ep);
                if (ep == k) break;
                g.freqs_khz[g.n_freqs++] = f;
                k = ep;
            }
        }

        if (g.id >= 0 && g.id < HFDL_MAX_GS) {
            st->gs[g.id] = g;
            st->valid[g.id] = true;
        }
        free(blk);
        p = end + 1;
    }
    return true;
}

bool hfdl_systable_load(hfdl_systable_t *st, const char *path) {
    if (!st || !path) return false;
    memset(st, 0, sizeof(*st));
    FILE *fp = fopen(path, "rb");
    if (!fp) return false;
    fseek(fp, 0, SEEK_END);
    long sz = ftell(fp);
    fseek(fp, 0, SEEK_SET);
    if (sz <= 0 || sz > 2 * 1024 * 1024) {
        fclose(fp);
        return false;
    }
    char *buf = malloc((size_t)sz + 1);
    if (!buf) { fclose(fp); return false; }
    size_t n = fread(buf, 1, (size_t)sz, fp);
    fclose(fp);
    buf[n] = '\0';

    const char *p = skip_ws(buf);
    bool ok = (*p == '{') ? parse_systable_json(st, buf) : parse_systable_conf(st, buf);
    free(buf);
    return ok;
}

/* -------------------------------------------------------------------------- */
/* Bitstream Helper (LSB-first per ARINC 635 / ICAO Annex 10)                 */
/* -------------------------------------------------------------------------- */

static uint32_t get_bits_lsb(const uint8_t *buf, size_t n_bytes, size_t bit_off, int n_bits) {
    uint32_t v = 0;
    for (int i = 0; i < n_bits; i++) {
        size_t pos = bit_off + (size_t)i;
        size_t bi = pos >> 3;
        if (bi >= n_bytes) break;
        uint32_t bit = (buf[bi] >> (pos & 7)) & 1u;
        v |= (bit << i);
    }
    return v;
}

static void append_gs_obj(la_vstring *v, const char *key, const hfdl_systable_t *st, int gs_id) {
    la_json_object_start(v, key);
    la_json_append_string(v, "type", "Ground station");
    la_json_append_int64(v, "id", gs_id);
    if (gs_id >= 0 && gs_id < HFDL_MAX_GS && st->valid[gs_id] && st->gs[gs_id].name[0]) {
        la_json_append_string(v, "name", st->gs[gs_id].name);
    }
    la_json_object_end(v);
}

static void append_ac_obj(la_vstring *v, const char *key, int ac_id) {
    la_json_object_start(v, key);
    la_json_append_string(v, "type", "Aircraft");
    la_json_append_int64(v, "id", ac_id);
    la_json_object_end(v);
}

static void append_freq_list(la_vstring *v, const char *key, const hfdl_systable_t *st,
                             int gs_id, uint32_t bitmap) {
    la_json_array_start(v, key);
    for (int i = 0; i < HFDL_MAX_GS_FREQ; i++) {
        if ((bitmap >> i) & 1u) {
            la_json_object_start(v, NULL);
            la_json_append_int64(v, "id", i);
            if (gs_id >= 0 && gs_id < HFDL_MAX_GS && st->valid[gs_id] && i < st->gs[gs_id].n_freqs) {
                la_json_append_double(v, "freq", st->gs[gs_id].freqs_khz[i]);
            }
            la_json_object_end(v);
        }
    }
    la_json_array_end(v);
}

static void append_envelope_header(la_vstring *v, const hfdl_proto_t *pr, const hfdl_frame_t *f) {
    la_json_start(v);
    la_json_object_start(v, "hfdl");

    la_json_object_start(v, "app");
    la_json_append_string(v, "name", HFDL_RX_APP_NAME);
    la_json_append_string(v, "ver", HFDL_RX_APP_VER);
    la_json_object_end(v);

    if (pr->station_id[0]) {
        la_json_append_string(v, "station", pr->station_id);
    }

    int64_t sec = (int64_t)floor(f->timestamp_sec);
    int64_t usec = (int64_t)llround((f->timestamp_sec - (double)sec) * 1e6);
    if (usec < 0) usec = 0;
    if (usec >= 1000000) { sec++; usec -= 1000000; }

    la_json_object_start(v, "t");
    la_json_append_int64(v, "sec", sec);
    la_json_append_int64(v, "usec", usec);
    la_json_object_end(v);

    la_json_append_int64(v, "freq", (int64_t)llround(f->freq_hz));
    la_json_append_int64(v, "bit_rate", f->bit_rate);
    la_json_append_double(v, "sig_level", f->sig_level_dbfs);
    la_json_append_double(v, "noise_level", f->noise_level_dbfs);
    la_json_append_double(v, "freq_skew", f->freq_skew_hz);
    char slot_str[2] = { f->slot, '\0' };
    la_json_append_string(v, "slot", slot_str);
}

static void emit_vstring(hfdl_proto_t *pr, la_vstring *v) {
    la_json_object_end(v); /* "hfdl" */
    la_json_end(v);
    if (pr->out_fp) {
        fwrite(v->str, 1, v->len, pr->out_fp);
        fputc('\n', pr->out_fp);
        fflush(pr->out_fp);
    }
}

/* -------------------------------------------------------------------------- */
/* SPDU Parser                                                                */
/* -------------------------------------------------------------------------- */

static const char *spdu_change_note(int code) {
    switch (code) {
        case 0: return "None";
        case 1: return "Frequency assignment change";
        case 2: return "System table change";
        case 3: return "Ground station status change";
        default: return "Unknown";
    }
}

static void decode_spdu(hfdl_proto_t *pr, const hfdl_frame_t *f) {
    const uint8_t *b = f->bytes;
    uint16_t calc = hfdl_crc16(b, 64);
    uint16_t stored = (uint16_t)(b[64] | (b[65] << 8));
    bool err = (calc != stored);
    if (err && !pr->output_corrupted) return;

    la_vstring *v = la_vstring_new();
    append_envelope_header(v, pr, f);
    la_json_object_start(v, "spdu");
    la_json_append_bool(v, "err", err);

    if (!err) {
        int spdu_ver = b[0] & 0x07;
        bool rls = ((b[0] >> 3) & 1u) != 0;
        bool iso = ((b[0] >> 5) & 1u) != 0;
        int change_note = (b[0] >> 6) & 0x03;

        int gs_id = b[1] & 0x7F;
        bool utc_sync0 = ((b[1] >> 7) & 1u) != 0;

        uint16_t w23 = (uint16_t)(b[2] | (b[3] << 8));
        int frame_idx = w23 & 0x0FFF;
        int frame_off = (w23 >> 12) & 0x0F;

        int min_prio = b[52] & 0x0F;
        int systable_ver = (int)get_bits_lsb(b, 64, 424, 12);
        uint32_t freqs0 = get_bits_lsb(b, 64, 436, 20);

        append_gs_obj(v, "src", &pr->st, gs_id);
        la_json_append_int64(v, "spdu_version", spdu_ver);
        la_json_append_bool(v, "rls", rls);
        la_json_append_bool(v, "iso", iso);
        la_json_append_string(v, "change_note", spdu_change_note(change_note));
        la_json_append_int64(v, "frame_index", frame_idx);
        la_json_append_int64(v, "frame_offset", frame_off);
        la_json_append_int64(v, "min_priority", min_prio);
        la_json_append_int64(v, "systable_version", systable_ver);

        la_json_array_start(v, "gs_status");
        /* Own ground station */
        if (gs_id > 0) {
            la_json_object_start(v, NULL);
            append_gs_obj(v, "gs", &pr->st, gs_id);
            la_json_append_bool(v, "utc_sync", utc_sync0);
            append_freq_list(v, "freqs", &pr->st, gs_id, freqs0);
            la_json_object_end(v);
        }
        /* Two neighbor ground stations (28 bits each starting at bit 456 -> 456+56=512=64 bytes) */
        for (int g = 0; g < 2; g++) {
            size_t off = 456 + (size_t)g * 28;
            int ngs = (int)get_bits_lsb(b, 64, off, 7);
            bool nutc = get_bits_lsb(b, 64, off + 7, 1) != 0;
            uint32_t nfreqs = get_bits_lsb(b, 64, off + 8, 20);
            if (ngs > 0 && nfreqs != 0) {
                la_json_object_start(v, NULL);
                append_gs_obj(v, "gs", &pr->st, ngs);
                la_json_append_bool(v, "utc_sync", nutc);
                append_freq_list(v, "freqs", &pr->st, ngs, nfreqs);
                la_json_object_end(v);
            }
        }
        la_json_array_end(v);
    }

    la_json_object_end(v); /* "spdu" */
    emit_vstring(pr, v);
    la_vstring_destroy(v, true);
}

/* -------------------------------------------------------------------------- */
/* HFNPDU Parsers (Performance Data, Frequency Data, Enveloped/ACARS, Systab) */
/* -------------------------------------------------------------------------- */

static void decode_latlon_40(const uint8_t *p, double *lat, double *lon) {
    /* 40-bit little-endian: low 20 bits = signed lat, high 20 bits = signed lon */
    uint64_t v = (uint64_t)p[0] | ((uint64_t)p[1] << 8) | ((uint64_t)p[2] << 16)
               | ((uint64_t)p[3] << 24) | ((uint64_t)p[4] << 32);
    int32_t la = (int32_t)(v & 0xFFFFFu);
    int32_t lo = (int32_t)((v >> 20) & 0xFFFFFu);
    if (la & 0x80000) la -= 0x100000;
    if (lo & 0x80000) lo -= 0x100000;
    *lat = (double)la * 180.0 / 524287.0;
    *lon = (double)lo * 180.0 / 524287.0;
}

static const char *perf_freq_change_cause(int code) {
    switch (code) {
        case 0: return "No cause";
        case 1: return "Logon timeout";
        case 2: return "SPDUs no longer received";
        case 3: return "Excessive link errors";
        case 4: return "Ground station requested";
        case 5: return "Frequency table updated";
        case 6: return "Pilot/maintenance initiated";
        case 7: return "No change";
        default: return "Unknown";
    }
}

static void parse_hfnpdu_perf(la_vstring *v, const hfdl_systable_t *st,
                              const uint8_t *buf, size_t len) {
    /* buf starts right after 0xFF 0xD1 */
    if (len < 45) {
        la_json_append_bool(v, "err", true);
        return;
    }
    la_json_append_bool(v, "err", false);
    la_json_object_start(v, "type");
    la_json_append_int64(v, "id", 209);
    la_json_append_string(v, "name", "Performance data");
    la_json_object_end(v);

    int ver = buf[13];
    la_json_append_int64(v, "version", ver);

    char flt[7];
    int fl = 0;
    for (int i = 0; i < 6; i++) {
        char ch = (char)(buf[i] & 0x7F);
        if (isalnum((unsigned char)ch) || ch == '-' || ch == ' ') flt[fl++] = ch;
    }
    while (fl > 0 && flt[fl - 1] == ' ') fl--;
    flt[fl] = '\0';
    if (fl > 0) la_json_append_string(v, "flight_id", flt);

    double lat, lon;
    decode_latlon_40(buf + 6, &lat, &lon);
    la_json_object_start(v, "pos");
    la_json_append_double(v, "lat", lat);
    la_json_append_double(v, "lon", lon);
    la_json_object_end(v);

    uint16_t t2 = (uint16_t)(buf[11] | (buf[12] << 8));
    int secs = (int)t2 * 2;
    la_json_object_start(v, "time");
    la_json_append_int64(v, "hour", (secs / 3600) % 24);
    la_json_append_int64(v, "min", (secs / 60) % 60);
    la_json_append_int64(v, "sec", secs % 60);
    la_json_object_end(v);

    la_json_append_int64(v, "flight_leg_num", buf[14]);

    int gs_id = buf[15] & 0x7F;
    int freq_idx = buf[16] & 0x1F;
    append_gs_obj(v, "gs", st, gs_id);
    la_json_object_start(v, "frequency");
    la_json_append_int64(v, "id", (int64_t)(1u << freq_idx));
    if (gs_id >= 0 && gs_id < HFDL_MAX_GS && st->valid[gs_id] && freq_idx < st->gs[gs_id].n_freqs) {
        la_json_append_double(v, "freq", st->gs[gs_id].freqs_khz[freq_idx]);
    }
    la_json_object_end(v);

    uint16_t prev_search = (uint16_t)(buf[17] | ((uint16_t)buf[18] << 8));
    uint16_t cur_search  = (uint16_t)(buf[19] | ((uint16_t)buf[20] << 8));
    la_json_object_start(v, "freq_search_cnt");
    la_json_append_int64(v, "cur_leg", cur_search);
    la_json_append_int64(v, "prev_leg", prev_search);
    la_json_object_end(v);

    uint16_t dis_prev = (uint16_t)(buf[21] | ((uint16_t)buf[22] << 8));
    uint16_t dis_this = (uint16_t)(buf[23] | ((uint16_t)buf[24] << 8));
    la_json_object_start(v, "hfdl_disabled_duration");
    la_json_append_int64(v, "this_leg", dis_this);
    la_json_append_int64(v, "prev_leg", dis_prev);
    la_json_object_end(v);

    /* PDU counters (bytes 23..43) */
    la_json_object_start(v, "pdu_stats");
    la_json_object_start(v, "mpdus_rx_ok_cnt");
    la_json_append_int64(v, "300bps", buf[28]);
    la_json_append_int64(v, "600bps", buf[27]);
    la_json_append_int64(v, "1200bps", buf[26]);
    la_json_append_int64(v, "1800bps", buf[25]);
    la_json_object_end(v);
    la_json_object_start(v, "mpdus_rx_err_cnt");
    la_json_append_int64(v, "300bps", buf[32]);
    la_json_append_int64(v, "600bps", buf[31]);
    la_json_append_int64(v, "1200bps", buf[30]);
    la_json_append_int64(v, "1800bps", buf[29]);
    la_json_object_end(v);
    la_json_object_start(v, "mpdus_tx_cnt");
    la_json_append_int64(v, "300bps", buf[39]);
    la_json_append_int64(v, "600bps", buf[38]);
    la_json_append_int64(v, "1200bps", buf[37]);
    la_json_append_int64(v, "1800bps", buf[36]);
    la_json_object_end(v);
    la_json_object_start(v, "mpdus_delivered_cnt");
    la_json_append_int64(v, "300bps", buf[43]);
    la_json_append_int64(v, "600bps", buf[42]);
    la_json_append_int64(v, "1200bps", buf[41]);
    la_json_append_int64(v, "1800bps", buf[40]);
    la_json_object_end(v);
    la_json_append_int64(v, "spdus_rx_ok_cnt", (int64_t)(buf[33] | ((uint16_t)buf[34] << 8)));
    la_json_append_int64(v, "spdus_missed_cnt", buf[35]);
    la_json_object_end(v);

    int cause = buf[44] & 0x0F;
    la_json_object_start(v, "last_freq_change_cause");
    la_json_append_int64(v, "code", cause);
    la_json_append_string(v, "descr", perf_freq_change_cause(cause));
    la_json_object_end(v);
}

static void parse_hfnpdu_freqdata(la_vstring *v, const hfdl_systable_t *st,
                                  const uint8_t *buf, size_t len) {
    /* buf starts right after 0xFF 0xD5 */
    if (len < 13) {
        la_json_append_bool(v, "err", true);
        return;
    }
    la_json_append_bool(v, "err", false);
    la_json_object_start(v, "type");
    la_json_append_int64(v, "id", 213);
    la_json_append_string(v, "name", "Frequency data");
    la_json_object_end(v);

    char flt[7];
    int fl = 0;
    for (int i = 0; i < 6; i++) {
        char ch = (char)(buf[i] & 0x7F);
        if (isalnum((unsigned char)ch) || ch == '-' || ch == ' ') flt[fl++] = ch;
    }
    while (fl > 0 && flt[fl - 1] == ' ') fl--;
    flt[fl] = '\0';
    if (fl > 0) la_json_append_string(v, "flight_id", flt);

    double lat, lon;
    decode_latlon_40(buf + 6, &lat, &lon);
    la_json_object_start(v, "pos");
    la_json_append_double(v, "lat", lat);
    la_json_append_double(v, "lon", lon);
    la_json_object_end(v);

    uint16_t t2 = (uint16_t)(buf[11] | (buf[12] << 8));
    int secs = (int)t2 * 2;
    la_json_object_start(v, "utc_time");
    la_json_append_int64(v, "hour", (secs / 3600) % 24);
    la_json_append_int64(v, "min", (secs / 60) % 60);
    la_json_append_int64(v, "sec", secs % 60);
    la_json_object_end(v);

    /* Remaining bytes: groups of 6 bytes (48 bits): 8-bit gs_id, 20-bit heard, 20-bit listening */
    la_json_array_start(v, "freq_data");
    size_t pos = 13;
    while (pos + 6 <= len) {
        int gs_id = buf[pos] & 0x7F;
        uint32_t heard_bm  = get_bits_lsb(buf + pos, 6, 8, 20);
        uint32_t listen_bm = get_bits_lsb(buf + pos, 6, 28, 20);
        if (gs_id > 0 && gs_id < HFDL_MAX_GS && (listen_bm || heard_bm)) {
            la_json_object_start(v, NULL);
            append_gs_obj(v, "gs", st, gs_id);
            append_freq_list(v, "listening_on_freqs", st, gs_id, listen_bm);
            append_freq_list(v, "heard_on_freqs", st, gs_id, heard_bm);
            la_json_object_end(v);
        }
        pos += 6;
    }
    la_json_array_end(v);
}

static void parse_hfnpdu_enveloped(la_vstring *v, hfdl_proto_t *pr, const hfdl_frame_t *f,
                                   const uint8_t *buf, size_t len, bool is_uplink) {
    la_json_append_bool(v, "err", false);
    la_json_object_start(v, "type");
    la_json_append_int64(v, "id", 255);
    la_json_append_string(v, "name", "Enveloped data");
    la_json_object_end(v);

    /*
     * ARINC 635 Enveloped Data carries ACARS starting after optional 1-byte
     * envelope header (0xFF 0xFF <proto> or directly starting at SOH 0x01 / mode).
     * Scan first few bytes for ACARS SOH (0x01) or strip envelope prefix.
     */
    size_t ac_off = 0;
    for (size_t i = 0; i < len && i < 6; i++) {
        if ((buf[i] & 0x7F) == 0x01) { /* SOH */
            ac_off = i + 1;
            break;
        }
    }
    if (ac_off < len && (len - ac_off) >= 12) {
        size_t ac_len = len - ac_off;
        /* If trailing pad bytes follow ETX/ETB + 2-byte BCS + DEL (0x7F), trim to DEL */
        if (ac_len >= 15 && buf[ac_off + ac_len - 1] != 0x7F) {
            for (size_t k = ac_len - 1; k >= 14; k--) {
                if (buf[ac_off + k] == 0x7F &&
                    ((buf[ac_off + k - 3] & 0x7F) == 0x03 ||
                     (buf[ac_off + k - 3] & 0x7F) == 0x17)) {
                    ac_len = k + 1;
                    break;
                }
            }
        }
        struct timeval tv;
        tv.tv_sec = (time_t)floor(f->timestamp_sec);
        tv.tv_usec = (suseconds_t)llround((f->timestamp_sec - (double)tv.tv_sec) * 1e6);
        la_msg_dir dir = is_uplink ? LA_MSG_DIR_GND2AIR : LA_MSG_DIR_AIR2GND;
        la_proto_node *node = la_acars_parse_and_reassemble(
            buf + ac_off, (int)ac_len, dir, pr->reasm, tv);
        if (node) {
            /* Format libacars proto tree into JSON and splice inner key/value into v.
             * libacars' la_json_* serializer maintains a trailing comma inside objects,
             * which la_json_object_end() replaces with '}'. Strip exactly one outer
             * '{' and '}' from ac_json and append with a trailing comma. */
            la_vstring *ac_json = la_proto_tree_format_json(NULL, node);
            if (ac_json && ac_json->len > 2) {
                const char *s = ac_json->str;
                const char *e = ac_json->str + ac_json->len;
                while (s < e && (*s == ' ' || *s == '\n' || *s == '\r' || *s == '\t')) s++;
                if (s < e && *s == '{') s++;
                while (e > s && (e[-1] == ' ' || e[-1] == '\n' || e[-1] == '\r' || e[-1] == '\t')) e--;
                if (e > s && e[-1] == '}') e--;
                if (e > s) {
                    la_vstring_append_sprintf(v, "%.*s,", (int)(e - s), s);
                }
            }
            if (ac_json) la_vstring_destroy(ac_json, true);
            la_proto_tree_destroy(node);
        }
    }
}

static void parse_hfnpdu(la_vstring *v, hfdl_proto_t *pr, const hfdl_frame_t *f,
                         const uint8_t *buf, size_t len, bool is_uplink) {
    if (len < 2) return;
    la_json_object_start(v, "hfnpdu");
    if (buf[0] == 0xFF) {
        uint8_t sub = buf[1];
        if (sub == 0xD1) {
            parse_hfnpdu_perf(v, &pr->st, buf + 2, len - 2);
        } else if (sub == 0xD5) {
            parse_hfnpdu_freqdata(v, &pr->st, buf + 2, len - 2);
        } else if (sub == 0xD0) {
            la_json_append_bool(v, "err", false);
            la_json_object_start(v, "type");
            la_json_append_int64(v, "id", 208);
            la_json_append_string(v, "name", "System table");
            la_json_object_end(v);
        } else if (sub == 0xFF || sub == 0xFE || sub == 0x00) {
            parse_hfnpdu_enveloped(v, pr, f, buf + 2, len - 2, is_uplink);
        } else {
            /* Many Enveloped data frames carry ACARS right after 0xFF <len/flag> */
            parse_hfnpdu_enveloped(v, pr, f, buf + 1, len - 1, is_uplink);
        }
    } else {
        /* Standard ISO 8208 / Enveloped HFNPDU */
        parse_hfnpdu_enveloped(v, pr, f, buf, len, is_uplink);
    }
    la_json_object_end(v);
}

/* -------------------------------------------------------------------------- */
/* LPDU & MPDU Parser                                                         */
/* -------------------------------------------------------------------------- */

static const char *lpdu_type_name(uint8_t t) {
    switch (t) {
        case 0x0D: return "Unnumbered data";
        case 0x1D: return "Unnumbered ack'ed data";
        case 0x3F: return "Logoff request";
        case 0x4F: return "Logon resume";
        case 0x5F: return "Logon resume confirm";
        case 0x8F: return "Logon request (normal)";
        case 0x9F: return "Logon confirm";
        case 0xAF: return "Logon denied";
        case 0xBF: return "Logon request (DLS)";
        default:   return "LPDU";
    }
}

static const char *logoff_reason_descr(uint8_t code) {
    switch (code) {
        case 0: return "No reason";
        case 1: return "Inactivity timeout";
        case 2: return "Invalid aircraft ID";
        case 3: return "Ground station full";
        case 4: return "Frequency change";
        case 5: return "System table change";
        case 6: return "Other";
        default: return "Unknown";
    }
}

static uint8_t bitrev8(uint8_t x) {
    x = (uint8_t)(((x & 0xF0u) >> 4) | ((x & 0x0Fu) << 4));
    x = (uint8_t)(((x & 0xCCu) >> 2) | ((x & 0x33u) << 2));
    x = (uint8_t)(((x & 0xAAu) >> 1) | ((x & 0x55u) << 1));
    return x;
}

static void format_icao(char out[8], const uint8_t *p) {
    /* ARINC 635 transmits 24-bit ICAO MSB-first across 3 octets (bit-reversed in LSB-first bytes) */
    snprintf(out, 8, "%02X%02X%02X", bitrev8(p[0]), bitrev8(p[1]), bitrev8(p[2]));
}

static void emit_lpdu(hfdl_proto_t *pr, const hfdl_frame_t *f,
                      const uint8_t *lp, size_t len,
                      int gs_id, int ac_id, bool is_uplink) {
    if (len < 3) return;
    uint16_t calc = hfdl_crc16(lp, len - 2);
    uint16_t stored = (uint16_t)(lp[len - 2] | (lp[len - 1] << 8));
    bool err = (calc != stored);
    if (err && !pr->output_corrupted) return;

    la_vstring *v = la_vstring_new();
    append_envelope_header(v, pr, f);
    la_json_object_start(v, "lpdu");
    la_json_append_bool(v, "err", err);

    if (!err) {
        uint8_t ltype = lp[0];
        if (is_uplink) {
            append_gs_obj(v, "src", &pr->st, gs_id);
            append_ac_obj(v, "dst", ac_id);
        } else {
            append_ac_obj(v, "src", ac_id);
            append_gs_obj(v, "dst", &pr->st, gs_id);
        }

        la_json_object_start(v, "type");
        la_json_append_int64(v, "id", ltype);
        la_json_append_string(v, "name", lpdu_type_name(ltype));
        la_json_object_end(v);

        size_t pay_len = len - 2; /* excluding CRC */
        if (ltype == 0x9F || ltype == 0x5F) {
            /* Logon confirm / Logon resume confirm: 3-byte ICAO + 1-byte assigned_ac_id */
            if (pay_len >= 5) {
                char icao[8];
                format_icao(icao, lp + 1);
                la_json_object_start(v, "ac_info");
                la_json_append_string(v, "icao", icao);
                la_json_object_end(v);
                la_json_append_int64(v, "assigned_ac_id", lp[4]);
            }
        } else if (ltype == 0x3F || ltype == 0xAF) {
            /* Logoff request / Logon denied: 3-byte ICAO + reason */
            if (pay_len >= 5) {
                char icao[8];
                format_icao(icao, lp + 1);
                la_json_object_start(v, "ac_info");
                la_json_append_string(v, "icao", icao);
                la_json_object_end(v);
                la_json_object_start(v, "reason");
                la_json_append_int64(v, "code", lp[4]);
                la_json_append_string(v, "descr", logoff_reason_descr(lp[4]));
                la_json_object_end(v);
            }
        } else if (ltype == 0xBF || ltype == 0x8F || ltype == 0x4F) {
            /* Logon request / Logon resume: 3-byte ICAO + optional HFNPDU (Frequency data) */
            if (pay_len >= 4) {
                char icao[8];
                format_icao(icao, lp + 1);
                la_json_object_start(v, "ac_info");
                la_json_append_string(v, "icao", icao);
                la_json_object_end(v);
                if (pay_len > 4) {
                    parse_hfnpdu(v, pr, f, lp + 4, pay_len - 4, is_uplink);
                }
            }
        } else if (ltype == 0x0D || ltype == 0x1D) {
            /* Unnumbered data / Unnumbered ack'ed data: HFNPDU starts at octet 1 */
            if (pay_len > 1) {
                parse_hfnpdu(v, pr, f, lp + 1, pay_len - 1, is_uplink);
            }
        }
    }

    la_json_object_end(v); /* "lpdu" */
    emit_vstring(pr, v);
    la_vstring_destroy(v, true);
}

static void decode_mpdu(hfdl_proto_t *pr, const hfdl_frame_t *f) {
    const uint8_t *b = f->bytes;
    size_t n = f->n_bytes;
    if (n < 9) return;

    /*
     * ARINC 635 MPDU header layout:
     *   Downlink (bit 7 of b[0] == 0):
     *     b[0]: bits 0..2 = 0x7 (MPDU), bit 3 = P/F, bits 4..6 = (n_lpdus - 1) or similar
     *     b[1]: gs_id (bits 0..6)
     *     b[2]: ac_id (8 bits)
     *     b[3..5]: downlink control / queue / slot fields
     *     b[6 .. 6+n_lpdus-1]: LPDU size octets (each = length - 1)
     *     next 2 bytes: CRC-16-CCITT (LE)
     *   Uplink (ground -> air):
     *     b[0]: U/D=1, P/F, n_lpdus
     *     b[1]: gs_id
     *     per-LPDU ac_id + size pairs, followed by 2-byte CRC-16.
     *
     * Verify exact header length via CRC-16 across valid header sizes!
     */
    size_t hdr_len = 0;
    for (size_t hl = 5; hl <= 64 && hl <= n; hl++) {
        uint16_t calc = hfdl_crc16(b, hl - 2);
        uint16_t stored = (uint16_t)(b[hl - 2] | (b[hl - 1] << 8));
        if (calc == stored) {
            hdr_len = hl;
            break;
        }
    }

    if (hdr_len == 0) {
        if (pr->output_corrupted) {
            la_vstring *v = la_vstring_new();
            append_envelope_header(v, pr, f);
            la_json_object_start(v, "mpdu");
            la_json_append_bool(v, "err", true);
            la_json_object_end(v);
            emit_vstring(pr, v);
            la_vstring_destroy(v, true);
        }
        return;
    }

    /*
     * ARINC 635 MPDU direction & header formats:
     *   b[0] bit 1 == 1 (bits 0..2 = 0x07) -> Downlink (Air -> Ground):
     *     b[1]&0x7F = gs_id, b[2] = ac_id, b[3..5] = ctrl, b[6..6+nl-1] = (len-1), 2-byte CRC
     *   b[0] bit 1 == 0 (bits 0..2 = 0x01) -> Uplink (Ground -> Air):
     *     b[1]&0x7F = gs_id, b[2] = first ac_id (or per-LPDU descriptor), ..., 2-byte CRC
     *     Note: 1-LPDU uplink verified: b[0]=01, b[1]=84(gs 4), b[2]=ff(ac 255), b[3]=13, b[4]=09(len-1), b[5..6]=CRC.
     *     Note: Downlink Logon resume verified: b[0]=07, b[1]=82(gs 2, flag bit 7=1), b[2]=ff(ac 255), b[3..5]=00 03 00, b[6]=38(len-1), b[7..8]=CRC.
     */
    int gs_id = b[1] & 0x7F;
    bool is_uplink = ((b[0] & 0x02u) == 0);

    if (!is_uplink && hdr_len >= 9) {
        int ac_id = b[2];
        int n_lpdus = (int)(hdr_len - 8);
        size_t pos = hdr_len;
        for (int i = 0; i < n_lpdus; i++) {
            size_t llen = (size_t)b[6 + i] + 1;
            if (pos + llen > n) break;
            emit_lpdu(pr, f, b + pos, llen, gs_id, ac_id, false);
            pos += llen;
        }
    } else if (hdr_len >= 7) {
        /* Uplink MPDU:
         * Single LPDU (hdr_len == 7): b[2] = ac_id, b[3] = ctrl, b[4] = len-1.
         * Multi-LPDU uplink (hdr_len > 7):
         *   Try 3-byte entries (ac_id, ctrl, len-1) starting at b[2],
         *   else 2-byte entries (ac_id, len-1) after b[2..base-1],
         *   else 1-byte lengths for same ac_id = b[2] starting at b[4].
         */
        if (hdr_len == 7) {
            int ac_id = b[2];
            size_t llen = (size_t)b[4] + 1;
            if (hdr_len + llen <= n && llen >= 3) {
                emit_lpdu(pr, f, b + hdr_len, llen, gs_id, ac_id, true);
            }
        } else {
            /* Try 3-byte per-LPDU descriptors starting at b[2]: (ac_id, ctrl, len-1) */
            bool matched = false;
            size_t body = hdr_len - 4; /* excluding b[0..1] and 2-byte CRC */
            if (body % 3 == 0) {
                size_t l0 = (size_t)b[4] + 1;
                if (hdr_len + l0 <= n && l0 >= 3) {
                    uint16_t c0 = hfdl_crc16(b + hdr_len, l0 - 2);
                    uint16_t s0 = (uint16_t)(b[hdr_len + l0 - 2] | (b[hdr_len + l0 - 1] << 8));
                    if (c0 == s0) {
                        int nl = (int)(body / 3);
                        size_t pos = hdr_len;
                        for (int i = 0; i < nl; i++) {
                            int ac_id = b[2 + 3 * i];
                            size_t llen = (size_t)b[2 + 3 * i + 2] + 1;
                            if (pos + llen > n) break;
                            emit_lpdu(pr, f, b + pos, llen, gs_id, ac_id, true);
                            pos += llen;
                        }
                        matched = true;
                    }
                }
            }
            if (!matched) {
                /* Try 1-byte lengths starting at b[4] with shared ac_id = b[2] (or b[2+2i], b[3+2i]) */
                size_t l0 = (size_t)b[4] + 1;
                if (hdr_len + l0 <= n && l0 >= 3) {
                    uint16_t c0 = hfdl_crc16(b + hdr_len, l0 - 2);
                    uint16_t s0 = (uint16_t)(b[hdr_len + l0 - 2] | (b[hdr_len + l0 - 1] << 8));
                    if (c0 == s0) {
                        int ac_id = b[2];
                        int nl = (int)(hdr_len - 6);
                        size_t pos = hdr_len;
                        for (int i = 0; i < nl; i++) {
                            size_t llen = (size_t)b[4 + i] + 1;
                            if (pos + llen > n) break;
                            emit_lpdu(pr, f, b + pos, llen, gs_id, ac_id, true);
                            pos += llen;
                        }
                        matched = true;
                    }
                }
            }
            if (!matched && body % 2 == 0) {
                /* Try 2-byte descriptors (ac_id, len-1) starting at b[2] */
                int nl = (int)(body / 2);
                size_t pos = hdr_len;
                for (int i = 0; i < nl; i++) {
                    int ac_id = b[2 + 2 * i];
                    size_t llen = (size_t)b[2 + 2 * i + 1] + 1;
                    if (pos + llen > n) break;
                    emit_lpdu(pr, f, b + pos, llen, gs_id, ac_id, true);
                    pos += llen;
                }
            }
        }
    }
}

/* -------------------------------------------------------------------------- */
/* Lifecycle & Top-Level Dispatch                                             */
/* -------------------------------------------------------------------------- */

hfdl_proto_t *hfdl_proto_create(const hfdl_systable_t *st, const char *station_id,
                                bool output_corrupted, bool output_mpdus, FILE *out_fp) {
    hfdl_proto_t *pr = calloc(1, sizeof(*pr));
    if (!pr) return NULL;
    if (st) pr->st = *st;
    if (station_id) {
        strncpy(pr->station_id, station_id, sizeof(pr->station_id) - 1);
    }
    pr->output_corrupted = output_corrupted;
    pr->output_mpdus = output_mpdus;
    pr->out_fp = out_fp ? out_fp : stdout;
    la_config_set_int("acars_bearer", LA_ACARS_BEARER_HFDL);
    pr->reasm = la_reasm_ctx_new();
    return pr;
}

void hfdl_proto_destroy(hfdl_proto_t *pr) {
    if (!pr) return;
    if (pr->reasm) la_reasm_ctx_destroy(pr->reasm);
    la_config_destroy();
    free(pr);
}

void hfdl_proto_process_frame(hfdl_proto_t *pr, const hfdl_frame_t *frame) {
    if (!pr || !frame || frame->n_bytes < 9) return;
    if (frame->is_spdu) {
        decode_spdu(pr, frame);
    } else {
        decode_mpdu(pr, frame);
    }
}
