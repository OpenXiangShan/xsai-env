# =============================================================================
# PLDM Build Configuration
# =============================================================================
# Include this file to use PLDM presets, or set PLDM_CI=1 for CI config.
# =============================================================================

# PLDM packaging options
PLDM_TAR_PREFIX         ?= XSAI-pldm
PLDM_BUILD_BACKUP_PREFIX ?= $(NOOP_HOME)/.pldm-build-backup
PLDM_NEMU_SO            ?= $(XS_PROJECT_ROOT)/local/riscv64-nemu-interpreter-so
PLDM_SKIP_BUILD         ?= 0
PLDM_COMPRESS           ?= 1
PLDM_KEEP_BUILD         ?= 0
RELEASE                 ?= 1

# Default PLDM configuration (local development)
PLDM_CONFIG_DEFAULT := DefaultMatrixConfig
PLDM_FLAGS_DEFAULT  := CONFIG=$(PLDM_CONFIG_DEFAULT) \
                       PLDM=1 MFC=1 \
                       WITH_CHISELDB=0 WITH_CONSTANTIN=0 \
                       SIM_MEM_SIZE=8 \
                       DEBUG_ARGS="--difftest-config ZESNHP"

PLDM_FLAGS_RELEASE  := CONFIG=$(PLDM_CONFIG_DEFAULT) \
                       PLDM=1 MFC=1 NUM_CORES=1 \
                       WITH_DRAMSIM3=1 \
                       RELEASE=1 \
                       WITH_CHISELDB=0 WITH_CONSTANTIN=0 \
                       SIM_MEM_SIZE=8 \
                       DEBUG_ARGS="--difftest-config ZESNHP"

# CI/Nightly configuration (matches .github/workflows/fpga.yml)
PLDM_CONFIG_CI      := DefaultMatrixConfig
PLDM_FLAGS_CI       := CONFIG=$(PLDM_CONFIG_CI) \
                       PLDM=1 NUM_CORES=1 \
                       WITH_CHISELDB=0 WITH_CONSTANTIN=0 \
                       DEBUG_ARGS="--difftest-config ZESNHP"

# Select config based on PLDM_CI flag
ifeq ($(PLDM_CI),1)
  PLDM_BUILD_FLAGS := $(PLDM_FLAGS_CI) -j
else ifeq ($(RELEASE),1)
  PLDM_BUILD_FLAGS := $(PLDM_FLAGS_RELEASE) -j
else
  PLDM_BUILD_FLAGS := $(PLDM_FLAGS_DEFAULT) -j
endif

# =============================================================================
# PLDM Targets
# =============================================================================

.PHONY: pldm

pldm:
ifeq ($(PLDM_SKIP_BUILD),0)
	@echo "Building sim-verilog in $(NOOP_HOME)..."
	$(MAKE) -C $(NOOP_HOME) WITH_DRAMSIM3=1 sim-verilog $(PLDM_BUILD_FLAGS)
else
	@echo "Skipping build (PLDM_SKIP_BUILD=1)..."
endif
	@XS_PROJECT_ROOT="$(XS_PROJECT_ROOT)" \
	NOOP_HOME="$(NOOP_HOME)" \
	PLDM_TAR_PREFIX="$(PLDM_TAR_PREFIX)" \
	PLDM_BUILD_BACKUP_PREFIX="$(PLDM_BUILD_BACKUP_PREFIX)" \
	PLDM_NEMU_SO="$(PLDM_NEMU_SO)" \
	PLDM_COMPRESS="$(PLDM_COMPRESS)" \
	PLDM_KEEP_BUILD="$(PLDM_KEEP_BUILD)" \
	./scripts/pldm-package.sh

# Generate only the raw SimTop RTL, without invoking Palladium or packaging.
# Keep WITH_DRAMSIM3=0: DRAMSim3 instantiates MemoryRequestHelper.v, which no-DPI PLDM rejects.
PLDM_TRACE_DIR ?= $(XS_PROJECT_ROOT)/build/pldm-trace
PLDM_TRACE_CONFIG ?= $(PLDM_CONFIG_DEFAULT)
PLDM_TRACE_SIM_MEM_SIZE ?= 8
PLDM_TRACE_SKIP_INIT ?= 1
.PHONY: pldm-trace-elab
pldm-trace-elab:
	$(MAKE) -C "$(NOOP_HOME)" -f Makefile -f "$(XS_PROJECT_ROOT)/tools/pldm-trace/scripts/elaborate.mk" \
	  trace-elaborate TRACE_OUT="$(abspath $(PLDM_TRACE_DIR))/soc" \
	  PLDM=1 CONFIG=$(PLDM_TRACE_CONFIG) MFC=1 NUM_CORES=1 RELEASE=1 \
	  WITH_DRAMSIM3=0 WITH_CHISELDB=0 WITH_CONSTANTIN=0 SIM_MEM_SIZE=$(PLDM_TRACE_SIM_MEM_SIZE)

.PHONY: pldm-trace-package
pldm-trace-package:
	NOOP_HOME="$(NOOP_HOME)" \
	PLDM_TRACE_SKIP_INIT="$(PLDM_TRACE_SKIP_INIT)" \
	bash tools/pldm-trace/scripts/package.sh "$(PLDM_TRACE_DIR)/soc/build" "$(PLDM_TRACE_DIR)/package"

# Preset for xsai-prof + CUTE performance profiling (elaborate + package).
PLDM_TRACE_PROF_TABLES  ?= LifeTimeCommitTrace,CUTELoadEvent,CUTEComputeEvent,CUTEStoreEvent,CUTEReleaseEvent
PLDM_TRACE_PROF_DEPTH   ?= 1024
PLDM_TRACE_PROF_STAGES  ?= xsai-prof
PLDM_TRACE_PROF_COMPACT ?= 1
PLDM_TRACE_PROF_DEDUP   ?= 1

.PHONY: pldm-trace-prof
pldm-trace-prof:
	PLDM_TRACE_TABLES="$(or $(PLDM_TRACE_TABLES),$(PLDM_TRACE_PROF_TABLES))" \
	PLDM_TRACE_DEPTH="$(or $(PLDM_TRACE_DEPTH),$(PLDM_TRACE_PROF_DEPTH))" \
	PLDM_TRACE_STAGES="$(or $(PLDM_TRACE_STAGES),$(PLDM_TRACE_PROF_STAGES))" \
	PLDM_TRACE_COMPACT="$(or $(PLDM_TRACE_COMPACT),$(PLDM_TRACE_PROF_COMPACT))" \
	PLDM_TRACE_DEDUP="$(or $(PLDM_TRACE_DEDUP),$(PLDM_TRACE_PROF_DEDUP))" \
	$(MAKE) pldm-trace-elab
	$(MAKE) pldm-trace-package
