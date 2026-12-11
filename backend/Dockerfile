FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Asia/Almaty
# Клиент PostgreSQL и openssl нужны скриптам резервного копирования
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-client openssl \
 && apt-get clean
WORKDIR /app
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY . .
RUN useradd -m sham && mkdir -p /data/files /data/care && chown -R sham /data /app
USER sham
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
