"""S3 Drive — a Google Drive-style web UI for a single S3 bucket.

Configuration (environment variables, or a .env file next to this script):
  S3_BUCKET          (required) bucket to browse
  AWS_REGION         region of the bucket (optional)
  S3_ENDPOINT_URL    custom endpoint for MinIO / R2 / Wasabi etc. (optional)
  S3_ROOT_PREFIX     restrict the UI to a sub-path of the bucket, e.g. "team/" (optional)
  APP_USERNAME / APP_PASSWORD   enable HTTP basic auth (recommended if exposed)
  HOST / PORT        bind address (default 127.0.0.1:8080)

AWS credentials are picked up the normal boto3 way (env vars, ~/.aws, IAM role).
"""

import io
import mimetypes
import os
import secrets
import zipfile
from functools import wraps
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from dotenv import load_dotenv
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, stream_with_context

# Read settings from .env next to this file (real environment variables take precedence)
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BUCKET = os.environ.get("S3_BUCKET")
if not BUCKET:
    raise SystemExit("S3_BUCKET environment variable is required")

ROOT = os.environ.get("S3_ROOT_PREFIX", "").strip("/")
ROOT = ROOT + "/" if ROOT else ""
DIRECT_LINKS = os.environ.get("DIRECT_LINKS", "1").lower() not in ("0", "false", "no", "off")
DIRECT_LINK_SECONDS = int(os.environ.get("DIRECT_LINK_HOURS", "6")) * 3600
USERNAME = os.environ.get("APP_USERNAME")
PASSWORD = os.environ.get("APP_PASSWORD")

def make_client(region, endpoint):
    return boto3.client(
        "s3", region_name=region, endpoint_url=endpoint,
        config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"}),
    )


REGION = os.environ.get("AWS_REGION") or None
ENDPOINT = os.environ.get("S3_ENDPOINT_URL") or None
s3 = make_client(REGION, ENDPOINT)
if not ENDPOINT:
    # On AWS, pin the client to the bucket's own regional endpoint. Otherwise boto3 may
    # presign share links against the global s3.amazonaws.com host, which rejects
    # signatures for any region other than us-east-1.
    try:
        REGION = s3.get_bucket_location(Bucket=BUCKET).get("LocationConstraint") or "us-east-1"
    except ClientError:
        REGION = REGION or "us-east-1"  # no permission to look it up: trust AWS_REGION
    s3 = make_client(REGION, f"https://s3.{REGION}.amazonaws.com")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = None  # allow large uploads


# ---------------------------------------------------------------- helpers

def requires_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if USERNAME and PASSWORD:
            auth = request.authorization
            ok = (
                auth is not None
                and secrets.compare_digest(auth.username or "", USERNAME)
                and secrets.compare_digest(auth.password or "", PASSWORD)
            )
            if not ok:
                return Response("Authentication required", 401,
                                {"WWW-Authenticate": 'Basic realm="S3 Drive"'})
        return fn(*args, **kwargs)
    return wrapper


def clean_path(path: str) -> str:
    """Normalise a user-supplied relative path (no leading slash, no '..')."""
    parts = [p for p in (path or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        abort(400, "Invalid path")
    return "/".join(parts)


def to_key(path: str, folder: bool = False) -> str:
    p = clean_path(path)
    key = ROOT + p
    if folder and p:
        key += "/"
    return key


def from_key(key: str) -> str:
    return key[len(ROOT):]


def iter_objects(prefix: str):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
        yield from page.get("Contents", [])


def delete_keys(keys):
    keys = list(keys)
    for i in range(0, len(keys), 1000):
        chunk = keys[i:i + 1000]
        s3.delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True})


def copy_object(src: str, dst: str):
    s3.copy({"Bucket": BUCKET, "Key": src}, BUCKET, dst)  # managed copy handles >5GB


def content_disposition(name: str, inline: bool) -> str:
    kind = "inline" if inline else "attachment"
    fallback = name.encode("ascii", "ignore").decode().replace('"', "") or "download"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"


