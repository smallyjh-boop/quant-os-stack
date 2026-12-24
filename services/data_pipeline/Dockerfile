FROM python:3.11-slim
WORKDIR /app
COPY services/data_pipeline/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY shared /app/shared
COPY services/data_pipeline /app/services/data_pipeline
ENV PYTHONPATH=/app
CMD ["python", "-m", "services.data_pipeline.pipeline", "--markets", "crypto,us,set"]
