import io
import re
import time
import uuid
import json
import asyncio
from collections import defaultdict
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Response, Request
from pydantic import BaseModel

from app.config import (
    UPLOADS_DIR, DATA_DIR, PDF_EXTENSIONS, PPTX_EXTENSIONS, DOCX_EXTENSIONS,
    IMAGE_EXTENSIONS, VIDEO_EXTENSIONS, ALLOWED_EXTENSIONS, MAX_UPLOAD_SIZE
)
from app.state_engine import state_manager, log_audit_event
from app.media_processor import (
    process_pdf_file, process_pptx_file, process_docx_file,
    process_image_file, get_default_starter_slides
)
from app.qr_service import generate_qr_png_bytes, generate_qr_data_uri
from app.models import SlideItem, MediaType

api_router = APIRouter(prefix="/api")

MAX_ROOMS_LIMIT = 50
_pin_fail_tracker: dict = defaultdict(list)


def _get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def verify_request_auth(room_id: str, request: Request, token: Optional[str] = None) -> bool:
    """Verifies whether incoming request has administrative clearance for the room."""
    tok = token or request.headers.get("x-auth-token") or request.query_params.get("token")
    if tok and state_manager.verify_auth_token(room_id, tok):
        return True
    return False


def require_request_auth(room_id: str, request: Request, token: Optional[str] = None):
    """Enforces administrative PIN authentication for mutative actions."""
    if not verify_request_auth(room_id, request, token):
        raise HTTPException(
            status_code=401,
            detail="Ushbu amalni bajarish uchun PIN-kod orqali autentifikatsiya talab qilinadi"
        )



class CreateRoomRequest(BaseModel):
    room_id: str
    room_name: str
    pin: str = "1234"
    description: str = ""


class UpdateRoomRequest(BaseModel):
    room_name: str
    pin: str = "1234"
    description: str = ""
    current_pin: Optional[str] = None


class VerifyPinRequest(BaseModel):
    pin: str


@api_router.get("/rooms")
def list_rooms():
    result = []
    for r_id, room in state_manager.rooms.items():
        clients = state_manager.get_connected_clients_summary(r_id)
        result.append({
            "room_id": room.room_id,
            "room_name": room.room_name,
            "has_pin": bool(room.pin),
            "description": room.description,
            "total_slides": len(room.slides),
            "display_mode": room.display_mode.value,
            "active_media_type": room.active_media_type.value,
            "screen1_slide": room.screen1.slide_index,
            "screen2_slide": room.screen2.slide_index,
            "connected_count": len(clients),
            "clients": clients
        })
    return {"status": "ok", "rooms": result}


@api_router.post("/rooms")
def create_room(req: CreateRoomRequest):
    r_id = req.room_id.strip().lower()
    if not r_id or not re.match(r"^[a-z0-9_-]{1,32}$", r_id):
        raise HTTPException(
            status_code=400,
            detail="Xona ID faqat lotin harflari, raqamlar, '-' va '_' dan iborat (1-32 belgi) bo'lishi kerak"
        )
    if r_id not in state_manager.rooms and len(state_manager.rooms) >= MAX_ROOMS_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"Maksimal {MAX_ROOMS_LIMIT} ta auditoriya ochish mumkin"
        )

    room = state_manager.create_or_update_room(
        room_id=r_id,
        name=req.room_name.strip() or f"Auditoriya {r_id}",
        pin=req.pin.strip() or "1234",
        description=req.description.strip()
    )
    return {"status": "ok", "room_id": room.room_id, "room_name": room.room_name}


@api_router.get("/room/{room_id}")
def get_room_details(room_id: str, request: Request, token: Optional[str] = None):
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    
    room_data = room.model_dump(mode="json")
    # Hide secret PIN if requester is unauthenticated
    if not verify_request_auth(room_id, request, token):
        room_data["pin"] = "****"

    return {
        "status": "ok",
        "room": room_data,
        "connected_clients": state_manager.get_connected_clients_summary(room_id)
    }


