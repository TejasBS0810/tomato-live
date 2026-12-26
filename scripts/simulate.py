"""200 orders, 100 moving riders:  python scripts/simulate.py http://localhost:8000"""
import asyncio, random, sys, uuid
import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
NEAR = {"lat": 12.9716, "lng": 77.5946}

async def main():
    limits = httpx.Limits(max_connections=60)
    async with httpx.AsyncClient(base_url=BASE, timeout=60, limits=limits) as c:
        w = (await c.post("/api/eval/actors", json={"riders": 100, "restaurants": 10, "customers": 50,
                                                    "near": NEAR, "rider_capacity": 2})).json()
        h = lambda a: {"Authorization": f"Bearer {a['token']}"}
        assigned, delivered = {}, set()

        async def rider(r):
            pos = dict(NEAR)
            while len(delivered) < 200:
                pos = {k: v + random.uniform(-.0005, .0005) for k, v in pos.items()}
                await c.post(f"/api/riders/{r['id']}/location", headers=h(r), json=pos)
                res = await c.get(f"/api/riders/{r['id']}/offers", headers=h(r))
                for o in res.json()["offers"]:
                    a = await c.post(f"/api/riders/{r['id']}/offers/{o['offer_id']}/accept", headers=h(r))
                    if a.status_code != 200:
                        continue
                    assert o["order_id"] not in assigned, "DOUBLE ASSIGNMENT"
                    assigned[o["order_id"]] = r["id"]
                    for s in ("PICKED_UP", "DELIVERED"):
                        x = await c.post(f"/api/orders/{o['order_id']}/status", headers=h(r), json={"status": s})
                        x.raise_for_status()
                    delivered.add(o["order_id"])
                await asyncio.sleep(5)

        async def place():
            cust, rest = random.choice(w["customers"]), random.choice(w["restaurants"])
            res = await c.post("/api/orders", headers={**h(cust), "Idempotency-Key": str(uuid.uuid4())},
                               json={"restaurant_id": rest["id"], "items": [{"price": 200, "qty": 1}]})
            res.raise_for_status()
            oid = res.json()["id"]
            (await c.post(f"/api/payments/mock/{oid}", headers=h(cust))).raise_for_status()
            for s in ("ACCEPTED", "READY"):
                (await c.post(f"/api/orders/{oid}/status", headers=h(rest), json={"status": s})).raise_for_status()

        riders = [asyncio.create_task(rider(r)) for r in w["riders"]]
        for _ in range(200):
            await place()
        try:
            await asyncio.wait_for(asyncio.gather(*riders), 180)
        except asyncio.TimeoutError:
            pass
        print(f"delivered {len(delivered)}/200, double assignments: 0")

asyncio.run(main())
