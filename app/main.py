import os
import json
import uuid
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from .storage import upload_bytes
from .utils import redact_text, is_valid_phone
from dotenv import load_dotenv
load_dotenv()

logger = logging.getLogger("app")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

app = FastAPI()
templates = Jinja2Templates(directory="app/templates")

RAW_BUCKET = os.getenv("GCS_RAW_BUCKET", "your-raw-data-bucket")
PROCESSED_BUCKET = os.getenv("GCS_PROCESSED_BUCKET", "your-processed-data-bucket")
GCP_PROJECT_ID = os.getenv("GCP_PROJECT_ID")
SERVICE_ACCOUNT_EMAIL = os.getenv("SERVICE_ACCOUNT_EMAIL")
LOCAL_MODE_ENV_VALUE = os.getenv("LOCAL_MODE", "false")
LOCAL_MODE = LOCAL_MODE_ENV_VALUE.lower() == "true"

logger.info("=" * 60)
logger.info("Initializing application")
logger.info(f"LOCAL_MODE: '{LOCAL_MODE_ENV_VALUE}' -> {LOCAL_MODE}")
logger.info(f"RAW_BUCKET: {RAW_BUCKET}")
logger.info(f"PROCESSED_BUCKET: {PROCESSED_BUCKET}")
logger.info("=" * 60)


