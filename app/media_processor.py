import os
import shutil
import hashlib
import time
import glob
import tempfile
import uuid
import zipfile
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path
from typing import List, Dict, Any, Optional
from PIL import Image, ImageDraw, ImageFont

from app.config import UPLOADS_DIR, CACHE_DIR, PUBLIC_BASE_URL
from app.models import SlideItem

# Check engines
try:
    import docx
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

try:
    import pypdfium2 as pdfium
    HAS_PDFIUM = True
except ImportError:
    HAS_PDFIUM = False

try:
    import fitz  # PyMuPDF
    HAS_FITZ = True
except ImportError:
    HAS_FITZ = False

try:
    from pptx import Presentation
    HAS_PPTX = True
except ImportError:
    HAS_PPTX = False

try:
    import win32com.client
    import pythoncom
    HAS_WIN32COM = True
except ImportError:
    HAS_WIN32COM = False


def get_file_hash(content: bytes) -> str:
    return hashlib.md5(content).hexdigest()[:12]


def ensure_room_dirs(room_id: str):
    room_upload = UPLOADS_DIR / room_id
    room_cache = CACHE_DIR / room_id
    room_upload.mkdir(parents=True, exist_ok=True)
    room_cache.mkdir(parents=True, exist_ok=True)
    return room_upload, room_cache


def process_pdf_file(file_bytes: bytes, filename: str, room_id: str) -> List[SlideItem]:
    """
    Convert each PDF page into Ultra-HD WebP image (1080p/2K resolution).
    Optimized for maximal speed and minimal CPU/RAM load (quality 85, method 0).
    """
    file_hash = get_file_hash(file_bytes)
    _, room_cache = ensure_room_dirs(room_id)
    pdf_cache_dir = room_cache / f"pdf_{file_hash}"
    pdf_cache_dir.mkdir(parents=True, exist_ok=True)

    slides: List[SlideItem] = []

    # 1. Primary: pypdfium2 (Ultra-fast vector rendering with adaptive scale)
    if HAS_PDFIUM:
        try:
            pdf = pdfium.PdfDocument(file_bytes)
            num_pages = len(pdf)
            for page_idx in range(num_pages):
                webp_filename = f"page_{page_idx + 1}.webp"
                webp_path = pdf_cache_dir / webp_filename
                
                if not webp_path.exists():
                    page = pdf[page_idx]
                    # Adaptive scale: Ensure width is ~1920px (Full HD) without creating multi-megapixel RAM bloat
                    page_w, page_h = page.get_size()
                    scale = 2.0
                    if page_w > 0:
                        scale = min(2.5, max(1.0, 1920.0 / page_w))

                    bitmap = page.render(scale=scale)
                    pil_image = bitmap.to_pil()
                    # method=0 provides 4x-5x faster encoding with minimal CPU consumption
                    pil_image.save(webp_path, "WEBP", quality=85, method=0)
                    bitmap.close()
                    del pil_image
                
                # Text extraction for search/notes if any
                page_text = ""
                try:
                    text_page = pdf[page_idx].get_textpage()
                    page_text = text_page.get_text_range()
                    text_page.close()
                except Exception:
                    pass

                slides.append(SlideItem(
                    id=f"{file_hash}_p{page_idx + 1}",
                    index=page_idx,
                    title=f"{Path(filename).stem} - Slayd {page_idx + 1}",
                    text_content=page_text[:300] if page_text else "",
                    image_url=f"/cache/{room_id}/pdf_{file_hash}/{webp_filename}",
                    speaker_notes=f"Slayd {page_idx + 1} / {num_pages}: {Path(filename).stem}",
                    slide_type="pdf_page",
                    extra_data={"page_number": page_idx + 1, "total_pages": num_pages, "file_hash": file_hash}
                ))
            pdf.close()
            return slides
        except Exception as e:
            print(f"[MediaProcessor] pypdfium2 failed: {e}, falling back to fitz...")

    # 2. Fallback: PyMuPDF (fitz) at 160 DPI with fast WebP encoding
    if HAS_FITZ:
        try:
            doc = fitz.open(stream=file_bytes, filetype="pdf")
            num_pages = len(doc)
            for page_idx in range(num_pages):
                webp_filename = f"page_{page_idx + 1}.webp"
                webp_path = pdf_cache_dir / webp_filename
                
                if not webp_path.exists():
                    page = doc.load_page(page_idx)
                    pix = page.get_pixmap(dpi=160)
                    img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    img.save(webp_path, "WEBP", quality=85, method=0)
                    del pix
                    del img
                
                page_text = doc[page_idx].get_text()

                slides.append(SlideItem(
                    id=f"{file_hash}_p{page_idx + 1}",
                    index=page_idx,
                    title=f"{Path(filename).stem} - Slayd {page_idx + 1}",
                    text_content=page_text[:300] if page_text else "",
                    image_url=f"/cache/{room_id}/pdf_{file_hash}/{webp_filename}",
                    speaker_notes=f"Slayd {page_idx + 1} / {num_pages}",
                    slide_type="pdf_page",
                    extra_data={"page_number": page_idx + 1, "total_pages": num_pages, "file_hash": file_hash}
                ))
            doc.close()
            return slides
        except Exception as e:
            print(f"[MediaProcessor] PyMuPDF failed: {e}")

    raise RuntimeError("No working PDF rendering engine found.")


