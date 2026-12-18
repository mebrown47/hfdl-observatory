/*
 * hfdl_rx.c - Clean-room C11 HFDL receiver & multi-channel decoder
 *
 * Usage:
 *   hfdl-rx --airspyhf --centerfreq 6613 --system-table data/systable.json 6529 6532 ...
 *   hfdl-rx --iq-file cap.cf32 --sample-format CF32 --sample-rate 768000 \
 *           --centerfreq 6613 --system-table data/systable.json 6661 ...
 *
 * Copyright (c) 2026 Mike Brown
 * SPDX-License-Identifier: MIT
 */

#include "hfdl_tables.h"
#include "hfdl_channelizer.h"
#include "hfdl_demod.h"
#include "hfdl_proto.h"
#include "hfdl_sdr.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <signal.h>
#include <unistd.h>
#include <time.h>
#include <math.h>
#include <pthread.h>
#include <libacars/version.h>

#define HFDL_RX_VERSION "0.2.0"

static volatile int g_stop = 0;

static void on_probe_timeout(int sig) {
    (void)sig;
    static const char msg[] = "\nhfdl-rx: --probe gave up after 30 s: the SoapySDR module stopped answering "
                              "(the details above are still valid)\n";
    ssize_t w = write(STDOUT_FILENO, msg, sizeof(msg) - 1);
    (void)w;
    _exit(3);
}

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

/*
 * --control-stdin: "tune ID CENTRE_KHZ CHAN_KHZ..." lines move the decoder to
 * another band without closing the radio (so the SDRplay API service does not
 * see a device released and selected again at each band change). The control
 * thread only parks the request here; the capture thread picks it up in
 * on_iq_block, asks the capture loop to tune the radio, then rebuilds the
 * channelizer and demodulators and answers with an "hfdl_tuned" line.
 * End of input (the receiver gone) stops the decoder.
 */
typedef struct {
    pthread_mutex_t mu;
    int gen;                    /* bumped by each tune line */
    long long id;
    double centre_hz;
    double chans_hz[HFDL_MAX_CHANNELS];
    int n_chans;
} tune_request_t;

static tune_request_t g_tune = { .mu = PTHREAD_MUTEX_INITIALIZER };
static int g_tune_req, g_tune_done, g_tune_ok;
static double g_tune_hz;

typedef struct {
    hfdl_channelizer_t *chz;
    hfdl_demod_t *demods[HFDL_MAX_CHANNELS];
    int n_chans;
    hfdl_proto_t *proto;
    double last_stats_t;
    double stats_interval;
    double centre_khz;
    double sample_rate;
    bool verbose;
    FILE *out_fp;
    /* retuning */
    int tune_seen;              /* the last g_tune.gen taken up */
    bool tuning;                /* waiting for the capture loop to tune the radio */
    int tune_sent;              /* g_tune_req value asked for */
    tune_request_t next;        /* the band being moved to */
    double settle_until;        /* drop samples until then: the radio is settling */
} app_ctx_t;

static void on_frame(const hfdl_frame_t *frame, void *user_ctx) {
    app_ctx_t *app = (app_ctx_t *)user_ctx;
    if (app->verbose) {
        fprintf(stderr, "[hfdl-rx] frame f=%.1f kHz rate=%d slot=%c skew=%+.2f Hz sig=%.1f noise=%.1f mse=%.3f m2=%d spdu=%d hex=",
                frame->freq_hz / 1000.0, frame->bit_rate, frame->slot, frame->freq_skew_hz,
                frame->sig_level_dbfs, frame->noise_level_dbfs, frame->eq_mse, frame->m2_shift, frame->is_spdu);
        for (size_t i = 0; i < frame->n_bytes && i < 20; i++) fprintf(stderr, "%02x", frame->bytes[i]);
        fputc('\n', stderr);
    }
    hfdl_proto_process_frame(app->proto, frame);
}

