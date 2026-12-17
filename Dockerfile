FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POLL_INTERVAL_SECONDS=20

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt curl_cffi

COPY config.py scraper.py state.py notifier.py monitor.py ./

CMD ["python", "monitor.py"]
