FROM python:3.11-slim
WORKDIR /app
COPY services/exec_settrade/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY shared /app/shared
COPY services/exec_settrade /app/services/exec_settrade
ENV PYTHONPATH=/app
CMD ["python", "-m", "services.exec_settrade.settrade_executor", "--loop", "120"]
