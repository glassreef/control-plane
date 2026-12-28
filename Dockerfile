FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt \
    && uv pip install --system --no-cache --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY skills ./skills
COPY blueprints ./blueprints
COPY adapters ./adapters
COPY dmz ./dmz
COPY routers ./routers
COPY audit.py auth.py blueprints.py commons_bridge.py matrix_bridge.py db.py dispatch_queue.py federation.py gates.py llm_adapter.py mcp_servers.py otel.py s3_compat.py vault.py oauth_providers.py mcp_oauth_client.py sandbox_jobs.py factory_pipeline.py state_store.py curator_graph.py langgraph_checkpointer.py langgraph_engine.py main.py ./

RUN useradd -m -u 1000 reef && mkdir -p /var/lib/reef/evidence && chown -R reef:reef /app /var/lib/reef
USER reef

ARG GIT_COMMIT=""
ENV GLASSREEF_GIT_COMMIT=${GIT_COMMIT}
ENV PORT=8080
EXPOSE 8080

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
