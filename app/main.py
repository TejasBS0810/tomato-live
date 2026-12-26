import asyncio, hashlib, json, time
from contextlib import asynccontextmanager
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

from . import config, db, dispatch, payments, support, tracking
from .core import (AppError, check_password, forbidden, hash_password, make_token, new_id, not_found,
                   rate_limit, require, stream_user)

@asynccontextmanager
async def lifespan(app):
    await db.connect()
    if config.ADMIN_EMAIL and config.ADMIN_PASSWORD:
        await db.pool.execute(
            "INSERT INTO users (id, role, email, password_hash) VALUES ($1,'admin',$2,$3) ON CONFLICT DO NOTHING",
            new_id("adm"), config.ADMIN_EMAIL, hash_password(config.ADMIN_PASSWORD))
    tasks = dispatch.start()
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await db.close()

app = FastAPI(title="Tomato Live", lifespan=lifespan)

# ---------- one error format ----------
def error(status, code, message, details=None):
    return JSONResponse({"error": {"code": code, "message": message, "details": details}}, status)

@app.exception_handler(AppError)
async def on_app_error(_, e):
    return error(e.status, e.code, e.message, e.details)

@app.exception_handler(RequestValidationError)
async def on_invalid(_, e):
    return error(422, "VALIDATION_ERROR", "Invalid request",
                 [{"field": ".".join(map(str, x["loc"])), "message": x["msg"]} for x in e.errors()])

@app.exception_handler(HTTPException)
async def on_http(_, e):
    return error(e.status_code, "HTTP_ERROR", str(e.detail))

@app.exception_handler(Exception)
async def on_crash(_, e):
    return error(500, "INTERNAL_ERROR", "Something went wrong")

# ---------- request models ----------
class Point(BaseModel):
    lat: float = Field(ge=-85, le=85)
    lng: float = Field(ge=-180, le=180)

class Register(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", max_length=200)
    password: str = Field(min_length=8, max_length=100)
    role: Literal["customer", "restaurant", "rider"]
    location: Optional[Point] = None

class Login(BaseModel):
    email: str
    password: str

class Item(BaseModel):
    name: str = Field(default="item", max_length=100)
    price: int = Field(default=100, ge=0, le=1_000_000)
    qty: int = Field(default=1, ge=1, le=100)

class NewOrder(BaseModel):
    restaurant_id: str
    items: list[Item] = Field(min_length=1, max_length=50)
    delivery_location: Optional[Point] = None

Status = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]

class StatusChange(BaseModel):
    status: Status

class Ask(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    order_id: Optional[str] = None

class Actors(BaseModel):
    riders: int = Field(0, ge=0, le=1000)
    restaurants: int = Field(0, ge=0, le=1000)
    customers: int = Field(0, ge=0, le=1000)
    near: Point
    rider_capacity: int = Field(2, ge=1, le=10)

# ---------- auth ----------
@app.post("/api/auth/register", status_code=201)
async def register(body: Register):
    uid, loc = new_id(body.role[:3]), body.location
    ok = await db.pool.fetchval(
        """INSERT INTO users (id, role, email, password_hash, lat, lng) VALUES ($1,$2,$3,$4,$5,$6)
           ON CONFLICT DO NOTHING RETURNING id""",
        uid, body.role, body.email.lower(), hash_password(body.password),
        loc and loc.lat, loc and loc.lng)
    if not ok:
        raise AppError(409, "EMAIL_TAKEN", "Email is already registered")
    return {"id": uid, "role": body.role, "token": make_token(uid, body.role)}

@app.post("/api/auth/login")
async def login(body: Login, request: Request):
    await rate_limit(f"login:{request.client.host}", 60)
    u = await db.pool.fetchrow("SELECT * FROM users WHERE email = $1", body.email.lower())
    if not u or not check_password(body.password, u["password_hash"]):
        raise AppError(401, "BAD_CREDENTIALS", "Wrong email or password")
    return {"id": u["id"], "role": u["role"], "token": make_token(u["id"], u["role"])}

# ---------- eval hooks ----------
if config.EVAL_HOOKS:
    @app.post("/api/eval/actors")
    async def actors(body: Actors):
        out, rows = {}, []
        for role, count in (("rider", body.riders), ("restaurant", body.restaurants),
                            ("customer", body.customers)):
            out[role + "s"] = []
            for _ in range(count):
                uid = new_id(role[:3])
                rows.append((uid, role, body.near.lat, body.near.lng, body.rider_capacity))
                actor = {"id": uid, "token": make_token(uid, role)}
                if role == "rider":
                    actor["capacity"] = body.rider_capacity
                out[role + "s"].append(actor)
        await db.pool.executemany(
            "INSERT INTO users (id, role, lat, lng, capacity) VALUES ($1,$2,$3,$4,$5)", rows)
        return out

# ---------- orders ----------
def check_access(order, user):
    owner = {"customer": "customer_id", "restaurant": "restaurant_id", "rider": "rider_id"}.get(user["role"])
    if user["role"] != "admin" and order[owner] != user["id"]:
        raise forbidden()

@app.post("/api/orders", status_code=201)
async def create_order(body: NewOrder, idempotency_key: str = Header(min_length=1, max_length=200),
                       user=Depends(require("customer"))):
    await rate_limit(f"order:{user['id']}", 600)
    request_hash = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True).encode()).hexdigest()
    restaurant = await db.pool.fetchrow(
        "SELECT * FROM users WHERE id = $1 AND role = 'restaurant'", body.restaurant_id)
    if not restaurant or restaurant["lat"] is None:
        raise not_found("Restaurant")
    loc = body.delivery_location
    if not loc:
        c = await db.pool.fetchrow("SELECT lat, lng FROM users WHERE id = $1", user["id"])
        if not c or c["lat"] is None:
            raise AppError(422, "VALIDATION_ERROR", "delivery_location is required")
        loc = Point(lat=c["lat"], lng=c["lng"])
    async with db.pool.acquire() as conn, conn.transaction():
        # A concurrent duplicate blocks here until the first commits, then inserts nothing.
        order_id = await conn.fetchval(
            """INSERT INTO orders (id, customer_id, restaurant_id, total, items, lat, lng, idem_key, request_hash)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT (customer_id, idem_key) DO NOTHING RETURNING id""",
            new_id("ord"), user["id"], body.restaurant_id, sum(i.price * i.qty for i in body.items),
            [i.model_dump() for i in body.items], loc.lat, loc.lng, idempotency_key, request_hash)
        if order_id:
            await conn.execute("INSERT INTO order_events (order_id, kind) VALUES ($1,'PLACED')", order_id)
        else:
            old = await conn.fetchrow("SELECT id, request_hash FROM orders WHERE customer_id=$1 AND idem_key=$2",
                                      user["id"], idempotency_key)
            if old["request_hash"] != request_hash:
                raise AppError(422, "IDEMPOTENCY_KEY_REUSED", "Key was used with a different request")
            order_id = old["id"]
    return await tracking.view(await tracking.fetch_order(order_id))

