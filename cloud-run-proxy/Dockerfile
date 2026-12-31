FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

RUN useradd -m -u 10001 appuser
WORKDIR /app
COPY app.py /app/app.py
RUN chown -R appuser:appuser /app

USER appuser
EXPOSE 8080
CMD ["python3", "/app/app.py"]
