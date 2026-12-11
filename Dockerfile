FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PYTHONUNBUFFERED=1 \
    FLASK_DEBUG=0 \
    PORT=8080
EXPOSE 8080

# Exactly one worker process and a separate production Gunicorn web process.
CMD ["python", "deploy.py"]
