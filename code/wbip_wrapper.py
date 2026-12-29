import hashlib
import hmac
import io
import json
import logging
import os
import re
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple
from urllib.parse import parse_qsl, urlparse

import backend.sqlite
import requests
from backend.common import Bookmark, Document
from bs4 import BeautifulSoup
from ebooklib import epub
from flask import Flask, jsonify, request, send_file, redirect, g
from my_secrets import oauth_creds
from PIL import Image
from public_http import PublicOnlyAdapter
from requests_oauthlib import OAuth1
from werkzeug.middleware.proxy_fix import ProxyFix
from trafilatura import extract_metadata

BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.5 Safari/605.1.15'
}
DOWNLOAD_TIMEOUT = (3, 30)
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
FETCH_WORKERS = 8  # parallel link checks / image downloads per request
WALLABAG_ID_PATTERN = re.compile(r"\[w-id_(\d+)\]")

# KOReader sends "KOReader/<version> (<model>; <os>; <arch>; ...) LuaSocket/..."
KOREADER_MODEL_PATTERN = re.compile(r"^KOReader/\S+ \(([^;)]+);")


class ImageProfile(NamedTuple):
    name: str  # part of the epub cache filename
    max_size: tuple[int, int]
    greyscale: bool


# Unknown devices get large colour images: KOReader can scale down, not up
DEFAULT_IMAGE_PROFILE = ImageProfile("default", (1264, 1680), False)
IMAGE_PROFILES = {
    "kobo_monza": ImageProfile("klc", (1264, 1680), False),  # Kobo Libra Colour
    "leaf2": ImageProfile("leaf2", (1264, 1680), True),  # Boox Leaf 2
    "virgo_perf1": ImageProfile("inkpalm", (720, 1280), True),  # Moaan InkPalm 5
    "kindle4": ImageProfile("kindle4", (600, 800), True),  # Kindle 4 non-touch
}

config = {
    "DEBUG": False,          # some Flask specific configs
}

class InstapaperAPIError(Exception):
    pass


session = requests.Session()  # reuse connections; saves TCP/TLS setup time
# Use this session for every URL that comes from a bookmark or an article
session.mount("http://", PublicOnlyAdapter())
session.mount("https://", PublicOnlyAdapter())

# Optional comma-separated list of usernames; empty means anyone may log in
ALLOWED_USERS = {
    name.strip().lower()
    for name in os.environ.get("WBIP_ALLOWED_USERS", "").split(",")
    if name.strip()}


def _is_allowed_user(username):
    return not ALLOWED_USERS or str(username).strip().lower() in ALLOWED_USERS


def is_html(url, timeout=(3, 5)):
    headers = {"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1"}

    try:
        r = session.head(url, headers=headers, timeout=timeout, allow_redirects=True)
        if r.status_code < 400 and "Content-Type" in r.headers:
            return _check(r)
    except requests.RequestException:
        pass

    # Fallback: GET, but don't download the body
    try:
        with session.get(url, headers=headers, timeout=timeout,
                         allow_redirects=True, stream=True) as r:
            if r.status_code >= 400 or "Content-Type" not in r.headers:
                return None
            return _check(r)
    except requests.RequestException:
        return None


def _check(r):
    content_type = r.headers.get("Content-Type")
    if not content_type:
        return None
    ctype = content_type.split(";")[0].strip().lower()
    return ctype in ("text/html", "application/xhtml+xml")


def _request_oauth_params():
    authorization = request.headers.get("Authorization", "")
    _, separator, token = authorization.partition(" ")
    if not separator:
        return {}
    return dict(parse_qsl(token))


def _is_logged_in():
    # Tokens are recorded in get_token() once Instapaper has accepted the login
    oauth_token = _request_oauth_params().get('oauth_token')
    if not oauth_token:
        return False
    username = g_storage_backend.get_instapaper_username(
        _oauth_token_fingerprint(oauth_token))
    return bool(username) and _is_allowed_user(username)


def _fetch_image(url):
    try:
        with session.get(url, timeout=3.05, stream=True) as response:
            content = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                content += chunk
                if len(content) > MAX_DOWNLOAD_BYTES:
                    app.logger.warning(f"Skipping image {url}: too large")
                    return None
            return bytes(content)
    except (requests.RequestException, ValueError) as e:
        app.logger.warning(f"Skipping image {url}: {e}")
        return None