def process_image_file(file_bytes: bytes, filename: str, room_id: str) -> List[SlideItem]:
    """
    Process uploaded image (PNG, JPG, WEBP) into an Ultra-HD slide card.
    Normalizes resolution, removes alpha artifacts, and converts instantly to WebP (method 0).
    """
    file_hash = get_file_hash(file_bytes)
    _, room_cache = ensure_room_dirs(room_id)
    img_cache_dir = room_cache / f"img_{file_hash}"
    img_cache_dir.mkdir(parents=True, exist_ok=True)

    webp_filename = "slide_1.webp"
    webp_path = img_cache_dir / webp_filename

    if not webp_path.exists():
        im = Image.open(BytesIO(file_bytes))
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            if im.mode == "RGBA":
                bg.paste(im, mask=im.split()[3])
            else:
                conv = im.convert("RGBA")
                bg.paste(conv, mask=conv.split()[3])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        # Constrain max dimension to 2560 (2K) for lightning-fast encoding and zero RAM bloat
        max_dim = 2560
        w, h = im.size
        if max(w, h) > max_dim:
            ratio = max_dim / max(w, h)
            im = im.resize((int(w * ratio), int(h * ratio)), Image.Resampling.BILINEAR)

        im.save(webp_path, "WEBP", quality=86, method=0)
        im.close()

    stem = Path(filename).stem
    slide = SlideItem(
        id=f"img_{file_hash}_1",
        index=0,
        title=f"{stem}",
        image_url=f"/cache/{room_id}/img_{file_hash}/{webp_filename}",
        speaker_notes=f"Tasvir: {filename}",
        slide_type="image_slide",
        extra_data={"file_hash": file_hash}
    )
    return [slide]

    stem = Path(filename).stem
    slide = SlideItem(
        id=f"img_{file_hash}_1",
        index=0,
        title=f"{stem}",
        image_url=f"/cache/{room_id}/img_{file_hash}/{webp_filename}",
        speaker_notes=f"Tasvir: {filename}",
        slide_type="image_slide",
        extra_data={"file_hash": file_hash}
    )
    return [slide]


def purge_deck_disk_files(room_id: str, deck: Any, remaining_decks: Optional[List[Any]] = None):
    """
    Physically and permanently deletes cached slide images and source files
    associated with a presentation deck, unless still referenced by another deck.
    """
    try:
        _, room_cache = ensure_room_dirs(room_id)
        room_upload = UPLOADS_DIR / room_id

        # Collect cache folders / upload files still in use by remaining decks
        active_cache_folders = set()
        active_upload_names = set()
        for other in (remaining_decks or []):
            for s in getattr(other, 'slides', []):
                u = getattr(s, 'image_url', '')
                if "/cache/" in u:
                    pts = u.strip("/").split("/")
                    if len(pts) >= 3:
                        active_cache_folders.add(pts[2])
                elif "/uploads/" in u:
                    active_upload_names.add(u.strip("/").split("/")[-1])
            other_name = getattr(other, 'name', '')
            if other_name:
                active_upload_names.add(other_name)

        # 1. Clean folders matching slide image URLs
        slides = getattr(deck, 'slides', [])
        for slide in slides:
            url = getattr(slide, 'image_url', '')
            if not url:
                continue
            if "/cache/" in url:
                parts = url.strip("/").split("/")
                if len(parts) >= 3:
                    folder_name = parts[2]
                    if folder_name in active_cache_folders:
                        continue
                    target_dir = room_cache / folder_name
                    if target_dir.exists() and target_dir.is_dir():
                        shutil.rmtree(target_dir, ignore_errors=True)
            elif "/uploads/" in url:
                parts = url.strip("/").split("/")
                if len(parts) >= 3:
                    filename = parts[-1]
                    if filename in active_upload_names:
                        continue
                    target_file = room_upload / filename
                    if target_file.exists() and target_file.is_file():
                        try: target_file.unlink(missing_ok=True)
                        except Exception: pass

        # 2. Also check if source file exists in uploads with deck.name
        deck_name = getattr(deck, 'name', '')
        if deck_name and deck_name not in active_upload_names:
            target_upload = room_upload / deck_name
            if target_upload.exists() and target_upload.is_file():
                try: target_upload.unlink(missing_ok=True)
                except Exception: pass
    except Exception as e:
        print(f"[MediaProcessor] Error purging deck disk files: {e}")



def find_soffice_binary() -> Optional[str]:
    """Finds LibreOffice soffice binary across PATH and standard OS locations."""
    # 1. System PATH
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        return soffice
    
    # 2. Windows locations
    if os.name == "nt":
        candidates = [
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
            r"D:\Program Files\LibreOffice\program\soffice.exe"
        ]
        for c in candidates:
            if os.path.exists(c):
                return c

    # 3. Linux locations
    for p in ["/usr/bin/libreoffice", "/usr/bin/soffice", "/usr/lib/libreoffice/program/soffice"]:
        if os.path.exists(p):
            return p
            
    return None


