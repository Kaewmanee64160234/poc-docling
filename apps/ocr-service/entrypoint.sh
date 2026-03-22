#!/bin/bash
# entrypoint.sh — ตรวจ GPU แล้ว start uvicorn
# วางไว้ใน apps/ocr-service/entrypoint.sh (ข้างๆ Dockerfile)
set -e

echo "================================================"
echo " Thai Legal OCR Service — starting up"
echo "================================================"

echo "=== Thai OCR Service — GPU detection ==="

# ── GPU auto-detect ───────────────────────────────────────────────────────────
if command -v nvidia-smi &>/dev/null && nvidia-smi --query-gpu=name --format=csv,noheader &>/dev/null 2>&1; then
    GPU_NAME=$(nvidia-smi --query-gpu=name --format=csv,noheader | head -1)
    GPU_MEM=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader | head -1)
    echo "GPU found: ${GPU_NAME} (${GPU_MEM})"
    export USE_GPU=true
    export CUDA_VISIBLE_DEVICES="${GPU_DEVICE:-0}"
else
    echo "No GPU detected — running on CPU"
    export USE_GPU=false
    export CUDA_VISIBLE_DEVICES=""
fi

echo "USE_GPU=${USE_GPU}"
echo "========================================="

# Set additional environment variables for the Python app
export gpu_enabled="${USE_GPU}"
export EASYOCR_MODEL_DIR="${EASYOCR_MODEL_DIR:-/data/poc/models/easyocr}"
export NUM_THREADS="${NUM_THREADS:-4}"

exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8010 \
    --workers 1 \
    --log-level info