def _image_profile():
    match = KOREADER_MODEL_PATTERN.match(request.headers.get("User-Agent", ""))
    model = match.group(1).strip().lower() if match else ""
    return IMAGE_PROFILES.get(model, DEFAULT_IMAGE_PROFILE)


def _oauth_token_fingerprint(token):
    key = str(oauth_creds['secret']).encode("utf-8")
    return hmac.new(key, token.encode("utf-8"), hashlib.sha256).hexdigest()


app = Flask(__name__)
app.config.from_mapping(config)
app.wsgi_app = ProxyFix(
    app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1
)
app.logger.setLevel(logging.INFO)

@app.errorhandler(InstapaperAPIError)
def handle_instapaper_api_error(error):
    app.logger.warning("Instapaper API request failed: %s", error)
    return jsonify({"error": "Instapaper API request failed"}), 502


BASE_URL = "https://www.instapaper.com"
API_VERSION = "/api/1"

INSTAPAPER_TIMEOUT = (5, 30)


def _instapaper_post(path, parameters, token=None, token_secret=None):
    auth = OAuth1(oauth_creds['key'], oauth_creds['secret'],
                  token, token_secret, signature_type='body')
    try:
        return requests.post(f"{BASE_URL}{API_VERSION}{path}", data=parameters,
                             auth=auth, timeout=INSTAPAPER_TIMEOUT)
    except requests.RequestException as e:
        raise InstapaperAPIError(f"Instapaper {path} failed: {e}") from e


try:
    with open("domain_map.json") as fh:
        domain_map = json.load(fh)
except:
    domain_map = {}
app.logger.debug(f"domain_map: {domain_map}")

@app.before_request
def start_timer():
    g.start = time.perf_counter()

@app.before_request
def check_allowed_user():
    # Also turns away logins from before the user was removed from the list
    if (ALLOWED_USERS and request.path.startswith("/api/")
            and not _is_logged_in()):
        return "Unauthorized", 401

@app.after_request
def log_request(response):
    duration_ms = (time.perf_counter() - g.start) * 1000
    app.logger.info(
        "%s %s -> %s (%.1f ms) from %s",
        request.method,
        request.full_path.rstrip("?"),
        response.status_code,
        duration_ms,
        request.remote_addr,
    )
    return response



@app.route("/")
def hello_world():
    return "Here there be dragons."


@app.post("/oauth/v2/token")
def get_token():
    try:
        params = json.loads(request.get_data())
    except:
        params = dict(parse_qsl(request.get_data().decode()))
    if not _is_allowed_user(params['username']):
        app.logger.warning(f"Login refused for {params['username']}: not in WBIP_ALLOWED_USERS")
        return "Unauthorized", 401
    app.logger.info(f"Logging in {params['username']}")
    response = _instapaper_post("/oauth/access_token", {
        'x_auth_mode': 'client_auth',
        'x_auth_username': params['username'],
        'x_auth_password': params['password']})
    if response.status_code == 200:
        access_token = response.content.decode('utf-8')
        oauth_token = dict(parse_qsl(access_token)).get('oauth_token')
        if not oauth_token:
            raise InstapaperAPIError("Instapaper returned an invalid access token")
        g_storage_backend.link_instapaper_token(
            _oauth_token_fingerprint(oauth_token), params['username'])
        return jsonify({"expires_in": 1800,
                        "scope": None,
                        "access_token": access_token
                        }), 200
    else:
        return "Unauthorized", 401


def _reconcile_koreader_progress(username, bookmark_id, mark):
    progress = g_storage_backend.get_linked_bookmark_progress(
        username, bookmark_id)
    if not progress:
        return

    try:
        instapaper_timestamp = int(mark.get('progress_timestamp') or 0)
        instapaper_percentage = float(mark.get('progress') or 0)
    except (TypeError, ValueError):
        app.logger.warning(
            "Skipping progress reconciliation for bookmark %s: invalid Instapaper progress",
            bookmark_id,
        )
        return

    if progress.timestamp <= instapaper_timestamp:
        return
    if abs(progress.percentage - instapaper_percentage) < 0.001:
        return

    get_api_data(
        "/bookmarks/update_read_progress",
        parameters={
            "bookmark_id": bookmark_id,
            "progress": progress.percentage,
            "progress_timestamp": progress.timestamp,
        },
    )
    app.logger.info(
        "Updated Instapaper progress from KOReader for bookmark %s",
        bookmark_id,
    )


