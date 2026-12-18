/*
 * hfdl_sdr.c - IQ input sources: libairspyhf, SoapySDR (RSP1A/RSP1/etc.), and file/stdin
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#include "hfdl_sdr.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <ctype.h>
#include <math.h>
#include <time.h>
#include <unistd.h>

#ifdef HAVE_AIRSPYHF
#include <airspyhf.h>
#endif

#ifdef HAVE_SOAPYSDR
#define HFDL_SOAPY_STALL_SEC 10
#include <SoapySDR/Device.h>
#include <SoapySDR/Formats.h>
#include <SoapySDR/Errors.h>
#endif

#ifdef HAVE_SOAPYSDR
static double now_mono_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}
#endif

static double now_utc_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

/* A retune the callback asked for and the loop has not done yet */
static bool tune_wanted(const hfdl_sdr_cfg_t *cfg) {
    return cfg->tune_req && __atomic_load_n(cfg->tune_req, __ATOMIC_ACQUIRE)
                            != __atomic_load_n(cfg->tune_done, __ATOMIC_ACQUIRE);
}

static void tune_finish(const hfdl_sdr_cfg_t *cfg, bool ok) {
    __atomic_store_n(cfg->tune_ok, ok ? 1 : 0, __ATOMIC_RELAXED);
    __atomic_store_n(cfg->tune_done, __atomic_load_n(cfg->tune_req, __ATOMIC_ACQUIRE), __ATOMIC_RELEASE);
}

#ifdef HAVE_AIRSPYHF
typedef struct {
    hfdl_iq_cb_t cb;
    void *user_ctx;
    double sample_rate;
    volatile int *stop_flag;
} airspy_ctx_t;

static int airspy_rx_cb(airspyhf_transfer_t *transfer) {
    airspy_ctx_t *ctx = (airspy_ctx_t *)transfer->ctx;
    if (*ctx->stop_flag) return 1;
    if (transfer->sample_count > 0 && transfer->samples) {
        double t_end = now_utc_sec();
        double t_start = t_end - (double)transfer->sample_count / ctx->sample_rate;
        ctx->cb((const float complex *)transfer->samples,
                (size_t)transfer->sample_count, t_start, ctx->user_ctx);
    }
    return (*ctx->stop_flag) ? 1 : 0;
}

static int run_airspyhf(const hfdl_sdr_cfg_t *cfg, volatile int *stop_flag,
                        hfdl_iq_cb_t cb, void *user_ctx) {
    airspyhf_device_t *dev = NULL;
    int r;
    if (cfg->has_serial) {
        r = airspyhf_open_sn(&dev, cfg->serial);
    } else {
        r = airspyhf_open(&dev);
    }
    if (r != AIRSPYHF_SUCCESS || !dev) {
        fprintf(stderr, "hfdl-rx: airspyhf_open() failed (%d)\n", r);
        return 1;
    }

    r = airspyhf_set_samplerate(dev, (uint32_t)cfg->sample_rate);
    if (r != AIRSPYHF_SUCCESS) {
        fprintf(stderr, "hfdl-rx: airspyhf_set_samplerate(%.0f) failed (%d)\n", cfg->sample_rate, r);
        airspyhf_close(dev);
        return 1;
    }

    /* whole hertz: airspyhf_set_freq_double() is missing from older libairspyhf */
    r = airspyhf_set_freq(dev, (uint32_t)llround(cfg->centre_hz));
    if (r != AIRSPYHF_SUCCESS) {
        fprintf(stderr, "hfdl-rx: airspyhf_set_freq(%.1f) failed (%d)\n", cfg->centre_hz, r);
        airspyhf_close(dev);
        return 1;
    }

    airspyhf_set_lib_dsp(dev, 1);
    airspyhf_set_hf_lna(dev, cfg->lna ? 1 : 0);
    if (cfg->agc >= 0) {
        airspyhf_set_hf_agc(dev, cfg->agc ? 1 : 0);
    } else {
        airspyhf_set_hf_agc(dev, 1);
    }
    if (cfg->att >= 0 && cfg->att <= 8) {
        airspyhf_set_hf_agc(dev, 0);
        airspyhf_set_hf_att(dev, (uint8_t)cfg->att);
    }

    airspy_ctx_t actx = {
        .cb = cb,
        .user_ctx = user_ctx,
        .sample_rate = cfg->sample_rate,
        .stop_flag = stop_flag
    };

    r = airspyhf_start(dev, airspy_rx_cb, &actx);
    if (r != AIRSPYHF_SUCCESS) {
        fprintf(stderr, "hfdl-rx: airspyhf_start() failed (%d)\n", r);
        airspyhf_close(dev);
        return 1;
    }

    while (!*stop_flag && airspyhf_is_streaming(dev)) {
        if (tune_wanted(cfg)) {
            double hz = *cfg->tune_hz;
            r = airspyhf_set_freq(dev, (uint32_t)llround(hz));
            if (r != AIRSPYHF_SUCCESS) {
                fprintf(stderr, "hfdl-rx: airspyhf_set_freq(%.1f) failed (%d)\n", hz, r);
            }
            tune_finish(cfg, r == AIRSPYHF_SUCCESS);
        }
        struct timespec sl = { 0, 20000000L }; /* 20 ms */
        nanosleep(&sl, NULL);
    }

    airspyhf_stop(dev);
    airspyhf_close(dev);
    return 0;
}
#endif /* HAVE_AIRSPYHF */

