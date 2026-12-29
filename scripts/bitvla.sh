#!/usr/bin/env bash
# Opt-in BitVLA integration in a dedicated xsai-env checkout.
set -eo pipefail
cd "$(dirname "$0")/.."
export XSAI_ENV_QUIET=1
source env.sh
set -u

die() { echo "bitvla: $*" >&2; exit 1; }
[[ "$XS_PROJECT_ROOT" == "$PWD" && "$NOOP_HOME" == "$PWD/XSAI" &&
   "$NEMU_HOME" == "$PWD/NEMU" && "$XSAI_FIRMWARE_HOME" == "$PWD/firmware" ]] ||
    die "start a fresh shell in this checkout and source env.sh"
[[ "$PWD" != *[[:space:]]* ]] || die "the firmware manifest requires paths without whitespace"

# Keep the default prefill/simulator pins intact. This set is specific to BitMTE.
declare -Ar revision=(
    [software/xsai-blas]=f3d9404b0d669948a6bc6b5d270e94d82d42def7
    [software/llama.cpp]=a5c5e8795eb8be688e7db291dff3d58085aff216
    [XSAI]=b6b38e6084975c7ba2e97be529abbf8ab6426de1
    [NEMU]=cc38d045f381554db97f11f6584105e6e491b473
)
software=(software/xsai-blas software/llama.cpp)
components=("${software[@]}" XSAI NEMU)
work="$PWD/build/bitvla"
cli="$work/llama/bin/llama-bitvla-cli"

check_revisions() {
    local path
    for path in "$@"; do
        [[ -e "$path/.git" && $(git -C "$path" rev-parse HEAD) == "${revision[$path]}" ]] ||
            die "$path does not match the BitVLA revision. See docs/bitvla.md"
    done
}

select_components() {
    local path
    if [[ ${BITVLA_SIM_ONLY:-0} == 1 ]]; then
        components=(XSAI NEMU)
    fi
    # Refuse dirty worktrees before switching any of the four revisions.
    for path in "${components[@]}"; do
        if [[ -e "$path/.git" ]]; then
            [[ -z $(git -C "$path" status --porcelain) ]] || die "local changes in $path"
        fi
    done
    for path in "${components[@]}"; do
        if [[ ! -e "$path/.git" ]]; then
            git submodule update --init --checkout -- "$path"
        fi
        if ! git -C "$path" cat-file -e "${revision[$path]}^{commit}" 2>/dev/null; then
            git -C "$path" fetch --no-tags origin "${revision[$path]}"
        fi
    done
    for path in "${components[@]}"; do
        if [[ $(git -C "$path" rev-parse HEAD) != "${revision[$path]}" ]]; then
            git -C "$path" switch --detach "${revision[$path]}"
        fi
    done
    make -C XSAI init GIT_FORCE_INIT=
    check_revisions "${components[@]}"
    git -C XSAI submodule status CUTE XSAICache difftest
}

build_cli() {
    check_revisions "${software[@]}"
    local jobs=${NPROC:-4} blas="$work/blas" llama="$work/llama"
    [[ $jobs =~ ^[1-9][0-9]*$ ]] || die "NPROC must be positive"
    [[ -x "$LLVM_HOME/bin/clang++" && -d "${RISCV:-}/sysroot" ]] ||
        die "set LLVM_HOME to BitMTE-capable LLVM and RISCV to the Linux toolchain"
    cmake -S software/xsai-blas -B "$blas" \
        -DCMAKE_TOOLCHAIN_FILE="$PWD/software/xsai-blas/cmake/riscv64-linux.cmake" \
        -DCMAKE_BUILD_TYPE=Release -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
        -DCMAKE_INSTALL_LIBDIR=lib -DCMAKE_INSTALL_PREFIX="$blas/install" \
        -DXSAI_BLAS_ENABLE_BITMTE=ON -DXSAI_BLAS_BUILD_TESTS=OFF
    cmake --build "$blas" --parallel "$jobs" --target install
    cmake -S software/llama.cpp -B "$llama" -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_TOOLCHAIN_FILE="$PWD/software/llama.cpp/cmake/riscv64-toolchain.cmake" \
        -DRISCV_ROOT_PATH="$LLVM_HOME" -DRISCV_TRIPLE=riscv64-unknown-linux-gnu \
        -DRISCV_MARCH=rv64gc_zba_zicbop -DRISCV_MABI=lp64d -DRISCV_USE_LLVM=ON \
        -DGGML_CCACHE=OFF -DGGML_OPENMP=OFF -DLLAMA_HTTPLIB=OFF \
        -DLLAMA_OPENSSL=OFF -DBUILD_SHARED_LIBS=OFF -DLLAMA_BUILD_TESTS=ON \
        -DLLAMA_BUILD_SERVER=OFF -DLLAMA_BUILD_TOOLS=ON -DGGML_XSAI=ON \
        -DGGML_RV_ZFH=ON -DGGML_RV_ZVFH=ON -DGGML_RV_ZVFBFWMA=OFF \
        -Dxsai-blas_DIR="$blas/install/lib/cmake/xsai-blas"
    cmake --build "$llama" --parallel "$jobs" --target llama-bitvla-cli test-xsai
    test -x "$cli"
    sha256sum "$cli"
    git -C software/xsai-blas rev-parse HEAD > "$work/blas.rev"
    git -C software/llama.cpp rev-parse HEAD > "$work/llama.rev"
}

