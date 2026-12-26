import json
import asyncpg
import redis.asyncio as aioredis
from . import config

pool: asyncpg.Pool = None
redis: aioredis.Redis = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id text PRIMARY KEY, role text NOT NULL, email text UNIQUE, password_hash text,
  lat double precision, lng double precision,
  capacity int NOT NULL DEFAULT 2, load int NOT NULL DEFAULT 0,
  CHECK (load >= 0 AND load <= capacity));
CREATE TABLE IF NOT EXISTS orders (
  id text PRIMARY KEY, customer_id text NOT NULL REFERENCES users,
  restaurant_id text NOT NULL REFERENCES users, rider_id text REFERENCES users,
  status text NOT NULL DEFAULT 'PLACED', paid boolean NOT NULL DEFAULT false,
  total int NOT NULL, items jsonb NOT NULL, lat double precision NOT NULL, lng double precision NOT NULL,
  idem_key text NOT NULL, request_hash text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (customer_id, idem_key));
CREATE TABLE IF NOT EXISTS order_events (
  seq bigserial PRIMARY KEY, order_id text NOT NULL REFERENCES orders, kind text NOT NULL,
  at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE IF NOT EXISTS offers (
  id text PRIMARY KEY, order_id text NOT NULL REFERENCES orders, rider_id text NOT NULL REFERENCES users,
  status text NOT NULL DEFAULT 'pending', expires_at timestamptz NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer ON offers(order_id) WHERE status = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer ON offers(order_id) WHERE status = 'accepted';
CREATE INDEX IF NOT EXISTS offers_rider ON offers(rider_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS offers_order ON offers(order_id);
CREATE INDEX IF NOT EXISTS waiting_orders ON orders(created_at) WHERE status = 'READY' AND rider_id IS NULL;
CREATE TABLE IF NOT EXISTS webhook_events (id text PRIMARY KEY, at timestamptz NOT NULL DEFAULT now());
"""

async def _init_conn(conn):
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")

async def connect():
    global pool, redis
    pool = await asyncpg.create_pool(config.DATABASE_URL, min_size=2, max_size=10, init=_init_conn)
    redis = aioredis.from_url(config.REDIS_URL, decode_responses=True)
    async with pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(1)")  # safe with several instances
        await c.execute(SCHEMA)

async def close():
    await pool.close()
    await redis.aclose()
