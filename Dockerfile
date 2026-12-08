FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLET_WEB=1 \
    FLET_SERVER_IP=0.0.0.0

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py pyproject.toml ./
COPY assets ./assets

EXPOSE 8550

CMD ["python", "main.py", "--web"]
