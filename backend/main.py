"""
Shongkho POS API — application entry point.

Wiring overview:
  1. Middleware: CORS (outermost, so every response gets CORS headers)
     and the signed-cookie session used for authentication.
  2. Static files: uploaded pictures served from backend/static.
  3. Routers: everything the SPA uses lives under /api/v1/*.
  4. Health check: GET /api/v1/health for uptime probes.

Run with:
  uvicorn main:app --reload                      (from the backend/ directory)
  uvicorn main:app --reload --app-dir backend    (from the project root)
"""
import hashlib
import os
import secrets
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy.engine import make_url
from starlette.middleware.sessions import SessionMiddleware

import database
import deps
from routes import analytics, auth, chat, customers, employees, products, sales, staff

STATIC_DIR = os.path.join(deps.BASE_DIR, "static")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Startup: make sure new tables and columns (chat_messages,
    products.photo, ...) exist before serving traffic. A migration
    failure is logged but does not block boot.
    """
    try:
        database.init_db()
    except Exception as exc:  # noqa: BLE001 - don't block boot on migration issues
        print(f"[startup] migration check failed: {exc}")
    yield


def _session_secret() -> str:
    """
    The cookie-signing key. A key published in this repository lets anyone
    forge a login cookie for any account, so an unset or placeholder value
    is never used as is. The fallback is derived from the database
    password: secret, and identical on every instance (a random key would
    log people out whenever a serverless host starts another copy).
    """
    key = (os.getenv("SESSION_SECRET_KEY") or "").strip()
    if key and key not in _PUBLIC_SECRETS:
        return key
    print("[startup] WARNING: SESSION_SECRET_KEY is not set (or is a "
          "placeholder). Set a long random value in the environment.")
    try:
        password = make_url(database.get_database_url()).password
    except Exception:  # noqa: BLE001 - no usable URL: fall through
        password = None
    if password:
        return hashlib.sha256(f"shongkho-session:{password}".encode()).hexdigest()
    return secrets.token_hex(32)  # local SQLite: logins end on restart


_PUBLIC_SECRETS = {
    "change-me-in-production",
    "CHANGE-THIS-TO-A-LONG-RANDOM-SECRET-STRING",
}


class CachedStaticFiles(StaticFiles):
    """
    Uploaded pictures with a browser cache lifetime. Uploads get a new
    random filename each time, so a cached picture can never go stale;
    seeded demo pictures have fixed names, hence a week and not forever.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            # s-maxage lets the host's CDN keep a copy too, so pictures do
            # not go through a Python function for every new visitor.
            response.headers.setdefault(
                "Cache-Control", "public, max-age=604800, s-maxage=604800")
        return response


app = FastAPI(title="Shongkho POS API", version="3.0", lifespan=lifespan)

# ---------------------------------------------------------
# MIDDLEWARE
# SessionMiddleware is added first, then CORS — middleware runs in
# reverse order of registration, so CORS ends up as the outermost layer
# and every response (including errors) carries CORS headers.
# ---------------------------------------------------------
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret(),
)

# Product, sales and analytics payloads are repetitive JSON (roughly 10x
# smaller compressed), which matters most on shop mobile connections.
app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------
# STATIC MEDIA (uploaded images, resolved from backend/ regardless of cwd)
# ---------------------------------------------------------
app.mount("/static", CachedStaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------
# PROFILE PHOTO UPLOAD
# ---------------------------------------------------------
@app.post("/api/v1/uploads/profile-photo", tags=["Uploads"])
async def upload_profile_photo(
    file: UploadFile = File(...),
    current_user=Depends(deps.get_current_user),
):
    """
    Save a profile picture and return its public /static URL.

    Used by the Profile page before saving; the URL is then attached to
    the account via PUT /employees/me/profile.
    """
    allowed = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
    if file.content_type not in allowed:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, WebP or GIF images are allowed.")

    ext = allowed[file.content_type]
    filename = f"{os.urandom(8).hex()}{ext}"  # random name — never trust client filenames

    contents = await file.read()
    if len(contents) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Image must be 5 MB or smaller.")

    upload_dir = os.path.join(STATIC_DIR, "profile_pics")
    os.makedirs(upload_dir, exist_ok=True)
    with open(os.path.join(upload_dir, filename), "wb") as out:
        out.write(contents)

    return {"photo_url": f"/static/profile_pics/{filename}"}


# ---------------------------------------------------------
# API ROUTERS (/api/v1/*)
# ---------------------------------------------------------
API_PREFIX = "/api/v1"

app.include_router(auth.router, prefix=API_PREFIX)
app.include_router(products.router, prefix=API_PREFIX)
app.include_router(customers.router, prefix=API_PREFIX)
app.include_router(employees.router, prefix=API_PREFIX)
app.include_router(sales.router, prefix=API_PREFIX)
app.include_router(sales.sales_router, prefix=API_PREFIX)
app.include_router(chat.router, prefix=API_PREFIX)
app.include_router(analytics.router, prefix=API_PREFIX)
app.include_router(staff.router, prefix=API_PREFIX)


# ---------------------------------------------------------
# HEALTH CHECK
# ---------------------------------------------------------
@app.get("/api/v1/health", tags=["Health"])
def health_check():
    """Uptime probe — no auth required."""
    return {"status": "ok", "service": "Shongkho POS API"}