static void on_chan_samples(int ch_idx, const float complex *samples, int n_samples,
                            double block_time_sec, void *user_ctx) {
    app_ctx_t *app = (app_ctx_t *)user_ctx;
    if (ch_idx < 0 || ch_idx >= app->n_chans) return;

    hfdl_chan_stats_t st;
    hfdl_channelizer_get_stats(app->chz, ch_idx, &st);
    hfdl_demod_set_noise_dbfs(app->demods[ch_idx], st.noise_dbfs);
    hfdl_demod_feed(app->demods[ch_idx], samples, n_samples, block_time_sec);
}

static void maybe_emit_stats(app_ctx_t *app, double now_t) {
    if (app->stats_interval <= 0.0) return;
    if (app->last_stats_t == 0.0) {
        app->last_stats_t = now_t;
        return;
    }
    if (now_t - app->last_stats_t < app->stats_interval) return;
    app->last_stats_t = now_t;

    fprintf(app->out_fp, "{\"hfdl_stats\":{\"t\":%.3f,\"centre_khz\":%.1f,\"channels\":[",
            now_t, app->centre_khz);
    for (int i = 0; i < app->n_chans; i++) {
        hfdl_chan_stats_t st;
        hfdl_channelizer_get_stats(app->chz, i, &st);
        if (i > 0) fputc(',', app->out_fp);
        fprintf(app->out_fp, "{\"freq_khz\":%.1f,\"noise_dbfs\":%.1f,\"power_dbfs\":%.1f,\"peak_dbfs\":%.1f}",
                st.freq_hz / 1000.0, st.noise_dbfs, st.power_dbfs, st.peak_dbfs);
    }
    fprintf(app->out_fp, "]}}\n");
    fflush(app->out_fp);
}

/* One line from fd 0 with read(2), not stdio: a thread blocked in fgets(stdin)
   holds the stream's lock, and exit() would wait on it when it flushes streams */
static bool read_control_line(char *line, size_t size) {
    static char buf[8192];
    static size_t have = 0;
    for (;;) {
        char *nl = memchr(buf, '\n', have);
        if (nl) {
            size_t n = (size_t)(nl - buf) + 1;
            size_t keep = n < size ? n : size - 1;
            memcpy(line, buf, keep);
            line[keep] = '\0';
            memmove(buf, buf + n, have - n);
            have -= n;
            return true;
        }
        if (have == sizeof(buf)) have = 0;      /* an absurdly long line: drop it */
        ssize_t r = read(STDIN_FILENO, buf + have, sizeof(buf) - have);
        if (r <= 0) return false;
        have += (size_t)r;
    }
}

static void *control_thread(void *arg) {
    (void)arg;
    char line[8192];
    while (read_control_line(line, sizeof(line))) {
        char *save = NULL;
        char *w = strtok_r(line, " \t\r\n", &save);
        if (!w) continue;
        if (strcmp(w, "stop") == 0) break;
        if (strcmp(w, "tune") != 0) {
            fprintf(stderr, "hfdl-rx: control: unknown command '%s'\n", w);
            continue;
        }
        tune_request_t t;
        memset(&t, 0, sizeof(t));
        char *id = strtok_r(NULL, " \t\r\n", &save);
        char *centre = strtok_r(NULL, " \t\r\n", &save);
        char *ch;
        while ((ch = strtok_r(NULL, " \t\r\n", &save)) && t.n_chans < HFDL_MAX_CHANNELS) {
            t.chans_hz[t.n_chans++] = strtod(ch, NULL) * 1000.0;
        }
        if (!id || !centre || t.n_chans == 0 || strtod(centre, NULL) <= 0.0) {
            fprintf(stderr, "hfdl-rx: control: tune needs ID CENTRE_KHZ CHAN_KHZ...\n");
            continue;
        }
        pthread_mutex_lock(&g_tune.mu);
        g_tune.id = strtoll(id, NULL, 10);
        g_tune.centre_hz = strtod(centre, NULL) * 1000.0;
        memcpy(g_tune.chans_hz, t.chans_hz, sizeof(t.chans_hz));
        g_tune.n_chans = t.n_chans;
        g_tune.gen++;
        pthread_mutex_unlock(&g_tune.mu);
    }
    g_stop = 1;     /* "stop", or the receiver is gone: don't keep the radio */
    return NULL;
}

