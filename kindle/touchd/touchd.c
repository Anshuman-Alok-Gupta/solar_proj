/*
 * touchd: tiny touchscreen tap reader for the Kindle solar dashboard.
 *
 * Finds the touchscreen in /proc/bus/input/devices (the device whose ABS bitmap has
 * ABS_MT_POSITION_X/Y, else ABS_X/Y), blocks on read() and prints one line per completed tap:
 *
 *     tap X Y        (screen pixels, 0..W-1 / 0..H-1, portrait framebuffer orientation)
 *
 * Swipes (moved more than -m px), long presses (held more than -l ms) and multi-touch are ignored.
 * With -i N it also prints "idle" once when N seconds pass after the last tap without another
 * one (poll() with a timeout only while armed; otherwise it sleeps in read()).
 *
 * Built static for ARMv7 (Kindle Paperwhite 3, kernel 3.0, 32-bit): see build.sh. It parses the
 * 32-bit struct input_event layout itself (16 bytes) instead of relying on libc headers, whose
 * time_t may be 64-bit (musl >= 1.2).
 *
 * It never runs anything and never exits the dashboard: it only prints taps for the shell loop.
 */
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifdef _WIN32
/* Host test build (MinGW) for the parser only: -f recorded events, no device, no poll. */
struct pollfd { int fd; short events, revents; };
#define POLLIN 1
static int poll(struct pollfd *p, unsigned n, int t) { (void)p; (void)n; (void)t; return 1; }
#define ioctl(fd, req, arg) ((void)(fd), (void)(req), (void)(arg), errno = ENOSYS, -1)
#define OPEN_FLAGS (O_RDONLY | O_BINARY)
#else
#include <poll.h>
#include <sys/ioctl.h>
#define OPEN_FLAGS O_RDONLY
#endif

#define EV_SYN 0x00
#define EV_KEY 0x01
#define EV_ABS 0x03
#define SYN_REPORT 0
#define SYN_MT_REPORT 2
#define BTN_TOUCH 0x14a
#define ABS_X 0x00
#define ABS_Y 0x01
#define ABS_MT_SLOT 0x2f
#define ABS_MT_POSITION_X 0x35
#define ABS_MT_POSITION_Y 0x36
#define ABS_MT_TRACKING_ID 0x39

/* _IOR('E', 0x40 + abs, struct input_absinfo[6 x int32]) and _IOW('E', 0x90, int) */
#define EVIOCGABS_(abs) (0x80000000u | (24u << 16) | ('E' << 8) | (0x40u + (abs)))
#define EVIOCGRAB_ (0x40000000u | (4u << 16) | ('E' << 8) | 0x90u)

#define MAX_SLOTS 16

struct ev32 { /* struct input_event on a 32-bit kernel */
    uint32_t sec, usec;
    uint16_t type, code;
    int32_t value;
};

struct range { int min, max; };

static int W = 1072, H = 1448, ROT = 0, INV_X = 0, INV_Y = 0, MOVE = 40, LONG_MS = 800, IDLE_S = 0;
static int DEBUG = 0, GRAB = 1;
static struct range RX = {0, 0}, RY = {0, 0};