package_image() {
    check_revisions "${software[@]}"
    local recipe=${BITVLA_RECIPE:-} model=${BITVLA_MODEL:-} inputs=${BITVLA_INPUTS:-}
    local gguf=${BITVLA_GGUF_DIR:-} trace=${BITVLA_TRACE:-1} fa=${BITVLA_FA_MODE:-auto}
    local kv=${BITVLA_KV_PACK:-legacy} patch=${BITVLA_PATCH_ACCUM:-}
    local small=${BITVLA_SMALL_M_BF16:-} path out r
    [[ $recipe == v1 || $recipe == v2 ]] || die "set BITVLA_RECIPE=v1 or v2"
    [[ $fa == auto || $fa == off || $fa == bf16 || ($recipe == v2 && $fa == a8-w1) ]] ||
        die "expected auto, off, bf16 or (v2 only) a8-w1"
    [[ $kv == legacy || ($recipe == v2 && $kv == direct && ($fa == auto || $fa == a8-w1)) ]] ||
        die "direct packing requires v2 binary attention"
    [[ $trace == 0 || $trace == 1 ]] || die "BITVLA_TRACE must be 0 or 1"
    [[ -z $patch || $patch == split ]] || die "BITVLA_PATCH_ACCUM must be unset or split"
    [[ -z $small || $small == ame ]] || die "BITVLA_SMALL_M_BF16 must be unset or ame"
    [[ -x $cli && -f $work/blas.rev && -f $work/llama.rev &&
       $(<"$work/blas.rev") == "${revision[software/xsai-blas]}" &&
       $(<"$work/llama.rev") == "${revision[software/llama.cpp]}" ]] ||
        die "missing or outdated CLI. Run make bitvla-linux first"
    [[ -d $model && -d $inputs ]] || die "set BITVLA_MODEL and BITVLA_INPUTS to existing directories"
    model=$(realpath "$model")
    inputs=$(realpath "$inputs")
    if [[ -n $gguf ]]; then
        gguf=$(realpath "$gguf")
        [[ -s $gguf/text.gguf && -s $gguf/proj.gguf ]] || die "missing text.gguf or proj.gguf"
    fi
    [[ "$model$inputs$gguf" != *[[:space:]]* ]] || die "use paths without whitespace"
    for path in "$model/dataset_statistics.json" "$inputs"/image{0,1}.png; do
        [[ -s $path ]] || die "missing $path"
    done
    make -C firmware check-external-dtsgen
    out=$(mktemp -d "$work/$recipe.XXXXXXXX")
    echo "BitVLA output directory: $out"
    cp "$cli" "$out/llama-bitvla-cli"
    if [[ -z $gguf ]]; then
        gguf=$out
        export PYTHONPATH="$PWD/software/llama.cpp/gguf-py${PYTHONPATH:+:$PYTHONPATH}"
        export BITVLA_QUANT="$recipe"
        unset BITVLA_WEIGHT_CONTAINER BITVLA_V_QUANT_AXIS
        unset BITVLA_VIT_V_QUANT_AXIS BITVLA_LLM_V_QUANT_AXIS
        local converter=software/llama.cpp/convert_hf_to_gguf.py
        python3 "$converter" "$model" --outtype bf16 --outfile "$out/text.gguf"
        python3 "$converter" "$model" --outtype bf16 --mmproj --outfile "$out/proj.gguf"
    fi
    # The guest cannot see host environment variables. Emit only validated settings.
    {
        echo '#!/bin/busybox sh'
        echo 'set -eu'
        echo "export BITVLA_QUANT=$recipe BITVLA_KV_PACK=$kv"
        if [[ $fa == off ]]; then
            echo 'flash=off'
        else
            echo "export BITVLA_FA_MODE=$fa"
            echo 'flash=on'
        fi
        if [[ $recipe == v2 ]]; then echo 'export BITVLA_V_QUANT_AXIS=sequence'; fi
        if [[ -n $patch ]]; then echo 'export BITVLA_PATCH_ACCUM=split'; fi
        if [[ -n $small ]]; then echo 'export BITVLA_SMALL_M_BF16=ame'; fi
        if [[ $trace == 1 ]]; then echo 'export GGML_XSAI_BIT_TRACE=1 GGML_SCHED_TRACE=1'; fi
        cat <<'GUEST'
. /etc/xsai-init-common.sh
setup_base_mounts
export XSAI_ALLOC_MODE=clab MTMD_BACKEND_DEVICE=XSAI BITVLA_LLM_ATTENTION=causal
echo "BITVLA_LINUX_BEGIN recipe=$BITVLA_QUANT"
rc=0
/bin/llama-bitvla-cli -m /root/text.gguf --mmproj /root/proj.gguf \
    --image /root/image0.png,/root/image1.png -p 'pick up the object' \
    --proprio 0,0,0,0,0,0,0,0 --stats /root/stats.json \
    --stats-key libero_object_no_noops -c 1024 -b 1024 -ub 1024 \
    --no-warmup --flash-attn "$flash" --cache-type-k f32 --cache-type-v f32 \
    -t 1 -tb 1 --seed 42 || rc=$?
echo "BITVLA_LINUX_END rc=$rc"
if [ "$rc" -eq 0 ]; then
    /bin/trap
else
    /bin/after_workload "$rc" || true
fi
/bin/busybox poweroff -f
GUEST
    } > "$out/init"
    sh -n "$out/init"
    r="$PWD/firmware/riscv-rootfs"
    cat > "$out/manifest.txt" <<MANIFEST
file /bin/busybox $r/rootfsimg/build/busybox 755 0 0
file /bin/trap $r/rootfsimg/build/trap 755 0 0
file /bin/after_workload $r/rootfsimg/build/after_workload 755 0 0
file /bin/llama-bitvla-cli $out/llama-bitvla-cli 755 0 0
file /root/text.gguf $gguf/text.gguf 644 0 0
file /root/proj.gguf $gguf/proj.gguf 644 0 0
file /root/image0.png $inputs/image0.png 644 0 0
file /root/image1.png $inputs/image1.png 644 0 0
file /root/stats.json $model/dataset_statistics.json 644 0 0
file /etc/xsai-init-common.sh $r/rootfsimg/xsai-init-common.sh 755 0 0
file /etc/init $out/init 755 0 0
slink /bin/sh /bin/busybox 755 0 0
slink /init /etc/init 755 0 0
MANIFEST

    # The firmware build shares its DTB and gcpt.bin across recipes.
    (
        flock -n 9 || die "another BitVLA firmware build is running"
        trap 'make -C firmware build-dtb' EXIT
        make -C firmware build-external APPS='busybox after_workload trap' \
            INITRAMFS_SOURCE="$out/manifest.txt" FIRMWARE_BUILD_DIR="$out/build" \
            FIRMWARE_LOG_DIR="$out/log" XSAI_MEMORY_SIZE_HUMAN=12GB \
            XSAI_DIRECT_MAP_MEM_START=0x100000000 XSAI_DIRECT_MAP_MEM_SIZE=0x180000000 \
            LINUX_MAKE_JOBS="${LINUX_MAKE_JOBS:-4}" ROOTFS_MAKE_JOBS="${ROOTFS_MAKE_JOBS:-2}"
        cp firmware/gcpt_restore/build-nemu/build/gcpt.bin "$out/gcpt.bin"
        cp firmware/nemu_board/dts/build/xiangshan_ai.{dts,dtb} "$out/"
    ) 9>"$work/firmware.lock"
    grep -A3 'direct_map@100000000' "$out/xiangshan_ai.dts"
    [[ -s $out/gcpt.bin && -s $out/xiangshan_ai.dtb ]] || die "empty image or device tree"
    (cd "$out" && sha256sum gcpt.bin xiangshan_ai.dtb init > SHA256SUMS)
    sha256sum "$out"/{llama-bitvla-cli,manifest.txt} "$gguf"/{text,proj}.gguf \
        "$inputs"/image{0,1}.png "$model/dataset_statistics.json" > "$out/inputs.sha256"
    echo "BitVLA payload: $out/gcpt.bin"
}

case ${1:-} in
    init) select_components ;;
    linux) build_cli ;;
    payload) package_image ;;
    *) die "use make bitvla-init, bitvla-linux or bitvla-payload" ;;
esac
