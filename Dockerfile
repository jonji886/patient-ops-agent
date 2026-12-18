FROM python:3.11-slim

# The index stays a build-time choice instead of a hard-coded mirror: the
# default is official PyPI, so CI is never silently served by a mirror and a
# mainland-China host can opt in with --build-arg. files.pythonhosted.org is the
# part that times out behind some networks, and a mirror serves both metadata
# and files from one host.
ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml setup.py README.md ./
COPY src ./src
RUN pip install --no-cache-dir --retries 5 --timeout 60 \
    --index-url "$PIP_INDEX_URL" '.[postgres]'
COPY contracts ./contracts
COPY data ./data
EXPOSE 8000
CMD ["patient-ops-agent"]
