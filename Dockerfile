FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py parser.py storage.py bot.py ./

RUN python -c "import datetime, hashlib, pathlib; h = hashlib.sha256(); [h.update(pathlib.Path(f).read_bytes()) for f in ('config.py', 'parser.py', 'storage.py', 'bot.py')]; ts = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC'); pathlib.Path('.build_id').write_text(f'{ts} ({h.hexdigest()[:8]})')"

RUN mkdir -p /app/data

CMD ["python", "bot.py"]