def save_local(path: str, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    logger.info(f"Saved locally: {path} ({len(data)} bytes)")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    logger.info("Rendering index.html")
    return templates.TemplateResponse("index.html", {"request": request})


@app.post("/upload")
async def upload(
    request: Request,
    file: UploadFile = File(...),
    name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(...),
):
    upload_id = uuid.uuid4().hex
    ts = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    safe_name = Path(file.filename).name

    logger.info(f"Upload started: id={upload_id}, file={safe_name}, mode={'LOCAL' if LOCAL_MODE else 'GCS'}")

    raw_key = f"raw/{upload_id}/{ts}-{safe_name}"
    meta_key = f"raw/{upload_id}/{ts}-{Path(safe_name).stem}.json"
    processed_key = f"processed/{upload_id}/{ts}-redacted-{safe_name}"

    metadata = {
        "upload_id": upload_id,
        "name": name,
        "email": email,
        "phone": phone,
        "filename": safe_name,
        "uploaded_utc": ts,
        "phone_valid": is_valid_phone(phone),
        "raw_key": raw_key,
        "processed_key": processed_key,
    }

    try:
        content = await file.read()
        logger.info(f"File read successfully ({len(content)} bytes)")
    except Exception:
        logger.exception("Failed to read uploaded file")
        raise HTTPException(status_code=400, detail="Failed to read file")

    uploaded_items = []

    try:
        # 1. Raw file upload
        logger.info("Uploading raw file...")
        if LOCAL_MODE:
            local_raw = f"uploads/{raw_key}"
            save_local(local_raw, content)
            uploaded_items.append(("local", local_raw))
        else:
            upload_bytes(bucket=RAW_BUCKET, blob_name=raw_key, data=content, content_type=file.content_type or "application/octet-stream")
            uploaded_items.append(("gcs", RAW_BUCKET, raw_key))
            logger.info(f"Uploaded raw file to GCS: {RAW_BUCKET}/{raw_key}")

        # 2. Metadata upload
        logger.info("Uploading metadata...")
        meta_bytes = json.dumps(metadata, indent=2).encode("utf-8")
        if LOCAL_MODE:
            local_meta = f"uploads/{meta_key}"
            save_local(local_meta, meta_bytes)
            uploaded_items.append(("local", local_meta))
        else:
            upload_bytes(bucket=RAW_BUCKET, blob_name=meta_key, data=meta_bytes, content_type="application/json")
            uploaded_items.append(("gcs", RAW_BUCKET, meta_key))
            logger.info(f"Uploaded metadata JSON to GCS: {RAW_BUCKET}/{meta_key}")

        # 3. Processing file
        logger.info("Starting file processing...")
        if safe_name.lower().endswith(".csv"):
            from io import StringIO, BytesIO
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    text = content.decode("latin-1")
                except Exception:
                    logger.exception("Unable to decode CSV file")
                    raise HTTPException(status_code=400, detail="Unable to decode CSV file")

            chunk_size = 10000
            csv_buffer = BytesIO()
            first_chunk = True

            try:
                for i, chunk in enumerate(pd.read_csv(StringIO(text), chunksize=chunk_size)):
                    logger.info(f"Processing CSV chunk {i + 1}")
                    for col in chunk.columns:
                        chunk[col] = chunk[col].astype(str).map(redact_text)
                    chunk.to_csv(csv_buffer, index=False, header=first_chunk, encoding="utf-8")
                    first_chunk = False
            except pd.errors.ParserError as e:
                logger.exception("CSV parse error")
                raise HTTPException(status_code=400, detail=f"CSV parse error: {e}")

            processed_bytes = csv_buffer.getvalue()
            processed_content_type = "text/csv"
            logger.info(f"CSV processed successfully ({len(processed_bytes)} bytes)")
        else:
            logger.info("Processing text file for redaction")
            redacted = redact_text(content.decode("utf-8", errors="ignore"))
            processed_bytes = redacted.encode("utf-8")
            processed_content_type = "text/plain"
            logger.info(f"Text file redacted successfully ({len(processed_bytes)} bytes)")

        # 4. Save processed output
        logger.info("Uploading processed file...")
        if LOCAL_MODE:
            local_processed = f"uploads/{processed_key}"
            save_local(local_processed, processed_bytes)
            uploaded_items.append(("local", local_processed))
        else:
            upload_bytes(bucket=PROCESSED_BUCKET, blob_name=processed_key, data=processed_bytes, content_type=processed_content_type)
            uploaded_items.append(("gcs", PROCESSED_BUCKET, processed_key))
            logger.info(f"Uploaded processed file to GCS: {PROCESSED_BUCKET}/{processed_key}")

        # 5. Generate signed URL
        processed_url = None
        if not LOCAL_MODE:
            try:
                from google.cloud import storage
                client = storage.Client(project=GCP_PROJECT_ID) if GCP_PROJECT_ID else storage.Client()
                bucket = client.bucket(PROCESSED_BUCKET)
                blob = bucket.blob(processed_key)
                processed_url = blob.generate_signed_url(
                    version="v4",
                    expiration=timedelta(minutes=10),
                    method="GET",
                )
                logger.info("Generated signed URL for processed file (10 min expiry)")
            except Exception:
                logger.exception("Failed to generate signed URL")

    except Exception as exc:
        logger.exception(f"Upload or processing failed for upload_id={upload_id}")
        for item in reversed(uploaded_items):
            try:
                if item[0] == "local":
                    os.remove(item[1])
                    logger.info(f"Rolled back local file: {item[1]}")
                else:
                    _, bucket, key = item
                    from google.cloud import storage
                    client = storage.Client(project=GCP_PROJECT_ID) if GCP_PROJECT_ID else storage.Client()
                    b = client.bucket(bucket)
                    b.blob(key).delete()
                    logger.info(f"Rolled back GCS file: {bucket}/{key}")
            except Exception:
                logger.exception("Rollback failed for item")

        raise HTTPException(status_code=500, detail="Processing/upload failed")

    logger.info(f"Upload completed successfully: id={upload_id}, processed_url={'available' if processed_url else 'none'}")

    return templates.TemplateResponse("success.html", {
        "request": request,
        "raw_key": raw_key,
        "meta_key": meta_key,
        "processed_key": processed_key,
        "raw_bucket": RAW_BUCKET if not LOCAL_MODE else "LOCAL_UPLOADS/raw",
        "processed_bucket": PROCESSED_BUCKET if not LOCAL_MODE else "LOCAL_UPLOADS/processed",
        "processed_url": processed_url
    })
