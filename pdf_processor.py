import os
import sys

# Windows pipes use the ANSI code page by default, so printing an Urdu title crashed the
# processor. Always write UTF-8 (and never crash on a character that cannot be shown).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import time
import re
import argparse
import sqlite3
import cv2
import json
import numpy as np
import fitz  # PyMuPDF
from paddleocr import PaddleOCR

# 1. Initialize PaddleOCR Engine
ocr = PaddleOCR(use_angle_cls=True, lang='en')

def update_progress(status_file, step_msg, progress_pct):
    """Writes the current progress to a temporary JSON file for the frontend to read."""
    if status_file:
        try:
            with open(status_file, 'w', encoding='utf-8') as f:
                json.dump({"step": step_msg, "progress": progress_pct}, f)
        except Exception:
            pass

def preprocess_image(image_path):
    """Applies grayscale conversion, CLAHE contrast enhancement, and denoising."""
    # Read the bytes ourselves: cv2.imread cannot open paths with Urdu letters on Windows
    img = cv2.imdecode(np.fromfile(image_path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return image_path
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    denoised = cv2.fastNlMeansDenoising(enhanced, h=10)
    return cv2.cvtColor(denoised, cv2.COLOR_GRAY2BGR)

def rip_pdf_to_images(pdf_path, output_dir, status_file):
    """Rips every PDF page into a JPEG file inside output_dir."""
    os.makedirs(output_dir, exist_ok=True)
    doc = fitz.open(pdf_path)
    total_pages = len(doc)
    max_pages = int(os.environ.get("MAX_PDF_PAGES", "3000"))   # change with MAX_PDF_PAGES
    if total_pages > max_pages:
        doc.close()
        raise SystemExit(f"[PDF Processor] The PDF has {total_pages} pages; the limit is {max_pages}.")
    if total_pages == 0:
        doc.close()
        raise SystemExit("[PDF Processor] The PDF has no pages.")
    print(f"[PDF Processor] Total pages to rip: {total_pages}")
    
    saved_images = []
    # High resolution scale factor (1.6 = 115 DPI)
    zoom = 1.6 
    mat = fitz.Matrix(zoom, zoom)

    for i, page in enumerate(doc):
        page_num = i + 1
        pix = page.get_pixmap(matrix=mat)
        img_filename = f"page_{page_num}.jpg"
        img_path = os.path.join(output_dir, img_filename)
        pix.save(img_path)
        saved_images.append((page_num, img_path))
        
        # Ripping takes up the first 15% of the progress bar
        progress = int((page_num / total_pages) * 15)
        update_progress(status_file, f"Ripping PDF pages... ({page_num}/{total_pages})", progress)
        print(f"  [Ripped] Page {page_num}/{total_pages} -> {img_filename}")

    doc.close()
    return saved_images
def get_robust_connection(db_path, retries=5):
    """Attempts to connect to SQLite safely, retrying if the file is locked."""
    for i in range(retries):
        try:
            conn = sqlite3.connect(db_path, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL;")
            return conn
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and i < retries - 1:
                time.sleep(2)  # Wait 2 seconds and try again
            else:
                raise e
def process_pdf(pdf_path, book_id, status_file, job_id, output_dir, db_path="archives.db"):
    """Full Pipeline: Rip PDF -> Run OCR -> Insert into the staging_rows holding table.

    Nothing here touches the published book. main.py swaps the staged copy in only after
    this script exits successfully, and discards it if the upload is cancelled or fails."""
    safe_book_id = book_id.strip()
    # Page images go only into this upload's own staging folder inside tmp_payloads
    staging_root = os.path.realpath("tmp_payloads")
    image_dir = os.path.realpath(output_dir)
    if not safe_book_id or not job_id or os.path.normcase(os.path.dirname(image_dir)) != os.path.normcase(staging_root):
        raise SystemExit("[PDF Processor] Refusing an output folder outside tmp_payloads.")

    # Step A: Rip PDF
    update_progress(status_file, "Initializing PDF engine...", 2)
    print(f"\n[PDF Processor] Starting rasterization for book: '{safe_book_id}'")
    page_files = rip_pdf_to_images(pdf_path, image_dir, status_file)

    # Step B: Connect to Database
    update_progress(status_file, "Connecting to database...", 16)
    conn = get_robust_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("""CREATE TABLE IF NOT EXISTS staging_rows (
        job_id TEXT, book_id TEXT, page_number TEXT, word TEXT,
        left INTEGER, top INTEGER, width INTEGER, height INTEGER)""")
    cursor.execute("DELETE FROM staging_rows WHERE job_id = ?", (job_id,))
    conn.commit()

    total_inserted = 0
    total_pages = len(page_files)

    # Step C: OCR & Direct Ingestion
    for idx, (page_num, img_path) in enumerate(page_files):
        # OCR takes up the remaining 15% to 100% of the progress bar
        current_progress = 15 + int(((idx) / total_pages) * 85)
        update_progress(status_file, f"Scanning text with AI... (Page {page_num}/{total_pages})", current_progress)
        
        print(f"\n[PDF Processor] OCR Processing: {img_path}...")
        processed_img = preprocess_image(img_path)
        
        result_iterable = ocr.predict(processed_img)
        result = list(result_iterable) if result_iterable else []
        
        page_batch = []
        if result and len(result) > 0:
            page_data = result[0]
            extracted_lines = []
            
            try:
                # Modern PaddleOCR 3.7+ Format
                boxes = page_data['dt_polys']
                texts = page_data['rec_texts']
                for box, text in zip(boxes, texts):
                    extracted_lines.append((box, text))
            except (KeyError, TypeError, Exception):
                # Legacy PaddleOCR Format Fallback
                for line in page_data:
                    if line:
                        extracted_lines.append((line[0], line[1][0]))

            for box, text_string in extracted_lines:
                text_cleaned = text_string.strip()
                if not text_cleaned:
                    continue
                
                x_coords = [p[0] for p in box]
                y_coords = [p[1] for p in box]
                left = int(min(x_coords))
                top = int(min(y_coords))
                width = int(max(x_coords) - left)
                height = int(max(y_coords) - top)

                # Same 7 columns as the archives table, plus the job id
                page_batch.append((job_id, safe_book_id, str(page_num), text_cleaned, left, top, width, height))

        if page_batch:
            cursor.executemany(
                "INSERT INTO staging_rows (job_id, book_id, page_number, word, left, top, width, height) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                page_batch
            )
            conn.commit()
            total_inserted += len(page_batch)
            print(f"  [DB Ingested] Page {page_num}: {len(page_batch)} word entries inserted.")
            # --- NEW: SECURE GPU VRAM FLUSH ---
        # Destroys large tensors and prevents Out-Of-Memory (OOM) crashes!
        import gc
        try:
            del processed_img
            del result
            del page_batch
        except Exception:
            pass
        
        gc.collect() # Force Python to empty the trash
        
        try:
            import paddle
            paddle.device.cuda.empty_cache() # Force NVIDIA GPU to release VRAM
        except Exception:
            pass
        # ----------------------------------
    conn.close()
    update_progress(status_file, f"Complete! Indexed {total_inserted} words.", 100)
    print(f"\n[PDF Processor SUCCESS] Book '{safe_book_id}' completely processed! Total rows: {total_inserted}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Process uploaded PDF into images & FTS5 database entries.")
    parser.add_argument("--pdf-path", required=True, help="Path to raw uploaded PDF file")
    parser.add_argument("--book-id", required=True, help="Unique identifier/title for the book")
    parser.add_argument("--status-file", required=False, default="", help="Path to JSON file for progress tracking")
    parser.add_argument("--job-id", required=True, help="Upload job id; rows are staged under it")
    parser.add_argument("--output-dir", required=True, help="Staging folder for page images (inside tmp_payloads)")
    args = parser.parse_args()

    process_pdf(args.pdf_path, args.book_id, args.status_file, args.job_id, args.output_dir)