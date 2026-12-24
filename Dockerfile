FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ANONYMIZED_TELEMETRY=False

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py texts.py ./
COPY texts ./texts
COPY LICENSE NOTICE ./

# The version of a published image (its tag), said by /health; empty when built from source.
ARG AIRANIS_VERSION=""
ENV AIRANIS_VERSION=$AIRANIS_VERSION
CMD ["python", "app.py"]
