"""mitmproxy addon: log the app's traffic with secrets blanked out.  Run: mitmdump -s spy.py"""
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mitmproxy import http

LOG = "app_traffic.log"
FULL = ("evilenlucifervk", "supabase")  # other hosts only get a one-line mention
SECRET = re.compile(r"auth|cookie|token|apikey|api_key|secret|passw|email|phone|birth|name$|ticket|nonce|session|signature|^sig$", re.I)
KEEP = {"song_name", "album_name", "artist_name", "band_name", "file_name", "x-request-id"}


def is_secret(key):
    return key.lower() not in KEEP and bool(SECRET.search(key))


def scrub_text(text):
    text = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", "<JWT>", text)
    return re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<EMAIL>", text)


def scrub(value, key=""):
    if isinstance(value, dict):
        return {k: scrub(v, k) for k, v in value.items()}
    if isinstance(value, list):
        more = [f"... {len(value) - 3} more"] if len(value) > 3 else []
        return [scrub(v, key) for v in value[:3]] + more
    if is_secret(key) and value not in (None, "", True, False):
        return "<REDACTED>"
    return scrub_text(value) if isinstance(value, str) else value


def scrub_url(url):
    parts = urlsplit(url)
    query = [(k, "<REDACTED>" if is_secret(k) else v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    return scrub_text(urlunsplit(parts._replace(query=urlencode(query, safe="<>,*()."))))


def body_of(message):
    content_type = message.headers.get("content-type", "")
    if not re.search(r"json|text|xml|mpegurl|urlencoded", content_type):
        size = len(message.raw_content or b"")
        return f"<{content_type or 'no type'}, {size} bytes>" if size else ""
    text = message.get_text(strict=False) or ""
    try:
        return json.dumps(scrub(json.loads(text)), ensure_ascii=False)[:4000]
    except ValueError:
        if "urlencoded" in content_type:
            return urlencode([(k, "<REDACTED>" if is_secret(k) else v) for k, v in parse_qsl(text)])[:4000]
        return scrub_text(text)[:2000]


def headers_of(message):
    return "\n".join(f"  {k}: {'<REDACTED>' if is_secret(k) else scrub_text(v)}" for k, v in message.headers.items())


class Spy:
    def response(self, flow: http.HTTPFlow) -> None:
        req, res = flow.request, flow.response
        line = f"{req.method} {scrub_url(req.pretty_url)} -> {res.status_code}"
        with open(LOG, "a", encoding="utf-8") as f:
            if not any(h in req.pretty_host for h in FULL):
                f.write(f"(other) {req.method} {req.pretty_host} -> {res.status_code}\n")
                return
            f.write(f"\n=== {line}\n{headers_of(req)}\n")
            if req.raw_content:
                f.write(f"SENT: {body_of(req)}\n")
            f.write(f"--- response\n{headers_of(res)}\n{body_of(res)}\n")
        print(line)


addons = [Spy()]
