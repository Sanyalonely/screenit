FROM python:3.11-slim

WORKDIR /app
ENV UPLOAD_DIR=/app/uploads

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py config.py database.py models.py ./
COPY services/ ./services/

EXPOSE 8000
# Порт из $PORT с запасным 8000: Render ждёт сервис на $PORT (по умолчанию 10000),
# локальный запуск остаётся на 8000. Exec-форма CMD плюс `exec` внутри sh -c, чтобы
# uvicorn остался PID 1 и получал SIGTERM напрямую (иначе graceful shutdown не работает).
# --proxy-headers включает разбор X-Forwarded-*, но только от доверенных адресов, а это
# по умолчанию 127.0.0.1/::1. Балансировщик Render приходит не с loopback, поэтому схема
# запроса внутри контейнера может оставаться http. На cookie это не влияет: при
# SESSION_COOKIE_SAMESITE=none флаг Secure ставится принудительно в коде
# (_session_cookie_flags, backend/main.py), установка и удаление используют одну и ту же
# функцию. --forwarded-allow-ips со '*' намеренно не задан: он позволил бы клиенту
# подделать X-Forwarded-Proto.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --proxy-headers"]
