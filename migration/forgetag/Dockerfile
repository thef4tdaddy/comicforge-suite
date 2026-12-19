FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends libarchive-tools && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
WORKDIR /app
COPY companion.py writer.py service.py cbr.py discord_notify.py retention.py apply_library.py /app/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
HEALTHCHECK --interval=5m --timeout=10s --start-period=30m --retries=3 CMD python -c "import json,time,os; from pathlib import Path; p=Path(os.environ.get('STATE_DIR','/state'))/'health.json'; assert time.time()-json.loads(p.read_text())['last_success'] < max(1800,3*int(os.environ.get('POLL_SECONDS','300')))"
CMD ["python", "service.py"]
