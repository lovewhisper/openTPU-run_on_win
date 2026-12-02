"""Static server for the article assets, with CORS so the MP editor page can fetch them."""
from __future__ import annotations

import functools
import http.server
import socketserver


class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *a) -> None:      # quiet
        pass


if __name__ == "__main__":
    root = r"D:\openTPU\win_test\logs\article"
    with socketserver.TCPServer(("127.0.0.1", 8766),
                                functools.partial(Handler, directory=root)) as srv:
        print("serving", root, "on 8766", flush=True)
        srv.serve_forever()
