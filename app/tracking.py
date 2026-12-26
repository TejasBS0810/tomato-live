"""Rider locations (Redis only), order views and ETA."""
import json, math, time
from . import config, db
from .core import not_found

def km(a, b):
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))

async def rider_location(rider_id):
    seen = await db.redis.zscore("riders:seen", rider_id)
    if not seen or seen < time.time() - config.OFFLINE_AFTER:
        return None
    pos = (await db.redis.geopos("riders:geo", rider_id))[0]
    return {"lat": pos[1], "lng": pos[0]} if pos else None

async def fetch_order(order_id, conn=None):
    row = await (conn or db.pool).fetchrow(
        """SELECT o.*, r.lat AS r_lat, r.lng AS r_lng FROM orders o
           JOIN users r ON r.id = o.restaurant_id WHERE o.id = $1""", order_id)
    if not row:
        raise not_found("Order")
    return dict(row)

async def view(order):
    """Public JSON for an order, with live rider location and ETA."""
    loc = await rider_location(order["rider_id"]) if order["rider_id"] else None
    status, eta = order["status"], None
    if status not in ("DELIVERED", "CANCELLED"):
        restaurant, customer = (order["r_lat"], order["r_lng"]), (order["lat"], order["lng"])
        minutes = lambda a, b: km(a, b) / config.SPEED_KMPH * 60
        rider = (loc["lat"], loc["lng"]) if loc else None
        if status == "PICKED_UP":
            travel = minutes(rider or restaurant, customer)
        else:
            to_restaurant = minutes(rider, restaurant) if rider else 5
            prep = 0
            if status != "READY":
                elapsed = (time.time() - order["created_at"].timestamp()) / 60
                prep = max(config.PREP_MINUTES - elapsed, 2)
            travel = max(prep, to_restaurant) + minutes(restaurant, customer)
        eta = max(60, round(travel * 60))
    keys = ("id", "status", "total", "paid", "items", "customer_id", "restaurant_id", "rider_id")
    return {**{k: order[k] for k in keys}, "created_at": order["created_at"].isoformat(),
            "rider_location": loc, "eta_seconds": eta}

async def publish(order_id):
    await db.redis.publish(f"order:{order_id}", json.dumps({"order_id": order_id}))

async def ping(rider_id, lat, lng):
    async with db.redis.pipeline() as p:
        p.geoadd("riders:geo", (lng, lat, rider_id))
        p.zadd("riders:seen", {rider_id: time.time()})
        p.smembers(f"rider:{rider_id}:orders")
        order_ids = (await p.execute())[-1]
    for order_id in order_ids:
        await publish(order_id)
