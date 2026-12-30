FROM python:3.12-slim

# ffmpeg: recording and clips. libgl1/libglib2.0-0: OpenCV.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libgl1 libglib2.0-0 tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
ENV YOLO_AUTOINSTALL=False

# CPU build of PyTorch, installed first so ultralytics does not pull the much larger GPU one
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# The code, database and model weights are mounted at /app/backend (docker-compose.yml)
CMD ["uvicorn", "app.main:app", "--app-dir", "backend", "--host", "0.0.0.0", "--port", "8000"]