# target status -> (allowed current statuses, roles allowed)
TRANSITIONS = {"ACCEPTED": ({"PLACED"}, {"restaurant"}), "READY": ({"ACCEPTED"}, {"restaurant"}),
               "PICKED_UP": ({"READY"}, {"rider"}), "DELIVERED": ({"PICKED_UP"}, {"rider"})}
CANCEL_FROM = {"customer": {"PLACED", "ACCEPTED"}, "restaurant": {"PLACED", "ACCEPTED", "READY"},
               "admin": {"PLACED", "ACCEPTED", "READY", "PICKED_UP"}}

@app.post("/api/orders/{order_id}/status")
async def change_status(order_id: str, body: StatusChange, user=Depends(require())):
    new = body.status
    async with db.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT 1 FROM orders WHERE id = $1 FOR UPDATE", order_id)
        order = await tracking.fetch_order(order_id, conn)
        check_access(order, user)
        if new == "CANCELLED":
            legal = order["status"] in CANCEL_FROM.get(user["role"], set())
        else:
            sources, roles = TRANSITIONS.get(new, (set(), set()))
            if user["role"] != "admin" and user["role"] not in roles:
                raise forbidden()
            legal = order["status"] in sources
        if not legal:
            raise AppError(409, "ILLEGAL_TRANSITION", f"Cannot go from {order['status']} to {new}")
        if new == "ACCEPTED" and not order["paid"]:
            raise AppError(409, "PAYMENT_REQUIRED", "Order has not been paid")
        if new == "PICKED_UP" and not order["rider_id"]:
            raise AppError(409, "NO_RIDER", "No rider is assigned")
        await conn.execute("UPDATE orders SET status = $2 WHERE id = $1", order_id, new)
        await conn.execute("INSERT INTO order_events (order_id, kind) VALUES ($1,$2)", order_id, new)
        finished_rider = None
        if new in ("DELIVERED", "CANCELLED"):
            pending = await conn.fetchval(
                "UPDATE offers SET status='cancelled' WHERE order_id=$1 AND status='pending' RETURNING rider_id",
                order_id)
            if pending:
                await dispatch.release(conn, pending)
            if order["rider_id"]:
                finished_rider = order["rider_id"]
                await dispatch.release(conn, finished_rider)
    if finished_rider:
        await db.redis.srem(f"rider:{finished_rider}:orders", order_id)
    if new == "READY":
        await dispatch.enqueue(order_id)
    await tracking.publish(order_id)
    return await tracking.view(await tracking.fetch_order(order_id))

@app.get("/api/orders/{order_id}")
async def get_order(order_id: str, user=Depends(require())):
    order = await tracking.fetch_order(order_id)
    check_access(order, user)
    return await tracking.view(order)

