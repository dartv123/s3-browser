"""S3 Drive: a Google Drive-style web UI for S3 buckets.

Configuration (environment variables, or a .env file next to this script). Everything is optional:

  S3_BUCKET          bucket opened by default (any bucket can also be opened from the UI / URL)
  AWS_REGION         region fallback for the server's credentials
  S3_ENDPOINT_URL    custom endpoint for MinIO / R2 / Wasabi etc., used with the server's credentials
  S3_ROOT_PREFIX     restrict the default bucket to a sub-path, e.g. "team/"
  ALLOWED_BUCKETS    comma-separated buckets the server's credentials may open (empty = any)
  APP_USERNAME / APP_PASSWORD   enable HTTP basic auth (recommended if exposed)
  HOST / PORT        bind address (default 127.0.0.1:8080)

Credentials:
  * Server credentials are used only when explicitly configured: AWS_ACCESS_KEY_ID +
    AWS_SECRET_ACCESS_KEY, or AWS_PROFILE, or SERVER_CREDENTIALS=auto (default boto3 chain,
    e.g. an EC2/ECS IAM role). A stray ~/.aws/credentials is never picked up silently.
  * Otherwise the UI asks for credentials, keeps them in the browser's localStorage, and sends
    them with each API request in headers. The server holds them in memory only.
"""

import hashlib
import io
import ipaddress
import mimetypes
import os
import re
import secrets
import threading
import time
import zipfile
from dataclasses import dataclass
from functools import wraps
from typing import Optional
from urllib.parse import quote, urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv
from flask import Flask, Response, abort, g, jsonify, render_template, request, stream_with_context

# Read settings from .env next to this file (real environment variables take precedence)
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))


def env(name, default=None):
    v = os.environ.get(name, "").strip()
    return v or default


DEFAULT_BUCKET = env("S3_BUCKET")
DEFAULT_REGION = env("AWS_REGION")
DEFAULT_ENDPOINT = env("S3_ENDPOINT_URL")
ROOT = (env("S3_ROOT_PREFIX", "") or "").strip("/")
ROOT = ROOT + "/" if ROOT else ""
ALLOWED_BUCKETS = {b.strip() for b in (env("ALLOWED_BUCKETS", "") or "").split(",") if b.strip()}
DIRECT_LINKS = (env("DIRECT_LINKS", "1") or "1").lower() not in ("0", "false", "no", "off")
DIRECT_LINK_SECONDS = int(env("DIRECT_LINK_HOURS", "6")) * 3600
ZIP_LIMIT = int(env("ZIP_LIMIT_MB", "1024")) * 1024 * 1024
USERNAME = env("APP_USERNAME")
PASSWORD = env("APP_PASSWORD")
MAX_SHARE_SECONDS = 7 * 24 * 3600  # SigV4 presigned URL limit

SERVER_CREDS = bool(
    (env("AWS_ACCESS_KEY_ID") and env("AWS_SECRET_ACCESS_KEY"))
    or env("AWS_PROFILE")
    or (env("SERVER_CREDENTIALS", "") or "").lower() in ("auto", "1", "true", "yes")
)
SERVER_SESSION = boto3.Session() if SERVER_CREDS else None

BOTO_CONFIG = Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"},
                     connect_timeout=10, read_timeout=60)
BUCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,61}[A-Za-z0-9]$")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = None  # allow large uploads


# ---------------------------------------------------------------- errors

class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@app.errorhandler(ApiError)
def handle_api_error(e):
    return jsonify(error=e.message, code=e.code), e.status


CLIENT_ERRORS = {
    "NoSuchKey": (404, "not_found", "File not found"),
    "404": (404, "not_found", "File not found"),
    "NoSuchBucket": (404, "no_such_bucket", "That bucket doesn't exist"),
    "AccessDenied": (403, "access_denied", None),
    "403": (403, "access_denied", "Access denied"),
    "AllAccessDisabled": (403, "access_denied", None),
    "InvalidAccessKeyId": (401, "bad_creds", "The access key ID isn't valid"),
    "SignatureDoesNotMatch": (401, "bad_creds", "The secret access key is wrong"),
    "ExpiredToken": (401, "bad_creds", "The session token has expired"),
    "InvalidToken": (401, "bad_creds", "The session token isn't valid"),
    "PermanentRedirect": (400, "wrong_region", "The bucket is in a different region"),
}