@app.errorhandler(ClientError)
def handle_client_error(e):
    code = e.response.get("Error", {}).get("Code", "Error")
    msg = e.response.get("Error", {}).get("Message", str(e))
    status = 404 if code in ("NoSuchKey", "404") else 403 if code in ("AccessDenied", "403") else 500
    if code in ("NoSuchKey", "404"):
        return jsonify(error="File not found"), 404
    return jsonify(error=f"{code}: {msg}"), status


@app.errorhandler(400)
def handle_bad_request(e):
    return jsonify(error=e.description), 400


# ---------------------------------------------------------------- pages

@app.get("/")
@requires_auth
def index():
    return render_template("index.html", bucket=BUCKET, root=ROOT)


# ---------------------------------------------------------------- API

@app.get("/api/list")
@requires_auth
def api_list():
    prefix = to_key(request.args.get("path", ""), folder=True)
    folders, files = [], []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix, Delimiter="/"):
        for cp in page.get("CommonPrefixes", []):
            p = cp["Prefix"]
            folders.append({"name": p[len(prefix):].rstrip("/"), "path": from_key(p).rstrip("/")})
        for obj in page.get("Contents", []):
            if obj["Key"] == prefix:  # folder placeholder object
                continue
            files.append({
                "name": obj["Key"][len(prefix):],
                "path": from_key(obj["Key"]),
                "size": obj["Size"],
                "modified": obj["LastModified"].isoformat(),
            })
    return jsonify(folders=folders, files=files)


@app.get("/api/search")
@requires_auth
def api_search():
    q = (request.args.get("q") or "").strip().lower()
    if not q:
        return jsonify(folders=[], files=[])
    folders, files, seen = [], [], set()
    for obj in iter_objects(ROOT):
        rel = from_key(obj["Key"])
        parts = rel.rstrip("/").split("/")
        # match folder names along the path
        for i, part in enumerate(parts[:-1] if not rel.endswith("/") else parts):
            fpath = "/".join(parts[: i + 1])
            if q in part.lower() and fpath not in seen:
                seen.add(fpath)
                folders.append({"name": part, "path": fpath})
        if not rel.endswith("/") and q in parts[-1].lower():
            files.append({"name": parts[-1], "path": rel, "size": obj["Size"],
                          "modified": obj["LastModified"].isoformat()})
        if len(files) >= 500:
            break
    return jsonify(folders=folders[:200], files=files)


@app.post("/api/folder")
@requires_auth
def api_new_folder():
    data = request.get_json(force=True)
    name = clean_path(data.get("name", ""))
    if not name:
        abort(400, "Folder name required")
    key = to_key(f"{data.get('path', '')}/{name}", folder=True)
    s3.put_object(Bucket=BUCKET, Key=key, Body=b"")
    return jsonify(ok=True)


@app.post("/api/upload")
@requires_auth
def api_upload():
    base = clean_path(request.form.get("path", ""))
    uploaded = []
    files = request.files.getlist("files")
    relpaths = request.form.getlist("relpaths")  # relative paths for folder uploads
    for i, f in enumerate(files):
        rel = clean_path(relpaths[i] if i < len(relpaths) and relpaths[i] else f.filename)
        if not rel:
            continue
        key = to_key(f"{base}/{rel}")
        extra = {"ContentType": f.mimetype} if f.mimetype else {}
        s3.upload_fileobj(f.stream, BUCKET, key, ExtraArgs=extra)
        uploaded.append(from_key(key))
    return jsonify(uploaded=uploaded)


@app.post("/api/delete")
@requires_auth
def api_delete():
    data = request.get_json(force=True)
    keys = []
    for item in data.get("items", []):
        if item.get("folder"):
            keys += [o["Key"] for o in iter_objects(to_key(item["path"], folder=True))]
        else:
            keys.append(to_key(item["path"]))
    if ROOT in keys or "" in keys:
        keys = [k for k in keys if k not in (ROOT, "")]
    delete_keys(keys)
    return jsonify(deleted=len(keys))


