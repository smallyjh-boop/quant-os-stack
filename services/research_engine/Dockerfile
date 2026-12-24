FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ git libgomp1 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY services/research_engine/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY shared /app/shared
COPY services/research_engine /app/services/research_engine
ENV PYTHONPATH=/app
CMD ["python", "-m", "services.research_engine.qlib_pipeline", "--markets", "crypto,us,set"]
