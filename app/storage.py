import os
from google.cloud import storage

def _ensure_service_account_file():
    creds = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not creds:
        return
    creds_str = creds.strip()
    if creds_str.startswith("{") and "private_key" in creds_str:
        tmp_path = "/tmp/sa-key.json"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(creds_str)
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = tmp_path

def gcs_client():
    _ensure_service_account_file()
    project_id = os.getenv("GCP_PROJECT_ID")
    return storage.Client(project=project_id)

def upload_bytes(bucket: str, blob_name: str, data: bytes, content_type: str = "application/octet-stream"):
    client = gcs_client()
    bucket_ref = client.bucket(bucket)
    blob = bucket_ref.blob(blob_name)
    blob.upload_from_string(data, content_type=content_type)
    return f"gs://{bucket}/{blob_name}"
