# House 3 in a container: only what is needed to run L2.
# Alpine base because it is already in the lab (zero pull). Non-root always.
FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN adduser -D -u 10001 agente && pip install --no-cache-dir httpx

WORKDIR /app
COPY agent/ ./agent/
COPY mcp/ ./mcp/
COPY l2agent/ ./l2agent/

USER agente
ENTRYPOINT ["python", "-m", "l2agent.main"]
CMD ["--help"]