def convert_to_pdf_with_libreoffice(input_path: Path, out_dir: Path) -> Optional[Path]:
    """Converts PPTX/DOCX to Vector PDF using headless LibreOffice with isolated profile."""
    soffice = find_soffice_binary()
    if not soffice:
        return None
    temp_profile = None
    try:
        import subprocess
        temp_profile = Path(tempfile.gettempdir()) / f"ddds_lo_{uuid.uuid4().hex[:8]}"
        temp_profile.mkdir(parents=True, exist_ok=True)
        profile_uri = temp_profile.resolve().as_uri()

        ext = input_path.suffix.lower()
        filter_arg = "pdf"
        if ext in [".pptx", ".ppt"]:
            filter_arg = "pdf:impress_pdf_Export"
        elif ext in [".docx", ".doc"]:
            filter_arg = "pdf:writer_pdf_Export"

        env = os.environ.copy()
        if os.name != "nt":
            env["HOME"] = "/tmp"
            env["SAL_USE_VCLPLUGIN"] = "svp"

        def _run_lo(src_path: Path) -> Optional[Path]:
            cmd = [
                soffice,
                "--headless",
                "--invisible",
                "--nocrashreport",
                "--nodefault",
                "--nofirststartwizard",
                "--nologo",
                "--norestore",
                f"-env:UserInstallation={profile_uri}",
                "--convert-to", filter_arg,
                str(src_path.resolve()),
                "--outdir", str(out_dir.resolve())
            ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, env=env)
            if proc.returncode != 0:
                print(f"[MediaProcessor] LibreOffice code {proc.returncode}: {proc.stderr.decode('utf-8', errors='ignore')}")
            expected = out_dir / f"{src_path.stem}.pdf"
            if expected.exists() and expected.stat().st_size > 0:
                return expected
            for p in out_dir.glob("*.pdf"):
                if p.stat().st_size > 0:
                    return p
            return None

        pdf_out = _run_lo(input_path)
        if pdf_out:
            return pdf_out

        # Retry after normalizing non-standard OOXML ZIP/XML via python-pptx / python-docx
        normalized_path = out_dir / f"normalized{ext}"
        try:
            if ext == ".pptx" and HAS_PPTX:
                Presentation(str(input_path)).save(str(normalized_path))
                return _run_lo(normalized_path)
            elif ext == ".docx" and HAS_DOCX:
                docx.Document(str(input_path)).save(str(normalized_path))
                return _run_lo(normalized_path)
        except Exception as norm_err:
            print(f"[MediaProcessor] OOXML normalization retry failed: {norm_err}")
    except Exception as e:
        print(f"[MediaProcessor] LibreOffice conversion exception: {e}")
    finally:
        if temp_profile and temp_profile.exists():
            try:
                shutil.rmtree(temp_profile, ignore_errors=True)
            except Exception:
                pass
    return None


def process_pptx_file(file_bytes: bytes, filename: str, room_id: str) -> List[SlideItem]:
    """
    Renders PowerPoint slides 100% UNCHANGED with ULTRA-HD clarity
    using PowerPoint Vector PDF Export + 300 DPI pypdfium2 renderer.
    """
    file_hash = get_file_hash(file_bytes)
    _, room_cache = ensure_room_dirs(room_id)
    pptx_cache_dir = room_cache / f"pptx_{file_hash}"
    pptx_cache_dir.mkdir(parents=True, exist_ok=True)
    
    temp_pptx = pptx_cache_dir / "presentation.pptx"
    temp_pptx.write_bytes(file_bytes)

    # 1. Extract speaker notes & titles with python-pptx
    notes_per_slide = {}
    titles_per_slide = {}
    num_slides = 0

    if HAS_PPTX:
        try:
            prs = Presentation(str(temp_pptx))
            num_slides = len(prs.slides)
            for idx, slide in enumerate(prs.slides):
                # Speaker notes
                if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                    t = slide.notes_slide.notes_text_frame.text.strip()
                    if t:
                        notes_per_slide[idx] = t
                # Slide title
                for shape in slide.shapes:
                    if shape.has_text_frame and shape.text_frame.text.strip():
                        titles_per_slide[idx] = shape.text_frame.text.strip()[:60]
                        break
        except Exception as e:
            print(f"[MediaProcessor] python-pptx parse warning: {e}")

    # 2. Convert PPTX to Vector PDF using PowerPoint COM (Format 32) on Windows
    pdf_converted = pptx_cache_dir / "presentation.pdf"
    if HAS_WIN32COM and not pdf_converted.exists():
        ppt_app = None
        pres = None
        try:
            pythoncom.CoInitialize()
            ppt_app = win32com.client.Dispatch("PowerPoint.Application")
            abs_pptx = str(temp_pptx.resolve())
            abs_pdf = str(pdf_converted.resolve())
            try:
                pres = ppt_app.Presentations.Open(abs_pptx, ReadOnly=1, Untitled=0, WithWindow=0)
            except Exception:
                pres = ppt_app.Presentations.Open(abs_pptx)
            # 32 = ppSaveAsPDF (Vector lossless)
            pres.SaveAs(abs_pdf, 32)
        except Exception as e:
            print(f"[MediaProcessor] PowerPoint COM PDF export error: {e}")
        finally:
            if pres:
                try: pres.Close()
                except Exception: pass
            if ppt_app:
                try: ppt_app.Quit()
                except Exception: pass
            try: pythoncom.CoUninitialize()
            except Exception: pass

    # 3. Fallback: Try LibreOffice headless (Linux & Windows)
    if not (pdf_converted.exists() and pdf_converted.stat().st_size > 0):
        lo_pdf = convert_to_pdf_with_libreoffice(temp_pptx, pptx_cache_dir)
        if lo_pdf:
            pdf_converted = lo_pdf

    # 4. If PDF was generated by either engine, render with Ultra-HD pypdfium2 at scale 3.0 (300 DPI)
    if pdf_converted.exists() and pdf_converted.stat().st_size > 0:
        slides = process_pdf_file(pdf_converted.read_bytes(), filename, room_id)
        # Attach extracted notes and titles
        for s in slides:
            if s.index in notes_per_slide:
                s.speaker_notes = notes_per_slide[s.index]
            if s.index in titles_per_slide:
                s.title = titles_per_slide[s.index]
            s.slide_type = "pptx_card"
        return slides

    # 5. Last resort fallback to clean presentation builder
    return build_fallback_pptx_slides(temp_pptx, filename, room_id, file_hash)