def _html_statuses(urls):
    statuses = {
        url: g_storage_backend.get_cached_html_status(
            url, max_age_seconds=24 * 60 * 60)
        for url in urls}
    unknown = [url for url, status in statuses.items() if status is None]
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        for url, status in zip(unknown, pool.map(is_html, unknown)):
            statuses[url] = status
            if status is not None:
                g_storage_backend.cache_html_status(url, status)
    return statuses


@app.route("/api/entries.json", methods=["GET", "POST"])
def get_entries():
    global g_storage_backend
    if request.method == "POST":
        url = request.get_json().get("url")
        if url:
            result = get_api_data("/bookmarks/add",
                                  parameters={"url": url})
            app.logger.info(f"Adding URL {url}: {result}")
            return jsonify(result[0])
    else:
        if int(request.args.get('page', 1)) > 1:
            return "only one page plz", 404
        entries = []
        done = True
        app.logger.debug("get entries")
        instapaper = get_api_data(
            "/bookmarks/list",
            parameters={"limit": request.args.get('perPage', 50)})
        oauth_token = _request_oauth_params().get('oauth_token')
        instapaper_username = None
        if oauth_token:
            instapaper_username = g_storage_backend.get_instapaper_username(
                _oauth_token_fingerprint(oauth_token))
        if not instapaper_username:
            app.logger.info(
                "KOReader progress reconciliation skipped: Instapaper token is not linked; log in again")
        html_statuses = _html_statuses({
            mark['url'] for mark in instapaper
            if mark['type'] == "bookmark" and mark['url'].startswith('http')})
        for mark in instapaper:
            if mark['type'] != "bookmark":
                continue
            done = False
            bookmark_id = int(mark['bookmark_id'])
            if instapaper_username:
                _reconcile_koreader_progress(
                    instapaper_username, bookmark_id, mark)
            mark['tags'] = [x['name'] for x in mark['tags']]
            mark['id'] = mark['bookmark_id']
            del mark['bookmark_id']
            del mark['type']
            if html_statuses.get(mark['url']):
                mark['mimetype'] = "text/html"
            #else:
            #    extension = mark['url'].split('.')[-1]
            #    mark['url'] = f"https://wbip.dsrw.org/api/entries/{mark['id']}/export.{extension}"
            # TODO
            # mark['updated_at'] = parse_somehow_mumble(mark['time']) like :   "updated_at": "2023-01-24T15:21:09+0000",
            bookmark = Bookmark(int(mark['id']), mark['title'], mark['url'], ",".join(mark['tags']))
            app.logger.debug(f"Bookmark: {bookmark.title}")
            g_storage_backend.update_bookmark(bookmark)
            entries.append(mark)
        return jsonify({"_embedded": {"items": entries}}), 200


@app.route("/api/entries/<int:id>.json", methods=['PATCH', 'DELETE'])
def archive_article(id):
    if request.method == "PATCH":
        if request.get_json().get("archive") != 1:
            return jsonify({}), 200
    app.logger.info(f"Archiving {id}")
    get_api_data("/bookmarks/update_read_progress",
                 parameters={"bookmark_id": id,
                             "progress": 1,
                             "progress_timestamp": int(time.time())})
    get_api_data(f"/bookmarks/archive",
                 parameters={"bookmark_id": id})
    return jsonify({"id": id, "archive": 1}), 200


@app.post("/api/entries/<int:id>/tags.json")
def post_tags(id):
    app.logger.warning(f"Tagging NOP for {id}")
    return jsonify({})


