#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#include "ame.h"

enum { tile = 64, elements = tile * tile };
static _Alignas(4096) uint32_t source[elements];

static int clab_pool_present(void) {
    const unsigned char expected[] = {0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0x80, 0, 0, 0};
    unsigned char reg[sizeof(expected) + 1];
    int fd = open("/proc/device-tree/reserved-memory/direct_map@100000000/reg", O_RDONLY);
    if (fd < 0)
        return 0;
    ssize_t count = read(fd, reg, sizeof(reg));
    close(fd);
    return count == sizeof(expected) && !memcmp(reg, expected, sizeof(expected));
}

static int first_store(int fd, uint32_t pattern) {
    for (size_t index = 0; index < elements; ++index)
        source[index] = pattern ^ index;

    uint32_t *output = mmap(NULL, sizeof(source), PROT_READ | PROT_WRITE,
                            fd < 0 ? MAP_PRIVATE | MAP_ANONYMOUS : MAP_SHARED,
                            fd, fd < 0 ? 0 : 0x110000000LL);
    if (output == MAP_FAILED) {
        perror("mmap");
        return 1;
    }

    unsigned long dimension;
    MSYNC_RESET(sync0);
    MSETCFG(mcfg4, AME_MCFG_INT32);
    MSETTILEM(dimension, tile);
    MSETTILEN(dimension, tile);
    MSETTILEK(dimension, tile);
    MFENCE();
    MLCE32(acc0, source, dimension * sizeof(*source));
    MSCE32(acc0, output, dimension * sizeof(*output));
    MRELEASE(sync0);
    MACQUIRE(sync0, 1UL);

    int failed = memcmp(output, source, sizeof(source)) != 0;
    if (failed)
        fprintf(stderr, "AME first-store data mismatch\n");
    if (munmap(output, sizeof(source))) {
        perror("munmap");
        return 1;
    }
    return failed;
}

int main(int argc, char **argv) {
    int fd = -1;
    if (argc == 2 && !strcmp(argv[1], "--exclusive-clab")) {
        if (!clab_pool_present()) {
            fprintf(stderr, "Expected XSAI reserved-memory region not found\n");
            return 1;
        }
        fd = open("/dev/mem", O_RDWR | O_CLOEXEC);
        if (fd < 0) {
            perror("/dev/mem");
            return 1;
        }
    } else if (argc != 2 || strcmp(argv[1], "--anonymous")) {
        fprintf(stderr, "Usage: %s --anonymous | --exclusive-clab\n", argv[0]);
        return 2;
    }

    int failed = first_store(fd, 0x13570000) || first_store(fd, 0x24680000);
    if (fd >= 0)
        close(fd);
    if (!failed)
        printf("AME first-store %s: PASS\n", argv[1]);
    return failed;
}
