FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir ".[ui]"

COPY db ./db
COPY scripts ./scripts
COPY evals ./evals
COPY data ./data

# The service to run is chosen by the compose file's command.
CMD ["uvicorn", "returnguard.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
