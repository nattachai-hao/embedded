FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir "aiohttp>=3.10,<4"

COPY main.py auth.py notify.py viewer.html login.html settings.html ./

RUN addgroup -S -g 1000 gw && adduser -S -u 1000 -G gw gw
USER gw

EXPOSE 8091

CMD ["python3", "main.py"]
