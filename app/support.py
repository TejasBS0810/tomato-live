"""Grounded support answers and delay classification."""
import json, logging, time
from anthropic import AsyncAnthropic
from . import config, db, tracking

log = logging.getLogger("support")

async def classify(order):
    """Delay reason from recorded timestamps only. Thresholds are in seconds."""
    events = {e["kind"]: e["at"].timestamp() for e in await db.pool.fetch(
        "SELECT kind, at FROM order_events WHERE order_id = $1 ORDER BY seq", order["id"])}
    age = lambda kind: time.time() - events.get(kind, time.time())
    status = order["status"]
    if status in ("DELIVERED", "CANCELLED"):
        return "NOT_ACTIVE"
    if status == "PLACED":
        if not order["paid"]:
            return "AWAITING_PAYMENT" if age("PLACED") > 120 else "ON_TIME"
        return "RESTAURANT_NOT_ACCEPTED" if age("PAID") > 180 else "ON_TIME"
    if status == "ACCEPTED":
        return "KITCHEN_SLOW" if age("ACCEPTED") > config.PREP_MINUTES * 60 else "ON_TIME"
    if status == "READY":
        if not order["rider_id"]:
            return "NO_RIDER_AVAILABLE" if age("READY") > 60 else "ON_TIME"
        return "PICKUP_DELAY" if age("ASSIGNED") > 600 else "ON_TIME"
    if not await tracking.rider_location(order["rider_id"]):
        return "RIDER_SIGNAL_LOST"
    return "TRANSIT_DELAY" if age("PICKED_UP") > 1800 else "ON_TIME"

async def facts(order_id):
    order = await tracking.fetch_order(order_id)
    v = await tracking.view(order)
    return {"order_id": v["id"], "status": v["status"], "paid": v["paid"], "rider_assigned": bool(v["rider_id"]),
            "eta_seconds": v["eta_seconds"], "delay_reason": await classify(order)}

def template(f):
    if not f:
        return "I could not find an order on your account."
    text = f"Order {f['order_id']} is currently {f['status']}."
    if f["eta_seconds"]:
        text += f" Estimated arrival in about {round(f['eta_seconds'] / 60)} minutes."
    if f["delay_reason"] not in ("ON_TIME", "NOT_ACTIVE"):
        text += f" Likely cause of delay: {f['delay_reason'].replace('_', ' ').lower()}."
    return text

TOOLS = [{"name": "get_order", "description": "Current facts for the customer's order.",
          "input_schema": {"type": "object", "properties": {}}}]
SYSTEM = ("You are Tomato's support agent. Call get_order before answering. State only facts from its result; "
          "never guess a status, time or reason. If it does not answer the question, say so. Two sentences.")

async def answer(question, order_id):
    """order_id has already been checked for ownership; the model cannot choose another order."""
    data = await facts(order_id) if order_id else None
    fallback = {"answer": template(data), "data": data, "source": "template"}
    if not (data and config.ANTHROPIC_API_KEY):
        return fallback
    try:
        client = AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY, timeout=15, max_retries=1)
        messages = [{"role": "user", "content": question}]
        called = False
        for _ in range(3):
            res = await client.messages.create(model=config.SUPPORT_MODEL, max_tokens=1000, system=SYSTEM,
                                               tools=TOOLS, messages=messages)
            if res.stop_reason != "tool_use":
                text = "".join(b.text for b in res.content if b.type == "text").strip()
                # An answer given without reading the order is discarded.
                return {"answer": text, "data": data, "source": "llm"} if called and text else fallback
            called = True
            messages.append({"role": "assistant", "content": res.content})
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(data)}
                for b in res.content if b.type == "tool_use"]})
    except Exception:
        log.exception("LLM call failed")
    return fallback
