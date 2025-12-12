import os
import re
import json
import uuid
import hashlib
import sqlite3
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import FastAPI, UploadFile, File, Form
from fastapi.responses import HTMLResponse, JSONResponse
from minio import Minio
from minio.error import S3Error
from PIL import Image, ExifTags

DB_PATH = os.getenv("DB_PATH", "photos.db")

MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "localhost:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_SECURE = os.getenv("MINIO_SECURE", "0") == "1"
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "photos")
PRESIGN_MINUTES = int(os.getenv("PRESIGN_MINUTES", "15"))

app = FastAPI()

minio_client = Minio(
    MINIO_ENDPOINT,
    access_key=MINIO_ACCESS_KEY,
    secret_key=MINIO_SECRET_KEY,
    secure=MINIO_SECURE,
)

def db_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = db_conn()
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS photos (
        id TEXT PRIMARY KEY,
        object_key TEXT NOT NULL,
        bucket TEXT NOT NULL,
        original_filename TEXT NOT NULL,
        content_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        title TEXT,
        description TEXT,
        tags TEXT,
        exif_json TEXT,
        created_at_utc TEXT NOT NULL
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_photos_created ON photos(created_at_utc)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_photos_tags ON photos(tags)")
    conn.commit()
    conn.close()

def ensure_bucket():
    if not minio_client.bucket_exists(MINIO_BUCKET):
        minio_client.make_bucket(MINIO_BUCKET)

def safe_ext(filename: str) -> str:
    m = re.search(r"\.([A-Za-z0-9]+)$", filename or "")
    if not m:
        return ""
    ext = m.group(1).lower()
    if ext in ["jpg", "jpeg", "png", "webp", "gif"]:
        return "." + ext
    return ""

def extract_exif(file_path: str) -> dict:
    try:
        img = Image.open(file_path)
        raw = getattr(img, "_getexif", None)
        if not raw:
            return {}
        raw_exif = raw()
        if not raw_exif:
            return {}

        tag_map = {v: k for k, v in ExifTags.TAGS.items()}

        def get_tag(name: str):
            key = tag_map.get(name)
            if not key:
                return None
            return raw_exif.get(key)

        exif_data = {
            "DateTimeOriginal": get_tag("DateTimeOriginal"),
            "Make": get_tag("Make"),
            "Model": get_tag("Model"),
            "Software": get_tag("Software"),
        }
        return {k: v for k, v in exif_data.items() if v is not None}
    except Exception:
        return {}

def presigned_get(bucket: str, object_key: str) -> str:
    return minio_client.presigned_get_object(
        bucket,
        object_key,
        expires=timedelta(minutes=PRESIGN_MINUTES),
    )

@app.on_event("startup")
def on_startup():
    init_db()
    ensure_bucket()

@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse(INDEX_HTML)

@app.post("/api/upload")
async def upload_photo(
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    tags: Optional[str] = Form(None),
):
    if not file.content_type or not file.content_type.startswith("image/"):
        return JSONResponse({"ok": False, "error": "File harus gambar (image/*)."}, status_code=400)

    photo_id = str(uuid.uuid4())
    ext = safe_ext(file.filename)
    object_key = f"{datetime.now(timezone.utc).strftime('%Y/%m/%d')}/{photo_id}{ext}"

    tmp_path = f"tmp_{photo_id}{ext if ext else ''}"
    sha = hashlib.sha256()
    size = 0

    with open(tmp_path, "wb") as f:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            sha.update(chunk)
            size += len(chunk)

    exif_dict = extract_exif(tmp_path)

    try:
        with open(tmp_path, "rb") as data:
            minio_client.put_object(
                MINIO_BUCKET,
                object_key,
                data,
                length=size,
                content_type=file.content_type,
                metadata={
                    "x-amz-meta-title": (title or "")[:200],
                    "x-amz-meta-tags": (tags or "")[:500],
                },
            )
    except S3Error as e:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        return JSONResponse({"ok": False, "error": f"Upload ke MinIO gagal: {str(e)}"}, status_code=500)

    try:
        os.remove(tmp_path)
    except Exception:
        pass

    conn = db_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO photos
        (id, object_key, bucket, original_filename, content_type, size_bytes, sha256, title, description, tags, exif_json, created_at_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            photo_id,
            object_key,
            MINIO_BUCKET,
            file.filename or "",
            file.content_type,
            size,
            sha.hexdigest(),
            title,
            description,
            tags,
            json.dumps(exif_dict, ensure_ascii=False),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    conn.close()

    url = presigned_get(MINIO_BUCKET, object_key)
    return {"ok": True, "id": photo_id, "url": url, "exif": exif_dict}

@app.get("/api/photos")
def list_photos(q: Optional[str] = None, tag: Optional[str] = None, limit: int = 30, offset: int = 0):
    limit = max(1, min(limit, 100))
    offset = max(0, offset)

    where = []
    params = []

    if q:
        like = f"%{q.strip()}%"
        where.append("(title LIKE ? OR description LIKE ? OR tags LIKE ? OR original_filename LIKE ?)")
        params.extend([like, like, like, like])

    if tag:
        like_tag = f"%{tag.strip()}%"
        where.append("(tags LIKE ?)")
        params.append(like_tag)

    sql = """
    SELECT id, object_key, bucket, original_filename, title, description, tags, created_at_utc
    FROM photos
    """
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at_utc DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    conn = db_conn()
    cur = conn.cursor()
    rows = cur.execute(sql, params).fetchall()
    conn.close()

    items = []
    for r in rows:
        url = presigned_get(r["bucket"], r["object_key"])
        items.append({
            "id": r["id"],
            "title": r["title"],
            "description": r["description"],
            "tags": r["tags"],
            "original_filename": r["original_filename"],
            "created_at_utc": r["created_at_utc"],
            "url": url,
        })

    return {"ok": True, "items": items}

INDEX_HTML = r"""
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>MinIO Photo Uploader</title>
  <style>
    body { font-family: Arial, sans-serif; max-width: 1000px; margin: 24px auto; padding: 0 12px; }
    .row { display: flex; gap: 12px; flex-wrap: wrap; }
    input, textarea, button { padding: 10px; font-size: 14px; }
    input[type="text"] { width: 260px; }
    textarea { width: 540px; height: 70px; }
    .card { border: 1px solid #ddd; border-radius: 10px; padding: 12px; margin-top: 12px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; margin-top: 12px; }
    .item { border: 1px solid #eee; border-radius: 10px; padding: 10px; }
    img { width: 100%; height: 180px; object-fit: cover; border-radius: 8px; background: #f5f5f5; }
    .meta { margin-top: 8px; font-size: 13px; }
    .muted { color: #666; }
  </style>
</head>
<body>
  <h2>Upload Foto ke MinIO, Metadata, Pencarian</h2>

  <div class="card">
    <h3>Upload</h3>
    <form id="uploadForm">
      <div class="row">
        <input type="file" id="file" name="file" accept="image/*" required />
        <input type="text" id="title" name="title" placeholder="Judul" />
        <input type="text" id="tags" name="tags" placeholder="Tag, pisahkan dengan koma" />
      </div>
      <div style="margin-top: 10px;">
        <textarea id="description" name="description" placeholder="Deskripsi"></textarea>
      </div>
      <div style="margin-top: 10px;">
        <button type="submit">Upload</button>
        <span id="uploadStatus" class="muted" style="margin-left: 10px;"></span>
      </div>
    </form>
  </div>

  <div class="card">
    <h3>Pencarian</h3>
    <div class="row">
      <input type="text" id="q" placeholder="Cari judul, deskripsi, tag, nama file" />
      <input type="text" id="tag" placeholder="Filter tag" />
      <button id="btnSearch">Cari</button>
      <button id="btnRefresh">Muat terbaru</button>
      <span id="searchStatus" class="muted"></span>
    </div>
    <div id="grid" class="grid"></div>
  </div>

<script>
async function fetchPhotos(params = {}) {
  const url = new URL('/api/photos', window.location.origin);
  for (const k of Object.keys(params)) {
    const v = params[k];
    if (v !== undefined && v !== null && String(v).trim() !== '') {
      url.searchParams.set(k, v);
    }
  }
  const res = await fetch(url.toString());
  return await res.json();
}

function render(items) {
  const grid = document.getElementById('grid');
  grid.innerHTML = '';
  for (const it of items) {
    const el = document.createElement('div');
    el.className = 'item';
    el.innerHTML = `
      <img src="${it.url}" alt="">
      <div class="meta">
        <div><b>${it.title ? it.title : '(tanpa judul)'}</b></div>
        <div class="muted">${it.original_filename}</div>
        <div class="muted">${it.tags ? it.tags : ''}</div>
        <div class="muted">${new Date(it.created_at_utc).toLocaleString()}</div>
      </div>
    `;
    grid.appendChild(el);
  }
}

async function refresh() {
  document.getElementById('searchStatus').textContent = 'Memuat...';
  const data = await fetchPhotos({ limit: 30, offset: 0 });
  if (data.ok) {
    render(data.items);
    document.getElementById('searchStatus').textContent = 'Total tampil: ' + data.items.length;
  } else {
    document.getElementById('searchStatus').textContent = 'Gagal memuat';
  }
}

document.getElementById('btnRefresh').addEventListener('click', refresh);

document.getElementById('btnSearch').addEventListener('click', async () => {
  const q = document.getElementById('q').value;
  const tag = document.getElementById('tag').value;
  document.getElementById('searchStatus').textContent = 'Mencari...';
  const data = await fetchPhotos({ q, tag, limit: 60, offset: 0 });
  if (data.ok) {
    render(data.items);
    document.getElementById('searchStatus').textContent = 'Hasil: ' + data.items.length;
  } else {
    document.getElementById('searchStatus').textContent = 'Gagal mencari';
  }
});

document.getElementById('uploadForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const status = document.getElementById('uploadStatus');
  status.textContent = 'Mengupload...';

  const fd = new FormData();
  fd.append('file', document.getElementById('file').files[0]);
  fd.append('title', document.getElementById('title').value);
  fd.append('tags', document.getElementById('tags').value);
  fd.append('description', document.getElementById('description').value);

  const res = await fetch('/api/upload', { method: 'POST', body: fd });
  const data = await res.json();
  if (data.ok) {
    status.textContent = 'Upload sukses';
    document.getElementById('uploadForm').reset();
    await refresh();
  } else {
    status.textContent = 'Upload gagal: ' + (data.error || 'unknown');
  }
});

refresh();
</script>
</body>
</html>
"""
