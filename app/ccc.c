/* Co-channel canceller core: separates two FM carriers on one channel.
 *
 * x = A1 e^{j phi1} + A2 e^{j phi2}. From |x| and the two amplitudes, theta = |phi2 - phi1| is
 * known exactly, but not its sign, and both signs explain x perfectly. The right sign is the one
 * that keeps both carriers' phases smooth (FM is band-limited), so a 4-state Viterbi over
 * (sign[i-1], sign[i]) picks the path with the smallest wrapped second differences of phi1 and phi2.
 *
 * Per sample, inputs: ang = arg(x), theta in [0, pi], beta = arg(A1 + A2 e^{j theta}) >= 0.
 * For sign s: phi1 = ang - s*beta, phi2 = phi1 + s*theta.
 *
 * Streaming: only the first `commit` signs are output; st[] is left holding the decoder state
 * just after sample commit-1, so the caller re-feeds samples [commit, n) next time (fixed lag).
 * st: [0..3] path metrics, [4..7] phases at i-1, [8..11] phases at i-2. Zeros are a valid start.
 * bp: scratch, 4*n bytes.
 *
 * Build: gcc -O2 -shared -fPIC -o libccc.so ccc.c -lm
 */
#include <math.h>
#include <string.h>

static inline double wrap(double a)
{
    a = fmod(a + M_PI, 2 * M_PI);
    if (a < 0) a += 2 * M_PI;
    return a - M_PI;
}

void ccc_track(const double *ang, const double *theta, const double *beta, int n, int commit,
               double w2, double *st, signed char *out, unsigned char *bp)
{
    double m[4], nm[4], p1[2][2], p2[2][2], snap[12];
    memcpy(m, st, sizeof m);
    memcpy(p1, st + 4, sizeof p1);
    memcpy(p2, st + 8, sizeof p2);
    memcpy(snap, st, sizeof snap);
    for (int i = 0; i < n; i++) {
        double c[2][2];                                /* c[b] = (phi1, phi2) for sign bit b */
        for (int b = 0; b < 2; b++) {
            double s = b ? -1.0 : 1.0;
            c[b][0] = ang[i] - s * beta[i];
            c[b][1] = c[b][0] + s * theta[i];
        }
        for (int ns = 0; ns < 4; ns++) {
            int a = ns >> 1, b = ns & 1;
            double best = INFINITY;
            int bi = 0;
            for (int p = 0; p < 2; p++) {
                int ps = (p << 1) | a;
                double e1 = wrap(c[b][0] - 2 * p1[a][0] + p2[p][0]);
                double e2 = wrap(c[b][1] - 2 * p1[a][1] + p2[p][1]);
                double cost = m[ps] + e1 * e1 + w2 * e2 * e2;
                if (cost < best) { best = cost; bi = ps; }
            }
            nm[ns] = best;
            bp[(size_t)i * 4 + ns] = (unsigned char)bi;
        }
        double mn = fmin(fmin(nm[0], nm[1]), fmin(nm[2], nm[3]));
        for (int k = 0; k < 4; k++) m[k] = nm[k] - mn;
        memcpy(p2, p1, sizeof p1);
        memcpy(p1, c, sizeof c);
        if (i == commit - 1) {
            memcpy(snap, m, sizeof m);
            memcpy(snap + 4, p1, sizeof p1);
            memcpy(snap + 8, p2, sizeof p2);
        }
    }
    int s = 0;
    double mn = m[0];
    for (int k = 1; k < 4; k++) if (m[k] < mn) { mn = m[k]; s = k; }
    for (int i = n - 1; i >= 0; i--) {
        if (i < commit) out[i] = (s & 1) ? -1 : 1;
        s = bp[(size_t)i * 4 + s];
    }
    memcpy(st, snap, sizeof snap);
}
