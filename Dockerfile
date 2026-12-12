FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1
ENV DENO_INSTALL=/usr/local

RUN apt-get update && apt-get install -y curl ca-certificates unzip ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://deno.land/install.sh | sh

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .

EXPOSE 8080

# One worker: the limits and download locks live in memory.
CMD ["sh", "-c", "gunicorn -w 1 --threads 8 --timeout 600 -b 0.0.0.0:${PORT:-8080} main:app"]
