from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime configuration comes from environment variables (see .env.example)."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="OPSPILOT_", extra="ignore")

    env: str = "local"
    log_level: str = "INFO"

    # API
    api_key: str = "change-me"

    # AWS / SQS (points at ElasticMQ locally, real SQS in AWS)
    aws_region: str = "ap-south-1"
    sqs_endpoint_url: str | None = None
    sqs_queue_name: str = "opspilot-incidents"
    sqs_dlq_name: str = "opspilot-incidents-dlq"
    sqs_wait_seconds: int = 10
    sqs_visibility_timeout: int = 120
    sqs_batch_size: int = 5

    # Storage
    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db: str = "opspilot"
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # Idempotency
    idempotency_ttl_seconds: int = 86400

    # LLM providers, tried in this order. Both expose OpenAI compatible endpoints.
    llm_providers: str = "groq,gemini"
    groq_api_key: str | None = None
    groq_model: str = "llama-3.3-70b-versatile"
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-2.0-flash"
    llm_timeout_seconds: float = 30.0
    llm_breaker_failure_threshold: int = 3
    llm_breaker_reset_seconds: int = 60

    # Kubernetes
    k8s_mode: str = "fixture"  # fixture | incluster | kubeconfig
    remediation_dry_run: bool = True

    # Outbox relay: re-publish incidents that were saved but never reached SQS
    outbox_relay_after_seconds: int = 30

    worker_metrics_port: int = 9100


@lru_cache
def get_settings() -> Settings:
    return Settings()
