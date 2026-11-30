FROM python:3.12-slim
RUN pip install --no-cache-dir netmiko
WORKDIR /app
COPY controller.py topology.json ui.html ./
ENV STATE_FILE=/data/state.json
EXPOSE 8080
CMD ["python", "-u", "controller.py"]
