/* Непрерывное направление с AC108 и сектор на кольце APA102.
   Тот же квадрат и та же формула азимута, что в audio/array.py.
   Карта отдаёт S32_LE, данные в старших 20 битах. */
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <time.h>
#include <unistd.h>

#define RATE 48000
#define N 4096
#define CH 4
#define MAX_LAG 16
#define LEDS 12
#define SPEED 343.0
#define HALF (0.058298 / 2.0)
#define PGA_MIN 0
#define PGA_MAX 31
/* Пик любого канала. −6 дБFS — уже близко к клипу, −12 — запас, чтобы +1 дБ не упёрся сразу. */
/* Отсчёт — старшие 20 бит (сырой S32 >> 12). Полная шкала такого слова — 2^19. */
#define FULLSCALE 524288.0
#define CLIP_PEAK 262768
#define QUIET_PEAK 131696
#define AVG_BLOCKS 2
#define F_LO 1000.0
#define F_HI 2800.0

static const double POS[CH][2] = {
    {HALF, HALF},
    {-HALF, HALF},
    {-HALF, -HALF},
    {HALF, -HALF},
};

static volatile sig_atomic_t stop_flag;
static FILE *cap;
static int spi = -1;
static int pga_db = -1;

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

static void pga_apply(int db) {
    char cmd[160];
    int i, rc;
    if (db < PGA_MIN)
        db = PGA_MIN;
    if (db > PGA_MAX)
        db = PGA_MAX;
    if (db == pga_db)
        return;
    for (i = 1; i <= CH; i++) {
        snprintf(cmd, sizeof cmd,
                 "amixer -q -c seeed4micvoicec cset name='ADC%d PGA gain' %d",
                 i, db);
        rc = system(cmd);
        if (rc != 0)
            fprintf(stderr, "PGA канал %d не записался\n", i);
    }
    fprintf(stderr, "PGA %d дБ\n", db);
    pga_db = db;
}

static int block_peak(const int32_t samples[CH][N]) {
    int peak = 0, c, i, v;
    for (c = 0; c < CH; c++) {
        for (i = 0; i < N; i++) {
            v = samples[c][i];
            if (v < 0)
                v = -v;
            if (v > peak)
                peak = v;
        }
    }
    return peak;
}

static void on_stop(int sig) {
    (void)sig;
    stop_flag = 1;
}

static double wrap(double x, double n) {
    double m = fmod(x, n);
    if (m < 0)
        m += n;
    return m;
}

static void leds_write(const int px[][3], int bright) {
    uint8_t buf[4 + LEDS * 4 + 8];
    int i, n = 0;
    if (spi < 0)
        return;
    if (bright < 1)
        bright = 1;
    if (bright > 31)
        bright = 31;
    memset(buf, 0, 4);
    n = 4;
    for (i = 0; i < LEDS; i++) {
        buf[n++] = (uint8_t)(0xE0 | bright);
        buf[n++] = (uint8_t)px[i][2];
        buf[n++] = (uint8_t)px[i][1];
        buf[n++] = (uint8_t)px[i][0];
    }
    memset(buf + n, 0xFF, 8);
    if (write(spi, buf, sizeof buf) < 0)
        perror("spi");
}

static void leds_off(void) {
    int px[LEDS][3] = {{0}};
    leds_write(px, 1);
}

static void spin_once(void) {
    int t, i;
    for (t = 0; t < LEDS; t++) {
        int px[LEDS][3] = {{0}};
        px[t][1] = 220;
        px[t][2] = 255;
        i = (t + LEDS - 1) % LEDS;
        px[i][1] = 50;
        px[i][2] = 70;
        leds_write(px, 31);
        usleep(70 * 1000);
        if (stop_flag)
            return;
    }
    leds_off();
}

static void sector(double az, int px[][3]) {
    double step = 2.0 * M_PI / LEDS;
    double frac = wrap((M_PI / 2.0 - az) / step, LEDS);
    int center = (int)floor(frac + 0.5) % LEDS;
    double delta = wrap(frac - center + LEDS / 2.0, LEDS) - LEDS / 2.0;
    int i;
    memset(px, 0, sizeof(int) * LEDS * 3);
    if (fabs(delta) >= 0.35) {
        int other = (center + (delta > 0 ? 1 : -1) + LEDS) % LEDS;
        double near = fmax(1e-6, 1.0 - fabs(delta));
        double far = fabs(delta);
        double m = fmax(near, far);
        px[center][1] = (int)(190 * near / m);
        px[center][2] = (int)(255 * near / m);
        px[other][1] = (int)(190 * far / m);
        px[other][2] = (int)(255 * far / m);
        return;
    }
    px[center][1] = 190;
    px[center][2] = 255;
    for (i = -1; i <= 1; i += 2) {
        int k = (center + i + LEDS) % LEDS;
        px[k][1] = 76;
        px[k][2] = 102;
    }
}

