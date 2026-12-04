FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY src ./src
COPY runbooks ./runbooks
COPY fixtures ./fixtures

RUN useradd --uid 10001 --no-create-home app
USER 10001

EXPOSE 8000 9100
# Same image runs the API, the SQS worker and the Celery worker; the command decides.
CMD ["uvicorn", "opspilot.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