/* Tear the channels down and build them for app->next (the radio is already there) */
static bool rebuild_channels(app_ctx_t *app) {
    hfdl_demod_t *demods[HFDL_MAX_CHANNELS];
    for (int i = 0; i < app->next.n_chans; i++) {
        demods[i] = hfdl_demod_create(app->next.chans_hz[i], on_frame, app);
    }
    hfdl_channelizer_t *chz = hfdl_channelizer_create(app->sample_rate, app->next.centre_hz,
                                                      app->next.chans_hz, app->next.n_chans,
                                                      on_chan_samples, app);
    if (!chz) {
        for (int i = 0; i < app->next.n_chans; i++) hfdl_demod_destroy(demods[i]);
        return false;
    }
    hfdl_channelizer_destroy(app->chz);
    for (int i = 0; i < app->n_chans; i++) hfdl_demod_destroy(app->demods[i]);
    app->chz = chz;
    for (int i = 0; i < app->next.n_chans; i++) app->demods[i] = demods[i];
    app->n_chans = app->next.n_chans;
    app->centre_khz = app->next.centre_hz / 1000.0;
    app->last_stats_t = 0.0;
    return true;
}

static void tuned(app_ctx_t *app, bool ok, double t) {
    if (ok && !rebuild_channels(app)) ok = false;
    fprintf(app->out_fp, "{\"hfdl_tuned\":{\"t\":%.3f,\"id\":%lld,\"ok\":%s,\"centre_khz\":%.1f,\"channels\":[",
            t, app->next.id, ok ? "true" : "false", app->centre_khz);
    for (int i = 0; i < app->n_chans; i++) {
        hfdl_chan_stats_t st;
        hfdl_channelizer_get_stats(app->chz, i, &st);
        fprintf(app->out_fp, "%s%.1f", i ? "," : "", st.freq_hz / 1000.0);
    }
    fprintf(app->out_fp, "]}}\n");
    fflush(app->out_fp);
    app->tuning = false;
    app->settle_until = t + 0.3;
}

static void on_iq_block(const float complex *iq, size_t n_samples,
                        double start_time_sec, void *user_ctx) {
    app_ctx_t *app = (app_ctx_t *)user_ctx;
    if (!app->tuning && __atomic_load_n(&g_tune.gen, __ATOMIC_ACQUIRE) != app->tune_seen) {
        pthread_mutex_lock(&g_tune.mu);
        app->next = g_tune;
        app->tune_seen = g_tune.gen;
        pthread_mutex_unlock(&g_tune.mu);
        if (fabs(app->next.centre_hz - app->centre_khz * 1000.0) < 0.5) {
            tuned(app, true, start_time_sec);           /* same centre: channels only */
        } else {
            g_tune_hz = app->next.centre_hz;
            app->tune_sent = __atomic_add_fetch(&g_tune_req, 1, __ATOMIC_RELEASE);
            app->tuning = true;
            return;
        }
    }
    if (app->tuning) {
        if (__atomic_load_n(&g_tune_done, __ATOMIC_ACQUIRE) != app->tune_sent) return;   /* still moving */
        tuned(app, __atomic_load_n(&g_tune_ok, __ATOMIC_RELAXED) != 0, start_time_sec);
    }
    if (start_time_sec < app->settle_until) return;
    hfdl_channelizer_feed(app->chz, iq, n_samples, start_time_sec);
    maybe_emit_stats(app, start_time_sec);
}