@app.post("/api/move")
@requires_auth
def api_move():
    """Rename or move a file/folder. Body: {path, folder, dest} where dest is the new full path."""
    data = request.get_json(force=True)
    src_path, dst_path = clean_path(data.get("path", "")), clean_path(data.get("dest", ""))
    if not src_path or not dst_path:
        abort(400, "Source and destination required")
    if src_path == dst_path:
        return jsonify(ok=True)
    if data.get("folder"):
        src, dst = to_key(src_path, folder=True), to_key(dst_path, folder=True)
        if dst.startswith(src):
            abort(400, "Cannot move a folder into itself")
        moved = []
        for obj in iter_objects(src):
            copy_object(obj["Key"], dst + obj["Key"][len(src):])
            moved.append(obj["Key"])
        delete_keys(moved)
    else:
        src, dst = to_key(src_path), to_key(dst_path)
        copy_object(src, dst)
        s3.delete_object(Bucket=BUCKET, Key=src)
    return jsonify(ok=True)


def guess_type(name: str):
    ctype, _ = mimetypes.guess_type(name)
    return ctype


@app.get("/api/file")
@requires_auth
def api_file():
    """Serve a file. ?inline=1 for in-browser preview, ?proxy=1 to force streaming through this server.

    By default (DIRECT_LINKS on) the browser is redirected to a short-lived presigned S3 URL, so
    video/audio streaming, seeking and large downloads go straight to S3 instead of through Python.
    """
    path = clean_path(request.args.get("path", ""))
    if not path:
        abort(400, "Path required")
    name = path.rsplit("/", 1)[-1]
    inline = request.args.get("inline") == "1"
    ctype_guess = guess_type(name)
    unsafe = ctype_guess in ("text/html", "application/xhtml+xml", "image/svg+xml")

    if DIRECT_LINKS and request.args.get("proxy") != "1" and not (inline and unsafe):
        params = {"Bucket": BUCKET, "Key": to_key(path),
                  "ResponseContentDisposition": content_disposition(name, inline)}
        if inline and ctype_guess and (ctype_guess.split("/")[0] in ("video", "audio", "image")
                                       or ctype_guess == "application/pdf"):
            # Files uploaded as application/octet-stream won't play inline; fix the type on the way out.
            params["ResponseContentType"] = ctype_guess
        url = s3.generate_presigned_url("get_object", Params=params, ExpiresIn=DIRECT_LINK_SECONDS)
        resp = redirect(url, 302)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    params = {"Bucket": BUCKET, "Key": to_key(path)}
    rng = request.headers.get("Range")
    if rng:
        params["Range"] = rng  # lets <video> seek
    try:
        obj = s3.get_object(**params)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "InvalidRange":
            return Response(status=416, headers={"Content-Range": "bytes */*"})
        raise
    body = obj["Body"]
    headers = {
        "Content-Disposition": content_disposition(path.rsplit("/", 1)[-1], request.args.get("inline") == "1"),
        "Content-Length": str(obj["ContentLength"]),
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=60",
    }
    if "ContentRange" in obj:
        headers["Content-Range"] = obj["ContentRange"]
    ctype = obj.get("ContentType") or "application/octet-stream"
    if ctype in ("application/octet-stream", "binary/octet-stream") and ctype_guess:
        ctype = ctype_guess
    if ctype in ("text/html", "application/xhtml+xml", "image/svg+xml"):
        headers["Content-Security-Policy"] = "sandbox"  # don't run scripts from bucket content
    return Response(stream_with_context(body.iter_chunks(1024 * 1024)),
                    status=206 if rng else 200, headers=headers, content_type=ctype)


