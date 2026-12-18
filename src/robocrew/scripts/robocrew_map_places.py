"""Editor for named points and areas on a satellite map; the agents see them on their maps.

Usage: robocrew-map-places [--file ~/.cache/robocrew/map_places.json] [--port 8000]
Run it on the robot and open http://<robot address>:8000 in a browser.
The file holds {"places": [{"name": ..., "type": "point" | "area", "points": [[lat, lon], ...]}]}.
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


PAGE = Path(__file__).with_name("robocrew_map_places.html")
PLACES_FILE = Path.home() / ".cache" / "robocrew" / "map_places.json"


def main():
    parser = argparse.ArgumentParser(description="Edit the named places on the robot's map.")
    parser.add_argument("--file", type=Path, default=PLACES_FILE)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    args.file.parent.mkdir(parents=True, exist_ok=True)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/places":
                body = args.file.read_bytes() if args.file.exists() else b'{"places": []}'
                content_type = "application/json"
            else:
                body, content_type = PAGE.read_bytes(), "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            places = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            # Agents read the file at every observation, so it is replaced whole, never seen half-written.
            temporary_file = args.file.with_suffix(".tmp")
            temporary_file.write_text(json.dumps(places, indent=1, ensure_ascii=False), encoding="utf-8")
            temporary_file.replace(args.file)
            self.send_response(204)
            self.end_headers()

    print(f"Map places editor on port {args.port}, saving to {args.file}")
    ThreadingHTTPServer(("", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