@app.route("/api/entries/<int:id>/export.<extension>", methods=['GET', 'HEAD'])
def get_epub(id, extension):
    app.logger.debug(f"id: {id}")
    global g_storage_backend
    # Cached files are shared between users, but only with logged in ones
    if not _is_logged_in():
        return "Unauthorized", 401
    profile = _image_profile()
    epub_path = f"/tmp/{id}-{profile.name}.epub"
    # Bookmarks that link straight to an epub are saved as-is for all devices.
    # Other content can end up under that name too, so check it's a zip.
    original_epub_path = f"/tmp/{id}.epub"
    cached_path = None
    if os.path.exists(epub_path):
        cached_path = epub_path
    elif zipfile.is_zipfile(original_epub_path):
        cached_path = original_epub_path
    if cached_path:
        if request.method == "HEAD":
            return jsonify({"id": id}, 200)
        return send_file(
            cached_path,
            mimetype='application/epub+zip'
        ), 200

    mark = g_storage_backend.get_bookmark(id)
    if not mark:
        get_entries()
        mark = g_storage_backend.get_bookmark(id)
    if not mark:
        return "No article?", 500
    app.logger.info(f"Building epub for {id} ({profile.name} images): {mark.title}")
    app.logger.debug(f"mark: {mark}")
    page_content = get_api_data("/bookmarks/get_text",
                                parameters={"bookmark_id": id})
    if not page_content:
        url_extension = os.path.splitext(urlparse(mark.url).path)[1].lstrip(".")
        if not url_extension:
            url_extension = extension
        if url_extension != extension:
            return redirect(f"/api/entries/{id}/export.{url_extension}", code=301)
        filename = f"{id}.{url_extension}"
        download_path = f"/tmp/{filename}"
        temp_path = None
        try:
            with session.get(
                mark.url,
                stream=True,
                headers=BROWSER_HEADERS,
                timeout=DOWNLOAD_TIMEOUT,
            ) as response:
                if not response.ok:
                    return "No content?", 500
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        if int(content_length) > MAX_DOWNLOAD_BYTES:
                            return "File too large", 413
                    except ValueError:
                        pass

                with tempfile.NamedTemporaryFile(
                    mode="wb", dir="/tmp", prefix=f"{id}.", suffix=".part",
                    delete=False,
                ) as fh:
                    temp_path = fh.name
                    size = 0
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_DOWNLOAD_BYTES:
                            return "File too large", 413
                        fh.write(chunk)
                mimetype = response.headers.get("Content-Type", "text/html")

            os.replace(temp_path, download_path)
            temp_path = None
        except requests.RequestException as e:
            app.logger.warning(f"couldn't download {mark.url}: {e}")
            return "No content?", 502
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)

        return send_file(
            download_path,
            mimetype=mimetype
        ), 200

    r_data = {}
    if mark.url.startswith('http'):
        app.logger.debug(f"enriching {id} with page metadata")
        r_data['domain'] = urlparse(mark.url).netloc.replace("www.", "", 1)
        try:
            resp = session.get(mark.url, headers=BROWSER_HEADERS, timeout=(3, 10))
            if resp.ok and _check(resp):
                md = extract_metadata(resp.text, default_url=mark.url)
                if md and md.author:
                    r_data['author'] = md.author.replace(";", ",")
        except Exception as e:
            app.logger.warning(f"couldn't enrich {mark.title}: {e}")
    else:
        r_data['author'] = "email"
    r_data.update(mark.__dict__)
    author = None
    if 'author' in r_data:
        author = r_data['author']
    elif 'domain' in r_data:
        author = domain_map.get(r_data['domain'], r_data['domain'])
    if not author:
        author = ""
    title = r_data.get('title', "No Title")
    header_line = ""
    author_line = ""
    if r_data.get('url', "").startswith("http"):
        domain = r_data['url'].split("/")[2].replace("www.", "", 1)
        domain = domain_map.get(domain, domain)
        header_line += f'<a href="{r_data.get("url", "")}">{domain}</a>'
        author_line = domain
    if author:
        if header_line:
            header_line += " &middot; "
        header_line += f"by {author}"
        if author_line:
            author_line = f"{author} for {author_line}"
        else:
            author_line = author
    page_content = f'<h1>{title}</h1><div>{header_line}</div>\n' + page_content
    book = epub.EpubBook()
    chapters = []
    book.set_title(r_data['title'])
    book.add_author(author_line)
    chapter = epub.EpubHtml(
        uid="0", title=r_data['title'], file_name=f"0.xhtml")
    chapter.content = '<html><head>' + \
        '<link rel="stylesheet" href="style/default.css" />' + \
        '</head><body>' + \
        page_content + \
        '</body></html>'
    book.add_item(chapter)
    chapters.append(chapter)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    with open("nook-glowlight-3.css") as f:
        nav_css = epub.EpubItem(
            uid="style_nav", file_name="style/default.css",
            media_type="text/css", content=f.read())
    book.add_item(nav_css)
    book.spine = chapters

    # now cache images into the book
    for item in book.items:
        if type(item) is not epub.EpubHtml:
            continue
        soup = BeautifulSoup('<html><body>%s</body></html>' %
                             item.content, 'html5lib')
        images = []
        for img in soup.find_all('img'):
            src = img.get('src')

            # Remove junk images
            if not src or "_noimg" in mark.tags:
                img.decompose()
                continue
            if src.startswith(('denied:', 'data:')):
                img.decompose()
                continue
            if len(images) >= 25:
                break
            try:
                ext = os.path.splitext(urlparse(src).path)[1]
            except ValueError as e:
                app.logger.warning(f"Skipping image {src}: {e}")
                continue
            img['src'] = re.sub("%2C$", "", src)
            images.append((img, str(hash(src)), ext))

        urls = {image_id: img['src'] for img, image_id, _ in images}
        with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
            contents = dict(zip(urls, pool.map(_fetch_image, urls.values())))

        image_names = set()
        for img, image_id, ext in images:
            name = image_id + ext
            if name not in image_names:
                content = contents[image_id]
                if content is None:
                    continue

                # Create `EpubImage` wrapper object
                image = epub.EpubImage()
                image.id = image_id
                image.file_name = name
                thumbnail = io.BytesIO()

                try:
                    # Create smaller, optionally greyscale image
                    # convert to `RGBA` before `L` or Pillow will complain
                    im = Image.open(io.BytesIO(content)).convert('RGBA')
                    im.thumbnail(profile.max_size)
                    fmt = 'png' if ext == '.png' else 'jpeg'
                    if fmt == 'jpeg' or profile.greyscale:
                        # JPEG and `L` have no alpha channel: flatten onto white
                        background = Image.new('RGB', im.size, 'white')
                        background.paste(im, mask=im.getchannel('A'))
                        im = background
                    if profile.greyscale:
                        im = im.convert('L')
                    im.save(thumbnail, fmt)
                except Exception as e:
                    # Pillow raises many types on bad input (OSError,
                    # DecompressionBombError, ...); never lose the article
                    app.logger.warning('Skipping image %s (%s)' %
                                       (img['src'], e))
                    continue

                image.content = thumbnail.getvalue()
                book.add_item(image)
                image_names.add(name)

            img['style'] = 'max-width: 100%'
            img['src'] = name
        item.content = str(soup.body)
    # Write then rename, so other requests never see a half-written epub
    fd, temp_path = tempfile.mkstemp(
        dir="/tmp", prefix=f"{id}.", suffix=".part")
    os.close(fd)
    try:
        epub.write_epub(temp_path, book)
        os.replace(temp_path, epub_path)
    except Exception:
        app.logger.exception(f"Cannot build epub for {id}")
        os.remove(temp_path)
        return f"Cannot build epub for {id}", 500

    if request.method == "HEAD":
        return jsonify({"id": id}, 200)
    return send_file(
        epub_path,
        mimetype='application/epub+zip'
    ), 200


