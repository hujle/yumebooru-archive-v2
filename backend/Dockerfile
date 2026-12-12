FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install system deps (libtorrent & hashlib should be available; torf is pure Python)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libssl-dev \
    unar \
    && rm -rf /var/lib/apt/lists/*

# Create a non-root user for running the app and processing untrusted archives.
RUN groupadd -r yume && useradd -r -g yume -d /app -s /sbin/nologin yume

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=yume:yume . /app

# Ensure required data subdirectories are writable by the runtime user.
RUN mkdir -p /app/data /app/data/archive /app/data/play /app/data/torrents \
    /app/data/uploads_tmp /app/data/admin_files \
    && chown -R yume:yume /app/data

USER yume

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