#ifdef HAVE_SOAPYSDR
static char *trim_inplace(char *s) {
    while (*s && isspace((unsigned char)*s)) s++;
    size_t n = strlen(s);
    while (n > 0 && isspace((unsigned char)s[n - 1])) s[--n] = '\0';
    return s;
}

/* The device's own name for an antenna given short: an exact name (any case), or one
 * whose last word it is ("B" for SoapySDRPlay3's "Antenna B"), or the name with '_'
 * or '-' for its spaces ("Antenna_B"), as the settings file splits options on spaces.
 * Returns a malloc'd name, or NULL when none matches (the given name is then tried as is). */
static char *soapy_match_antenna(SoapySDRDevice *dev, const char *want) {
    size_t n = 0;
    char **names = SoapySDRDevice_listAntennas(dev, SOAPY_SDR_RX, 0, &n);
    char *found = NULL;
    for (int pass = 0; pass < 3 && !found; pass++) {
        for (size_t i = 0; i < n && !found; i++) {
            const char *s = names[i];
            if (pass == 0) {
                if (strcasecmp(s, want) == 0) found = strdup(s);
            } else if (pass == 1) {
                const char *sp = strrchr(s, ' ');
                if (sp && strcasecmp(sp + 1, want) == 0) found = strdup(s);
            } else {
                size_t len = strlen(s);
                if (len != strlen(want)) continue;
                bool same = true;
                for (size_t k = 0; k < len && same; k++) {
                    char a = s[k], b = want[k];
                    if (a == ' ' && (b == '_' || b == '-')) continue;
                    same = tolower((unsigned char)a) == tolower((unsigned char)b);
                }
                if (same) found = strdup(s);
            }
        }
    }
    SoapySDRStrings_clear(&names, n);
    return found;
}

static void apply_soapy_kv(SoapySDRDevice *dev, const char *spec, bool is_gain, bool verbose) {
    if (!spec || !*spec) return;
    char *copy = strdup(spec);
    if (!copy) return;
    char *p = copy;
    while (p && *p) {
        char *comma = strchr(p, ',');
        if (comma) *comma = '\0';
        char *eq = strchr(p, '=');
        if (eq) {
            *eq = '\0';
            char *k = trim_inplace(p);
            char *v = trim_inplace(eq + 1);
            if (*k && *v) {
                if (is_gain) {
                    double gv = strtod(v, NULL);
                    if (SoapySDRDevice_setGainElement(dev, SOAPY_SDR_RX, 0, k, gv) != 0) {
                        fprintf(stderr, "hfdl-rx: soapysdr setGainElement(%s=%.1f) warning: %s\n",
                                k, gv, SoapySDRDevice_lastError());
                    } else if (verbose) {
                        fprintf(stderr, "[hfdl-rx] soapysdr gain %s=%.1f\n", k, gv);
                    }
                } else {
                    if (SoapySDRDevice_writeSetting(dev, k, v) != 0) {
                        fprintf(stderr, "hfdl-rx: soapysdr writeSetting(%s=%s) warning: %s\n",
                                k, v, SoapySDRDevice_lastError());
                    } else if (verbose) {
                        fprintf(stderr, "[hfdl-rx] soapysdr setting %s=%s\n", k, v);
                    }
                }
            }
        }
        p = comma ? (comma + 1) : NULL;
    }
    free(copy);
}

