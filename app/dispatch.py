"""Dispatch worker. Postgres decides who gets an order; Redis only queues and finds nearby riders.

Lock order in every transaction: order -> offer -> rider (prevents deadlocks)."""
import asyncio, logging, time
from . import config, db, tracking
from .core import new_id

log = logging.getLogger("dispatch")
QUEUE = "dispatch:queue"   # sorted set, so an order is queued at most once

async def enqueue(order_id):
    await db.redis.zadd(QUEUE, {order_id: time.time()}, nx=True)

async def release(conn, rider_id):
    await conn.execute("UPDATE users SET load = load - 1 WHERE id = $1", rider_id)

async def nearby(lat, lng):
    """Online riders inside the radius, nearest first."""
    ids = await db.redis.geosearch("riders:geo", longitude=lng, latitude=lat,
                                   radius=config.RADIUS_KM, unit="km", sort="ASC")
    if not ids:
        return []
    seen = await db.redis.zmscore("riders:seen", ids)
    cutoff = time.time() - config.OFFLINE_AFTER
    return [i for i, t in zip(ids, seen) if t and t >= cutoff]

async def dispatch(order_id):
    async with db.pool.acquire() as conn, conn.transaction():
        order = await conn.fetchrow(
            """SELECT * FROM orders WHERE id = $1 AND status = 'READY' AND rider_id IS NULL
               FOR UPDATE SKIP LOCKED""", order_id)
        if not order or await conn.fetchval(
                "SELECT 1 FROM offers WHERE order_id = $1 AND status = 'pending'", order_id):
            return None
        r = await conn.fetchrow("SELECT lat, lng FROM users WHERE id = $1", order["restaurant_id"])
        candidates = await nearby(r["lat"], r["lng"])
        free = {x["id"] for x in await conn.fetch(
            """SELECT id FROM users WHERE id = ANY($1) AND role = 'rider' AND load < capacity
               AND id NOT IN (SELECT rider_id FROM offers WHERE order_id = $2
                              AND expires_at > clock_timestamp() - make_interval(secs => $3))""",
            candidates, order_id, config.REOFFER_COOLDOWN)}
        for rider_id in (c for c in candidates if c in free):
            # Atomic reservation: the WHERE is re-checked after any concurrent update commits.
            if not await conn.fetchval(
                    "UPDATE users SET load = load + 1 WHERE id = $1 AND load < capacity RETURNING id", rider_id):
                continue
            await conn.execute(
                """INSERT INTO offers (id, order_id, rider_id, expires_at)
                   VALUES ($1, $2, $3, clock_timestamp() + make_interval(secs => $4))""",
                new_id("off"), order_id, rider_id, config.OFFER_TTL)
            return rider_id
    return None

async def expire_offers():
    due = await db.pool.fetch(
        "SELECT id, order_id FROM offers WHERE status = 'pending' AND expires_at <= clock_timestamp()")
    for offer in due:
        async with db.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM orders WHERE id = $1 FOR UPDATE", offer["order_id"])
            rider = await conn.fetchval(
                "UPDATE offers SET status = 'expired' WHERE id = $1 AND status = 'pending' RETURNING rider_id",
                offer["id"])
            if rider:
                await release(conn, rider)
        await enqueue(offer["order_id"])

async def consumer():
    while True:
        try:
            job = await db.redis.bzpopmin(QUEUE, timeout=1)
            if job:
                await dispatch(job[1])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dispatch failed; the sweeper will retry")
            await asyncio.sleep(1)

async def sweeper():
    """Every second: expire offers, and requeue waiting orders (also recovers lost jobs)."""
    while True:
        try:
            await expire_offers()
            for row in await db.pool.fetch(
                    """SELECT id FROM orders o WHERE status = 'READY' AND rider_id IS NULL AND NOT EXISTS
                       (SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.status = 'pending')
                       ORDER BY created_at LIMIT 500"""):
                await enqueue(row["id"])
            stale = await db.redis.zrangebyscore("riders:seen", 0, time.time() - config.OFFLINE_AFTER)
            if stale:
                await db.redis.zrem("riders:geo", *stale)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("sweeper failed")
        await asyncio.sleep(1)

def start():
    return [asyncio.create_task(consumer()) for _ in range(4)] + [asyncio.create_task(sweeper())]