def process_docx_file(file_bytes: bytes, filename: str, room_id: str) -> List[SlideItem]:
    """
    Converts Word documents (.docx, .doc) into Vector PDF via LibreOffice (or Word COM on Windows),
    then renders each page into an Ultra-HD WebP slide card.
    """
    file_hash = get_file_hash(file_bytes)
    _, room_cache = ensure_room_dirs(room_id)
    doc_cache_dir = room_cache / f"doc_{file_hash}"
    doc_cache_dir.mkdir(parents=True, exist_ok=True)
    
    ext = Path(filename).suffix.lower() or ".docx"
    temp_doc = doc_cache_dir / f"document{ext}"
    temp_doc.write_bytes(file_bytes)
    pdf_converted = doc_cache_dir / "document.pdf"

    # 1. Primary: LibreOffice headless (Linux, Docker, Windows)
    lo_pdf = convert_to_pdf_with_libreoffice(temp_doc, doc_cache_dir)
    if lo_pdf:
        pdf_converted = lo_pdf

    # 2. Secondary: Windows Word COM (if on Windows)
    if not (pdf_converted.exists() and pdf_converted.stat().st_size > 0) and HAS_WIN32COM:
        word_app = None
        doc = None
        try:
            pythoncom.CoInitialize()
            word_app = win32com.client.Dispatch("Word.Application")
            abs_doc = str(temp_doc.resolve())
            abs_pdf = str(pdf_converted.resolve())
            try:
                doc = word_app.Documents.Open(abs_doc, ReadOnly=True, Visible=False)
            except Exception:
                doc = word_app.Documents.Open(abs_doc)
            # 17 = wdFormatPDF
            doc.SaveAs(abs_pdf, 17)
        except Exception as e:
            print(f"[MediaProcessor] Word COM PDF export failed: {e}")
        finally:
            if doc:
                try: doc.Close(SaveChanges=False)
                except Exception: pass
            if word_app:
                try: word_app.Quit()
                except Exception: pass
            try: pythoncom.CoUninitialize()
            except Exception: pass

    # 3. If PDF was generated, render with Ultra-HD pypdfium2 / PyMuPDF
    if pdf_converted.exists() and pdf_converted.stat().st_size > 0:
        slides = process_pdf_file(pdf_converted.read_bytes(), filename, room_id)
        for s in slides:
            s.slide_type = "word_doc"
            s.title = f"{Path(filename).stem} ({s.index + 1}-bet)"
        return slides

    # 4. Pure Python Fallback: If LibreOffice and Word COM are unavailable, parse and render with python-docx
    return build_fallback_docx_slides(temp_doc, filename, room_id, file_hash)


def build_fallback_docx_slides(docx_path: Path, filename: str, room_id: str, file_hash: str) -> List[SlideItem]:
    """
    Renders Word document (.docx) into Ultra-HD slide pages using python-docx and Pillow.
    Provides 100% reliable conversion even if LibreOffice or MS Word is not installed on the server.
    """
    _, room_cache = ensure_room_dirs(room_id)
    doc_cache_dir = room_cache / f"doc_{file_hash}"
    doc_cache_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(filename).stem

    items = []
    if HAS_DOCX:
        try:
            doc = docx.Document(str(docx_path))
            for p in doc.paragraphs:
                t = p.text.strip()
                if not t:
                    continue
                is_heading = p.style.name.startswith("Heading") or (len(p.runs) > 0 and p.runs[0].bold and len(t) < 70)
                items.append({
                    "type": "heading" if is_heading else "paragraph",
                    "text": t
                })
            for table in doc.tables:
                rows_data = []
                for row in table.rows:
                    row_cells = [cell.text.strip() for cell in row.cells]
                    if any(row_cells):
                        rows_data.append(" | ".join(row_cells))
                if rows_data:
                    items.append({
                        "type": "table",
                        "text": "\n".join(rows_data[:8])
                    })
        except Exception as e:
            print(f"[MediaProcessor] docx parse error: {e}")

    if not items:
        try:
            with zipfile.ZipFile(str(docx_path)) as z:
                if "word/document.xml" in z.namelist():
                    xml_root = ET.fromstring(z.read("word/document.xml"))
                    for node in xml_root.iter():
                        if node.text and node.text.strip():
                            items.append({"type": "paragraph", "text": node.text.strip()})
        except Exception:
            pass

    if not items:
        items = [{"type": "heading", "text": stem}, {"type": "paragraph", "text": "Word hujjati yuklandi."}]

    # Group into pages (6 items per page)
    pages = []
    current_page = []
    for item in items:
        current_page.append(item)
        if item["type"] == "table" or len(current_page) >= 6:
            pages.append(current_page)
            current_page = []
    if current_page:
        pages.append(current_page)

    slides = []
    total_pages = len(pages)
    for idx, page_items in enumerate(pages):
        webp_name = f"page_{idx + 1}.webp"
        webp_path = doc_cache_dir / webp_name
        render_clean_document_page(webp_path, stem, page_items, idx + 1, total_pages)
        slides.append(SlideItem(
            id=f"{file_hash}_p{idx + 1}",
            index=idx,
            title=f"{stem} ({idx + 1}/{total_pages}-bet)",
            image_url=f"/cache/{room_id}/doc_{file_hash}/{webp_name}",
            speaker_notes=f"Word Hujjati: {stem} (Sahifa {idx + 1}/{total_pages})",
            slide_type="word_doc"
        ))
    return slides


