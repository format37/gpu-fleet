#!/bin/bash
# build_fat.sh — multi-arch build of the gpu-enum enumerator for the fleet.
# Covers sm_61 (1080 Ti) .. sm_90 (H100) SASS + compute_90 PTX (JIT for newer archs).
# Mandatory nvcc workaround flags are the same as gpu-enum/run/00_build.sh.
# Output: build/enum_fat  (also copied into worker/ docker build context)
set -e
cd "$(dirname "$0")"
GENEVALGO=/home/alex/projects/cuda-secp256k1/include
SRC=../gpu-enum/src/enum_main.cu
OUT=build/enum_fat

ARCHES="61 70 75 80 86 89 90"
GENCODE=""
for a in $ARCHES; do GENCODE="$GENCODE -gencode arch=compute_$a,code=sm_$a"; done
GENCODE="$GENCODE -gencode arch=compute_90,code=compute_90"   # PTX for JIT on sm_100+

NVCCFLAGS="-O2 -std=c++17 $GENCODE -Xcicc --Xopt,-disable-reuse-local-memory -DCUDA_SECP256K1_REUSE_LOCAL_MEMORY_OFF"
mkdir -p build worker
echo "building $OUT for sm_{$ARCHES} + PTX compute_90 ..."
nvcc $NVCCFLAGS -I"$GENEVALGO" -o "$OUT" "$SRC"
cp "$OUT" worker/enum
chmod 755 "$OUT" worker/enum
ls -la "$OUT"
echo "OK: build/enum_fat (worker/enum updated for docker build)"