@app.get("/api/zip")
@requires_auth
def api_zip():
    """Download a folder (or several paths) as a zip."""
    paths = request.args.getlist("path")
    folders = set(request.args.getlist("folder"))
    buf = io.BytesIO()
    total = 0
    limit = int(os.environ.get("ZIP_LIMIT_MB", "1024")) * 1024 * 1024
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in paths:
            p = clean_path(p)
            if p in folders:
                prefix = to_key(p, folder=True)
                base = p.rsplit("/", 1)[-1]
                for obj in iter_objects(prefix):
                    if obj["Key"].endswith("/"):
                        continue
                    total += obj["Size"]
                    if total > limit:
                        abort(400, "Selection too large to zip")
                    data = s3.get_object(Bucket=BUCKET, Key=obj["Key"])["Body"].read()
                    zf.writestr(f"{base}/{obj['Key'][len(prefix):]}", data)
            else:
                data = s3.get_object(Bucket=BUCKET, Key=to_key(p))["Body"].read()
                total += len(data)
                if total > limit:
                    abort(400, "Selection too large to zip")
                zf.writestr(p.rsplit("/", 1)[-1], data)
    name = (request.args.get("name") or "download") + ".zip"
    return Response(buf.getvalue(), content_type="application/zip",
                    headers={"Content-Disposition": content_disposition(name, False)})


@app.get("/api/details")
@requires_auth
def api_details():
    path = clean_path(request.args.get("path", ""))
    if request.args.get("folder") == "1" or not path:
        prefix = to_key(path, folder=True) if path else ROOT
        files = folders = size = 0
        latest = None
        for obj in iter_objects(prefix):
            if obj["Key"].endswith("/"):
                if obj["Key"] != prefix:
                    folders += 1
                continue
            files += 1
            size += obj["Size"]
            if latest is None or obj["LastModified"] > latest:
                latest = obj["LastModified"]
        return jsonify(folder=True, path=path, files=files, subfolders=folders, size=size,
                       modified=latest.isoformat() if latest else None,
                       uri=f"s3://{BUCKET}/{prefix}")
    key = to_key(path)
    h = s3.head_object(Bucket=BUCKET, Key=key)
    return jsonify(
        folder=False, path=path, size=h["ContentLength"], modified=h["LastModified"].isoformat(),
        content_type=h.get("ContentType"), etag=(h.get("ETag") or "").strip('"'),
        storage_class=h.get("StorageClass", "STANDARD"), version_id=h.get("VersionId"),
        encryption=h.get("ServerSideEncryption"), metadata=h.get("Metadata", {}),
        uri=f"s3://{BUCKET}/{key}",
    )


MAX_SHARE_SECONDS = 7 * 24 * 3600  # SigV4 presigned URL limit


@app.post("/api/share")
@requires_auth
def api_share():
    """Create a time-limited public link (S3 presigned URL) for a file."""
    data = request.get_json(force=True)
    path = clean_path(data.get("path", ""))
    if not path:
        abort(400, "Path required")
    expires = max(60, min(int(data.get("expires", 86400)), MAX_SHARE_SECONDS))
    key = to_key(path)
    s3.head_object(Bucket=BUCKET, Key=key)  # 404 if missing
    params = {"Bucket": BUCKET, "Key": key,
              "ResponseContentDisposition": content_disposition(path.rsplit("/", 1)[-1], not data.get("download"))}
    url = s3.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)
    warning = None
    try:
        creds = boto3.DEFAULT_SESSION.get_credentials() if boto3.DEFAULT_SESSION else None
        if creds and creds.token:
            warning = ("These are temporary AWS credentials, so the link stops working "
                       "when they expire, possibly sooner than requested.")
    except Exception:
        pass
    return jsonify(url=url, expires_in=expires, warning=warning)


@app.get("/api/usage")
@requires_auth
def api_usage():
    count = size = 0
    for obj in iter_objects(ROOT):
        count += 1
        size += obj["Size"]
    return jsonify(objects=count, bytes=size)


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8080")), threaded=True)
