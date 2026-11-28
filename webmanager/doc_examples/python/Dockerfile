FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# A user of its own, owning /data (where the app keeps what it must not lose).
RUN useradd --create-home appuser && mkdir -p /data && chown appuser /data
USER appuser
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "app.py"]
