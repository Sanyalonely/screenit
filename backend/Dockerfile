FROM python:3.11-slim

WORKDIR /app
ENV UPLOAD_DIR=/app/uploads

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py config.py database.py models.py ./
COPY services/ ./services/

EXPOSE 8002
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8002"]