def render_clean_document_page(output_path: Path, doc_title: str, items: List[dict], page_num: int, total_pages: int):
    width, height = 1920, 1080
    img = Image.new("RGB", (width, height), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)

    try:
        font_header = ImageFont.truetype("arial.ttf", 36)
        font_h1 = ImageFont.truetype("arial.ttf", 32)
        font_body = ImageFont.truetype("arial.ttf", 26)
        font_footer = ImageFont.truetype("arial.ttf", 20)
    except Exception:
        font_header = ImageFont.load_default()
        font_h1 = ImageFont.load_default()
        font_body = ImageFont.load_default()
        font_footer = ImageFont.load_default()

    # Top header bar
    draw.rectangle([60, 40, width - 60, 120], fill=(30, 41, 59), outline=(51, 65, 85), width=2)
    draw.text((100, 58), f"📄 {doc_title[:70]}", fill=(56, 189, 248), font=font_header)
    draw.text((width - 240, 64), f"Sahifa {page_num} / {total_pages}", fill=(148, 163, 184), font=font_footer)

    y = 160
    for it in items:
        if it["type"] == "heading":
            draw.text((100, y), it["text"][:85], fill=(255, 255, 255), font=font_h1)
            y += 50
        elif it["type"] == "table":
            draw.rectangle([100, y, width - 100, y + 140], fill=(24, 34, 53), outline=(71, 85, 105), width=1)
            draw.text((120, y + 15), it["text"][:280], fill=(226, 232, 240), font=font_body)
            y += 160
        else:
            draw.ellipse([100, y + 10, 110, y + 20], fill=(56, 189, 248))
            draw.text((125, y), it["text"][:95], fill=(226, 232, 240), font=font_body)
            y += 48
        if y > height - 120:
            break

    # Bottom footer
    draw.line([60, height - 60, width - 60, height - 60], fill=(51, 65, 85), width=1)
    draw.text((100, height - 48), "DDDS Smart Auditoriya — Word Hujjat Ko'rish Rejimi (Zoom & Pan qo'llab-quvvatlanadi)", fill=(100, 116, 139), font=font_footer)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, "WEBP", quality=90)


def build_fallback_pptx_slides(pptx_path: Path, filename: str, room_id: str, file_hash: str) -> List[SlideItem]:
    """
    Renders presentation slides with slide text and embedded images directly from PPTX package
    if vector PDF conversion engines (LibreOffice / MS PowerPoint) are not present.
    """
    slides = []
    pptx_cache_dir = CACHE_DIR / room_id / f"pptx_{file_hash}"
    pptx_cache_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(filename).stem

    raw_slides = []
    # 1. Safely inspect PPTX zip archive directly
    try:
        with zipfile.ZipFile(str(pptx_path)) as z:
            slides_xml = sorted(
                [f for f in z.namelist() if f.startswith('ppt/slides/slide') and f.endswith('.xml')],
                key=lambda x: int(''.join(filter(str.isdigit, x)) or 0)
            )
            for idx, sname in enumerate(slides_xml):
                xml_data = z.read(sname)
                root = ET.fromstring(xml_data)
                texts = [node.text.strip() for node in root.iter() if node.text and node.text.strip()]
                
                # Check for images associated with this slide
                rel_name = sname.replace('ppt/slides/', 'ppt/slides/_rels/') + '.rels'
                slide_imgs_data = []
                if rel_name in z.namelist():
                    rel_root = ET.fromstring(z.read(rel_name))
                    for rel in rel_root.iter('{http://schemas.openxmlformats.org/package/2006/relationships}Relationship'):
                        target = rel.attrib.get('Target', '')
                        if 'media' in target:
                            img_path = 'ppt/' + target.replace('../', '')
                            if img_path in z.namelist():
                                slide_imgs_data.append(z.read(img_path))
                raw_slides.append({
                    "title": texts[0] if texts else f"{stem} - Slayd {idx + 1}",
                    "lines": texts[1:8] if len(texts) > 1 else [],
                    "images": slide_imgs_data
                })
    except Exception as e:
        print(f"[MediaProcessor] Fallback zip extraction error: {e}")

    # Fallback to python-pptx if zip extraction failed
    if not raw_slides and HAS_PPTX:
        try:
            prs = Presentation(str(pptx_path))
            for idx, slide in enumerate(prs.slides):
                lines = []
                title = f"{stem} - Slayd {idx + 1}"
                for shape in slide.shapes:
                    if shape.has_text_frame:
                        for p in shape.text_frame.paragraphs:
                            t = p.text.strip()
                            if t:
                                if not lines: title = t
                                lines.append(t)
                raw_slides.append({"title": title, "lines": lines[1:8], "images": []})
        except Exception:
            pass

    if not raw_slides:
        raw_slides = [{"title": stem, "lines": ["Taqdimot slaydi"], "images": []}]

    total_slides = len(raw_slides)
    for idx, sdata in enumerate(raw_slides):
        webp_name = f"slide_{idx + 1}.webp"
        webp_path = pptx_cache_dir / webp_name
        render_rich_fallback_slide(webp_path, sdata["title"], sdata["lines"], sdata["images"], idx + 1, total_slides)
        slides.append(SlideItem(
            id=f"{file_hash}_s{idx + 1}",
            index=idx,
            title=sdata["title"],
            image_url=f"/cache/{room_id}/pptx_{file_hash}/{webp_name}",
            speaker_notes=f"Slayd #{idx+1}: {sdata['title']}",
            slide_type="pptx_card"
        ))
    return slides