@api_router.put("/room/{room_id}")
async def update_room_endpoint(room_id: str, req: UpdateRoomRequest, request: Request, token: Optional[str] = None):
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")

    # Authorize if valid token OR if supplied PIN matches current room PIN
    is_authed = verify_request_auth(room_id, request, token)
    if not is_authed:
        check_pin = (req.current_pin or req.pin or "").strip()
        if check_pin and check_pin == room.pin:
            is_authed = True

    if not is_authed:
        raise HTTPException(
            status_code=401,
            detail="Ushbu amalni bajarish uchun to'g'ri PIN-kod talab qilinadi"
        )

    updated = await state_manager.update_room(
        room_id=room_id,
        name=req.room_name.strip(),
        pin=req.pin.strip(),
        description=req.description.strip()
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    return {"status": "ok", "room": updated.model_dump(mode="json")}


@api_router.delete("/room/{room_id}")
async def delete_room_endpoint(room_id: str, request: Request, token: Optional[str] = None, pin: Optional[str] = None):
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")

    is_authed = verify_request_auth(room_id, request, token)
    if not is_authed and pin and pin.strip() == room.pin:
        is_authed = True

    if not is_authed:
        raise HTTPException(
            status_code=401,
            detail="Auditoriyani o'chirish uchun to'g'ri PIN-kod talab qilinadi"
        )

    success = await state_manager.delete_room(room_id)
    if not success:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    return {"status": "ok", "deleted_room_id": room_id}


@api_router.post("/room/{room_id}/verify_pin")
def verify_room_pin(room_id: str, req: VerifyPinRequest, request: Request):
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")

    client_ip = _get_client_ip(request)
    rate_key = f"{client_ip}:{room_id}"
    now = time.time()
    recent_fails = [t for t in _pin_fail_tracker[rate_key] if now - t < 300]
    _pin_fail_tracker[rate_key] = recent_fails
    if len(recent_fails) >= 10:
        raise HTTPException(
            status_code=429,
            detail="Juda ko'p noto'g'ri urinish! 5 daqiqadan keyin qayta urinib ko'ring."
        )

    if req.pin == room.pin:
        _pin_fail_tracker.pop(rate_key, None)
        token = state_manager.create_auth_token(room_id)
        log_audit_event(
            room_id=room_id,
            action="PIN_LOGIN",
            ip=client_ip,
            user_agent=request.headers.get("user-agent", ""),
            details="Admin/Remote PIN verified"
        )
        return {"status": "ok", "valid": True, "token": token, "room_name": room.room_name}
    else:
        _pin_fail_tracker[rate_key].append(now)
        return {"status": "error", "valid": False, "detail": "PIN-kod noto'g'ri"}


class AddTextSlideRequest(BaseModel):
    title: str
    content: str


@api_router.post("/room/{room_id}/upload")
async def upload_lecture_media(
    room_id: str,
    request: Request,
    file: UploadFile = File(...),
    custom_name: Optional[str] = Form(None),
    auto_activate: bool = Form(True),
    token: Optional[str] = Form(None)
):
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")

    require_request_auth(room_id, request, token)

    raw_name = custom_name.strip() if custom_name and custom_name.strip() else (file.filename or "uploaded_file")
    filename = re.sub(r'[\\/:*?"<>|]+', '_', Path(raw_name).name).strip() or "uploaded_file"
    ext = Path(file.filename or filename).suffix.lower()

    content = await file.read()
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Fayl bo'sh")

    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"Fayl hajmi 100 MB dan oshmasligi kerak (Siz yuklagan: {len(content) // (1024 * 1024)} MB)"
        )

    slides = []
    format_type = "pdf"

    # 1. PDF File Processing (Ultra fast 2K/4K offloaded to thread pool)
    if ext in PDF_EXTENSIONS:
        format_type = "pdf"
        try:
            slides = await asyncio.to_thread(process_pdf_file, content, filename, room_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"PDF qayta ishlashda xatolik: {e}")

    # 1b. PPTX / PPT Presentation Processing (LibreOffice Vector PDF + pypdfium2)
    elif ext in PPTX_EXTENSIONS:
        format_type = "pptx"
        try:
            slides = await asyncio.to_thread(process_pptx_file, content, filename, room_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Taqdimotni (PPTX) qayta ishlashda xatolik: {e}")

    # 1c. DOCX / DOC Document Processing (LibreOffice Vector PDF + pypdfium2)
    elif ext in DOCX_EXTENSIONS:
        format_type = "docx"
        try:
            slides = await asyncio.to_thread(process_docx_file, content, filename, room_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Hujjatni (DOCX) qayta ishlashda xatolik: {e}")

    # 2. Image Processing (PNG, JPG, WEBP offloaded to thread pool)
    elif ext in IMAGE_EXTENSIONS:
        format_type = "image"
        try:
            slides = await asyncio.to_thread(process_image_file, content, filename, room_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Rasm qayta ishlashda xatolik: {e}")

    # 3. Video File Processing
    elif ext in VIDEO_EXTENSIONS:
        upload_dir = UPLOADS_DIR / room_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        unique_video_name = f"{uuid.uuid4().hex[:8]}_{filename}"
        video_path = upload_dir / unique_video_name
        video_path.write_bytes(content)

        video_url = f"/uploads/{room_id}/{unique_video_name}"
        room.video_state.src = video_url
        room.video_state.is_playing = False
        room.video_state.current_time = 0.0
        log_audit_event(
            room_id=room_id,
            action="VIDEO_UPLOAD",
            ip=_get_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
            details=unique_video_name
        )
        if auto_activate:
            room.active_media_type = MediaType.VIDEO
            await state_manager.broadcast_state(room_id, reason="VIDEO_UPLOADED")
        return {
            "status": "ok",
            "media_type": "video",
            "video_url": video_url,
            "filename": filename,
            "auto_activated": auto_activate
        }
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Qo'llab-quvvatlanmaydigan format: {ext}. Faqat PPTX, PPT, PDF, DOCX, PNG, JPG, WEBP va MP4 qo'llab-quvvatlanadi."
        )

    if slides:
        await state_manager.set_deck_slides(
            room_id, filename, slides, format_type=format_type, auto_activate=auto_activate
        )
        log_audit_event(
            room_id=room_id,
            action="FILE_UPLOAD",
            ip=_get_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
            details=f"{filename} ({len(slides)} slides)"
        )
        return {
            "status": "ok",
            "deck_name": filename,
            "slides_count": len(slides),
            "format": format_type,
            "auto_activated": auto_activate
        }


@api_router.post("/room/{room_id}/activate_deck/{deck_id}")
async def activate_deck_endpoint(room_id: str, deck_id: str, request: Request, token: Optional[str] = None):
    require_request_auth(room_id, request, token)
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    await state_manager.activate_deck(room_id, deck_id)
    return {"status": "ok", "active_deck_id": deck_id}


@api_router.delete("/room/{room_id}/delete_deck/{deck_id}")
async def delete_deck_endpoint(room_id: str, deck_id: str, request: Request, token: Optional[str] = None):
    require_request_auth(room_id, request, token)
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    await state_manager.delete_deck_from_portfolio(room_id, deck_id)
    return {"status": "ok", "deleted_id": deck_id}


@api_router.post("/room/{room_id}/clear_decks")
async def clear_decks_endpoint(room_id: str, request: Request, token: Optional[str] = None):
    require_request_auth(room_id, request, token)
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    await state_manager.clear_deck_portfolio(room_id)
    log_audit_event(
        room_id=room_id,
        action="CLEAR_DECKS",
        ip=_get_client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
        details="Cleared non-permanent decks & uploads"
    )
    return {"status": "ok"}



@api_router.post("/room/{room_id}/add_text_slide")
async def add_text_slide_endpoint(room_id: str, req: AddTextSlideRequest, request: Request, token: Optional[str] = None):
    require_request_auth(room_id, request, token)
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    await state_manager.add_text_slide_to_active(room_id, req.title, req.content)
    return {"status": "ok"}


@api_router.post("/room/{room_id}/reset_starter")
async def reset_to_starter(room_id: str, request: Request, token: Optional[str] = None):
    require_request_auth(room_id, request, token)
    room = state_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Xona topilmadi")
    
    starter_slides = get_default_starter_slides(room_id, room.room_name, room.pin)
    await state_manager.set_deck_slides(room_id, "Ulanish_Yoriqnomasi", starter_slides)
    return {"status": "ok", "slides_count": len(starter_slides)}


@api_router.get("/room/{room_id}/qr.png")
def get_room_qr_image(room_id: str, request: Request):
    base_url = str(request.base_url).rstrip("/")
    join_url = f"{base_url}/join/{room_id}"
    png_bytes = generate_qr_png_bytes(join_url, box_size=12, border=2)
    return Response(content=png_bytes, media_type="image/png")


class FeedbackRequest(BaseModel):
    name: str
    role: str = "O'qituvchi / Talaba"
    contact: Optional[str] = ""
    message: str


@api_router.post("/feedback")
async def submit_feedback(req: FeedbackRequest, request: Request):
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Fikr yoki taklif matni bo'sh bo'lishi mumkin emas")
    
    feedback_file = DATA_DIR / "feedback.json"
    items = []
    if feedback_file.exists():
        try:
            items = json.loads(feedback_file.read_text(encoding="utf-8"))
        except Exception:
            items = []
    
    new_item = {
        "id": str(uuid.uuid4())[:8],
        "name": req.name.strip() or "Foydalanuvchi",
        "role": req.role.strip() or "O'qituvchi",
        "contact": req.contact.strip() if req.contact else "",
        "message": req.message.strip(),
        "timestamp": time.time(),
        "date_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "client_ip": request.client.host if request.client else "unknown"
    }
    items.append(new_item)
    feedback_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"status": "ok", "message": "Taklifingiz muallifga muvaffaqiyatli yetkazildi! Rahmat ✨"}

