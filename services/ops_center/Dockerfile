FROM python:3.11-slim
WORKDIR /app
COPY services/ops_center/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY shared /app/shared
COPY services/ops_center /app/services/ops_center
ENV PYTHONPATH=/app
EXPOSE 8088
CMD ["uvicorn", "services.ops_center.app:app", "--host", "0.0.0.0", "--port", "8088"]