static double spec_re[CH][N], spec_im[CH][N];
static double acc_re[CH - 1][N], acc_im[CH - 1][N];
static int acc_n;
static double acc_stamp;

static void fft(double *re, double *im, int n, int inv) {
    int i, j, k, len, half;
    j = 0;
    for (i = 1; i < n; i++) {
        k = n >> 1;
        while (j >= k) {
            j -= k;
            k >>= 1;
        }
        j += k;
        if (i < j) {
            double tr = re[i], ti = im[i];
            re[i] = re[j];
            im[i] = im[j];
            re[j] = tr;
            im[j] = ti;
        }
    }
    for (len = 2; len <= n; len <<= 1) {
        double ang = (inv ? 2.0 : -2.0) * M_PI / len;
        double wlen_re = cos(ang), wlen_im = sin(ang);
        half = len >> 1;
        for (i = 0; i < n; i += len) {
            double wr = 1, wi = 0;
            for (k = 0; k < half; k++) {
                int a = i + k, b = a + half;
                double ur = re[b] * wr - im[b] * wi;
                double ui = re[b] * wi + im[b] * wr;
                double nr = wr * wlen_re - wi * wlen_im;
                double ni = wr * wlen_im + wi * wlen_re;
                re[b] = re[a] - ur;
                im[b] = im[a] - ui;
                re[a] += ur;
                im[a] += ui;
                wr = nr;
                wi = ni;
            }
        }
    }
    if (inv) {
        for (i = 0; i < n; i++) {
            re[i] /= n;
            im[i] /= n;
        }
    }
}

static void fft_real(const int32_t *x, double *re, double *im) {
    int i;
    for (i = 0; i < N; i++) {
        re[i] = x[i];
        im[i] = 0;
    }
    fft(re, im, N, 0);
}

static void phat_add(int dst, const double *ar, const double *ai,
                     const double *br, const double *bi) {
    double df = (double)RATE / N;
    int klo = (int)ceil(F_LO / df);
    int khi = (int)floor(F_HI / df);
    int k;
    if (khi > N / 2 - 1)
        khi = N / 2 - 1;
    double maxmag = 0;
    for (k = klo; k <= khi; k++) {
        double re = ar[k] * br[k] + ai[k] * bi[k];
        double im = ai[k] * br[k] - ar[k] * bi[k];
        double mag = hypot(re, im);
        if (mag > maxmag)
            maxmag = mag;
    }
    if (maxmag < 1e-6)
        return;
    /* Тихий бин после PHAT голосует наравне с громким и размазывает пик.
       Оставляем только те, что не тише сильнейшего больше чем на 14 дБ. */
    for (k = klo; k <= khi; k++) {
        double re = ar[k] * br[k] + ai[k] * bi[k];
        double im = ai[k] * br[k] - ar[k] * bi[k];
        double mag = hypot(re, im);
        int m;
        if (mag < 0.2 * maxmag)
            continue;
        mag += 1e-12;
        re /= mag;
        im /= mag;
        m = N - k;
        acc_re[dst][k] += re;
        acc_im[dst][k] += im;
        acc_re[dst][m] += re;
        acc_im[dst][m] -= im;
    }
}

static double delay_from_acc(int dst) {
    double re[N], im[N], scores[MAX_LAG * 2 + 1];
    int lag, best_k = 0;
    double best = -1e300, y0, y1, y2, den, frac;
    memcpy(re, acc_re[dst], sizeof re);
    memcpy(im, acc_im[dst], sizeof im);
    fft(re, im, N, 1);
    for (lag = -MAX_LAG; lag <= MAX_LAG; lag++) {
        int idx = lag >= 0 ? lag : N + lag;
        scores[lag + MAX_LAG] = re[idx];
        if (re[idx] > best) {
            best = re[idx];
            best_k = lag;
        }
    }
    y1 = scores[best_k + MAX_LAG];
    y0 = best_k == -MAX_LAG ? y1 : scores[best_k - 1 + MAX_LAG];
    y2 = best_k == MAX_LAG ? y1 : scores[best_k + 1 + MAX_LAG];
    den = y0 - 2 * y1 + y2;
    frac = 0;
    if (den < 0) {
        frac = 0.5 * (y0 - y2) / den;
        if (frac > 0.5)
            frac = 0.5;
        if (frac < -0.5)
            frac = -0.5;
    }
    return best_k + frac;
}

