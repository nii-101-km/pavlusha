"""One bounded HTTP request in a workspace-free Bubblewrap process."""
import http.client
import json
import sys
from urllib.parse import urlsplit


def fetch(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None
            or parsed.port == 0 or any(c.isspace() or c in "\\\x00" for c in url)):
        return {"error": "Expected an HTTP(S) URL without credentials."}
    client = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = client(parsed.hostname, parsed.port, timeout=8)
    try:
        path = parsed.path or "/"
        connection.request("GET", path + ("?" + parsed.query if parsed.query else ""),
                           headers={"Accept-Encoding": "identity", "User-Agent": "Pavlusha"})
        response = connection.getresponse()
        mime = response.headers.get_content_type()
        result = dict(status=response.status, media_type=mime)
        if 300 <= response.status < 400:
            return dict(result, redirect=response.getheader("Location", "")[:2048])
        if not (mime.startswith("text/") or mime in ("application/json", "application/xml")
                or mime.endswith(("+json", "+xml"))):
            return dict(result, error="Only text responses are supported.")
        data = response.read(16001)
        return dict(result, text=data[:16000].decode("utf-8", "replace"), truncated=len(data) > 16000)
    finally:
        connection.close()


try:
    print(json.dumps(fetch(json.load(sys.stdin)["url"])))
except (OSError, ValueError, http.client.HTTPException):
    print(json.dumps({"error": "Invalid URL or HTTP request failed."}))
