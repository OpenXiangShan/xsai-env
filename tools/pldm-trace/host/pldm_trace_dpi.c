/*
 * Binary GFIFO DPI-C receiver for Palladium PLDM1 snapshots.
 * Eliminates Xcelium $display("%h") ASCII formatting and text-log I/O.
 * Configured via environment variables:
 *   PLDM_TRACE_BIN       output binary PLDM1 file path (required)
 *   PLDM_TRACE_MANIFEST  input pldm-trace.tsv manifest path (required)
 *   PLDM_TRACE_CHUNKS    output chunks.tsv index path (optional)
 */
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "svdpi.h"

#ifdef __cplusplus
extern "C" {
#endif

#define MAX_BANKS 65536
#define MAX_OVERRIDES 1024

typedef struct {
  uint32_t rec_bytes;
  uint32_t depth;
  uint8_t stamp_bits;
} BankMeta;

typedef struct {
  char name[128];
  uint32_t depth;
} DepthOverride;

static bool g_init = false;
static bool g_failed = false;
static FILE *g_fbin = NULL;
static FILE *g_fidx = NULL;
static char g_incomplete_path[PATH_MAX];
static bool g_has_incomplete_marker = false;

static BankMeta g_banks_meta[MAX_BANKS];
static uint32_t g_manifest_banks = 0;

static bool g_in_chunk = false;
static bool g_got_magic = false;
static uint64_t g_chunk_idx = 0;
static uint64_t g_chunk_offset = 0;
static uint64_t g_chunk_bytes = 0;
static uint64_t g_total_bytes = 0;
static uint64_t g_total_records = 0;
static uint64_t g_frozen = 0, g_length = 0, g_banks = 0;
static uint64_t g_headers = 0, g_records = 0;
static uint64_t g_min_stamp = UINT64_MAX, g_max_stamp = 0;
static uint64_t g_bank_remaining = 0;
static uint32_t g_cur_part = 0, g_cur_rec_bytes = 0;
static uint8_t g_cur_stamp_bits = 48;

static void failf(const char *fmt, ...) {
  if (g_failed) return;
  g_failed = true;
  va_list ap;
  fprintf(stderr, "[pldm_trace_dpi] ERROR (chunk=%" PRIu64 " headers=%" PRIu64 "): ",
          g_chunk_idx, g_headers);
  va_start(ap, fmt);
  vfprintf(stderr, fmt, ap);
  va_end(ap);
  fputc('\n', stderr);
}

static uint32_t read_u32_le(const uint8_t *b) {
  return (uint32_t)b[0] | ((uint32_t)b[1] << 8) | ((uint32_t)b[2] << 16) | ((uint32_t)b[3] << 24);
}

static uint64_t read_u48_le(const uint8_t *b) {
  return (uint64_t)b[0] | ((uint64_t)b[1] << 8) | ((uint64_t)b[2] << 16) |
         ((uint64_t)b[3] << 24) | ((uint64_t)b[4] << 32) | ((uint64_t)b[5] << 40);
}

static bool valid_depth(uint64_t d) {
  return d >= 4 && d <= (1ULL << 24) && (d & (d - 1)) == 0;
}

static bool parse_u64_exact(const char *s, uint64_t *out) {
  if (!s || !*s) return false;
  char *end = NULL;
  errno = 0;
  unsigned long long v = strtoull(s, &end, 10);
  if (errno != 0 || end == s || *end != '\0') return false;
  *out = (uint64_t)v;
  return true;
}

static bool read_line_full(FILE *f, char *buf, size_t sz) {
  if (!fgets(buf, (int)sz, f)) return false;
  size_t len = strlen(buf);
  if (len == sz - 1 && buf[len - 1] != '\n' && !feof(f)) {
    failf("manifest line exceeds %zu bytes", sz - 1);
    return false;
  }
  while (len > 0 && (buf[len - 1] == '\n' || buf[len - 1] == '\r')) {
    buf[--len] = '\0';
  }
  return true;
}

static void load_manifest(const char *path) {
  if (!path || !path[0]) {
    failf("PLDM_TRACE_MANIFEST is required");
    return;
  }
  FILE *f = fopen(path, "r");
  if (!f) {
    failf("open manifest %s: %s", path, strerror(errno));
    return;
  }

  char line[8192];
  if (!read_line_full(f, line, sizeof(line))) {
    if (!g_failed) failf("empty manifest %s", path);
    fclose(f);
    return;
  }

  /* Header: PLDM1\t<depth>[\tTable=depth...] */
  char *tok = strtok(line, "\t");
  if (!tok || strcmp(tok, "PLDM1") != 0) {
    failf("invalid manifest header magic");
    fclose(f);
    return;
  }
  tok = strtok(NULL, "\t");
  uint64_t default_depth = 0;
  if (!tok || !parse_u64_exact(tok, &default_depth) || !valid_depth(default_depth)) {
    failf("invalid manifest default depth");
    fclose(f);
    return;
  }

  DepthOverride overrides[MAX_OVERRIDES];
  size_t num_overrides = 0;
  while ((tok = strtok(NULL, "\t")) != NULL) {
    char *eq = strchr(tok, '=');
    if (!eq || eq == tok) {
      failf("invalid depth override: %s", tok);
      fclose(f);
      return;
    }
    *eq = '\0';
    uint64_t ov = 0;
    if (!parse_u64_exact(eq + 1, &ov) || !valid_depth(ov)) {
      failf("invalid depth override value for %s", tok);
      fclose(f);
      return;
    }
    if (num_overrides >= MAX_OVERRIDES || strlen(tok) >= sizeof(overrides[0].name)) {
      failf("too many or too long depth overrides");
      fclose(f);
      return;
    }
    strcpy(overrides[num_overrides].name, tok);
    overrides[num_overrides].depth = (uint32_t)ov;
    num_overrides++;
  }

  uint32_t n = 0;
  while (read_line_full(f, line, sizeof(line))) {
    if (line[0] == '\0') continue;
    if (n >= MAX_BANKS) {
      failf("manifest exceeds %u banks", (unsigned)MAX_BANKS);
      fclose(f);
      return;
    }
    char *t_bank = line;
    char *t_table = strchr(t_bank, '\t');
    if (!t_table) { failf("malformed manifest row %u", n); fclose(f); return; }
    *t_table++ = '\0';
    char *t_site = strchr(t_table, '\t');
    if (!t_site) { failf("malformed manifest row %u", n); fclose(f); return; }
    *t_site++ = '\0';
    char *t_layout = strchr(t_site, '\t');
    if (!t_layout) { failf("malformed manifest row %u", n); fclose(f); return; }
    *t_layout++ = '\0';

    uint64_t bank_idx = 0;
    if (!parse_u64_exact(t_bank, &bank_idx) || bank_idx != n) {
      failf("non-sequential bank index in manifest row %u", n);
      fclose(f);
      return;
    }

    char *p = t_layout;
    uint8_t sbits = 48;
    uint64_t bits = 48;
    if (strncmp(p, "STAMP:32,", 9) == 0) {
      sbits = 32;
      bits = 32;
      p += 9;
    }
    size_t nfields = 0;
    while (*p) {
      char *colon = strchr(p, ':');
      if (!colon || colon == p) { failf("bad layout in manifest row %u", n); fclose(f); return; }
      char *comma = strchr(colon + 1, ',');
      if (comma) *comma = '\0';
      uint64_t w = 0;
      if (!parse_u64_exact(colon + 1, &w) || w < 1 || w > 64) {
        failf("invalid field width in manifest row %u", n);
        fclose(f);
        return;
      }
      bits += w;
      nfields++;
      if (!comma) break;
      p = comma + 1;
    }
    if (nfields == 0 || bits > 128ULL * 65536ULL) {
      failf("invalid record width in manifest row %u", n);
      fclose(f);
      return;
    }

    uint32_t depth = (uint32_t)default_depth;
    for (size_t i = 0; i < num_overrides; i++) {
      if (strcmp(overrides[i].name, t_table) == 0) {
        depth = overrides[i].depth;
        break;
      }
    }

    g_banks_meta[n].rec_bytes = (sbits == 32 && bits <= 64)
                                    ? 8U
                                    : (uint32_t)(16ULL * ((bits + 127ULL) / 128ULL));
    g_banks_meta[n].depth = depth;
    g_banks_meta[n].stamp_bits = sbits;
    n++;
  }
  fclose(f);
  if (g_failed) return;
  if (n == 0) {
    failf("manifest contains no banks");
    return;
  }
  g_manifest_banks = n;
}

static void dpi_cleanup(void) {
  if (g_in_chunk) {
    failf("simulation exited before pldm_snap_done");
  }
  if (g_fbin) {
    if (fflush(g_fbin) != 0) failf("fflush PLDM_TRACE_BIN: %s", strerror(errno));
    if (fclose(g_fbin) != 0) failf("fclose PLDM_TRACE_BIN: %s", strerror(errno));
    g_fbin = NULL;
  }
  if (g_fidx) {
    if (fflush(g_fidx) != 0) failf("fflush PLDM_TRACE_CHUNKS: %s", strerror(errno));
    if (fclose(g_fidx) != 0) failf("fclose PLDM_TRACE_CHUNKS: %s", strerror(errno));
    g_fidx = NULL;
  }
  if (g_has_incomplete_marker) {
    if (!g_failed && g_chunk_idx > 0) {
      if (remove(g_incomplete_path) != 0) {
        failf("remove %s: %s", g_incomplete_path, strerror(errno));
      }
    } else {
      fprintf(stderr, "[pldm_trace_dpi] WARNING: leaving incomplete marker %s\n", g_incomplete_path);
    }
    g_has_incomplete_marker = false;
  }
  if (g_init && (g_chunk_idx > 0 || g_failed)) {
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
    failf("PLDM_TRACE_BIN not set");
    return;
  }
  /* Validate manifest before opening or truncating any output file. */
  load_manifest(manifest_path);
  if (g_failed) return;

  int n = snprintf(g_incomplete_path, sizeof(g_incomplete_path), "%s.incomplete", bin_path);
  if (n <= 0 || (size_t)n >= sizeof(g_incomplete_path)) {
    failf("PLDM_TRACE_BIN path too long");
    return;
  }
  FILE *fmark = fopen(g_incomplete_path, "wb");
  if (!fmark || fclose(fmark) != 0) {
    failf("create marker %s: %s", g_incomplete_path, strerror(errno));
    return;
  }
  g_has_incomplete_marker = true;

  g_fbin = fopen(bin_path, "wb");
  if (!g_fbin) {
    failf("open PLDM_TRACE_BIN %s: %s", bin_path, strerror(errno));
    return;
  }
  static char bin_buf[8 << 20];
  setvbuf(g_fbin, bin_buf, _IOFBF, sizeof(bin_buf));
  if (idx_path && idx_path[0]) {
    g_fidx = fopen(idx_path, "wb");
    if (!g_fidx) {
      failf("open PLDM_TRACE_CHUNKS %s: %s", idx_path, strerror(errno));
      return;
    }
    if (fprintf(g_fidx, "chunk\toffset\tbytes\tfrozen\tdone\tlength\trecords\tmin_stamp\tmax_stamp\n") < 0) {
      failf("write PLDM_TRACE_CHUNKS header: %s", strerror(errno));
      return;
    }
  }
}

static void handle_word(uint8_t size, const uint8_t *buf) {
  if (g_failed) return;
  if (!g_in_chunk) {
    failf("word before freeze");
    return;
  }
  if (!g_got_magic) {
    if (size != 8 || memcmp(buf, "PLDM1\0\0\0", 8) != 0) {
      failf("bad magic (size=%u)", size);
      return;
    }
    g_got_magic = true;
  } else if (size == 12) {
    if (g_bank_remaining != 0 || g_cur_part != 0) {
      failf("previous bank incomplete (remaining=%" PRIu64 " part=%u)", g_bank_remaining, g_cur_part);
      return;
    }
    uint32_t bank = read_u32_le(buf);
    uint32_t count = read_u32_le(buf + 4);
    uint32_t lost = read_u32_le(buf + 8);
    if (bank != g_headers || bank >= g_manifest_banks || lost != 0 || count > g_banks_meta[bank].depth) {
      failf("bank header invalid: expected %" PRIu64 " got %u count=%u depth=%u dropped=%u",
            g_headers, bank, count, bank < g_manifest_banks ? g_banks_meta[bank].depth : 0U, lost);
      return;
    }
    g_cur_part = 0;
    g_cur_rec_bytes = g_banks_meta[bank].rec_bytes;
    g_cur_stamp_bits = g_banks_meta[bank].stamp_bits;
    g_bank_remaining = (uint64_t)count * (uint64_t)g_cur_rec_bytes;
    g_headers++;
    g_records += count;
  } else if (g_headers > 0 && (size == 8 || size == 16 || size == 24 || size == 32 ||
                               size == 40 || size == 48 || size == 56 || size == 64)) {
    if ((uint64_t)size > g_bank_remaining) {
      failf("excess data: size=%u remaining=%" PRIu64, size, g_bank_remaining);
      return;
    }
    if (g_cur_rec_bytes == 8) {
      for (uint8_t off = 0; off < size; off += 8) {
        uint64_t stamp = read_u32_le(buf + off);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
    } else if (g_cur_rec_bytes == 16 && (size % 16 == 0)) {
      for (uint8_t off = 0; off < size; off += 16) {
        uint64_t stamp = (g_cur_stamp_bits == 32) ? read_u32_le(buf + off) : read_u48_le(buf + off);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
    } else if (g_cur_rec_bytes == 32 && (size == 32 || size == 64)) {
      for (uint8_t off = 0; off < size; off += 32) {
        uint64_t stamp = (g_cur_stamp_bits == 32) ? read_u32_le(buf + off) : read_u48_le(buf + off);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
    } else if (size == 16) {
      if (g_cur_part == 0) {
        uint64_t stamp = (g_cur_stamp_bits == 32) ? read_u32_le(buf) : read_u48_le(buf);
        if (stamp < g_min_stamp) g_min_stamp = stamp;
        if (stamp > g_max_stamp) g_max_stamp = stamp;
      }
      g_cur_part++;
      if (g_cur_part >= g_cur_rec_bytes / 16) g_cur_part = 0;
    } else {
      failf("unexpected size %u for rec_bytes=%u", size, g_cur_rec_bytes);
      return;
    }
    g_bank_remaining -= size;
  } else {
    failf("bad frame size=%u", size);
    return;
  }
  if (fwrite(buf, 1, size, g_fbin) != size) {
    failf("write PLDM_TRACE_BIN: %s", strerror(errno));
    return;
  }
  g_chunk_bytes += size;
}

void pldm_snap_freeze(uint64_t cycle, uint64_t length, uint32_t banks) {
  ensure_init();
  if (g_failed) return;
  if (g_in_chunk) {
    failf("duplicate freeze");
    return;
  }
  if (banks != g_manifest_banks) {
    failf("bank count mismatch: freeze=%u manifest=%u", banks, g_manifest_banks);
    return;
  }
  g_in_chunk = true;
  g_got_magic = false;
  g_chunk_offset = g_total_bytes;
  g_chunk_bytes = 0;
  g_frozen = cycle;
  g_length = length;
  g_banks = banks;
  g_headers = 0;
  g_records = 0;
  g_bank_remaining = 0;
  g_cur_part = 0;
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
  if (!g_in_chunk || !g_got_magic || g_headers == 0 || g_headers != g_banks ||
      g_bank_remaining != 0 || g_cur_part != 0) {
    failf("incomplete chunk (got_magic=%d headers=%" PRIu64 "/%" PRIu64 " remaining=%" PRIu64 " part=%u)",
          g_got_magic ? 1 : 0, g_headers, g_banks, g_bank_remaining, g_cur_part);
    return;
  }
  if (g_min_stamp == UINT64_MAX) g_min_stamp = 0;
  if (g_fidx) {
    if (fprintf(g_fidx, "%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\n",
                g_chunk_idx, g_chunk_offset, g_chunk_bytes, g_frozen, cycle, g_length, g_records, g_min_stamp, g_max_stamp) < 0) {
      failf("write PLDM_TRACE_CHUNKS: %s", strerror(errno));
      return;
    }
  }
  g_total_bytes += g_chunk_bytes;
  g_total_records += g_records;
  g_chunk_idx++;
  g_in_chunk = false;
  if (g_chunk_idx % 500 == 0) {
    if (g_fidx && fflush(g_fidx) != 0) {
      failf("fflush PLDM_TRACE_CHUNKS: %s", strerror(errno));
      return;
    }
    fprintf(stderr, "[pldm_trace_dpi] chunks=%" PRIu64 " records=%" PRIu64 " bytes=%.1fMB stamps=[%" PRIu64 "..%" PRIu64 "]\n",
            g_chunk_idx, g_total_records, (double)g_total_bytes / (1024.0 * 1024.0), g_min_stamp, g_max_stamp);
  }
}

#ifdef __cplusplus
}
#endif
