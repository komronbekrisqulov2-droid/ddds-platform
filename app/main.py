import os
import time
import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import STATIC_DIR, UPLOADS_DIR, CACHE_DIR, DEBUG
from app.routes.views import views_router
from app.routes.api import api_router
from app.routes.websocket import ws_router
from app.state_engine import state_manager


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds standard defensive HTTP headers to protect client devices."""
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        return response


async def _idle_room_cleanup_loop():
    """Clears non-permanent uploaded files from rooms idle for > 2 hours."""
    IDLE_SECONDS = 7200  # 2 hours
    while True:
        try:
            await asyncio.sleep(600)  # check every 10 minutes
            now = time.time()
            for room_id, room in list(state_manager.rooms.items()):
                if now - room.updated_at > IDLE_SECONDS:
                    has_temp_decks = any(not getattr(d, "is_permanent", False) for d in room.saved_decks)
                    room_upload_dir = UPLOADS_DIR / room_id
                    has_uploads = room_upload_dir.exists() and any(room_upload_dir.iterdir())
                    if has_temp_decks or has_uploads:
                        print(f"[AutoCleanup] Room {room_id} idle > 2h, clearing non-permanent files...")
                        await state_manager.clear_deck_portfolio(room_id)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[AutoCleanup] Error: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure all directories exist
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_task = asyncio.create_task(_idle_room_cleanup_loop())
    print("=" * 60)
    print(" 🚀 DDDS Cloud (Distributed Dual-Display Smart Classroom)")
    print(" 🏛 Universitet Smart Auditoriyalari Boshqaruv Platformasi")
    print(f" 📡 Faol Auditoriyalar: {list(state_manager.rooms.keys())}")
    print("=" * 60)
    yield
    cleanup_task.cancel()
    print("🛑 DDDS Cloud to'xtatildi.")


app = FastAPI(
    title="DDDS Cloud",
    description="Distributed Dual-Display Smart Classroom Platform",
    version="2.0.0",
    lifespan=lifespan
)

# Security & GZip middlewares
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# CORS Middleware for intranet Wi-Fi / LAN multi-device access
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Static and Media paths
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/uploads", StaticFiles(directory=str(UPLOADS_DIR)), name="uploads")
app.mount("/cache", StaticFiles(directory=str(CACHE_DIR)), name="cache")

# Include Routers
app.include_router(views_router)
app.include_router(api_router)
app.include_router(ws_router)

