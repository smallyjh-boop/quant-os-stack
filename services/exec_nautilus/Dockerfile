FROM python:3.11-slim
WORKDIR /app
COPY services/exec_nautilus/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY shared /app/shared
COPY services/exec_nautilus /app/services/exec_nautilus
ENV PYTHONPATH=/app
CMD ["python", "-m", "services.exec_nautilus.rebalancer", "--markets", "crypto,us", "--loop", "60"]