static bool spec_mentions_ifgr(const char *spec) {
    if (!spec) return false;
    return (strstr(spec, "IFGR") != NULL || strstr(spec, "ifgr") != NULL);
}

static int run_soapysdr(const hfdl_sdr_cfg_t *cfg, volatile int *stop_flag,
                        hfdl_iq_cb_t cb, void *user_ctx) {
    SoapySDRDevice *dev = SoapySDRDevice_makeStrArgs(cfg->soapy_args ? cfg->soapy_args : "");
    if (!dev) {
        fprintf(stderr, "hfdl-rx: SoapySDRDevice_makeStrArgs(\"%s\") failed: %s\n",
                cfg->soapy_args ? cfg->soapy_args : "", SoapySDRDevice_lastError());
        return 1;
    }

    /* Apply device settings (e.g. rfnotch_ctrl=true, dabnotch_ctrl=true on RSP1A) */
    apply_soapy_kv(dev, cfg->soapy_settings, false, cfg->verbose);

    if (cfg->antenna && *cfg->antenna) {
        char *ant = soapy_match_antenna(dev, cfg->antenna);
        const char *use = ant ? ant : cfg->antenna;
        if (SoapySDRDevice_setAntenna(dev, SOAPY_SDR_RX, 0, use) != 0) {
            fprintf(stderr, "hfdl-rx: soapysdr setAntenna(%s) warning: %s\n",
                    use, SoapySDRDevice_lastError());
        } else if (ant && strcmp(ant, cfg->antenna) != 0) {
            fprintf(stderr, "[hfdl-rx] antenna '%s' is \"%s\"\n", cfg->antenna, ant);
        }
        free(ant);
    }

    if (SoapySDRDevice_setSampleRate(dev, SOAPY_SDR_RX, 0, cfg->sample_rate) != 0) {
        fprintf(stderr, "hfdl-rx: soapysdr setSampleRate(%.0f) failed: %s\n",
                cfg->sample_rate, SoapySDRDevice_lastError());
        SoapySDRDevice_unmake(dev);
        return 1;
    }
    double actual_rate = SoapySDRDevice_getSampleRate(dev, SOAPY_SDR_RX, 0);
    if (actual_rate <= 0.0) actual_rate = cfg->sample_rate;
    if (fabs(actual_rate - cfg->sample_rate) > 10.0) {
        fprintf(stderr, "hfdl-rx: warning: requested sample rate %.0f Hz, device set %.0f Hz\n",
                cfg->sample_rate, actual_rate);
    }

    if (cfg->bandwidth_hz > 0.0) {
        if (SoapySDRDevice_setBandwidth(dev, SOAPY_SDR_RX, 0, cfg->bandwidth_hz) != 0) {
            fprintf(stderr, "hfdl-rx: soapysdr setBandwidth(%.0f) warning: %s\n",
                    cfg->bandwidth_hz, SoapySDRDevice_lastError());
        }
    }

    if (SoapySDRDevice_setFrequency(dev, SOAPY_SDR_RX, 0, cfg->centre_hz, NULL) != 0) {
        fprintf(stderr, "hfdl-rx: soapysdr setFrequency(%.1f) failed: %s\n",
                cfg->centre_hz, SoapySDRDevice_lastError());
        SoapySDRDevice_unmake(dev);
        return 1;
    }

    if (cfg->ppm != 0.0) {
        SoapySDRDevice_setFrequencyComponent(dev, SOAPY_SDR_RX, 0, "CORR", cfg->ppm, NULL);
    }

    /*
     * Gain / AGC ordering matters on SoapySDRPlay3 (RSP1A):
     *   - IF AGC is enabled by default on RSP1A and blocks manual IFGR changes.
     *   - If the user sets explicit --agc, honor it; else disable AGC only when
     *     manual overall gain or manual IFGR was requested, otherwise enable AGC
     *     when supported (allowing manual RFGR alongside IF AGC on RSP1A).
     */
    if (SoapySDRDevice_hasGainMode(dev, SOAPY_SDR_RX, 0)) {
        bool want_agc;
        if (cfg->agc >= 0) {
            want_agc = (cfg->agc != 0);
        } else if (cfg->has_gain || spec_mentions_ifgr(cfg->gain_elements)) {
            want_agc = false;
        } else {
            want_agc = true;
        }
        SoapySDRDevice_setGainMode(dev, SOAPY_SDR_RX, 0, want_agc);
    }

    if (cfg->has_gain) {
        if (SoapySDRDevice_setGain(dev, SOAPY_SDR_RX, 0, cfg->gain_db) != 0) {
            fprintf(stderr, "hfdl-rx: soapysdr setGain(%.1f) warning: %s\n",
                    cfg->gain_db, SoapySDRDevice_lastError());
        }
    }
    apply_soapy_kv(dev, cfg->gain_elements, true, cfg->verbose);

    if (cfg->verbose) {
        char *drv = SoapySDRDevice_getDriverKey(dev);
        char *hw  = SoapySDRDevice_getHardwareKey(dev);
        fprintf(stderr, "[hfdl-rx] soapysdr driver=%s hw=%s freq=%.1f Hz rate=%.0f Hz bw=%.0f Hz agc=%d\n",
                drv ? drv : "?", hw ? hw : "?",
                SoapySDRDevice_getFrequency(dev, SOAPY_SDR_RX, 0),
                actual_rate,
                SoapySDRDevice_getBandwidth(dev, SOAPY_SDR_RX, 0),
                SoapySDRDevice_hasGainMode(dev, SOAPY_SDR_RX, 0) ? (int)SoapySDRDevice_getGainMode(dev, SOAPY_SDR_RX, 0) : -1);
        free(drv);
        free(hw);
    }

    SoapySDRKwargs sargs;
    memset(&sargs, 0, sizeof(sargs));
    size_t chan = 0;
    SoapySDRStream *rx = SoapySDRDevice_setupStream(dev, SOAPY_SDR_RX, SOAPY_SDR_CF32, &chan, 1, &sargs);
    if (!rx) {
        fprintf(stderr, "hfdl-rx: soapysdr setupStream failed: %s\n", SoapySDRDevice_lastError());
        SoapySDRDevice_unmake(dev);
        return 1;
    }

    if (SoapySDRDevice_activateStream(dev, rx, 0, 0, 0) != 0) {
        fprintf(stderr, "hfdl-rx: soapysdr activateStream failed: %s\n", SoapySDRDevice_lastError());
        SoapySDRDevice_closeStream(dev, rx);
        SoapySDRDevice_unmake(dev);
        return 1;
    }

    /*
     * Cap reads to 4096 samples with generous tail padding:
     * SoapyMiri (RSP1/MSi2500) segfaults on reads >= 16384 or tight buffers,
     * while 4096 works smoothly for both SoapyMiri and SoapySDRPlay3 (RSP1A).
     */
    const size_t chunk = 4096;
    float complex *buf = malloc((chunk + 65536) * sizeof(float complex));
    if (!buf) {
        SoapySDRDevice_deactivateStream(dev, rx, 0, 0);
        SoapySDRDevice_closeStream(dev, rx);
        SoapySDRDevice_unmake(dev);
        return 1;
    }

    /*
     * Stall watchdog: readStream timeouts are retried, but if the device sends
     * nothing at all for HFDL_SOAPY_STALL_SEC (driver service hung, radio gone
     * from USB), exit non-zero so the caller restarts us instead of sitting silent.
     * An overflow means samples are flowing, so it counts as alive.
     */
    double last_alive = now_mono_sec();
    int ret = 0;

    /* Discard ~0.25 s so tuner PLL and AGC settle */
    size_t skip = (size_t)(actual_rate * 0.25);
    int consec_errs = 0;
    while (!*stop_flag && skip > 0) {
        void *buffs[] = { buf };
        int flags = 0;
        long long time_ns = 0;
        size_t want = (skip < chunk) ? skip : chunk;
        int r = SoapySDRDevice_readStream(dev, rx, buffs, want, &flags, &time_ns, 250000);
        if (r > 0 || r == SOAPY_SDR_OVERFLOW) {
            if (r > 0) skip = ((size_t)r >= skip) ? 0 : (skip - (size_t)r);
            consec_errs = 0;
            last_alive = now_mono_sec();
        } else if (r != SOAPY_SDR_TIMEOUT && ++consec_errs > 20) {
            break;
        }
        if (now_mono_sec() - last_alive > HFDL_SOAPY_STALL_SEC) {
            fprintf(stderr, "hfdl-rx: soapysdr sent no samples for %d s; giving up\n", HFDL_SOAPY_STALL_SEC);
            ret = 1;
            break;
        }
    }

    consec_errs = 0;
    while (!*stop_flag && ret == 0) {
        void *buffs[] = { buf };
        int flags = 0;
        long long time_ns = 0;
        int r = SoapySDRDevice_readStream(dev, rx, buffs, chunk, &flags, &time_ns, 250000);
        if (r > 0) {
            double t_end = now_utc_sec();
            double t_start = t_end - (double)r / actual_rate;
            cb(buf, (size_t)r, t_start, user_ctx);
            consec_errs = 0;
            last_alive = now_mono_sec();
            if (tune_wanted(cfg)) {
                double hz = *cfg->tune_hz;
                int fr = SoapySDRDevice_setFrequency(dev, SOAPY_SDR_RX, 0, hz, NULL);
                if (fr != 0) {
                    fprintf(stderr, "hfdl-rx: soapysdr setFrequency(%.1f) failed: %s\n",
                            hz, SoapySDRDevice_lastError());
                }
                tune_finish(cfg, fr == 0);
                last_alive = now_mono_sec();
            }
        } else if (r == SOAPY_SDR_OVERFLOW) {
            last_alive = now_mono_sec();
        } else if (r != SOAPY_SDR_TIMEOUT) {
            if (++consec_errs > 25) {
                fprintf(stderr, "hfdl-rx: soapysdr readStream fatal error %d (%s)\n",
                        r, SoapySDR_errToStr(r));
                ret = 1;
                break;
            }
        }
        if (now_mono_sec() - last_alive > HFDL_SOAPY_STALL_SEC) {
            fprintf(stderr, "hfdl-rx: soapysdr sent no samples for %d s; giving up\n", HFDL_SOAPY_STALL_SEC);
            ret = 1;
            break;
        }
    }

    free(buf);
    SoapySDRDevice_deactivateStream(dev, rx, 0, 0);
    SoapySDRDevice_closeStream(dev, rx);
    SoapySDRDevice_unmake(dev);
    return ret;
}
#endif /* HAVE_SOAPYSDR */

