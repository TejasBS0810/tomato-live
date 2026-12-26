"""Create demo logins:  DEMO_PASSWORD=... python scripts/seed.py https://your-app"""
import os, sys
import httpx

base, password = sys.argv[1], os.environ["DEMO_PASSWORD"]
for role in ("customer", "restaurant", "rider"):
    r = httpx.post(f"{base}/api/auth/register", json={
        "email": f"{role}@demo.test", "password": password, "role": role,
        "location": {"lat": 12.9716, "lng": 77.5946}})
    print(role, r.status_code, r.json().get("id", r.text))
