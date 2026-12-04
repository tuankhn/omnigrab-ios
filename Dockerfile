FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod -R a+rX /app

ENV HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    OTEL_SDK_DISABLED=true

CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-10000}"]