static void acc_clear(void) {
    memset(acc_re, 0, sizeof acc_re);
    memset(acc_im, 0, sizeof acc_im);
    acc_n = 0;
}

static int fft_ok(void) {
    double re[64], im[64];
    int i;
    memset(re, 0, sizeof re);
    memset(im, 0, sizeof im);
    re[3] = 1;
    fft(re, im, 64, 0);
    fft(re, im, 64, 1);
    for (i = 0; i < 64; i++)
        if (fabs(re[i] - (i == 3)) > 1e-6 || fabs(im[i]) > 1e-6)
            return 0;
    return 1;
}

static int azimuth(const double delays[CH], double *az) {
    double scale = RATE / SPEED;
    double ata00 = 0, ata01 = 0, ata11 = 0, atb0 = 0, atb1 = 0, det, ux, uy;
    int i;
    for (i = 1; i < CH; i++) {
        if (fabs(delays[i]) < 1e-4)
            continue;
        {
            double x = -(POS[i][0] - POS[0][0]) * scale;
            double y = -(POS[i][1] - POS[0][1]) * scale;
            ata00 += x * x;
            ata01 += x * y;
            ata11 += y * y;
            atb0 += x * delays[i];
            atb1 += y * delays[i];
        }
    }
    if (fabs(atb0) + fabs(atb1) < 1e-6)
        return 0;
    det = ata00 * ata11 - ata01 * ata01;
    if (fabs(det) < 1e-9)
        return 0;
    ux = (atb0 * ata11 - atb1 * ata01) / det;
    uy = (ata00 * atb1 - ata01 * atb0) / det;
    if (hypot(ux, uy) < 1e-3)
        return 0;
    {
        double err = 0;
        int n = 0;
        double big = 0;
        for (i = 1; i < CH; i++) {
            double x = -(POS[i][0] - POS[0][0]) * scale;
            double y = -(POS[i][1] - POS[0][1]) * scale;
            double e = x * ux + y * uy - delays[i];
            if (fabs(delays[i]) > big)
                big = fabs(delays[i]);
            err += e * e;
            n++;
        }
        /* Почти нулевые или взаимно противоречивые задержки угла не дают. */
        if (big < 0.6 || (n && sqrt(err / n) > 2.0))
            return 0;
    }
    *az = atan2(uy, ux);
    return 1;
}

static double rms_of(const int32_t *x, double *rms_out) {
    double acc = 0;
    int i;
    for (i = 0; i < N; i++)
        acc += (double)x[i] * x[i];
    acc = sqrt(acc / N);
    *rms_out = acc;
    return 20.0 * log10(acc / FULLSCALE + 1e-12);
}