@app.errorhandler(ClientError)
def handle_client_error(e):
    err = e.response.get("Error", {})
    code, msg = err.get("Code", "Error"), err.get("Message") or str(e)
    status, slug, friendly = CLIENT_ERRORS.get(code, (500, "s3_error", None))
    return jsonify(error=friendly or f"{code}: {msg}", code=slug), status


@app.errorhandler(BotoCoreError)
def handle_botocore_error(e):
    return jsonify(error=f"Couldn't reach S3: {e}", code="connection"), 502


@app.errorhandler(400)
def handle_bad_request(e):
    return jsonify(error=e.description, code="bad_request"), 400


# ---------------------------------------------------------------- connections

@dataclass(frozen=True)
class Conn:
    """Who we talk to S3 as. key_id None means the server's own credentials."""
    key_id: Optional[str]
    secret: Optional[str] = None
    token: Optional[str] = None
    region: Optional[str] = None
    endpoint: Optional[str] = None

    @property
    def cache_id(self):
        h = hashlib.sha256(f"{self.key_id}\0{self.secret}\0{self.token}".encode()).hexdigest()
        return (h, self.region, self.endpoint)

    @property
    def temporary(self):
        if self.key_id:
            return bool(self.token)
        try:
            c = SERVER_SESSION.get_credentials()
            return bool(c and c.token)
        except Exception:
            return False


@dataclass
class Ctx:
    s3: object
    bucket: str
    root: str
    conn: Conn
    region: str


_clients = {}
_clients_lock = threading.Lock()
CLIENT_TTL = 3600


def _new_client(conn: Conn, region, endpoint):
    with _clients_lock:  # boto3 sessions aren't thread-safe when creating clients
        if conn.key_id:
            session = boto3.Session(aws_access_key_id=conn.key_id, aws_secret_access_key=conn.secret,
                                    aws_session_token=conn.token)
        else:
            session = SERVER_SESSION
        return session.client("s3", region_name=region, endpoint_url=endpoint, config=BOTO_CONFIG)


