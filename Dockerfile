FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2 \
    PORT=8000 \
    DATA_DIR=/tmp/reelhouse-data \
    FFMPEG_PRESET=ultrafast \
    FFMPEG_THREADS=1 \
    FFMPEG_TIMEOUT_S=300

# Install FFmpeg and DejaVu fonts required by drawtext overlays/captions
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first for better layer caching
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy only the application package (keeps tests and dev files out of the runtime image)
COPY app ./app

# Run as an unprivileged user
RUN useradd --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /tmp/reelhouse-data && \
    chown -R appuser:appuser /app /tmp/reelhouse-data

USER appuser

EXPOSE 8000

# Respect Render's dynamically injected PORT while defaulting to 8000 locally
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8000}"]
