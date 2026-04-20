# Container image for running a Slipstream helper on Fly.io (or any Docker host).
# The coordinator uses the same image with a different CMD — see fly.toml.

FROM python:3.11-slim

WORKDIR /app

# Install the package. Copy only what pip needs first to keep the layer cache warm.
COPY pyproject.toml README.md ./
COPY slipstream ./slipstream
RUN pip install --no-cache-dir -e .

# Fly injects PORT; helper honors it. Default matches local dev.
ENV PORT=8001

EXPOSE 8001

CMD ["slipstream-helper"]