int main(void) {
    int32_t ch[CH][N];
    int32_t raw[N * CH];
    double noise = 0;
    int primed = 0, have = 0;
    double quiet_from = -1, last_move = -1e9;
    double last_deg = -1000;
    int last_led = -1;
    double sux = 0, suy = 0;
    const char *cmd =
        "arecord -D hw:seeed4micvoicec,0 -f S32_LE -r 48000 -c 4 -t raw -q";

    setvbuf(stderr, NULL, _IOLBF, 0);
    signal(SIGINT, on_stop);
    signal(SIGTERM, on_stop);

    int led_lock = open("/tmp/jarvis-led.lock", O_CREAT | O_RDWR, 0644);
    if (led_lock < 0 || flock(led_lock, LOCK_EX | LOCK_NB) < 0) {
        fprintf(stderr, "Кольцо уже занято другой программой, сектор не трогаю\n");
        spi = -1;
        if (led_lock >= 0)
            close(led_lock);
    } else {
        spi = open("/dev/spidev0.0", O_WRONLY);
        if (spi < 0)
            perror("spidev");
    }
    if (!fft_ok()) {
        fprintf(stderr, "проверка FFT не сошлась\n");
        return 1;
    }
    pga_apply(PGA_MAX);
    spin_once();
    fprintf(stderr, "слежу голос, GCC-PHAT %.0f–%.0f Гц, окно %.2f с\n",
            F_LO, F_HI, (AVG_BLOCKS * (double)N) / RATE);
    acc_clear();

    cap = popen(cmd, "r");
    if (!cap) {
        perror("arecord");
        return 1;
    }
    while (!stop_flag) {
        double rms[CH], loud = 0, db = -100, delays[CH], az, ux, uy, nrm;
        int c, i, got, voiced;
        size_t nread = fread(raw, sizeof(int32_t), (size_t)N * CH, cap);
        if (nread < (size_t)N * CH)
            break;
        for (i = 0; i < N; i++)
            for (c = 0; c < CH; c++)
                ch[c][i] = raw[i * CH + c] >> 12;
        for (c = 0; c < CH; c++) {
            rms_of(ch[c], &rms[c]);
            if (rms[c] > loud) {
                loud = rms[c];
                db = 20.0 * log10(loud / FULLSCALE + 1e-12);
            }
        }
        if (!primed) {
            noise = loud;
            primed = 1;
            fprintf(stderr, "шум %.1f дБ\n", db);
        } else if (loud < noise * 2.5) {
            noise = noise * 0.7 + loud * 0.3;
        }
        {
            int peak = block_peak(ch);
            double t = now_s();
            if (peak >= CLIP_PEAK && pga_db > PGA_MIN) {
                double pdb = 20.0 * log10(peak / FULLSCALE);
                int excess = (int)(pdb - (-6.0) + 0.5);
                int drop = excess < 1 ? 1 : (excess > 3 ? 3 : excess);
                if (primed)
                    noise *= pow(10.0, -drop / 20.0);
                pga_apply(pga_db - drop);
                quiet_from = -1;
                last_move = t;
            } else if (peak >= QUIET_PEAK) {
                quiet_from = -1;
            } else {
                if (quiet_from < 0)
                    quiet_from = t;
                if (pga_db < PGA_MAX && t - quiet_from >= 5.0 && t - last_move >= 5.0) {
                    if (primed)
                        noise *= pow(10.0, 0.05);
                    pga_apply(pga_db + 1);
                    last_move = t;
                    quiet_from = t;
                }
            }
        }
        voiced = loud > noise * 4.0;
        if (!voiced) {
            if (acc_n && now_s() - acc_stamp > 0.4)
                acc_clear();
            continue;
        }
        acc_stamp = now_s();
        for (c = 0; c < CH; c++)
            fft_real(ch[c], spec_re[c], spec_im[c]);
        for (c = 1; c < CH; c++)
            phat_add(c - 1, spec_re[c], spec_im[c], spec_re[0], spec_im[0]);
        if (++acc_n < AVG_BLOCKS)
            continue;
        delays[0] = 0;
        got = 1;
        for (c = 1; c < CH; c++) {
            delays[c] = delay_from_acc(c - 1);
            if (fabs(delays[c]) > 12.5)
                got = 0;
        }
        acc_clear();
        if (!got || !azimuth(delays, &az))
            continue;
        ux = cos(az);
        uy = sin(az);
        if (!have) {
            sux = ux;
            suy = uy;
            have = 1;
        } else {
            sux = sux * 0.35 + ux * 0.65;
            suy = suy * 0.35 + uy * 0.65;
        }
        nrm = hypot(sux, suy);
        if (nrm < 1e-6)
            continue;
        az = atan2(suy / nrm, sux / nrm);
        /* Зеркало и 180° платы, затем 90° против часовой: сектор был левее говорящего. */
        az = M_PI - az + M_PI / 2.0;
        {
            int px[LEDS][3];
            int lit[3], nlit = 0, k;
            double deg = wrap(az * 180.0 / M_PI, 360.0);
            sector(az, px);
            leds_write(px, 24);
            for (k = 0; k < LEDS && nlit < 3; k++)
                if (px[k][1] || px[k][2])
                    lit[nlit++] = k;
            if (nlit && (lit[0] != last_led || fabs(deg - last_deg) >= 12.0)) {
                fprintf(stderr, "азимут %.0f°  %.1f дБ  задержки %+.2f %+.2f %+.2f  светодиоды",
                        deg, db, delays[1], delays[2], delays[3]);
                for (k = 0; k < nlit; k++)
                    fprintf(stderr, " %d", lit[k]);
                fprintf(stderr, "\n");
                last_led = lit[0];
                last_deg = deg;
            }
        }
    }
    if (cap)
        pclose(cap);
    leds_off();
    if (spi >= 0)
        close(spi);
    fprintf(stderr, "стоп\n");
    return 0;
}
