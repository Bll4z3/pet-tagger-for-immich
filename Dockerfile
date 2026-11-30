FROM python:3.12-slim

# cpu (default) or a CUDA wheel index such as cu124 / cu126 / cu128
ARG TORCH_INDEX=cpu

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    YOLO_CONFIG_DIR=/data/ultralytics \
    HF_HOME=/data/models/hf \
    TORCH_HOME=/data/models/torch

# libgl1 + libglib2.0-0 are needed by OpenCV (pulled in by ultralytics); ffmpeg samples video
# frames; curl for the healthcheck
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 ffmpeg curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install torch torchvision --index-url https://download.pytorch.org/whl/${TORCH_INDEX}

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY static ./static
COPY tests ./tests

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/api/ping || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
