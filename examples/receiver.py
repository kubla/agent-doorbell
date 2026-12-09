import hashlib
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def main():
    secret = os.environ["RECEIVER_SECRET"].encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            signature = self.headers.get("X-Hub-Signature-256", "").encode()
            expected = b"sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest().encode()
            authorization = self.headers.get("Authorization", "").encode()
            if not (
                hmac.compare_digest(signature, expected)
                or hmac.compare_digest(authorization, b"Bearer " + secret)
            ):
                self.send_error(401)
                return
            try:
                payload = json.loads(body)
            except (UnicodeError, ValueError):
                self.send_error(400)
                return
            print(json.dumps(payload), flush=True)
            self.send_response(204)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 8000), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