def get_api_data(url, parameters={}):
    token = request.headers['Authorization'].split(" ", 2)[1]
    token = dict(parse_qsl(token))
    response = _instapaper_post(url, parameters, token.get("oauth_token"),
                                token.get('oauth_token_secret'))
    status = response.status_code
    if status == 200:
        data = response.content.decode()
        try:
            return json.loads(data)
        except ValueError:
            return data
    if url == "/bookmarks/get_text" and status == 400:
        app.logger.info("Instapaper has no readable text for bookmark; trying its URL")
        return None
    raise InstapaperAPIError(
        f"Instapaper {url} returned HTTP {status}")

# # # PROGRESS SYNC CODE


@app.route('/users/create', methods=['POST'])
def register():
    global g_storage_backend

    if not g_allow_registration:
        return "Registration has been disabled", 400

    if not request.is_json:
        return "Invalid Request", 400

    j = request.get_json()
    username = j.get("username")
    userkey = j.get("password")
    app.logger.warning(f"CREATING NEW SYNC USER {username}")

    # Check that they're both present
    if (not username) or (not userkey):
        return "Invalid Request", 400
    if not _is_allowed_user(username):
        return "Registration is not open to this username", 403
    if not g_storage_backend.create_user(username, userkey):
        return "Username is already registered", 409

    # Return the created username
    return jsonify(dict(username=username)), 201


