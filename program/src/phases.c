/* phases.c - compute -> chase -> stream, `phase` iterations each */

#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <time.h>

#define LINE 64
#define MAXK 64

typedef struct { size_t next; char pad[LINE - sizeof(size_t)]; } node_t;

static size_t chain_pos[MAXK];
static int g_k = 4;
static int g_fill = 0;
static size_t stream_i = 0;
static double *sa, *sb, *sc;
static node_t *nodes;
static size_t n_nodes;
static size_t n_stream;

static inline __attribute__((always_inline))
void fill(uint64_t n)
{
    // Force Independent work that won't be optimised away
    // Four to Seven ALU ops to Total Instructions
    uint64_t it = 0, it1 = 0, it2 = 0, it3 = 0;
    while (it++ < n)
    {
        it1 += 3; it2 += 4; it3 += 5;
        asm volatile("" : "+r"(it), "+r"(it1), "+r"(it2), "+r"(it3));
    }
}

static uint64_t g = 88172645463325252ULL;   // fixed seed   
static inline uint64_t rnd(void) {
    g ^= g << 13; g ^= g >> 7; g ^= g << 17;
    return g;
}

static inline __attribute__((always_inline))
uint64_t k_chase(const int K, long iters)
{
    node_t *const nd = nodes;     /* locals so globals aren't re-read */
    const int fl = g_fill;
    size_t p[MAXK];

    for (int j = 0; j < K; j++)
        p[j] = chain_pos[j];

    for (long n = 0; n < iters; n++) {
        #pragma GCC unroll 16
        for (int j = 0; j < K; j++)
            p[j] = nd[p[j]].next;     /* K independent misses */
        fill(fl);
    }

    uint64_t s = 0;
    for (int j = 0; j < K; j++) {
        s += p[j];
        chain_pos[j] = p[j];
    }
    return s;
}

// CHANGED: dispatch to a compile-time K so p[] stays in registers
static uint64_t chase_dispatch(long n) {
    switch (g_k) {
        case 1:  return k_chase(1, n);
        case 2:  return k_chase(2, n);
        case 4:  return k_chase(4, n);
        case 8:  return k_chase(8, n);
        case 16: return k_chase(16, n);
        default:
            fprintf(stderr, "k must be 1, 2, 4, 8 or 16\n");
            exit(1);
    }
}

static uint64_t k_stream(long it) {
    for (long n = 0; n < it; n++) {
        sa[stream_i] = sb[stream_i] + 3.0 * sc[stream_i];
        if (++stream_i == n_stream) stream_i = 0;
        fill(g_fill);
    }
    return (uint64_t)sa[0];
}

static uint64_t k_compute(long it) {
    static uint64_t small[2048];             /* 16 KiB, L1-resident */
    uint64_t a0 = 1, a1 = 2, a2 = 3, a3 = 4;
    for (long n = 0; n < it; n++) {
        size_t i = n & 2047;
        a0 += small[i]; a1 ^= a0; a2 += a1 >> 1; a3 ^= a2;
        small[i] = a3;
        asm volatile("" : "+r"(a0), "+r"(a1), "+r"(a2), "+r"(a3));
    }
    return a0 ^ a1 ^ a2 ^ a3;
}

// Program Under Test

static inline __attribute__((always_inline))
uint64_t test(long phase, long iters)
{
    uint64_t chk = 0;
    long left = iters; int ph = 0;
    while (left > 0) {
        long n = left < phase ? left : phase;
        chk ^= (ph == 0) ? k_compute(n) : (ph == 1) ? chase_dispatch(n) : k_stream(n);
        ph = (ph + 1) % 3; left -= n;
    }
    return chk;
}

void setup(size_t bytes)
{
    n_nodes = bytes / LINE;
    nodes = aligned_alloc(LINE, n_nodes * sizeof(node_t));
    for (size_t i = 0; i < n_nodes; i++)
        nodes[i].next = i;
    /* Sattolo's shuffle: ONE random cycle (no short loops) */
    for (size_t i = n_nodes - 1; i > 0; i--) {
        size_t j = rnd() % i;
        size_t t = nodes[i].next; nodes[i].next = nodes[j].next; nodes[j].next = t;
    }
    /* Evenly spaced chain starts, as in chase.c */
    size_t gap = n_nodes / MAXK, cur = 0;
    for (int j = 0; j < MAXK; j++) {
        chain_pos[j] = cur;
        for (size_t s = 0; s < gap; s++)
            cur = nodes[cur].next;
    }

    /* Stream arrays: three of n_stream doubles each, about `bytes` total */
    n_stream = bytes / (3 * sizeof(double));
    sa = malloc(n_stream * sizeof(double));
    sb = malloc(n_stream * sizeof(double));
    sc = malloc(n_stream * sizeof(double));
    for (size_t i = 0; i < n_stream; i++) {
        sa[i] = 0; sb[i] = (double)i; sc[i] = 2.0;
    }
}

// ==================== //

enum ARG_TYPE
{
    K_CHAINS,
    WORKING_SET_SIZE,
    ALU_OPS,
    ITERS_PER_RUN,
    PHASE,

    // Size of Args
    TOTAL_ARGS
};

static const char *args[TOTAL_ARGS] =
{
    "-k",        // Number of independent pointer chains
    "-mb",       // Working set size in MiB
    "-fill",     // Number of independent ALU ops for each memory op
    "-iters",    // Number of loop iterations to run
    "-phase"     // Iterations per phase
};

int main(int argc, char **argv) {
    // Defaults
    size_t mb = 16;
    long iters = 2000000;
    long phase = 200000;

    // Collect Args
    for (int i = 1; i < argc - 1; i++)
    {
        for (int j = 0; j < TOTAL_ARGS; j++)
            if (strcmp(argv[i], args[j]) == 0)
            {
                long value = atol(argv[i + 1]);
                switch (j)
                {
                    case K_CHAINS:          g_k    = (int)value; break;
                    case WORKING_SET_SIZE:  mb     = value;      break;
                    case ALU_OPS:           g_fill = (int)value; break;
                    case ITERS_PER_RUN:     iters  = value;      break;
                    case PHASE:             phase  = value;      break;
                }
                i++;                     
                break;
            }
    }

    // Make sure pointer chains nums are reasonable
    if (g_k < 1) g_k = 1;
    if (g_k > MAXK) g_k = MAXK;

    if (phase < 1) phase = 1;

    setup(mb << 20);
    uint64_t result = test(phase, iters);

    printf("checksum=%llu\n", (unsigned long long)result);

    return 0;
}