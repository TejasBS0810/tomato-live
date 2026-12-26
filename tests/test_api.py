"""Runs against a live server with EVAL_HOOKS=true:  BASE_URL=http://localhost:8000 pytest -q"""
import json, os, random, time, uuid
from concurrent.futures import ThreadPoolExecutor
import httpx
from app.payments import sign

c = httpx.Client(base_url=os.getenv("BASE_URL", "http://localhost:8000"), timeout=30)

def auth(a):
    return {"Authorization": f"Bearer {a['token']}"}

def world(riders, capacity=2):
    near = {"lat": random.uniform(-60, 60), "lng": random.uniform(-150, 150)}  # isolates each test
    w = c.post("/api/eval/actors", json={"riders": riders, "restaurants": 1, "customers": 1,
                                         "near": near, "rider_capacity": capacity}).json()
    return w, near

def order(w, key=None):
    return c.post("/api/orders", headers={**auth(w["customers"][0]), "Idempotency-Key": key or str(uuid.uuid4())},
                  json={"restaurant_id": w["restaurants"][0]["id"], "items": [{"price": 250, "qty": 2}]})

def status(actor, oid, s):
    return c.post(f"/api/orders/{oid}/status", headers=auth(actor), json={"status": s})

def webhook(oid, amount, event=None, sig=None):
    raw = json.dumps({"id": event or str(uuid.uuid4()), "type": "payment.succeeded",
                      "data": {"order_id": oid, "amount": amount}}).encode()
    return c.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig or sign(raw, int(time.time()))})

def ready(w):
    o = order(w).json()
    assert webhook(o["id"], o["total"]).status_code == 200
    for s in ("ACCEPTED", "READY"):
        assert status(w["restaurants"][0], o["id"], s).status_code == 200
    return o["id"]

def offers(r):
    return c.get(f"/api/riders/{r['id']}/offers", headers=auth(r)).json()["offers"]

def ping(r, near):
    assert c.post(f"/api/riders/{r['id']}/location", headers=auth(r), json=near).status_code == 200

def accept(r, offer_id):
    return c.post(f"/api/riders/{r['id']}/offers/{offer_id}/accept", headers=auth(r))

def test_idempotent_create_in_parallel():
    w, _ = world(0)
    with ThreadPoolExecutor(10) as ex:
        ids = {r.json()["id"] for r in ex.map(lambda _: order(w, "same-key"), range(10))}
    assert len(ids) == 1

def test_payment_and_transitions():
    w, _ = world(0)
    o = order(w).json()
    rest = w["restaurants"][0]
    assert status(rest, o["id"], "ACCEPTED").json()["error"]["code"] == "PAYMENT_REQUIRED"
    assert webhook(o["id"], 500, sig="t=1,v1=bad").status_code == 401
    assert webhook(o["id"], 1).status_code == 400
    assert webhook(o["id"], 500, event=f"e-{o['id']}").json() == {"received": True}
    assert webhook(o["id"], 500, event=f"e-{o['id']}").json()["duplicate"]
    assert status(rest, o["id"], "READY").status_code == 409

def test_dispatch_race_never_exceeds_capacity():
    w, near = world(riders=5, capacity=2)
    for r in w["riders"]:
        ping(r, near)
    with ThreadPoolExecutor(20) as ex:
        ids = list(ex.map(lambda _: ready(w), range(20)))
    time.sleep(3)
    all_offers = [(r, o) for r in w["riders"] for o in offers(r)]
    assert len(all_offers) == 10                                   # 5 riders x 2 slots
    assert len({o["order_id"] for _, o in all_offers}) == 10       # no order offered twice
    with ThreadPoolExecutor(20) as ex:                             # each accept sent twice
        codes = [r.status_code for r in ex.map(lambda p: accept(p[0], p[1]["offer_id"]), all_offers * 2)]
    assert codes == [200] * 20
    cust = w["customers"][0]
    riders = [c.get(f"/api/orders/{i}", headers=auth(cust)).json()["rider_id"] for i in ids]
    assert all(riders.count(r["id"]) == 2 for r in w["riders"])

def test_late_accept_is_rejected_and_order_moves_on():
    """Takes OFFER_TTL seconds; start the server with OFFER_TTL=3 to make it quick."""
    w, near = world(riders=2)
    for r in w["riders"]:
        ping(r, near)
    ready(w)
    time.sleep(2)
    first = next(r for r in w["riders"] if offers(r))
    old = offers(first)[0]["offer_id"]
    time.sleep(int(os.getenv("OFFER_TTL", "30")) + 1)
    assert accept(first, old).status_code == 409
    other = next(r for r in w["riders"] if r["id"] != first["id"])
    assert offers(other)

def test_support_reports_real_status():
    w, _ = world(0)
    o = order(w).json()
    r = c.post("/api/support/ask", headers=auth(w["customers"][0]), json={"question": "where is my order?"})
    assert r.json()["data"]["status"] == "PLACED" and r.json()["data"]["order_id"] == o["id"]
