
FROM python:3.11-slim

WORKDIR /app

ENV UPLOAD_DIR=/app/uploads

COPY backend/requirements.txt ./

RUN pip install --no-cache-dir -r requirements.txt

COPY backend/main.py backend/config.py backend/database.py backend/models.py ./

COPY backend/services/ ./services/

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