static void usage(const char *prog) {
    fprintf(stderr,
        "hfdl-rx %s (libacars %s) - Clean-room HFDL receiver and decoder\n"
        "Usage: %s [options] FREQ_KHZ [FREQ_KHZ ...]\n"
        "  --airspyhf                  Read directly from Airspy HF+ via libairspyhf\n"
        "  --soapysdr ARGS             Read directly from SoapySDR device (e.g. driver=sdrplay or driver=miri)\n"
        "  --list-devices [ARGS]       List SoapySDR devices, one line of device args each, and exit\n"
        "  --probe [ARGS]              Open each SoapySDR device (or those matching ARGS), print what it\n"
        "                              offers (gains, rates, antennas, settings) and exit\n"
        "  --gain DB                   SoapySDR overall RX gain in dB\n"
        "  --gain-elements SPEC        SoapySDR per-stage gains (e.g. RFGR=0,IFGR=40)\n"
        "  --bandwidth HZ              SoapySDR analog IF bandwidth in Hz (0=driver default)\n"
        "  --antenna NAME              SoapySDR RX antenna port\n"
        "  --soapy-settings SPEC       SoapySDR device settings (e.g. rfnotch_ctrl=true,dabnotch_ctrl=true)\n"
        "  --ppm VAL                   Frequency correction in ppm\n"
        "  --serial HEX                Airspy HF+ serial number\n"
        "  --lna                       Enable HF+ LNA (+6 dB)\n"
        "  --agc on|off                AGC setting (HF+ or SoapySDR)\n"
        "  --attenuation 0..8          HF+ attenuator (6 dB steps)\n"
        "  --iq-file PATH              Read IQ from file or '-' for stdin\n"
        "  --control-stdin             Take commands on stdin: 'tune ID CENTRE_KHZ CHAN_KHZ...' moves to\n"
        "                              another band without closing the radio (answered by an\n"
        "                              hfdl_tuned line); 'stop' or end of input stops\n"
        "  --sample-format FMT         CF32 (default), CS16/CI16, CU8\n"
        "  --sample-rate HZ            Sample rate in Hz (default 768000)\n"
        "  --centerfreq KHZ            Centre frequency in kHz (required)\n"
        "  --system-table PATH         System table JSON or systable.conf\n"
        "  --station-id ID             Station identifier included in JSON output\n"
        "  --output-corrupted-pdus     Also emit CRC-failed PDUs\n"
        "  --output-mpdus              Also emit MPDU header lines\n"
        "  --stats-interval SECS       Emit per-channel noise/power JSON every N s (0=off)\n"
        "  --output SPEC               Ignored compatibility flag (always JSONL to stdout unless file=)\n"
        "  --utc                       Compatibility flag (timestamps are always UTC)\n"
        "  -v, --verbose               Verbose diagnostics to stderr\n"
        "  --version                   Print version and exit\n",
        HFDL_RX_VERSION, LA_VERSION, prog);
}