def render_rich_fallback_slide(output_path: Path, title: str, lines: List[str], images: List[bytes], num: int, total: int):
    width, height = 1920, 1080
    img = Image.new("RGB", (width, height), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)
    try:
        font_title = ImageFont.truetype("arial.ttf", 44)
        font_body = ImageFont.truetype("arial.ttf", 26)
        font_sub = ImageFont.truetype("arial.ttf", 20)
    except Exception:
        font_title = ImageFont.load_default()
        font_body = ImageFont.load_default()
        font_sub = ImageFont.load_default()

    # Title box
    draw.rectangle([80, 50, width - 80, 160], fill=(30, 41, 59), outline=(51, 65, 85), width=2)
    draw.text((120, 80), title[:65], fill=(248, 250, 252), font=font_title)

    has_imgs = len(images) > 0
    text_max = 75 if has_imgs else 115

    y = 200
    for l in lines[:7]:
        draw.ellipse([120, y + 8, 130, y + 18], fill=(0, 210, 255))
        draw.text((145, y), l[:text_max], fill=(226, 232, 240), font=font_body)
        y += 62

    # If slide contains images, paste up to 2 images on right side of slide
    if has_imgs:
        img_x = 1120
        img_y = 200
        for raw_img in images[:2]:
            try:
                pil_im = Image.open(BytesIO(raw_img))
                pil_im.thumbnail((720, 380), Image.Resampling.LANCZOS)
                border_box = [img_x - 3, img_y - 3, img_x + pil_im.width + 3, img_y + pil_im.height + 3]
                draw.rectangle(border_box, fill=(30, 41, 59), outline=(56, 189, 248), width=2)
                img.paste(pil_im, (img_x, img_y))
                img_y += pil_im.height + 25
            except Exception as im_err:
                print(f"[MediaProcessor] Fallback image paste error: {im_err}")

    draw.text((80, height - 55), f"Slayd {num} / {total}", fill=(148, 163, 184), font=font_sub)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, "WEBP", quality=90)


