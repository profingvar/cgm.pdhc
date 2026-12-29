FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev gcc && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN test -f pdhc_keyauth/security.py || \
    (echo "pdhc_keyauth missing or older than 723b396 (no security.py); refresh the vendored copy" >&2 && exit 1)

EXPOSE 9080

CMD ["gunicorn", "--bind", "0.0.0.0:9080", "app:create_app()"]
