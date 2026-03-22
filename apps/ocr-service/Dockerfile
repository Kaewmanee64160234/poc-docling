# ─────────────────────────────────────────────────────────────────────────────
# Thai Legal OCR Service — Dockerfile
#
# Base: nvidia/cuda 12.1 (GPU optional — falls back to CPU automatically)
# For CPU-only: change FROM to python:3.11-slim and remove torch cuda lines
# ─────────────────────────────────────────────────────────────────────────────
FROM nvidia/cuda:12.1.1-cudnn8-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive

# ── System packages ───────────────────────────────────────────────────────────
# docling-parse ต้องการ: build-essential, cmake, libpoppler-dev
# (ตัว pip wheel มา pre-compiled แล้ว แต่ถ้า build from source ต้องการ cmake)
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.11 \
        python3.11-dev \
        python3-pip \
        # ── docling-parse build deps (ถ้า wheel ไม่รองรับ platform) ──────────
        build-essential \
        cmake \
        # ── PDF runtime ───────────────────────────────────────────────────────
        poppler-utils \
        libpoppler-dev \
        libpoppler-cpp-dev \
        # ── OpenCV runtime ────────────────────────────────────────────────────
        libgl1 \
        libglib2.0-0 \
        libsm6 \
        libxrender1 \
        libxext6 \
        # ── Tesseract (optional OCR fallback) ─────────────────────────────────
        tesseract-ocr \
        tesseract-ocr-tha \
        # ── General ───────────────────────────────────────────────────────────
        git \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.11 1 \
    && update-alternatives --install /usr/bin/python  python  /usr/bin/python3.11 1

RUN python3 -m pip install --no-cache-dir --upgrade pip setuptools wheel

# ── Python dependencies ───────────────────────────────────────────────────────
WORKDIR /app
COPY requirements.txt /app/requirements.txt

# Install torch (CUDA) first — easyocr picks up GPU build
RUN pip install --no-cache-dir \
        --extra-index-url https://download.pytorch.org/whl/cu121 \
        torch torchvision

# Install all remaining deps (includes docling-parse)
RUN pip install --no-cache-dir -r /app/requirements.txt

# ── Pre-download Docling layout models at build time ─────────────────────────
# ป้องกัน cold-start delay ตอน request แรก
# Comment out ถ้าต้องการ image ขนาดเล็กกว่า (models จะ download ครั้งแรกที่ใช้)
RUN python3 -c "\
from docling.document_converter import DocumentConverter; \
DocumentConverter()" 2>/dev/null || echo '[WARN] Docling model pre-download skipped'

# ── Application source ────────────────────────────────────────────────────────
COPY . /app
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# ── Runtime environment ───────────────────────────────────────────────────────
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    USE_GPU=auto \
    GPU_DEVICE=0 \
    NUM_THREADS=4 \
    CUDA_VISIBLE_DEVICES=0 \
    EASYOCR_MODEL_DIR=/data/poc/models/easyocr \
    DOCLING_MODEL_DIR=/data/poc/models/docling

EXPOSE 8010
ENTRYPOINT ["/entrypoint.sh"]
