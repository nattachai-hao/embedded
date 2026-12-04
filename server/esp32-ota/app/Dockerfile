FROM python:3.12-alpine

RUN adduser -D -u 1000 app

WORKDIR /app
COPY update_server.py ./

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 1000
EXPOSE 8088

CMD ["python3", "update_server.py"]
