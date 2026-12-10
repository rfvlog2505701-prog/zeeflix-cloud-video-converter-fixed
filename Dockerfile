FROM python:3.11-slim

# Install FFmpeg/FFprobe with a build that supports the required codecs
# (Debian's ffmpeg package includes libx264, aac, vp8/vp9, h265 decode, etc.)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Verify ffmpeg/ffprobe are present and log key capabilities at build time
RUN ffmpeg -version && ffprobe -version

WORKDIR /app

# Keep all cache (pip, HF model downloads) inside /app so it's owned by the
# non-root app user created below.
ENV HF_HOME=/app/.cache/huggingface
ENV XDG_CACHE_HOME=/app/.cache

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-download the faster-whisper model at build time so the first real
# request isn't slowed down by a cold model download.
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('base', device='cpu', compute_type='int8')"

COPY . .

# Hugging Face Spaces (Docker SDK) expects the app to listen on 7860
ENV APP_PORT=7860
ENV TEMP_DIR=/app/tmp
RUN mkdir -p /app/tmp

EXPOSE 7860

# Run as a non-root user for defense in depth
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860"]