int main(int argc, char **argv) {
    hfdl_sdr_cfg_t scfg;
    memset(&scfg, 0, sizeof(scfg));
    scfg.sample_rate = 768000.0;
    scfg.agc = -1;
    scfg.att = -1;
    scfg.fmt = HFDL_FMT_CF32;
    scfg.iq_file = "-";

    const char *systable_path = NULL;
    const char *station_id = "";
    const char *out_path = NULL;
    bool output_corrupted = false;
    bool output_mpdus = false;
    bool have_centre = false;
    double stats_interval = 0.0;
    bool verbose = false;
    bool control_stdin = false;

    double chans_hz[HFDL_MAX_CHANNELS];
    int n_chans = 0;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        if (strcmp(a, "--version") == 0) {
            printf("hfdl-rx %s (libacars %s"
#ifdef HAVE_AIRSPYHF
                   ", airspyhf"
#endif
#ifdef HAVE_SOAPYSDR
                   ", soapysdr"
#endif
                   ")\n", HFDL_RX_VERSION, LA_VERSION);
            return 0;
        } else if (strcmp(a, "--list-devices") == 0 || strcmp(a, "--probe") == 0) {
            const char *dargs = (i + 1 < argc && argv[i + 1][0] != '-') ? argv[i + 1] : "";
            if (strcmp(a, "--probe") == 0) {
                /* Some SoapySDR modules hang while opening or closing a device: print as we go, give up after 30 s */
                setvbuf(stdout, NULL, _IOLBF, 0);
                signal(SIGALRM, on_probe_timeout);
                alarm(30);
                return hfdl_soapy_probe(dargs, stdout);
            }
            int n = hfdl_soapy_list(dargs, stdout);
            if (n < 0) {
                fprintf(stderr, "hfdl-rx: built without SoapySDR support\n");
                return 1;
            }
            return 0;
        } else if (strcmp(a, "-h") == 0 || strcmp(a, "--help") == 0) {
            usage(argv[0]);
            return 0;
        } else if (strcmp(a, "--airspyhf") == 0) {
            scfg.use_airspyhf = true;
            scfg.soapy_args = NULL;
        } else if (strcmp(a, "--soapysdr") == 0 && i + 1 < argc) {
            scfg.soapy_args = argv[++i];
            scfg.use_airspyhf = false;
        } else if (strcmp(a, "--gain") == 0 && i + 1 < argc) {
            scfg.gain_db = strtod(argv[++i], NULL);
            scfg.has_gain = true;
        } else if (strcmp(a, "--gain-elements") == 0 && i + 1 < argc) {
            scfg.gain_elements = argv[++i];
        } else if (strcmp(a, "--bandwidth") == 0 && i + 1 < argc) {
            scfg.bandwidth_hz = strtod(argv[++i], NULL);
        } else if (strcmp(a, "--antenna") == 0 && i + 1 < argc) {
            scfg.antenna = argv[++i];
        } else if (strcmp(a, "--soapy-settings") == 0 && i + 1 < argc) {
            scfg.soapy_settings = argv[++i];
        } else if (strcmp(a, "--ppm") == 0 && i + 1 < argc) {
            scfg.ppm = strtod(argv[++i], NULL);
        } else if (strcmp(a, "--serial") == 0 && i + 1 < argc) {
            scfg.serial = strtoull(argv[++i], NULL, 16);
            scfg.has_serial = true;
        } else if (strcmp(a, "--lna") == 0) {
            scfg.lna = true;
        } else if (strcmp(a, "--agc") == 0 && i + 1 < argc) {
            const char *v = argv[++i];
            scfg.agc = (strcasecmp(v, "on") == 0 || strcmp(v, "1") == 0) ? 1 : 0;
        } else if (strcmp(a, "--attenuation") == 0 && i + 1 < argc) {
            scfg.att = atoi(argv[++i]);
        } else if (strcmp(a, "--iq-file") == 0 && i + 1 < argc) {
            scfg.iq_file = argv[++i];
            scfg.use_airspyhf = false;
            scfg.soapy_args = NULL;
        } else if (strcmp(a, "--sample-format") == 0 && i + 1 < argc) {
            const char *f = argv[++i];
            if (strcasecmp(f, "CF32") == 0) scfg.fmt = HFDL_FMT_CF32;
            else if (strcasecmp(f, "CS16") == 0 || strcasecmp(f, "CI16") == 0) scfg.fmt = HFDL_FMT_CS16;
            else if (strcasecmp(f, "CU8") == 0) scfg.fmt = HFDL_FMT_CU8;
            else {
                fprintf(stderr, "hfdl-rx: unsupported sample format: %s\n", f);
                return 2;
            }
        } else if (strcmp(a, "--sample-rate") == 0 && i + 1 < argc) {
            scfg.sample_rate = strtod(argv[++i], NULL);
        } else if ((strcmp(a, "--centerfreq") == 0 || strcmp(a, "--centrefreq") == 0) && i + 1 < argc) {
            scfg.centre_hz = strtod(argv[++i], NULL) * 1000.0;
            have_centre = true;
        } else if (strcmp(a, "--system-table") == 0 && i + 1 < argc) {
            systable_path = argv[++i];
        } else if (strcmp(a, "--station-id") == 0 && i + 1 < argc) {
            station_id = argv[++i];
        } else if (strcmp(a, "--output-corrupted-pdus") == 0) {
            output_corrupted = true;
        } else if (strcmp(a, "--output-mpdus") == 0) {
            output_mpdus = true;
        } else if (strcmp(a, "--stats-interval") == 0 && i + 1 < argc) {
            stats_interval = strtod(argv[++i], NULL);
        } else if (strcmp(a, "--output") == 0 && i + 1 < argc) {
            const char *spec = argv[++i];
            const char *p = strstr(spec, "path=");
            if (p) {
                p += 5;
                if (strcmp(p, "-") != 0) out_path = p;
            }
        } else if (strcmp(a, "--control-stdin") == 0) {
            control_stdin = true;
        } else if (strcmp(a, "--utc") == 0) {
            /* always UTC */
        } else if (strcmp(a, "-v") == 0 || strcmp(a, "--verbose") == 0) {
            verbose = true;
            scfg.verbose = true;
        } else if (a[0] == '-') {
            fprintf(stderr, "hfdl-rx: unknown option: %s\n", a);
            return 2;
        } else {
            if (n_chans < HFDL_MAX_CHANNELS) {
                chans_hz[n_chans++] = strtod(a, NULL) * 1000.0;
            }
        }
    }

    if (!have_centre || n_chans == 0) {
        fprintf(stderr, "hfdl-rx: --centerfreq and at least one channel frequency (kHz) are required\n");
        return 2;
    }

    if (control_stdin && !scfg.use_airspyhf && !scfg.soapy_args
            && (!scfg.iq_file || strcmp(scfg.iq_file, "-") == 0)) {
        fprintf(stderr, "hfdl-rx: --control-stdin needs stdin, which --iq-file - takes\n");
        return 2;
    }

    hfdl_systable_t st;
    memset(&st, 0, sizeof(st));
    if (systable_path && !hfdl_systable_load(&st, systable_path)) {
        fprintf(stderr, "hfdl-rx: warning: failed to load system table %s\n", systable_path);
    }

    FILE *out_fp = stdout;
    if (out_path) {
        out_fp = fopen(out_path, "w");
        if (!out_fp) {
            fprintf(stderr, "hfdl-rx: cannot open output file: %s\n", out_path);
            return 1;
        }
    }

    app_ctx_t app;
    memset(&app, 0, sizeof(app));
    app.n_chans = n_chans;
    app.stats_interval = stats_interval;
    app.centre_khz = scfg.centre_hz / 1000.0;
    app.sample_rate = scfg.sample_rate;
    app.verbose = verbose;
    app.out_fp = out_fp;
    app.proto = hfdl_proto_create(&st, station_id, output_corrupted, output_mpdus, out_fp);

    for (int i = 0; i < n_chans; i++) {
        app.demods[i] = hfdl_demod_create(chans_hz[i], on_frame, &app);
    }
    app.chz = hfdl_channelizer_create(scfg.sample_rate, scfg.centre_hz,
                                      chans_hz, n_chans, on_chan_samples, &app);
    if (!app.chz) {
        fprintf(stderr, "hfdl-rx: failed to initialize channelizer\n");
        return 1;
    }

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    signal(SIGPIPE, SIG_IGN);

    if (control_stdin) {
        scfg.tune_req = &g_tune_req;
        scfg.tune_done = &g_tune_done;
        scfg.tune_ok = &g_tune_ok;
        scfg.tune_hz = &g_tune_hz;
        pthread_t th;
        if (pthread_create(&th, NULL, control_thread, NULL) != 0) {
            fprintf(stderr, "hfdl-rx: cannot start the control thread\n");
            return 1;
        }
        pthread_detach(th);
    }

    int rc = hfdl_sdr_run(&scfg, &g_stop, on_iq_block, &app);

    /* Flush remaining buffered samples at EOF */
    if (!g_stop) {
        struct timespec ts;
        clock_gettime(CLOCK_REALTIME, &ts);
        double end_t = (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
        hfdl_channelizer_flush(app.chz, end_t);
        for (int i = 0; i < app.n_chans; i++) {
            hfdl_demod_flush(app.demods[i]);
        }
    }

    hfdl_channelizer_destroy(app.chz);
    for (int i = 0; i < app.n_chans; i++) {
        hfdl_demod_destroy(app.demods[i]);
    }
    hfdl_proto_destroy(app.proto);
    if (out_fp != stdout) fclose(out_fp);
    return rc;
}