#ifdef HAVE_SOAPYSDR
/* One-line, comma-separated form of enumeration args, values with commas or '=' quoted out */
static void print_kwargs_line(const SoapySDRKwargs *kw, FILE *out) {
    for (size_t i = 0; i < kw->size; i++) {
        const char *v = kw->vals[i] ? kw->vals[i] : "";
        fprintf(out, "%s%s=", i ? "," : "", kw->keys[i]);
        for (const char *c = v; *c; c++) fputc((*c == ',' || *c == '\n') ? ' ' : *c, out);
    }
    fputc('\n', out);
}

int hfdl_soapy_list(const char *args, FILE *out) {
    size_t n = 0;
    SoapySDRKwargs *list = SoapySDRDevice_enumerateStrArgs(args ? args : "", &n);
    for (size_t i = 0; i < n; i++) print_kwargs_line(&list[i], out);
    SoapySDRKwargsList_clear(list, n);
    return (int)n;
}

static void print_ranges(FILE *out, const char *label, SoapySDRRange *r, size_t n, double scale, const char *unit) {
    fprintf(out, "  %-16s", label);
    if (!n) fprintf(out, " (none reported)");
    for (size_t i = 0; i < n; i++) {
        if (r[i].minimum == r[i].maximum) fprintf(out, "%s %g", i ? "," : "", r[i].minimum / scale);
        else fprintf(out, "%s %g-%g", i ? "," : "", r[i].minimum / scale, r[i].maximum / scale);
    }
    fprintf(out, " %s\n", unit);
}

