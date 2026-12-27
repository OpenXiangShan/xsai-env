/*
 * Binary GFIFO DPI-C receiver for Palladium PLDM1 snapshots.
 * Eliminates Xcelium $display("%h") ASCII formatting and text-log I/O.
 * Configured via environment variables:
 *   PLDM_TRACE_BIN       output binary PLDM1 file path (required when capturing)
 *   PLDM_TRACE_CHUNKS    output chunks.tsv index path (optional)
 *   PLDM_TRACE_MANIFEST  input pldm-trace.tsv manifest path (for stamp tracking)
 */
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "svdpi.h"

#ifdef __cplusplus
extern "C" {
#endif

static bool g_init = false;
static bool g_failed = false;
static FILE *g_fbin = NULL;
static FILE *g_fidx = NULL;
static uint32_t *g_bank_rec_bytes = NULL;
static uint8_t *g_bank_stamp_bits = NULL;
static uint32_t g_manifest_banks = 0;

static bool g_in_chunk = false;
static bool g_got_magic = false;
static uint64_t g_chunk_idx = 0;
static uint64_t g_chunk_offset = 0;
static uint64_t g_chunk_bytes = 0;
static uint64_t g_total_bytes = 0;
static uint64_t g_total_records = 0;
static uint64_t g_frozen = 0, g_length = 0, g_banks = 0;
static uint64_t g_headers = 0, g_records = 0, g_pieces = 0;
static uint64_t g_min_stamp = UINT64_MAX, g_max_stamp = 0;
static uint32_t g_cur_part = 0, g_cur_rec_bytes = 16;
static uint8_t g_cur_stamp_bits = 48;

static uint32_t read_u32_le(const uint8_t *b) {
  return (uint32_t)b[0] | ((uint32_t)b[1] << 8) | ((uint32_t)b[2] << 16) | ((uint32_t)b[3] << 24);
}

static uint64_t read_u48_le(const uint8_t *b) {
  return (uint64_t)b[0] | ((uint64_t)b[1] << 8) | ((uint64_t)b[2] << 16) |
         ((uint64_t)b[3] << 24) | ((uint64_t)b[4] << 32) | ((uint64_t)b[5] << 40);
}

static void load_manifest(const char *path) {
  if (!path || !path[0]) return;
  FILE *f = fopen(path, "r");
  if (!f) { perror("[pldm_trace_dpi] open manifest"); g_failed = true; return; }
  char line[8192];
  if (!fgets(line, sizeof(line), f)) { fclose(f); return; }
  size_t cap = 512, n = 0;
  uint32_t *rec_bytes = (uint32_t *)malloc(cap * sizeof(uint32_t));
  uint8_t *stamp_bits = (uint8_t *)malloc(cap * sizeof(uint8_t));
  while (fgets(line, sizeof(line), f)) {
    if (line[0] == '\n' || line[0] == '\0') continue;
    char *p = strchr(line, '\t');
    if (!p) continue;
    p = strchr(p + 1, '\t');
    if (!p) continue;
    p = strchr(p + 1, '\t');
    if (!p) continue;
    p++;
    uint8_t sbits = 48;
    uint32_t bits = 48;
    if (strncmp(p, "STAMP:32,", 9) == 0) {
      sbits = 32;
      bits = 32;
      p += 9;
    }
    while (*p && *p != '\n' && *p != '\r') {
      char *colon = strchr(p, ':');
      if (!colon) break;
      bits += (uint32_t)strtoul(colon + 1, &p, 10);
      if (*p == ',') p++;
    }
    if (n == cap) {
      cap *= 2;
      rec_bytes = (uint32_t *)realloc(rec_bytes, cap * sizeof(uint32_t));
      stamp_bits = (uint8_t *)realloc(stamp_bits, cap * sizeof(uint8_t));
    }
    rec_bytes[n] = (sbits == 32 && bits <= 64) ? 8 : (16 * ((bits + 127) / 128));
    stamp_bits[n] = sbits;
    n++;
  }
  fclose(f);
  g_bank_rec_bytes = rec_bytes;
  g_bank_stamp_bits = stamp_bits;
  g_manifest_banks = (uint32_t)n;
}

static void dpi_cleanup(void) {
  if (g_fbin) { fflush(g_fbin); fclose(g_fbin); g_fbin = NULL; }
  if (g_fidx) { fflush(g_fidx); fclose(g_fidx); g_fidx = NULL; }
  if (g_bank_rec_bytes) { free(g_bank_rec_bytes); g_bank_rec_bytes = NULL; }
  if (g_bank_stamp_bits) { free(g_bank_stamp_bits); g_bank_stamp_bits = NULL; }
  if (g_init && g_chunk_idx > 0) {
    fprintf(stderr, "[pldm_trace_dpi] DONE chunks=%" PRIu64 " records=%" PRIu64 " bytes=%.2fMB failed=%d\n",
            g_chunk_idx, g_total_records, (double)g_total_bytes / (1024.0 * 1024.0), g_failed ? 1 : 0);
  }
}

static void ensure_init(void) {
  if (g_init) return;
  g_init = true;
  atexit(dpi_cleanup);
  const char *bin_path = getenv("PLDM_TRACE_BIN");
  const char *idx_path = getenv("PLDM_TRACE_CHUNKS");
  const char *manifest_path = getenv("PLDM_TRACE_MANIFEST");
  if (!bin_path || !bin_path[0]) {
    fprintf(stderr, "[pldm_trace_dpi] PLDM_TRACE_BIN not set\n");
    g_failed = true;
    return;
  }
  load_manifest(manifest_path);
  g_fbin = fopen(bin_path, "wb");
  if (!g_fbin) { perror("[pldm_trace_dpi] open PLDM_TRACE_BIN"); g_failed = true; return; }
  static char bin_buf[8 << 20];
  setvbuf(g_fbin, bin_buf, _IOFBF, sizeof(bin_buf));
  if (idx_path && idx_path[0]) {
    g_fidx = fopen(idx_path, "wb");
    if (!g_fidx) { perror("[pldm_trace_dpi] open PLDM_TRACE_CHUNKS"); g_failed = true; return; }
    fprintf(g_fidx, "chunk\toffset\tbytes\tfrozen\tdone\tlength\trecords\tmin_stamp\tmax_stamp\n");
  }
}

static void handle_word(uint8_t size, const uint8_t *buf) {
  if (g_failed) return;
  if (!g_in_chunk) {
    fprintf(stderr, "[pldm_trace_dpi] word before freeze\n");
    g_failed = true;
    return;
  }
  if (!g_got_magic) {
    if (size != 8 || memcmp(buf, "PLDM1\0\0\0", 8) != 0) {
      fprintf(stderr, "[pldm_trace_dpi] bad magic (size=%u)\n", size);
      g_failed = true;
      return;
    }
    g_got_magic = true;
  } else if (size == 12) {
    uint32_t bank = read_u32_le(buf);
    uint32_t count = read_u32_le(buf + 4);
    uint32_t lost = read_u32_le(buf + 8);
    if (bank != g_headers || lost != 0) {
      fprintf(stderr, "[pldm_trace_dpi] bank mismatch or dropped: expected %" PRIu64 " got %u dropped=%u\n",
              g_headers, bank, lost);
      g_failed = true;
      return;
    }
    g_cur_part = 0;
    g_cur_rec_bytes = (bank < g_manifest_banks) ? g_bank_rec_bytes[bank] : 16;
    g_cur_stamp_bits = (bank < g_manifest_banks) ? g_bank_stamp_bits[bank] : 48;
    g_headers++;
    g_records += count;
  } else if (g_headers > 0 && (size == 8 || size == 16 || size == 24 || size == 32 ||
                               size == 40 || size == 48 || size == 56 || size == 64)) {
    if (g_cur_rec_bytes == 8) {
      for (uint8_t off = 0; off < size; off += 8) {
        uint64_t stamp = read_u32_le(buf + off);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
      g_pieces += size / 8;
    } else if (g_cur_rec_bytes == 16 && (size % 16 == 0)) {
      for (uint8_t off = 0; off < size; off += 16) {
        uint64_t stamp = (g_cur_stamp_bits == 32) ? read_u32_le(buf + off) : read_u48_le(buf + off);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
      g_pieces += size / 16;
    } else if (g_cur_rec_bytes == 32 && (size == 32 || size == 64)) {
      for (uint8_t off = 0; off < size; off += 32) {
        uint64_t stamp = (g_cur_stamp_bits == 32) ? read_u32_le(buf + off) : read_u48_le(buf + off);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
      g_pieces += size / 16;
    } else if (size == 16) {
      if (g_cur_part == 0) {
        uint64_t stamp = (g_cur_stamp_bits == 32) ? read_u32_le(buf) : read_u48_le(buf);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
      g_cur_part++;
      if (g_cur_part >= g_cur_rec_bytes / 16) g_cur_part = 0;
      g_pieces++;
    } else {
      fprintf(stderr, "[pldm_trace_dpi] unexpected size %u for rec_bytes=%u\n", size, g_cur_rec_bytes);
      g_failed = true;
      return;
    }
  } else {
    fprintf(stderr, "[pldm_trace_dpi] bad frame size=%u\n", size);
    g_failed = true;
    return;
  }
  if (fwrite(buf, 1, size, g_fbin) != size) {
    perror("[pldm_trace_dpi] write");
    g_failed = true;
    return;
  }
  g_chunk_bytes += size;
}

void pldm_snap_freeze(uint64_t cycle, uint64_t length, uint32_t banks) {
  ensure_init();
  if (g_failed) return;
  if (g_in_chunk) {
    fprintf(stderr, "[pldm_trace_dpi] duplicate freeze\n");
    g_failed = true;
    return;
  }
  g_in_chunk = true;
  g_got_magic = false;
  g_chunk_offset = g_total_bytes;
  g_chunk_bytes = 0;
  g_frozen = cycle;
  g_length = length;
  g_banks = banks;
  g_headers = g_records = g_pieces = 0;
  g_min_stamp = UINT64_MAX;
  g_max_stamp = 0;
}

void pldm_snap_word64(const svBitVecVal *data) {
  handle_word(64, (const uint8_t *)data);
}

void pldm_snap_short(uint8_t nbytes, const svBitVecVal *data) {
  handle_word(nbytes, (const uint8_t *)data);
}

void pldm_snap_done(uint64_t cycle) {
  if (g_failed) return;
  if (!g_in_chunk || !g_got_magic || g_headers == 0 || g_headers != g_banks || g_pieces < g_records) {
    fprintf(stderr, "[pldm_trace_dpi] incomplete chunk %" PRIu64 "\n", g_chunk_idx);
    g_failed = true;
    return;
  }
  if (g_min_stamp == UINT64_MAX) g_min_stamp = 0;
  if (g_fidx) {
    fprintf(g_fidx, "%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\n",
            g_chunk_idx, g_chunk_offset, g_chunk_bytes, g_frozen, cycle, g_length, g_records, g_min_stamp, g_max_stamp);
  }
  g_total_bytes += g_chunk_bytes;
  g_total_records += g_records;
  g_chunk_idx++;
  g_in_chunk = false;
  if (g_chunk_idx % 500 == 0) {
    if (g_fidx) fflush(g_fidx);
    fprintf(stderr, "[pldm_trace_dpi] chunks=%" PRIu64 " records=%" PRIu64 " bytes=%.1fMB stamps=[%" PRIu64 "..%" PRIu64 "]\n",
            g_chunk_idx, g_total_records, (double)g_total_bytes / (1024.0 * 1024.0), g_min_stamp, g_max_stamp);
  }
}

#ifdef __cplusplus
}
#endif
