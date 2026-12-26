FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /sandbox

RUN pip install --no-cache-dir pytest ruff google-cloud-storage

COPY runner.py /sandbox/runner.py

RUN useradd -m -u 1000 sandbox && chown -R sandbox:sandbox /sandbox
USER sandbox

ENTRYPOINT ["python3", "/sandbox/runner.py"]
