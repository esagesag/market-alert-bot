FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MPLBACKEND=Agg

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY config.yaml /app/config.yaml
COPY run_bot_24x7.py run_stage1.py run_stage2.py run_stage3.py run_stage4.py /app/
COPY src /app/src

RUN mkdir -p /app/data/cache /app/logs /app/output/stage4

HEALTHCHECK --interval=5m --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import json,pathlib,sys; p=pathlib.Path('/app/data/cache/bot_health.json'); sys.exit(0 if p.exists() and json.loads(p.read_text()).get('status') in {'ok','waiting','running'} else 1)"

CMD ["python", "run_bot_24x7.py"]
