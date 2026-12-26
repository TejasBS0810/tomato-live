import hashlib, hmac, json, time
from . import config, db, tracking
from .core import AppError, not_found

def sign(raw: bytes, t: int):
    mac = hmac.new(config.WEBHOOK_SECRET.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"

def verify(raw: bytes, header: str):
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        t = int(parts["t"])
        ok = hmac.compare_digest(sign(raw, t).split("v1=")[1].encode(), parts["v1"].encode())
    except (ValueError, KeyError, AttributeError):
        ok = False
    if not ok or abs(time.time() - t) > 300:
        raise AppError(401, "INVALID_SIGNATURE", "Webhook signature is missing, wrong or too old")

async def process(raw: bytes, header: str):
    verify(raw, header)
    try:
        event = json.loads(raw)
        event_id, kind = str(event["id"]), event["type"]
        order_id, amount = str(event["data"]["order_id"]), event["data"]["amount"]
    except (ValueError, KeyError, TypeError):
        raise AppError(400, "BAD_EVENT", "Malformed event body")
    if kind != "payment.succeeded":
        return {"received": True, "ignored": True}
    # Event id and order update commit together, so a failure never "uses up" an event.
    async with db.pool.acquire() as conn, conn.transaction():
        if not await conn.fetchval(
                "INSERT INTO webhook_events (id) VALUES ($1) ON CONFLICT DO NOTHING RETURNING id", event_id):
            return {"received": True, "duplicate": True}
        order = await conn.fetchrow("SELECT total, paid, status FROM orders WHERE id = $1 FOR UPDATE", order_id)
        if not order:
            raise not_found("Order")
        if amount != order["total"]:
            raise AppError(400, "AMOUNT_MISMATCH", "Amount does not match the order total")
        if not order["paid"] and order["status"] != "CANCELLED":
            await conn.execute("UPDATE orders SET paid = true WHERE id = $1", order_id)
            await conn.execute("INSERT INTO order_events (order_id, kind) VALUES ($1, 'PAID')", order_id)
    await tracking.publish(order_id)
    return {"received": True}