@app.get("/api/orders/{order_id}/track")
async def track(order_id: str, request: Request, user=Depends(stream_user)):
    """SSE stream. `order` events carry status, rider_location and eta_seconds."""
    check_access(await tracking.fetch_order(order_id), user)

    async def stream():
        sub = db.redis.pubsub()
        await sub.subscribe(f"order:{order_id}")   # subscribe before the snapshot so nothing is missed
        try:
            while not await request.is_disconnected():
                data = await tracking.view(await tracking.fetch_order(order_id))
                yield f"event: order\ndata: {json.dumps(data)}\n\n"
                if data["status"] in ("DELIVERED", "CANCELLED"):
                    break
                deadline = time.monotonic() + 10   # resend at least every 10s as a heartbeat
                while time.monotonic() < deadline:
                    if await sub.get_message(ignore_subscribe_messages=True, timeout=1):
                        break
        finally:
            await sub.aclose()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

# ---------- riders ----------
def own_rider(rider_id, user):
    if user["id"] != rider_id:
        raise forbidden()

@app.post("/api/riders/{rider_id}/location")
async def location(rider_id: str, body: Point, user=Depends(require("rider"))):
    own_rider(rider_id, user)
    await tracking.ping(rider_id, body.lat, body.lng)
    return {"ok": True}

@app.get("/api/riders/{rider_id}/offers")
async def offers(rider_id: str, user=Depends(require("rider"))):
    own_rider(rider_id, user)
    rows = await db.pool.fetch(
        """SELECT id AS offer_id, order_id, expires_at FROM offers
           WHERE rider_id=$1 AND status='pending' AND expires_at > clock_timestamp()""", rider_id)
    return {"offers": [{**dict(r), "expires_at": r["expires_at"].isoformat()} for r in rows]}

@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
async def accept(rider_id: str, offer_id: str, user=Depends(require("rider"))):
    own_rider(rider_id, user)
    async with db.pool.acquire() as conn, conn.transaction():
        order_id = await conn.fetchval("SELECT order_id FROM offers WHERE id=$1 AND rider_id=$2",
                                       offer_id, rider_id)
        if not order_id:
            raise not_found("Offer")
        await conn.execute("SELECT 1 FROM orders WHERE id=$1 FOR UPDATE", order_id)
        offer = await conn.fetchrow(
            "SELECT status, expires_at > clock_timestamp() AS live FROM offers WHERE id=$1 FOR UPDATE", offer_id)
        if offer["status"] != "accepted":   # repeating a successful accept is harmless
            if offer["status"] != "pending" or not offer["live"]:
                raise AppError(409, "OFFER_EXPIRED", "This offer is no longer available")
            await conn.execute("UPDATE offers SET status='accepted' WHERE id=$1", offer_id)
            await conn.execute("UPDATE orders SET rider_id=$2 WHERE id=$1", order_id, rider_id)
            await conn.execute("INSERT INTO order_events (order_id, kind) VALUES ($1,'ASSIGNED')", order_id)
    status = await db.pool.fetchval("SELECT status FROM orders WHERE id=$1", order_id)
    if status not in ("DELIVERED", "CANCELLED"):
        await db.redis.sadd(f"rider:{rider_id}:orders", order_id)
    await tracking.publish(order_id)
    return {"offer_id": offer_id, "order_id": order_id, "status": "accepted"}

# ---------- payments ----------
@app.post("/api/payments/webhook")
async def webhook(request: Request, x_signature: str = Header("")):
    return await payments.process(await request.body(), x_signature)

@app.post("/api/payments/mock/{order_id}")
async def mock_pay(order_id: str, user=Depends(require("customer"))):
    """Mock provider: builds and signs a webhook for your own order."""
    order = await tracking.fetch_order(order_id)
    check_access(order, user)
    raw = json.dumps({"id": new_id("evt"), "type": "payment.succeeded",
                      "data": {"order_id": order_id, "amount": order["total"]}}).encode()
    return await payments.process(raw, payments.sign(raw, int(time.time())))

# ---------- support and ops ----------
@app.post("/api/support/ask")
async def ask(body: Ask, user=Depends(require("customer"))):
    await rate_limit(f"ask:{user['id']}", 20)
    order_id = body.order_id
    if order_id:
        check_access(await tracking.fetch_order(order_id), user)
    else:
        order_id = await db.pool.fetchval(
            "SELECT id FROM orders WHERE customer_id=$1 ORDER BY created_at DESC LIMIT 1", user["id"])
    return await support.answer(body.question, order_id)

@app.get("/api/ops/delays")
async def delays(user=Depends(require("admin"))):
    rows = await db.pool.fetch(
        "SELECT id FROM orders WHERE status NOT IN ('DELIVERED','CANCELLED') ORDER BY created_at LIMIT 200")
    found = []
    for r in rows:
        order = await tracking.fetch_order(r["id"])
        reason = await support.classify(order)
        if reason != "ON_TIME":
            found.append({"order_id": r["id"], "status": order["status"], "reason": reason})
    return {"delayed": found}

@app.get("/health")
async def health():
    await db.pool.fetchval("SELECT 1")
    await db.redis.ping()
    return {"ok": True}

from fastapi.responses import RedirectResponse

@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/docs")