static void dbg(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void dbg(const char *fmt, ...) {
    if (!DEBUG) return;
    va_list ap;
    va_start(ap, fmt);
    fputs("touchd: ", stderr);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}

/* ------------------------------------------------------------------ device discovery */

static int hexval(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

/* "B: ABS=2658000 3" -> is bit n set? Words are unsigned longs, the highest word first. */
static int abs_bit(const char *bits, int n) {
    const int word_bits = (int)sizeof(long) * 8;
    unsigned long words[16];
    int count = 0;
    const char *p = bits;
    while (*p && count < 16) {
        while (*p == ' ') p++;
        if (!*p || *p == '\n') break;
        unsigned long v = 0;
        while (hexval(*p) >= 0) v = (v << 4) | (unsigned long)hexval(*p++);
        words[count++] = v;
    }
    int idx = n / word_bits; /* from the lowest word, i.e. the last one printed */
    if (idx >= count) return 0;
    return (int)((words[count - 1 - idx] >> (n % word_bits)) & 1ul);
}

/* Picks the event device with ABS_MT_POSITION_X/Y (or ABS_X/Y as a fallback). */
static int find_device(const char *proc, char *out, size_t outlen) {
    FILE *f = fopen(proc, "r");
    if (!f) return -1;
    char line[512], handler[64] = "", fallback[64] = "";
    int found = 0;
    while (fgets(line, sizeof line, f)) {
        if (line[0] == 'I' && line[1] == ':') handler[0] = '\0';
        if (strncmp(line, "H: Handlers=", 12) == 0) {
            char *e = strstr(line, "event");
            if (e) {
                size_t n = strcspn(e, " \n");
                if (n >= sizeof handler) n = sizeof handler - 1;
                memcpy(handler, e, n);
                handler[n] = '\0';
            }
        }
        if (strncmp(line, "B: ABS=", 7) == 0 && handler[0]) {
            if (abs_bit(line + 7, ABS_MT_POSITION_X) && abs_bit(line + 7, ABS_MT_POSITION_Y)) {
                snprintf(out, outlen, "/dev/input/%s", handler);
                found = 1;
                break;
            }
            if (!fallback[0] && abs_bit(line + 7, ABS_X) && abs_bit(line + 7, ABS_Y))
                snprintf(fallback, sizeof fallback, "%s", handler);
        }
    }
    fclose(f);
    if (!found && fallback[0]) {
        snprintf(out, outlen, "/dev/input/%s", fallback);
        found = 1;
    }
    return found ? 0 : -1;
}

static int get_range(int fd, int code, struct range *r) {
    int32_t info[6]; /* value, minimum, maximum, fuzz, flat, resolution */
    if (ioctl(fd, EVIOCGABS_(code), info) < 0) return -1;
    if (info[2] <= info[1]) return -1;
    r->min = info[1];
    r->max = info[2];
    return 0;
}

/* ------------------------------------------------------------------ coordinates */

static double norm(int v, struct range r) {
    if (r.max <= r.min) return 0;
    double t = (double)(v - r.min) / (double)(r.max - r.min);
    return t < 0 ? 0 : t > 1 ? 1 : t;
}

/* raw panel point -> screen pixels: scale with the ABS min/max, rotate (the panel's 0,0 corner
 * relative to the screen's, clockwise) and mirror if asked. */
static void to_screen(int rx, int ry, int *sx, int *sy) {
    double u = norm(rx, RX), v = norm(ry, RY), x, y;
    switch (ROT) {
    case 90: x = 1 - v; y = u; break;
    case 180: x = 1 - u; y = 1 - v; break;
    case 270: x = v; y = 1 - u; break;
    default: x = u; y = v;
    }
    if (INV_X) x = 1 - x;
    if (INV_Y) y = 1 - y;
    *sx = (int)(x * (W - 1) + 0.5);
    *sy = (int)(y * (H - 1) + 0.5);
}

/* ------------------------------------------------------------------ gesture state */

struct slot { int active, x, y; };

static struct slot slots[MAX_SLOTS];
static int cur_slot = 0, mt_b = 0, mt_a = 0, frame_reports = 0, frame_has_xy = 0;
static int st_x = -1, st_y = -1, btn = 0, a_x = -1, a_y = -1, a_cx = -1, a_cy = -1;
static int touching = 0, max_contacts = 0, moved = 0, start_sx, start_sy;
static long long start_ms;

static long long ms_of(const struct ev32 *e) { return (long long)e->sec * 1000 + e->usec / 1000; }

static int emit(const char *line) {
    if (fputs(line, stdout) == EOF || fflush(stdout) == EOF) return -1;
    return 0;
}

/* Called at SYN_REPORT. Returns 1 when a tap was printed, -1 when stdout is gone. */
static int end_of_frame(const struct ev32 *e) {
    int n = 0, px = -1, py = -1;
    if (mt_a) { /* protocol A (some drivers also send tracking ids): count this frame's reports */
        n = frame_reports;
        px = a_cx;
        py = a_cy;
    } else if (mt_b) { /* protocol B: the slots that hold a contact */
        for (int i = 0; i < MAX_SLOTS; i++)
            if (slots[i].active) {
                if (px < 0) { px = slots[i].x; py = slots[i].y; }
                n++;
            }
    } else { /* single-touch panel */
        n = btn ? 1 : 0;
        px = st_x;
        py = st_y;
    }
    frame_reports = 0;
    a_cx = a_cy = -1;

    if (n > 0 && px >= 0 && py >= 0) {
        int sx, sy;
        to_screen(px, py, &sx, &sy);
        if (!touching) {
            touching = 1;
            max_contacts = n;
            moved = 0;
            start_sx = sx;
            start_sy = sy;
            start_ms = ms_of(e);
        } else {
            if (n > max_contacts) max_contacts = n;
            int dx = sx - start_sx, dy = sy - start_sy;
            if (dx * dx + dy * dy > MOVE * MOVE) moved = 1;
        }
        return 0;
    }
    if (n == 0 && touching) {
        touching = 0;
        long long held = ms_of(e) - start_ms;
        if (max_contacts > 1) {
            dbg("ignored: %d fingers", max_contacts);
        } else if (moved) {
            dbg("ignored: swipe");
        } else if (held > LONG_MS) {
            dbg("ignored: long press (%lld ms)", held);
        } else {
            char line[48];
            snprintf(line, sizeof line, "tap %d %d\n", start_sx, start_sy);
            return emit(line) < 0 ? -1 : 1;
        }
    }
    return 0;
}

/* Returns 1 for a printed tap, -1 when stdout is gone, else 0. */
static int handle(const struct ev32 *e) {
    if (e->type == EV_ABS) {
        switch (e->code) {
        case ABS_MT_SLOT:
            mt_b = 1;
            cur_slot = (e->value >= 0 && e->value < MAX_SLOTS) ? e->value : MAX_SLOTS - 1;
            break;
        case ABS_MT_TRACKING_ID:
            mt_b = 1;
            slots[cur_slot].active = e->value >= 0;
            break;
        case ABS_MT_POSITION_X:
            slots[cur_slot].x = a_x = e->value;
            frame_has_xy = 1;
            break;
        case ABS_MT_POSITION_Y:
            slots[cur_slot].y = a_y = e->value;
            frame_has_xy = 1;
            break;
        case ABS_X: st_x = e->value; break;
        case ABS_Y: st_y = e->value; break;
        }
    } else if (e->type == EV_KEY && e->code == BTN_TOUCH) {
        btn = e->value != 0;
    } else if (e->type == EV_SYN && e->code == SYN_MT_REPORT) {
        mt_a = 1;
        if (frame_has_xy) { /* an empty report marks "no contact" in protocol A */
            if (frame_reports == 0) { a_cx = a_x; a_cy = a_y; }
            frame_reports++;
        }
        frame_has_xy = 0;
    } else if (e->type == EV_SYN && e->code == SYN_REPORT) {
        frame_has_xy = 0;
        return end_of_frame(e);
    }
    return 0;
}

/* ------------------------------------------------------------------ main */

static void usage(void) {
    fputs("usage: touchd [-e /dev/input/eventN] [-p /proc/bus/input/devices] [-f events.bin]\n"
          "              [-w 1072] [-h 1448] [-r 0|90|180|270] [-x] [-y] [-m 40] [-l 800] [-i 0]\n"
          "              [-R minx,maxx,miny,maxy] [-P pidfile] [-n] [-d]\n"
          "  -e device (default: found in -p)   -f read recorded events from a file (tests)\n"
          "  -w/-h screen size in pixels        -r panel rotation, clockwise; -x/-y mirror\n"
          "  -m max movement for a tap (px)     -l max press for a tap (ms)\n"
          "  -i print \"idle\" N s after the last tap   -R raw ranges instead of the device's\n"
          "  -P append our pid to this file     -n do not grab the device   -d debug to stderr\n",
          stderr);
}

int main(int argc, char **argv) {
    const char *dev = NULL, *proc = "/proc/bus/input/devices", *file = NULL, *pidfile = NULL, *ranges = NULL;
    int opt;
    while ((opt = getopt(argc, argv, "e:p:f:w:h:r:xym:l:i:R:P:nd")) != -1) {
        switch (opt) {
        case 'e': dev = optarg; break;
        case 'p': proc = optarg; break;
        case 'f': file = optarg; break;
        case 'w': W = atoi(optarg); break;
        case 'h': H = atoi(optarg); break;
        case 'r': ROT = atoi(optarg) % 360; break;
        case 'x': INV_X = 1; break;
        case 'y': INV_Y = 1; break;
        case 'm': MOVE = atoi(optarg); break;
        case 'l': LONG_MS = atoi(optarg); break;
        case 'i': IDLE_S = atoi(optarg); break;
        case 'R': ranges = optarg; break;
        case 'P': pidfile = optarg; break;
        case 'n': GRAB = 0; break;
        case 'd': DEBUG = 1; break;
        default: usage(); return 2;
        }
    }
    if (W < 2 || H < 2 || (ROT != 0 && ROT != 90 && ROT != 180 && ROT != 270)) {
        usage();
        return 2;
    }
#ifdef SIGPIPE
    signal(SIGPIPE, SIG_DFL); /* the shell loop is gone: stop */
#endif

    char path[96];
    if (!file && !dev) {
        if (find_device(proc, path, sizeof path) < 0) {
            fprintf(stderr, "touchd: no touchscreen found in %s\n", proc);
            return 1;
        }
        dev = path;
    }
    int fd = open(file ? file : dev, OPEN_FLAGS);
    if (fd < 0) {
        fprintf(stderr, "touchd: cannot open %s: %s\n", file ? file : dev, strerror(errno));
        return 1;
    }
    if (ranges) {
        if (sscanf(ranges, "%d,%d,%d,%d", &RX.min, &RX.max, &RY.min, &RY.max) != 4) {
            usage();
            return 2;
        }
    } else if (file) {
        RX.min = 0; RX.max = W - 1; RY.min = 0; RY.max = H - 1;
    } else {
        /* MT axes first; ABS_X/Y for single-touch panels */
        if (get_range(fd, ABS_MT_POSITION_X, &RX) < 0 && get_range(fd, ABS_X, &RX) < 0) RX.max = W - 1;
        if (get_range(fd, ABS_MT_POSITION_Y, &RY) < 0 && get_range(fd, ABS_Y, &RY) < 0) RY.max = H - 1;
    }
    if (!file && GRAB && ioctl(fd, EVIOCGRAB_, 1) < 0)
        dbg("could not grab %s (%s), continuing", dev, strerror(errno));
    if (pidfile) {
        FILE *p = fopen(pidfile, "a");
        if (p) {
            fprintf(p, "%d\n", (int)getpid());
            fclose(p);
        }
    }
    dbg("reading %s: x %d..%d, y %d..%d -> %dx%d, rotate %d%s%s", file ? file : dev, RX.min, RX.max, RY.min,
        RY.max, W, H, ROT, INV_X ? ", mirror x" : "", INV_Y ? ", mirror y" : "");

    unsigned char buf[16 * 64];
    size_t have = 0;
    int armed = 0; /* an idle line is due IDLE_S after the last tap */
    for (;;) {
        if (armed && !file) {
            struct pollfd pfd = {fd, POLLIN, 0};
            int r = poll(&pfd, 1, IDLE_S * 1000);
            if (r == 0) {
                armed = 0;
                if (emit("idle\n") < 0) return 0;
                continue;
            }
            if (r < 0 && errno == EINTR) continue;
        }
        ssize_t n = read(fd, buf + have, sizeof buf - have);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) {
            if (file) return 0;
            fprintf(stderr, "touchd: read failed: %s\n", n < 0 ? strerror(errno) : "end of device");
            return 1;
        }
        have += (size_t)n;
        size_t off = 0;
        for (; off + 16 <= have; off += 16) {
            struct ev32 e;
            memcpy(&e.sec, buf + off, 4);
            memcpy(&e.usec, buf + off + 4, 4);
            memcpy(&e.type, buf + off + 8, 2);
            memcpy(&e.code, buf + off + 10, 2);
            memcpy(&e.value, buf + off + 12, 4);
            int r = handle(&e);
            if (r < 0) return 0;
            if (r > 0 && IDLE_S > 0) armed = 1;
        }
        memmove(buf, buf + off, have - off);
        have -= off;
    }
}
