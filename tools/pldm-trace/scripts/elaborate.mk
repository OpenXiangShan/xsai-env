# Loaded after XSAI/Makefile. Use its generator flags without replacing XSAI/build.
.PHONY: trace-elaborate
trace-elaborate:
	@test -n "$(PLDM_TRACE_TABLES)" || { echo "Set PLDM_TRACE_TABLES to a comma-separated table list" >&2; exit 1; }
	@mkdir -p "$(TRACE_OUT)/build/rtl"
	@mill -i show xiangshan.test.runClasspath > "$(TRACE_OUT)/classpath.json"
	@set -e; cd "$(TRACE_OUT)"; \
	cp=$$(python3 -c 'import json, os; print(os.pathsep.join(x.split(":", 3)[-1] for x in json.load(open("classpath.json"))))'); \
	NOOP_HOME="$$PWD" java -Xmx$(JVM_XMX) -Xss$(JVM_XSS) -cp "$$cp" $(SIMTOP) \
	  --target-dir build/rtl --config $(CONFIG) --issue $(ISSUE) $(SIM_MEM_ARGS) \
	  --num-cores $(NUM_CORES) $(SIM_ARGS) --full-stacktrace
	@test -s "$(TRACE_OUT)/build/pldm-trace.tsv"
	$(MEM_GEN_SEP) "$(MEM_GEN)" "$(TRACE_OUT)/build/rtl/$(SIM_TOP).$(RTL_SUFFIX).conf" "$(TRACE_OUT)/build/rtl"
	@python3 -B "$(XS_PROJECT_ROOT)/tools/pldm-trace/pldm_trace.py" budget "$(TRACE_OUT)/build/pldm-trace.tsv"