static void probe_one(const SoapySDRKwargs *enum_args, FILE *out) {
    char *as = SoapySDRKwargs_toString(enum_args);
    fprintf(out, "device: %s\n", as ? as : "?");
    SoapySDRDevice *dev = SoapySDRDevice_make(enum_args);
    if (!dev) {
        fprintf(out, "  cannot open: %s\n  (another program using it? stop hfdl-receiver first)\n\n",
                SoapySDRDevice_lastError());
        free(as);
        return;
    }
    free(as);
    char *drv = SoapySDRDevice_getDriverKey(dev), *hw = SoapySDRDevice_getHardwareKey(dev);
    fprintf(out, "  driver          %s\n  hardware        %s\n", drv ? drv : "?", hw ? hw : "?");
    free(drv); free(hw);
    SoapySDRKwargs info = SoapySDRDevice_getHardwareInfo(dev);
    for (size_t i = 0; i < info.size; i++) fprintf(out, "  info            %s=%s\n", info.keys[i], info.vals[i]);
    SoapySDRKwargs_clear(&info);
    fprintf(out, "  rx channels     %zu\n", SoapySDRDevice_getNumChannels(dev, SOAPY_SDR_RX));

    size_t n = 0;
    char **ants = SoapySDRDevice_listAntennas(dev, SOAPY_SDR_RX, 0, &n);
    fprintf(out, "  antennas       ");
    for (size_t i = 0; i < n; i++) fprintf(out, "%s%s", i ? ", " : " ", ants[i]);
    fprintf(out, "\n");
    SoapySDRStrings_clear(&ants, n);

    SoapySDRRange *r = SoapySDRDevice_getFrequencyRange(dev, SOAPY_SDR_RX, 0, &n);
    print_ranges(out, "frequency", r, n, 1e6, "MHz");
    free(r);
    r = SoapySDRDevice_getSampleRateRange(dev, SOAPY_SDR_RX, 0, &n);
    print_ranges(out, "sample rates", r, n, 1e6, "MS/s");
    free(r);
    r = SoapySDRDevice_getBandwidthRange(dev, SOAPY_SDR_RX, 0, &n);
    print_ranges(out, "IF bandwidths", r, n, 1e3, "kHz");
    free(r);

    fprintf(out, "  agc             %s\n", SoapySDRDevice_hasGainMode(dev, SOAPY_SDR_RX, 0) ? "yes" : "no");
    SoapySDRRange g = SoapySDRDevice_getGainRange(dev, SOAPY_SDR_RX, 0);
    fprintf(out, "  gain (overall)  %g-%g dB\n", g.minimum, g.maximum);
    char **gains = SoapySDRDevice_listGains(dev, SOAPY_SDR_RX, 0, &n);
    for (size_t i = 0; i < n; i++) {
        SoapySDRRange e = SoapySDRDevice_getGainElementRange(dev, SOAPY_SDR_RX, 0, gains[i]);
        fprintf(out, "  gain element    %s %g-%g\n", gains[i], e.minimum, e.maximum);
    }
    SoapySDRStrings_clear(&gains, n);

    SoapySDRArgInfo *si = SoapySDRDevice_getSettingInfo(dev, &n);
    for (size_t i = 0; i < n; i++) {
        char *v = SoapySDRDevice_readSetting(dev, si[i].key);
        fprintf(out, "  setting         %s=%s\n", si[i].key, v ? v : "");
        free(v);
    }
    SoapySDRArgInfoList_clear(si, n);
    SoapySDRDevice_unmake(dev);
    fprintf(out, "\n");
}