def client_for(conn: Conn, bucket: str):
    """Return (client, region) for this bucket, pinned to its regional endpoint on AWS."""
    key = (conn.cache_id, bucket)
    now = time.time()
    hit = _clients.get(key)
    if hit and hit[2] > now:
        return hit[0], hit[1]
    if conn.endpoint:
        region = conn.region or "us-east-1"
        cl = _new_client(conn, region, conn.endpoint)
    else:
        # Pin to the bucket's own regional endpoint. Otherwise boto3 may presign links against the
        # global s3.amazonaws.com host, which rejects signatures for regions other than us-east-1.
        region = conn.region or "us-east-1"
        probe = _new_client(conn, region, None)
        try:
            region = probe.get_bucket_location(Bucket=bucket).get("LocationConstraint") or "us-east-1"
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            if code in ("NoSuchBucket", "InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "InvalidToken"):
                raise
            # No GetBucketLocation permission: S3 often still tells us the region in a header
            hdrs = e.response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
            region = hdrs.get("x-amz-bucket-region") or region
        cl = _new_client(conn, region, f"https://s3.{region}.amazonaws.com")
    with _clients_lock:
        if len(_clients) > 200:
            for k in [k for k, v in _clients.items() if v[2] <= now] or list(_clients)[:50]:
                _clients.pop(k, None)
        _clients[key] = (cl, region, now + CLIENT_TTL)
    return cl, region


BLOCKED_HOSTS = {"169.254.169.254", "fd00:ec2::254", "metadata.google.internal", "metadata", "100.100.100.200"}


def check_endpoint(url: str) -> str:
    """Endpoints typed into the browser: plain http(s) URLs only, and never cloud metadata services."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ApiError(400, "bad_endpoint", "Endpoint must be an http:// or https:// URL")
    host = u.hostname.lower()
    if host in BLOCKED_HOSTS:
        raise ApiError(400, "bad_endpoint", "That endpoint isn't allowed")
    try:
        if ipaddress.ip_address(host).is_link_local:
            raise ApiError(400, "bad_endpoint", "That endpoint isn't allowed")
    except ValueError:
        pass
    return url.rstrip("/")


def conn_from_headers() -> Conn:
    h = request.headers
    key_id, secret = (h.get("X-AWS-Access-Key-Id") or "").strip(), (h.get("X-AWS-Secret-Access-Key") or "").strip()
    if key_id and secret:
        endpoint = (h.get("X-S3-Endpoint") or "").strip()
        return Conn(key_id, secret, (h.get("X-AWS-Session-Token") or "").strip() or None,
                    (h.get("X-S3-Region") or "").strip() or None, check_endpoint(endpoint) if endpoint else None)
    if SERVER_CREDS:
        return Conn(None, region=DEFAULT_REGION, endpoint=DEFAULT_ENDPOINT)
    raise ApiError(401, "no_creds", "Enter your AWS credentials to connect")


def make_ctx(conn: Conn, bucket: str) -> Ctx:
    if not bucket:
        raise ApiError(400, "no_bucket", "Choose a bucket to open")
    if not BUCKET_RE.match(bucket):
        raise ApiError(400, "bad_bucket", "That isn't a valid bucket name")
    if conn.key_id is None and ALLOWED_BUCKETS and bucket not in ALLOWED_BUCKETS:
        raise ApiError(403, "bucket_not_allowed", f"This server isn't allowed to open “{bucket}”")
    s3, region = client_for(conn, bucket)
    root = ROOT if bucket == DEFAULT_BUCKET and conn.key_id is None else ""
    return Ctx(s3, bucket, root, conn, region)


def ctx() -> Ctx:
    """The S3 context for this request: from a ticket (?t=) or from request headers."""
    if "ctx" not in g:
        token = request.args.get("t")
        if token:
            t = TICKETS.get(token)
            if not t or t[0] < time.time():
                raise ApiError(410, "expired", "This link has expired. Reload the page and try again.")
            g.ticket = t[3]
            g.ctx = make_ctx(t[1], t[2])
        else:
            bucket = (request.headers.get("X-S3-Bucket") or DEFAULT_BUCKET or "").strip()
            g.ctx = make_ctx(conn_from_headers(), bucket)
    return g.ctx


# Short-lived tickets let <video>, <img> and plain downloads (which can't send headers) reach
# proxied endpoints. They live in memory only: token -> (expires, conn, bucket, payload)
TICKETS = {}
_tickets_lock = threading.Lock()


def make_ticket(payload: dict, ttl: int) -> str:
    c = ctx()
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _tickets_lock:
        for k in [k for k, v in TICKETS.items() if v[0] < now]:
            TICKETS.pop(k, None)
        TICKETS[token] = (now + ttl, c.conn, c.bucket, payload)
    return token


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


def to_key(c: Ctx, path: str, folder: bool = False) -> str:
    p = clean_path(path)
    key = c.root + p
    if folder and p:
        key += "/"
    return key


def from_key(c: Ctx, key: str) -> str:
    return key[len(c.root):]


def iter_objects(c: Ctx, prefix: str):
    for page in c.s3.get_paginator("list_objects_v2").paginate(Bucket=c.bucket, Prefix=prefix):
        yield from page.get("Contents", [])


def delete_keys(c: Ctx, keys):
    keys = list(keys)
    for i in range(0, len(keys), 1000):
        chunk = keys[i:i + 1000]
        c.s3.delete_objects(Bucket=c.bucket, Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True})


def copy_object(c: Ctx, src: str, dst: str):
    c.s3.copy({"Bucket": c.bucket, "Key": src}, c.bucket, dst)  # managed copy handles >5GB


def content_disposition(name: str, inline: bool) -> str:
    kind = "inline" if inline else "attachment"
    fallback = name.encode("ascii", "ignore").decode().replace('"', "") or "download"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"


def guess_type(name: str):
    ctype, _ = mimetypes.guess_type(name)
    return ctype


UNSAFE_INLINE = ("text/html", "application/xhtml+xml", "image/svg+xml")


# ---------------------------------------------------------------- pages

@app.get("/")
@requires_auth
def index():
    return render_template("index.html")


# ---------------------------------------------------------------- API

@app.get("/api/config")
@requires_auth
def api_config():
    """What the UI needs before it can connect. Never returns secrets."""
    return jsonify(default_bucket=DEFAULT_BUCKET, server_creds=SERVER_CREDS,
                   allowed_buckets=sorted(ALLOWED_BUCKETS) or None, direct_links=DIRECT_LINKS)


@app.get("/api/check")
@requires_auth
def api_check():
    """Check that the current credentials can list the bucket."""
    c = ctx()
    c.s3.list_objects_v2(Bucket=c.bucket, Prefix=c.root, MaxKeys=1)
    return jsonify(ok=True, bucket=c.bucket, region=c.region, root=c.root,
                   creds="browser" if c.conn.key_id else "server")


@app.get("/api/list")
@requires_auth
def api_list():
    c = ctx()
    prefix = to_key(c, request.args.get("path", ""), folder=True)
    folders, files = [], []
    for page in c.s3.get_paginator("list_objects_v2").paginate(Bucket=c.bucket, Prefix=prefix, Delimiter="/"):
        for cp in page.get("CommonPrefixes", []):
            p = cp["Prefix"]
            folders.append({"name": p[len(prefix):].rstrip("/"), "path": from_key(c, p).rstrip("/")})
        for obj in page.get("Contents", []):
            if obj["Key"] == prefix:  # folder placeholder object
                continue
            files.append({
                "name": obj["Key"][len(prefix):],
                "path": from_key(c, obj["Key"]),
                "size": obj["Size"],
                "modified": obj["LastModified"].isoformat(),
            })
    return jsonify(bucket=c.bucket, root=c.root, folders=folders, files=files)


@app.get("/api/search")
@requires_auth
def api_search():
    c = ctx()
    q = (request.args.get("q") or "").strip().lower()
    if not q:
        return jsonify(bucket=c.bucket, root=c.root, folders=[], files=[])
    folders, files, seen = [], [], set()
    for obj in iter_objects(c, c.root):
        rel = from_key(c, obj["Key"])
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
    return jsonify(bucket=c.bucket, root=c.root, folders=folders[:200], files=files)


@app.post("/api/folder")
@requires_auth
def api_new_folder():
    c = ctx()
    data = request.get_json(force=True)
    name = clean_path(data.get("name", ""))
    if not name:
        abort(400, "Folder name required")
    key = to_key(c, f"{data.get('path', '')}/{name}", folder=True)
    c.s3.put_object(Bucket=c.bucket, Key=key, Body=b"")
    return jsonify(ok=True)


@app.post("/api/upload")
@requires_auth
def api_upload():
    c = ctx()
    base = clean_path(request.form.get("path", ""))
    uploaded = []
    files = request.files.getlist("files")
    relpaths = request.form.getlist("relpaths")  # relative paths for folder uploads
    for i, f in enumerate(files):
        rel = clean_path(relpaths[i] if i < len(relpaths) and relpaths[i] else f.filename)
        if not rel:
            continue
        key = to_key(c, f"{base}/{rel}")
        extra = {"ContentType": f.mimetype} if f.mimetype else {}
        c.s3.upload_fileobj(f.stream, c.bucket, key, ExtraArgs=extra)
        uploaded.append(from_key(c, key))
    return jsonify(uploaded=uploaded)


@app.post("/api/delete")
@requires_auth
def api_delete():
    c = ctx()
    data = request.get_json(force=True)
    keys = []
    for item in data.get("items", []):
        if item.get("folder"):
            keys += [o["Key"] for o in iter_objects(c, to_key(c, item["path"], folder=True))]
        else:
            keys.append(to_key(c, item["path"]))
    keys = [k for k in keys if k not in (c.root, "")]
    delete_keys(c, keys)
    return jsonify(deleted=len(keys))


@app.post("/api/move")
@requires_auth
def api_move():
    """Rename or move a file/folder. Body: {path, folder, dest} where dest is the new full path."""
    c = ctx()
    data = request.get_json(force=True)
    src_path, dst_path = clean_path(data.get("path", "")), clean_path(data.get("dest", ""))
    if not src_path or not dst_path:
        abort(400, "Source and destination required")
    if src_path == dst_path:
        return jsonify(ok=True)
    if data.get("folder"):
        src, dst = to_key(c, src_path, folder=True), to_key(c, dst_path, folder=True)
        if dst.startswith(src):
            abort(400, "Cannot move a folder into itself")
        moved = []
        for obj in iter_objects(c, src):
            copy_object(c, obj["Key"], dst + obj["Key"][len(src):])
            moved.append(obj["Key"])
        delete_keys(c, moved)
    else:
        src, dst = to_key(c, src_path), to_key(c, dst_path)
        copy_object(c, src, dst)
        c.s3.delete_object(Bucket=c.bucket, Key=src)
    return jsonify(ok=True)


@app.post("/api/links")
@requires_auth
def api_links():
    """URLs the browser can load directly (<img>, <video>, downloads) for a batch of files.

    With DIRECT_LINKS on these are short-lived presigned S3 URLs, so streaming and big downloads
    go straight to S3. Otherwise (and for HTML/SVG previews) they are ticket URLs proxied here.
    """
    c = ctx()
    data = request.get_json(force=True)
    inline = bool(data.get("inline"))
    urls = {}
    for raw in (data.get("paths") or [])[:500]:
        path = clean_path(raw)
        if not path:
            continue
        name = path.rsplit("/", 1)[-1]
        ctype = guess_type(name)
        if DIRECT_LINKS and not (inline and ctype in UNSAFE_INLINE):
            params = {"Bucket": c.bucket, "Key": to_key(c, path),
                      "ResponseContentDisposition": content_disposition(name, inline)}
            if inline and ctype and (ctype.split("/")[0] in ("video", "audio", "image") or ctype == "application/pdf"):
                # Files uploaded as application/octet-stream won't play inline; fix the type on the way out
                params["ResponseContentType"] = ctype
            urls[raw] = c.s3.generate_presigned_url("get_object", Params=params, ExpiresIn=DIRECT_LINK_SECONDS)
        else:
            urls[raw] = "api/file?t=" + make_ticket({"path": path, "inline": inline}, DIRECT_LINK_SECONDS)
    return jsonify(urls=urls, expires_in=DIRECT_LINK_SECONDS)


@app.get("/api/file")
@requires_auth
def api_file():
    """Stream a file through this server. Auth by ?t= ticket, or by headers with ?path= (for fetch())."""
    c = ctx()
    ticket = g.get("ticket")
    if ticket is not None:
        if "path" not in ticket:
            raise ApiError(400, "bad_ticket", "Wrong kind of link")
        path, inline = ticket["path"], ticket["inline"]
    else:
        path, inline = clean_path(request.args.get("path", "")), request.args.get("inline") == "1"
    if not path:
        abort(400, "Path required")
    name = path.rsplit("/", 1)[-1]
    params = {"Bucket": c.bucket, "Key": to_key(c, path)}
    rng = request.headers.get("Range")
    if rng:
        params["Range"] = rng  # lets <video> seek
    try:
        obj = c.s3.get_object(**params)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "InvalidRange":
            return Response(status=416, headers={"Content-Range": "bytes */*"})
        raise
    headers = {
        "Content-Disposition": content_disposition(name, inline),
        "Content-Length": str(obj["ContentLength"]),
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=60",
    }
    if "ContentRange" in obj:
        headers["Content-Range"] = obj["ContentRange"]
    ctype = obj.get("ContentType") or "application/octet-stream"
    if ctype in ("application/octet-stream", "binary/octet-stream") and guess_type(name):
        ctype = guess_type(name)
    if ctype in UNSAFE_INLINE:
        headers["Content-Security-Policy"] = "sandbox"  # don't run scripts from bucket content
    return Response(stream_with_context(obj["Body"].iter_chunks(1024 * 1024)),
                    status=206 if rng else 200, headers=headers, content_type=ctype)


@app.post("/api/zip-link")
@requires_auth
def api_zip_link():
    """Get a one-off download URL for a zip of folders/files (plain downloads can't send headers)."""
    data = request.get_json(force=True)
    payload = {"zip": True, "paths": [clean_path(p) for p in data.get("paths", [])][:1000],
               "folders": [clean_path(p) for p in data.get("folders", [])][:1000],
               "name": (data.get("name") or "download")[:200]}
    return jsonify(url="api/zip?t=" + make_ticket(payload, 300))


@app.get("/api/zip")
@requires_auth
def api_zip():
    """Download a folder (or several paths) as a zip. Needs a ticket from /api/zip-link."""
    c = ctx()
    t = g.get("ticket")
    if not t or not t.get("zip"):
        raise ApiError(400, "bad_ticket", "Use /api/zip-link to get a download link")
    folders = set(t["folders"])
    buf = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in t["paths"]:
            if p in folders:
                prefix = to_key(c, p, folder=True)
                base = p.rsplit("/", 1)[-1]
                for obj in iter_objects(c, prefix):
                    if obj["Key"].endswith("/"):
                        continue
                    total += obj["Size"]
                    if total > ZIP_LIMIT:
                        abort(400, "Selection too large to zip")
                    data = c.s3.get_object(Bucket=c.bucket, Key=obj["Key"])["Body"].read()
                    zf.writestr(f"{base}/{obj['Key'][len(prefix):]}", data)
            else:
                data = c.s3.get_object(Bucket=c.bucket, Key=to_key(c, p))["Body"].read()
                total += len(data)
                if total > ZIP_LIMIT:
                    abort(400, "Selection too large to zip")
                zf.writestr(p.rsplit("/", 1)[-1], data)
    return Response(buf.getvalue(), content_type="application/zip",
                    headers={"Content-Disposition": content_disposition(t["name"] + ".zip", False)})


@app.get("/api/details")
@requires_auth
def api_details():
    c = ctx()
    path = clean_path(request.args.get("path", ""))
    if request.args.get("folder") == "1" or not path:
        prefix = to_key(c, path, folder=True) if path else c.root
        files = folders = size = 0
        latest = None
        for obj in iter_objects(c, prefix):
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
                       uri=f"s3://{c.bucket}/{prefix}", region=c.region)
    key = to_key(c, path)
    h = c.s3.head_object(Bucket=c.bucket, Key=key)
    return jsonify(
        folder=False, path=path, size=h["ContentLength"], modified=h["LastModified"].isoformat(),
        content_type=h.get("ContentType"), etag=(h.get("ETag") or "").strip('"'),
        storage_class=h.get("StorageClass", "STANDARD"), version_id=h.get("VersionId"),
        encryption=h.get("ServerSideEncryption"), metadata=h.get("Metadata", {}),
        uri=f"s3://{c.bucket}/{key}", region=c.region,
    )


@app.post("/api/share")
@requires_auth
def api_share():
    """Create a time-limited public link (S3 presigned URL) for a file."""
    c = ctx()
    data = request.get_json(force=True)
    path = clean_path(data.get("path", ""))
    if not path:
        abort(400, "Path required")
    expires = max(60, min(int(data.get("expires", 86400)), MAX_SHARE_SECONDS))
    key = to_key(c, path)
    c.s3.head_object(Bucket=c.bucket, Key=key)  # 404 if missing
    params = {"Bucket": c.bucket, "Key": key,
              "ResponseContentDisposition": content_disposition(path.rsplit("/", 1)[-1], not data.get("download"))}
    url = c.s3.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)
    warning = None
    if c.conn.temporary:
        warning = ("These are temporary AWS credentials, so the link stops working "
                   "when they expire, possibly sooner than requested.")
    return jsonify(url=url, expires_in=expires, warning=warning)


@app.get("/api/usage")
@requires_auth
def api_usage():
    c = ctx()
    count = size = 0
    for obj in iter_objects(c, c.root):
        count += 1
        size += obj["Size"]
    return jsonify(objects=count, bytes=size)


if __name__ == "__main__":
    app.run(host=env("HOST", "127.0.0.1"), port=int(env("PORT", "8080")), threaded=True)