def _load_ui_font(size: int, bold: bool = False):
    """Loads a crisp TrueType font across Linux (DejaVu/Liberation) and Windows."""
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "arialbd.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "arial.ttf",
        ]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def get_default_starter_slides(room_id: str, room_name: str, room_pin: str = "") -> List[SlideItem]:
    """
    Renders a clean, high-contrast 1920x1080 Teacher Laptop Connection Guide slide
    with step-by-step instructions, direct /admin/{room_id} URL, Room PIN, and scannable QR code.
    """
    import qrcode

    _, room_cache = ensure_room_dirs(room_id)
    starter_dir = room_cache / "starter_deck"
    starter_dir.mkdir(parents=True, exist_ok=True)

    slide1_path = starter_dir / "slide_1.webp"
    admin_url = f"{PUBLIC_BASE_URL}/admin/{room_id}"
    pin_display = room_pin or "1234"

    width, height = 1920, 1080
    img = Image.new("RGB", (width, height), color=(11, 15, 25))
    draw = ImageDraw.Draw(img)

    # Subtle decorative grid & accent border
    for gx in range(0, width, 80):
        draw.line([(gx, 0), (gx, height)], fill=(18, 25, 42), width=1)
    for gy in range(0, height, 80):
        draw.line([(0, gy), (width, gy)], fill=(18, 25, 42), width=1)

    draw.rounded_rectangle([40, 40, width - 40, height - 40], radius=32, outline=(30, 41, 59), width=3)

    f_badge = _load_ui_font(26, bold=True)
    f_title = _load_ui_font(60, bold=True)
    f_sub = _load_ui_font(30, bold=False)
    f_step_num = _load_ui_font(32, bold=True)
    f_step_title = _load_ui_font(32, bold=True)
    f_step_desc = _load_ui_font(24, bold=False)
    f_url = _load_ui_font(32, bold=True)
    f_qr_title = _load_ui_font(30, bold=True)
    f_qr_sub = _load_ui_font(24, bold=False)
    f_pin = _load_ui_font(30, bold=True)

    # Top Badge (dark teal fill for crisp contrast)
    badge_text = f"DDDS SMART AUDITORIYA  •  {room_name.upper()}"
    draw.rounded_rectangle([90, 85, 1020, 145], radius=30, fill=(16, 42, 76), outline=(56, 189, 248), width=2)
    draw.text((120, 99), badge_text[:54], fill=(56, 189, 248), font=f_badge)

    # Main Title & Subtitle
    draw.text((90, 175), "O'qituvchi Qurilmasini Ulash", fill=(248, 250, 252), font=f_title)
    draw.text((90, 255), "Noutbuk yoki telefon orqali monitorni simsiz boshqarish", fill=(148, 163, 184), font=f_sub)

    # Left: 3 Step Cards
    steps = [
        ("1", "Havolani oching", "Noutbuk yoki telefon brauzerida manzilga kiring / QR-kodni skanerlang"),
        ("2", f"PIN-kodni kiriting:  {pin_display}", "Boshqaruv panelini ochish uchun ekrandagi shu PIN-kodni tering"),
        ("3", "Darsni boshlang", "Noutbukdan «Jonli Ekran» ni yoqing yoki telefondan PPTX / PDF yuklang"),
    ]
    card_y = 335
    for num, stitle, sdesc in steps:
        draw.rounded_rectangle([90, card_y, 1180, card_y + 135], radius=22, fill=(19, 28, 48), outline=(51, 65, 85), width=2)
        draw.ellipse([120, card_y + 32, 190, card_y + 102], fill=(14, 165, 233))
        draw.text((144, card_y + 47), num, fill=(255, 255, 255), font=f_step_num)
        draw.text((220, card_y + 24), stitle, fill=(248, 250, 252), font=f_step_title)
        draw.text((220, card_y + 74), sdesc, fill=(148, 163, 184), font=f_step_desc)
        card_y += 160

    # Bottom-left: Direct Admin URL Box
    draw.rounded_rectangle([90, 835, 1180, 975], radius=22, fill=(12, 34, 62), outline=(56, 189, 248), width=3)
    draw.text((125, 855), "NOUTBUK YOKI TELEFON BRAUZERIGA YOZING:", fill=(56, 189, 248), font=f_step_desc)
    draw.text((125, 902), admin_url, fill=(255, 255, 255), font=f_url)

    # Right Side: QR Code Card for /admin/{room_id}
    draw.rounded_rectangle([1260, 210, 1820, 975], radius=32, fill=(19, 28, 48), outline=(56, 189, 248), width=3)

    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=12, border=2)
    qr.add_data(admin_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#0f172a", back_color="#ffffff").convert("RGB")
    qr_img = qr_img.resize((450, 450), Image.Resampling.NEAREST)

    # White QR backing
    draw.rounded_rectangle([1300, 260, 1780, 740], radius=24, fill=(255, 255, 255))
    img.paste(qr_img, (1315, 275))

    draw.text((1315, 775), "Noutbuk / Telefon (QR)", fill=(248, 250, 252), font=f_qr_title)
    draw.text((1315, 822), f"Xona ID: {room_id}", fill=(148, 163, 184), font=f_qr_sub)
    draw.rounded_rectangle([1315, 872, 1765, 940], radius=14, fill=(16, 42, 76), outline=(56, 189, 248), width=2)
    draw.text((1345, 888), f"PIN-KOD:  {pin_display}", fill=(56, 189, 248), font=f_pin)

    img.save(slide1_path, "WEBP", quality=92)

    return [
        SlideItem(
            id="ddds_s1",
            index=0,
            title=f"Ulanish Yo'riqnomasi — {room_name}",
            image_url=f"/cache/{room_id}/starter_deck/slide_1.webp",
            speaker_notes=f"O'qituvchi ulash manzili: {admin_url} | PIN: {pin_display}",
            slide_type="pptx_card"
        )
    ]


def get_whiteboard_permanent_slides(room_id: str) -> List[SlideItem]:
    """
    Generates 3 pristine whiteboard canvases (Clean White, Math Dot-Grid, Dark Academic)
    that stay permanently in the room portfolio for free drawing and formulas.
    """
    _, room_cache = ensure_room_dirs(room_id)
    wb_dir = room_cache / "whiteboard_deck"
    wb_dir.mkdir(parents=True, exist_ok=True)

    # 1. Toza Oq Doska
    p1 = wb_dir / "board_1.webp"
    if not p1.exists():
        render_whiteboard_canvas(p1, bg_color=(255, 255, 255), is_grid=False, title="TOZA OQ DOSKA")

    # 2. Katakli Matematik Doska (Grid)
    p2 = wb_dir / "board_2.webp"
    if not p2.exists():
        render_whiteboard_canvas(p2, bg_color=(252, 253, 255), is_grid=True, title="KATAKLI DOSKA (GRID)")

    # 3. Qora Akademik Doska
    p3 = wb_dir / "board_3.webp"
    if not p3.exists():
        render_whiteboard_canvas(p3, bg_color=(15, 23, 42), is_grid=False, title="QORA AKADEMIK DOSKA", is_dark=True)

    return [
        SlideItem(
            id="wb_p1",
            index=0,
            title="📋 1. Toza Oq Doska",
            image_url=f"/cache/{room_id}/whiteboard_deck/board_1.webp",
            speaker_notes="Toza oq doska: qalam yoki marker orqali formulalar va erkin chizish uchun.",
            slide_type="whiteboard_page"
        ),
        SlideItem(
            id="wb_p2",
            index=1,
            title="📐 2. Katakli Doska (Matematika & Grafik)",
            image_url=f"/cache/{room_id}/whiteboard_deck/board_2.webp",
            speaker_notes="Katakli doska: grafiklar, jadvallar va geometrik chizmalar uchun qulay.",
            slide_type="whiteboard_page"
        ),
        SlideItem(
            id="wb_p3",
            index=2,
            title="🎓 3. Qora Akademik Doska",
            image_url=f"/cache/{room_id}/whiteboard_deck/board_3.webp",
            speaker_notes="Qora fonli akademik doska: kontrastli ranglarda chizish uchun.",
            slide_type="whiteboard_page"
        )
    ]


def render_creative_smart_slide(output_path: Path, badge_tag: str, badge_color: tuple,
                                main_title: str, subtitle: str, bullet_points: list,
                                slide_num: int, total_slides: int, quote: str):
    """
    Renders an Ultra-HD (1920x1080) modern educational presentation slide
    with rich futuristic cyber-indigo styling, glowing pill tags, and sleek cards.
    """
    width, height = 1920, 1080
    # Futuristic deep cyber-indigo canvas
    img = Image.new("RGB", (width, height), color=(10, 15, 29))
    draw = ImageDraw.Draw(img)

    try:
        font_badge = ImageFont.truetype("arial.ttf", 26)
        font_title = ImageFont.truetype("arial.ttf", 62)
        font_sub = ImageFont.truetype("arial.ttf", 34)
        font_bullet = ImageFont.truetype("arial.ttf", 32)
        font_quote = ImageFont.truetype("arial.ttf", 28)
        font_footer = ImageFont.truetype("arial.ttf", 22)
    except Exception:
        font_badge = ImageFont.load_default()
        font_title = ImageFont.load_default()
        font_sub = ImageFont.load_default()
        font_bullet = ImageFont.load_default()
        font_quote = ImageFont.load_default()
        font_footer = ImageFont.load_default()

    # Subtle background accent card
    draw.rounded_rectangle([80, 60, width - 80, height - 60], radius=28, fill=(16, 24, 46), outline=(30, 45, 80), width=2)

    # Top Glowing Pill Tag
    tag_w = len(badge_tag) * 16 + 40
    draw.rounded_rectangle([130, 110, 130 + tag_w, 160], radius=25, fill=(badge_color[0]//4, badge_color[1]//4, badge_color[2]//4), outline=badge_color, width=2)
    draw.text((150, 122), badge_tag, fill=badge_color, font=font_badge)

    # Main Title & Subtitle
    draw.text((130, 190), main_title, fill=(255, 255, 255), font=font_title)
    draw.text((130, 275), subtitle, fill=(148, 163, 184), font=font_sub)

    # Horizontal glowing separator
    draw.line([(130, 335), (width - 130, 335)], fill=(30, 50, 90), width=2)

    # Bullet Points (with glowing indicators)
    curr_y = 380
    for idx, pt in enumerate(bullet_points):
        # Card background for bullet
        draw.rounded_rectangle([130, curr_y, width - 130, curr_y + 70], radius=14, fill=(22, 32, 60), outline=(38, 54, 98), width=1)
        # Bullet badge
        draw.rounded_rectangle([150, curr_y + 16, 188, curr_y + 54], radius=10, fill=badge_color)
        draw.text((163, curr_y + 20), str(idx + 1), fill=(255, 255, 255), font=font_badge)
        # Bullet text
        draw.text((210, curr_y + 18), pt, fill=(241, 245, 249), font=font_bullet)
        curr_y += 92

    # Bottom Quote Box
    draw.rounded_rectangle([130, height - 190, width - 130, height - 120], radius=14, fill=(15, 23, 42), outline=(40, 60, 100), width=1)
    draw.text((160, height - 165), quote, fill=(203, 213, 225), font=font_quote)

    # Footer
    draw.text((130, height - 95), "DDDS Cloud • Smart Classroom Platform", fill=(100, 116, 139), font=font_footer)
    draw.text((width - 240, height - 95), f"Slayd {slide_num} / {total_slides}", fill=(148, 163, 184), font=font_footer)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, "WEBP", quality=98, method=6)


def render_whiteboard_canvas(output_path: Path, bg_color: tuple, is_grid: bool = False,
                            title: str = "OQ DOSKA", is_dark: bool = False):
    """Generates an Ultra-HD 1920x1080 whiteboard slide canvas with optional math grid dots."""
    width, height = 1920, 1080
    img = Image.new("RGB", (width, height), color=bg_color)
    draw = ImageDraw.Draw(img)

    try:
        font_header = ImageFont.truetype("arial.ttf", 22)
    except Exception:
        font_header = ImageFont.load_default()

    # Optional Math / Coordinate Grid
    if is_grid:
        grid_step = 60
        dot_color = (210, 220, 235) if not is_dark else (40, 55, 85)
        for x in range(60, width - 60, grid_step):
            for y in range(60, height - 60, grid_step):
                draw.rectangle([x - 1, y - 1, x + 1, y + 1], fill=dot_color)

    # Subtle discrete header badge at top right
    badge_bg = (235, 240, 250) if not is_dark else (25, 35, 60)
    badge_fg = (100, 116, 139) if not is_dark else (148, 163, 184)
    draw.rounded_rectangle([width - 320, 24, width - 40, 64], radius=12, fill=badge_bg)
    draw.text((width - 300, 34), f"DDDS • {title}", fill=badge_fg, font=font_header)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, "WEBP", quality=95, method=6)