int hfdl_soapy_probe(const char *args, FILE *out) {
    size_t n = 0;
    SoapySDRKwargs *list = SoapySDRDevice_enumerateStrArgs(args ? args : "", &n);
    if (n == 0) {
        fprintf(out, "no SoapySDR device found%s%s\n", (args && *args) ? " for " : "", (args && *args) ? args : "");
        SoapySDRKwargsList_clear(list, n);
        return 1;
    }
    for (size_t i = 0; i < n; i++) probe_one(&list[i], out);
    SoapySDRKwargsList_clear(list, n);
    return 0;
}
#else
int hfdl_soapy_list(const char *args, FILE *out) { (void)args; (void)out; return -1; }
int hfdl_soapy_probe(const char *args, FILE *out) {
    (void)args;
    fprintf(out, "hfdl-rx: built without SoapySDR support (install libsoapysdr-dev and rebuild)\n");
    return 1;
}
#endif /* HAVE_SOAPYSDR */

static int run_file(const hfdl_sdr_cfg_t *cfg, volatile int *stop_flag,
                    hfdl_iq_cb_t cb, void *user_ctx) {
    FILE *fp = stdin;
    bool close_fp = false;
    bool is_stdin = (!cfg->iq_file || strcmp(cfg->iq_file, "-") == 0);
    if (!is_stdin) {
        fp = fopen(cfg->iq_file, "rb");
        if (!fp) {
            fprintf(stderr, "hfdl-rx: cannot open IQ file: %s\n", cfg->iq_file);
            return 1;
        }
        close_fp = true;
    }

    const size_t chunk = 16384;
    size_t elem_bytes = (cfg->fmt == HFDL_FMT_CF32) ? 8 : (cfg->fmt == HFDL_FMT_CS16 ? 4 : 2);
    uint8_t *raw = malloc(chunk * elem_bytes);
    float complex *iq = malloc(chunk * sizeof(float complex));
    if (!raw || !iq) {
        free(raw); free(iq);
        if (close_fp) fclose(fp);
        return 1;
    }

    double t_file_start = now_utc_sec();
    uint64_t sample_idx = 0;

    while (!*stop_flag) {
        size_t got = fread(raw, elem_bytes, chunk, fp);
        if (got == 0) break;

        if (cfg->fmt == HFDL_FMT_CF32) {
            memcpy(iq, raw, got * sizeof(float complex));
        } else if (cfg->fmt == HFDL_FMT_CS16) {
            const int16_t *s16 = (const int16_t *)raw;
            const float inv = 1.0f / 32768.0f;
            for (size_t i = 0; i < got; i++) {
                iq[i] = ((float)s16[2 * i] * inv) + ((float)s16[2 * i + 1] * inv) * I;
            }
        } else {
            const float inv = 1.0f / 127.5f;
            for (size_t i = 0; i < got; i++) {
                float re = ((float)raw[2 * i] - 127.5f) * inv;
                float im = ((float)raw[2 * i + 1] - 127.5f) * inv;
                iq[i] = re + im * I;
            }
        }

        double t_start = is_stdin
            ? (now_utc_sec() - (double)got / cfg->sample_rate)
            : (t_file_start + (double)sample_idx / cfg->sample_rate);
        cb(iq, got, t_start, user_ctx);
        sample_idx += got;
        if (tune_wanted(cfg)) {
            tune_finish(cfg, true);     /* a recording: only the channels change */
        }
    }

    free(raw);
    free(iq);
    if (close_fp) fclose(fp);
    return 0;
}

int hfdl_sdr_run(const hfdl_sdr_cfg_t *cfg, volatile int *stop_flag,
                 hfdl_iq_cb_t cb, void *user_ctx) {
    if (cfg->soapy_args && *cfg->soapy_args) {
#ifdef HAVE_SOAPYSDR
        return run_soapysdr(cfg, stop_flag, cb, user_ctx);
#else
        fprintf(stderr, "hfdl-rx: built without SoapySDR support (install libsoapysdr-dev and rebuild)\n");
        return 1;
#endif
    }
    if (cfg->use_airspyhf) {
#ifdef HAVE_AIRSPYHF
        return run_airspyhf(cfg, stop_flag, cb, user_ctx);
#else
        fprintf(stderr, "hfdl-rx: built without libairspyhf support (install libairspyhf-dev and rebuild)\n");
        return 1;
#endif
    }
    return run_file(cfg, stop_flag, cb, user_ctx);
}
