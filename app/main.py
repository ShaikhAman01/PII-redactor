import os

import json

import uuid

import logging

from datetime import datetime, timedelta

from pathlib import Path

# NEW: Imports for Prisma and FastAPI lifespan

from contextlib import asynccontextmanager

from client import Prisma, register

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

# NEW: Instantiate and register the Prisma client

db = Prisma()

# NEW: Use a lifespan manager to connect/disconnect the DB

@asynccontextmanager

async def lifespan(app: FastAPI):

logger.info("Connecting to database...")

await db.connect()

yield

logger.info("Disconnecting from database...")

await db.disconnect()

# NEW: Pass the lifespan manager to the FastAPI app

app = FastAPI(lifespan=lifespan)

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

# (save_local function remains the same)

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

# NEW: Get the datetime object first for the DB

ts_dt = datetime.utcnow()

ts_str = ts_dt.strftime("%Y%m%d-%H%M%S")

safe_name = Path(file.filename).name

logger.info(f"Upload started: id={upload_id}, file={safe_name}, mode={'LOCAL' if LOCAL_MODE else 'GCS'}")

raw_key = f"raw/{upload_id}/{ts_str}-{safe_name}"

# REMOVED: meta_key is no longer needed

# meta_key = f"raw/{upload_id}/{ts_str}-{Path(safe_name).stem}.json"

processed_key = f"processed/{upload_id}/{ts_str}-redacted-{safe_name}"

# NEW: This data will be saved to Postgres

# Note that we are using the ts_dt (datetime object) for uploaded_utc

metadata_to_save = {

"upload_id": upload_id,

"name": name,

"email": email,

"phone": phone,

"filename": safe_name,

"uploaded_utc": ts_dt, # NEW: Use the datetime object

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

# 2. Metadata upload (REPLACED)

logger.info("Saving metadata to database...")

if LOCAL_MODE:

# In local mode, we'll just log it.

# You could also save to a local .json OR connect to your Neon DB.

# For simplicity, we'll assume LOCAL_MODE can also access the DB.

logger.info(f"LOCAL_MODE: Skipping DB insert, metadata: {metadata_to_save}")

# NEW: To actually save in local mode (if DATABASE_URL is set),

# just remove the if/else and run the code block below.

# For this example, we'll just log it.

# To make it write locally AND in production, remove the if LOCAL_MODE check.

pass

# NEW: Write to Postgres if not in local mode (or if you want local mode to write too)

if not LOCAL_MODE:

try:

# This is the database insert

await db.upload.create(data=metadata_to_save)

# NEW: Add the DB record to the rollback list

uploaded_items.append(("db", upload_id))

logger.info(f"Saved metadata to database for upload_id: {upload_id}")

except Exception:

logger.exception("Failed to write metadata to database")

# This will trigger the rollback logic below

raise HTTPException(status_code=500, detail="Failed to save metadata")

# 3. Processing file (No changes here)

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

# 4. Save processed output (No changes here)

logger.info("Uploading processed file...")

if LOCAL_MODE:

local_processed = f"uploads/{processed_key}"

save_local(local_processed, processed_bytes)

uploaded_items.append(("local", local_processed))

else:

upload_bytes(bucket=PROCESSED_BUCKET, blob_name=processed_key, data=processed_bytes, content_type=processed_content_type)

uploaded_items.append(("gcs", PROCESSED_BUCKET, processed_key))

logger.info(f"Uploaded processed file to GCS: {PROCESSED_BUCKET}/{processed_key}")

# 5. Generate signed URL (No changes here)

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

# NEW: The rollback logic now includes the database

for item in reversed(uploaded_items):

try:

if item[0] == "local":

os.remove(item[1])

logger.info(f"Rolled back local file: {item[1]}")

elif item[0] == "gcs":

_, bucket, key = item

from google.cloud import storage

client = storage.Client(project=GCP_PROJECT_ID) if GCP_PROJECT_ID else storage.Client()

b = client.bucket(bucket)

b.blob(key).delete()

logger.info(f"Rolled back GCS file: {bucket}/{key}")

# NEW: Rollback logic for the database

elif item[0] == "db":

db_upload_id = item[1]

await db.upload.delete(where={"upload_id": db_upload_id})

logger.info(f"Rolled back database record: {db_upload_id}")

except Exception:

logger.exception("Rollback failed for item")

raise HTTPException(status_code=500, detail="Processing/upload failed")

logger.info(f"Upload completed successfully: id={upload_id}, processed_url={'available' if processed_url else 'none'}")

return templates.TemplateResponse("success.html", {

"request": request,

"raw_key": raw_key,

# NEW: meta_key is no longer needed

# "meta_key": meta_key,

"processed_key": processed_key,

"raw_bucket": RAW_BUCKET if not LOCAL_MODE else "LOCAL_UPLOADS/raw",

"processed_bucket": PROCESSED_BUCKET if not LOCAL_MODE else "LOCAL_UPLOADS/processed",

"processed_url": processed_url

})