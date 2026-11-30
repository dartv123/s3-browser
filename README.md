# S3 Drive

A small Python web server that lets you browse and manage Amazon S3 buckets (or any S3-compatible storage) through a Google Drive-style interface.

It is a single Flask app (`app.py`) plus one HTML page (`templates/index.html`). There is no build step and no database.

## Features

- **Any bucket:** switch buckets from the sidebar. The bucket and folder are in the page address (`/#/my-bucket/photos/2024`), so you can bookmark them
- **Bring your own keys:** if the server has no AWS credentials, the page asks for them and keeps them in your browser
- **Browse** folders in list or grid view, sort by name, date or size, and filter by file type
- **Upload** files or whole folders with the New button or by dragging them onto the page, with a progress panel
- **Organise:** create folders, rename, move (drag onto a folder or the folder path), delete
- **Download** single files, or folders and multiple items as a zip
- **Preview** images, video, audio, PDFs and text/code files, with arrow keys for next/previous
- **Search** file and folder names across the whole bucket
- **Details panel** with size, dates, content type, storage class, ETag, S3 URI and custom metadata
- **Share links:** time-limited public links to a file (1 hour up to 7 days) that work without the server
- Light and dark themes, keyboard shortcuts, works on phones

## Requirements

- Python 3.9 or newer
- An S3 bucket and credentials that can access it (see [AWS permissions](#aws-permissions))

## Setup

1. **Get the code**

   ```bash
   git clone git@github.com:dartv123/s3-browser.git
   cd s3-browser
   ```

2. **Create a virtual environment and install dependencies**

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

   On Windows, use `.venv\Scripts\pip` and `.venv\Scripts\python` instead.

3. **Create your config file**

   ```bash
   cp .env.example .env
   ```

   Every setting is optional. You have two choices:

   - **Server credentials:** fill in `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and optionally `S3_BUCKET` (the bucket that opens first). Everyone using the page acts with these keys, so also set `ALLOWED_BUCKETS` and a login (see [Running it for other people](#running-it-for-other-people)).
   - **Browser credentials:** leave the keys empty. The page then asks each user for a bucket, region and access key when they first open it. See [Browser credentials](#browser-credentials).

   See [Configuration](#configuration) for every setting. `.env` is listed in `.gitignore`, so your credentials are never committed.

4. **Start the server**

   ```bash
   .venv/bin/python app.py
   ```

5. Open <http://127.0.0.1:8080> in your browser.

## Configuration

The server reads settings from `.env` in the project folder when it starts. Real environment variables take priority over the file, which is handy for Docker or systemd.

| Variable | Required | Default | What it does |
| --- | --- | --- | --- |
| `S3_BUCKET` | no | | Bucket that opens first. Any other bucket can be opened from the page |
| `AWS_ACCESS_KEY_ID` | no* | | Server's access key. Leave empty to have the page ask each user for theirs |
| `AWS_SECRET_ACCESS_KEY` | no* | | Server's secret key |
| `AWS_SESSION_TOKEN` | no | | Only for temporary credentials |
| `AWS_PROFILE` | no | | Use a named profile from `~/.aws` as the server's credentials |
| `SERVER_CREDENTIALS` | no | off | Set to `auto` to use the standard AWS credential chain, e.g. an EC2/ECS IAM role |
| `ALLOWED_BUCKETS` | no | any | Comma-separated buckets the **server's** credentials may open, e.g. `photos,backups`. Strongly recommended with server credentials |
| `AWS_REGION` | no | looked up | Region fallback. On AWS the server looks up each bucket's real region, so this is only used when that lookup isn't allowed |
| `S3_ENDPOINT_URL` | no | AWS | Endpoint for S3-compatible storage (see below), used with the server's credentials. Leave empty for AWS |
| `S3_ROOT_PREFIX` | no | whole bucket | Limit the `S3_BUCKET` bucket to one folder, e.g. `team/shared` |
| `HOST` | no | `127.0.0.1` | Address to listen on. Use `0.0.0.0` to allow other machines |
| `PORT` | no | `8080` | Port to listen on |
| `APP_USERNAME` / `APP_PASSWORD` | no | off | Turn on a login prompt (HTTP basic auth). Set both |
| `ZIP_LIMIT_MB` | no | `1024` | Largest total size allowed for a zip download |
| `DIRECT_LINKS` | no | `1` | Send previews and downloads straight from S3 instead of through the server. See [Large videos and downloads](#large-videos-and-downloads) |
| `DIRECT_LINK_HOURS` | no | `6` | How long those direct links stay valid. Raise it if people watch videos longer than this in one sitting |

\* The server only uses AWS credentials you configure on purpose: the two key lines, `AWS_PROFILE`, or `SERVER_CREDENTIALS=auto`. It never silently picks up a default profile in `~/.aws/credentials`, so your personal keys on the same machine aren't exposed through the page by accident.

### Browser credentials

When the server has no credentials of its own, the page shows a **Connect to S3** dialog asking for:

- bucket name
- region (optional on AWS, where it's looked up when the key is allowed to)
- access key ID and secret access key
- under *Advanced*: a session token for temporary credentials, and an endpoint URL for MinIO, R2 and others

How the keys are handled:

- They're saved in that browser's **localStorage**, so each person uses their own keys and nothing is stored on the server.
- The page sends them to the server in request headers on every call. The server uses them for that request and keeps them in memory only, never on disk or in logs.
- Anyone with access to that browser profile can read them, and so could any malicious script that got onto the page. **Use an IAM access key limited to the buckets you need** (see [AWS permissions](#aws-permissions)), never your main or admin keys.
- **Connection** in the sidebar (or the key icon at the top right) changes them, and **Forget saved keys** removes them from the browser.
- An endpoint URL typed into the page must be `http(s)://` and can't point at cloud metadata addresses such as `169.254.169.254`.

Even when the server has credentials, users can tick **Use my own AWS credentials** in the dialog to use theirs instead.

### Bucket in the address bar

The page address shows the bucket and folder, for example:

```
http://127.0.0.1:8080/#/my-bucket/photos/2024
http://127.0.0.1:8080/#/my-bucket?q=invoice      (search)
```

Change the bucket there, through **Open bucket…** in the sidebar, or by clicking a recently used bucket. The address alone grants nothing: whoever opens it still needs credentials that can read that bucket.

### S3-compatible storage

Set `S3_ENDPOINT_URL` and use that provider's keys:

| Provider | `S3_ENDPOINT_URL` | `AWS_REGION` |
| --- | --- | --- |
| MinIO | `http://localhost:9000` (your server) | `us-east-1` |
| Cloudflare R2 | `https://<account-id>.r2.cloudflarestorage.com` | `auto` |
| Wasabi | `https://s3.<region>.wasabisys.com` | your region |
| DigitalOcean Spaces | `https://<region>.digitaloceanspaces.com` | your region |
| Backblaze B2 | `https://s3.<region>.backblazeb2.com` | your region |

Share links point at `S3_ENDPOINT_URL`, so they only work for people who can reach that address.

## AWS permissions

Give the credentials only what the app needs, whether they live in `.env` or in a browser. This IAM policy covers every feature for one bucket; replace `your-bucket-name`, and list more buckets in `Resource` if needed:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
      "Resource": "arn:aws:s3:::your-bucket-name"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::your-bucket-name/*"
    }
  ]
}
```

- For a **read-only** setup, drop `s3:PutObject` and `s3:DeleteObject`. Uploads, rename, move and delete will then show an access error.
- `s3:GetBucketLocation` is optional. Without it the server uses `AWS_REGION`, which must then be the bucket's real region or share links will fail.
- If you use `S3_ROOT_PREFIX`, you can narrow the object resource to `arn:aws:s3:::your-bucket-name/your-prefix/*`.

You do **not** need to change the bucket's CORS settings or make anything public. All browsing, uploads and downloads go through the server.

## Running it for other people

The built-in server (`python app.py`) is fine for yourself on your own machine. To let others use it:

1. **Turn on the login prompt** by setting `APP_USERNAME` and `APP_PASSWORD`. With server credentials and no login, anyone who can reach the server has full read/write/delete access to every bucket those keys can reach. Set `ALLOWED_BUCKETS` too, so the keys can't be pointed at other buckets through the address bar.
2. **Use a production server** instead of Flask's built-in one:

   ```bash
   .venv/bin/pip install gunicorn
   .venv/bin/gunicorn -w 2 --threads 8 --timeout 0 -b 0.0.0.0:8080 app:app
   ```

   `--timeout 0` stops gunicorn from killing long uploads and downloads.
3. **Put it behind HTTPS.** Basic auth sends the password with every request, so run a reverse proxy such as Caddy or nginx in front. With nginx, also set `client_max_body_size 0;` so large uploads aren't rejected.

## Share links

Share links are S3 presigned URLs. They:

- go straight to S3, so they keep working even when this server is off
- expire after the time you choose, up to 7 days (an S3 limit)
- can't be cancelled early. The only way to kill a link before it expires is to deactivate the access key that signed it
- work for files only, not folders

With temporary credentials (`AWS_SESSION_TOKEN`, or an IAM role), a link also stops working when those credentials expire, which may be sooner than you asked for. The share dialog warns you when this applies.

## Large videos and downloads

By default the server doesn't pass file contents through Python. When you preview or download a file, it checks the login and then redirects the browser to a short-lived S3 link, so the browser streams the file straight from S3. Seeking in a video is instant, big downloads run at full S3 speed, and the server isn't slowed down while videos play.

The browser must be able to reach S3 for this to work. That's always true on AWS, but not if your `S3_ENDPOINT_URL` is an address only the server can see, such as MinIO on a private network. In that case set `DIRECT_LINKS=0`, and files stream through the server instead. Seeking still works because the server passes range requests on to S3, but use gunicorn (see above) so several viewers don't block each other.

Text and code previews always go through the server, because the page reads their contents with JavaScript, and that would need CORS rules on the bucket.

**If a video still won't play or seek well,** the problem is usually the file, not the server:

- **Format:** browsers play MP4 (H.264/AAC) and WebM everywhere. MKV, AVI and many MOV/HEVC files won't play in the browser at all, so download them instead or convert them to MP4.
- **"Fast start":** if an MP4's index is stored at the end of the file, the browser has to fetch the end before it can start playing. Re-saving moves the index to the front without re-encoding:

  ```bash
  ffmpeg -i input.mp4 -c copy -movflags +faststart output.mp4
  ```

- **Very large files:** for heavy or public video use, put Amazon CloudFront in front of the bucket, or convert videos to HLS with AWS Elemental MediaConvert for adaptive quality. Both are beyond what this app sets up for you.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| Double-click / Enter | Open folder or preview file |
| Ctrl/Cmd + click, Shift + click | Select several items |
| Ctrl/Cmd + A | Select all |
| Delete / Backspace | Delete selection |
| F2 | Rename |
| `/` | Jump to search |
| Esc | Clear selection, close menus and dialogs |
| ← / → | Previous / next file in preview |

## Good to know

- **Delete is permanent.** S3 has no trash. Turn on bucket versioning if you want to be able to recover deleted files.
- **Folders aren't real in S3.** They are just name prefixes. Renaming or moving a folder copies every file inside it and then deletes the originals, so it takes a while for big folders.
- **Search, storage usage and folder details scan the bucket.** They're quick for thousands of files but slow for millions.
- **Zip downloads are built in memory** on the server, which is why they're capped by `ZIP_LIMIT_MB`.
- The UI loads its fonts and icons from Google Fonts, so the browser needs internet access to show icons properly.

## Project layout

```
app.py                Flask server and JSON API
templates/index.html  The whole web UI (HTML, CSS, JavaScript)
requirements.txt      Python dependencies
.env.example          Config template; copy to .env
```

## License

[MIT](LICENSE). Use it, change it, share it; it comes with no warranty.

This project isn't affiliated with or endorsed by Google or Amazon. Icons are [Material Symbols](https://fonts.google.com/icons) (Apache 2.0).
