from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread


class Receiver:
    def __init__(
        self, statuses: Sequence[int], location: str | None = None, *,
        bodies: Sequence[bytes] = (),
    ):
        self.requests: list[tuple[dict[str, str], bytes]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                index = min(len(self.requests), len(statuses) - 1)
                status = statuses[index]
                response = bodies[index] if index < len(bodies) else b""
                body = handler.rfile.read(int(handler.headers["Content-Length"]))
                self.requests.append((dict(handler.headers), body))
                handler.send_response(status)
                if 300 <= status < 400 and location is not None:
                    handler.send_header("Location", location)
                if status != 204:
                    handler.send_header("Content-Length", str(len(response)))
                handler.end_headers()
                if status != 204:
                    handler.wfile.write(response)

            def log_message(self, format, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/wake"

    def __enter__(self):
        self._thread = Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01})
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
