FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir fastapi==0.115.6 uvicorn==0.32.1 requests==2.32.3 python-multipart==0.0.20

COPY app.py /app/app.py

CMD ["python", "-u", "/app/app.py"]
