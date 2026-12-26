"""Errors, auth, ids and rate limiting."""
import hashlib, hmac, os, secrets, time
import jwt
from fastapi import Depends, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from . import config, db

class AppError(Exception):
    def __init__(self, status, code, message, details=None):
        self.status, self.code, self.message, self.details = status, code, message, details

def not_found(what="Resource"):
    return AppError(404, "NOT_FOUND", f"{what} not found")

def forbidden():
    return AppError(403, "FORBIDDEN", "You are not allowed to do this")

def new_id(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"

def hash_password(password, salt=None):
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ":" + digest.hex()

def check_password(password, stored):
    salt = bytes.fromhex(stored.split(":")[0])
    return hmac.compare_digest(hash_password(password, salt), stored)

def make_token(user_id, role):
    return jwt.encode({"sub": user_id, "role": role, "exp": int(time.time()) + 7 * 86400},
                      config.JWT_SECRET, algorithm="HS256")

bearer = HTTPBearer(auto_error=False)

def decode(token):
    try:
        claims = jwt.decode(token or "", config.JWT_SECRET, algorithms=["HS256"])
        return {"id": claims["sub"], "role": claims["role"]}
    except jwt.PyJWTError:
        raise AppError(401, "UNAUTHORIZED", "Missing or invalid token")

def require(*roles):
    async def dep(cred: HTTPAuthorizationCredentials = Depends(bearer)):
        user = decode(cred.credentials if cred else None)
        if roles and user["role"] not in roles:
            raise forbidden()
        return user
    return dep

async def stream_user(cred: HTTPAuthorizationCredentials = Depends(bearer), token: str = Query(None)):
    return decode(cred.credentials if cred else token)  # browsers' EventSource cannot set headers

async def rate_limit(key, limit, window=60):
    k = f"rl:{key}:{int(time.time() // window)}"
    async with db.redis.pipeline() as p:
        count, _ = await p.incr(k).expire(k, window).execute()
    if count > limit:
        raise AppError(429, "RATE_LIMITED", "Too many requests, try again shortly")
