"""Builds shared clients once per process. Tests replace these with fakes."""

from functools import lru_cache

from pymongo import MongoClient
from redis import Redis

from opspilot.config import get_settings
from opspilot.queue import IncidentQueue
from opspilot.store import IncidentStore


@lru_cache
def get_store() -> IncidentStore:
    s = get_settings()
    store = IncidentStore(MongoClient(s.mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True), s.mongo_db)
    store.ensure_indexes()
    return store


@lru_cache
def get_queue() -> IncidentQueue:
    return IncidentQueue(get_settings())


@lru_cache
def get_redis() -> Redis:
    return Redis.from_url(get_settings().redis_url)