@app.route('/users/auth')
def authorize():
    global g_storage_backend

    username = request.headers.get("x-auth-user")
    userkey = request.headers.get("x-auth-key")
    app.logger.info(f"Logging in sync user {username}")

    # Check that they're both present
    if (not username) or (not userkey):
        return "Invalid Request", 400

    if g_storage_backend.check_login(username, userkey):
        # Success
        return jsonify(dict(authorized="OK"))
    # Access Denied
    return "Incorrect username or password.", 401


@app.route('/syncs/progress', methods=['PUT'])
def sync_progress():
    global g_storage_backend

    if not request.is_json:
        return "Invalid Request", 400

    j = request.get_json()
    if not j:
        return "Invalid JSON Data", 400

    username = request.headers.get("x-auth-user")
    userkey = request.headers.get("x-auth-key")
    document = j.get("document")
    progress = j.get("progress")
    percentage = j.get("percentage")
    device = j.get("device")
    device_id = j.get("device_id")
    timestamp = int(time.time())
    app.logger.info(
        f"Syncing for {username}: {document} {int(percentage * 100)}%")

    if ((username is None) or (document is None) or (progress is None) or (percentage is None)
       or (userkey is None) or (device is None) or (device_id is None) or (timestamp is None)):
        return "Missing/invalid parameters provided", 400

    # Let's authenticate first
    if not g_storage_backend.check_login(username, userkey):
        return "Incorrect username or password.", 401

    # Create a document based on all of the provided paramters
    doc = Document(document, progress, percentage,
                   device, device_id, timestamp)

    # Add the document to the database
    g_storage_backend.update_document(username, doc)
    metadata = j.get("metadata")
    filename = metadata.get("filename") if isinstance(metadata, dict) else None
    match = WALLABAG_ID_PATTERN.search(filename or "")
    if match:
        g_storage_backend.update_linked_bookmark_progress(
            username, int(match.group(1)), doc)

    return jsonify(dict(document=document, timestamp=timestamp))


@app.route('/syncs/progress/<document>')
def get_progress(document):
    global g_storage_backend

    username = request.headers.get("x-auth-user")
    userkey = request.headers.get("x-auth-key")
    # Let's authenticate first
    if not g_storage_backend.check_login(username, userkey):
        return "Incorrect username or password.", 401

    # Get the document
    doc = g_storage_backend.get_document(username, document)
    if doc is None:
        return "Document does not exist", 404
    app.logger.info(
        f"Getting sync for {username}: {document} {int(doc.percentage * 100)}%")
    # Return it to the client
    return jsonify(doc), 200


def initialize():
    # Set some global configuration variables
    if "KOSYNC_SQLITE3_DB" in os.environ:
        db = os.environ["KOSYNC_SQLITE3_DB"]
    else:
        db = "./data/sqlite3.db"

    global g_allow_registration
    g_allow_registration = True
    if ("KOSYNC_SQLITE3_DB" in os.environ) and (os.environ["KOSYNC_SQLITE3_DB"] == "false"):
        g_allow_registration = False

    # Initialize the database
    global g_storage_backend
    g_storage_backend = backend.sqlite.BackendSQLite(db)


initialize()

# # # END PROGRESS SYNC CODE


if __name__ == "__main__":
    app.run(debug=True, host='0.0.0.0', port=8081)
