import os

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
JWT_SECRET = os.getenv("JWT_SECRET", "dev-only-secret-change-me-in-production")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
EVAL_HOOKS = os.getenv("EVAL_HOOKS", "false").lower() == "true"
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
SUPPORT_MODEL = os.getenv("SUPPORT_MODEL", "claude-haiku-5-5")

OFFER_TTL = int(os.getenv("OFFER_TTL", "30"))
RADIUS_KM = float(os.getenv("RADIUS_KM", "5"))
OFFLINE_AFTER = 60
REOFFER_COOLDOWN = 120   # seconds before the same rider is offered the same order again
SPEED_KMPH = 20
PREP_MINUTES = 15
