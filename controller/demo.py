#!/usr/bin/env python3
"""Run the controller web page with simulated data: no routers, no Prometheus, nothing is changed.

    python controller/demo.py        then open http://localhost:8080

It plays the lab scenario: carrier link POP01-R01 1/1/c3/1 fails, 1/1/c2/1 congests,
the real controller logic picks the detour, and the load settles on the new LSP.
"""
import json
import os
import random
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FAKE_PROM_PORT = 19090
os.environ.update(PROM_URL=f"http://127.0.0.1:{FAKE_PROM_PORT}", DRY_RUN="0", DEMO="1", COOLDOWN_SECONDS="0",
                  STATE_FILE=str(Path(tempfile.mkdtemp(prefix="igw-te-demo-")) / "state.json"))
import controller  # noqa: E402  (must come after the environment is set)

controller.push = lambda node, cmds: None            # never touch a router in the demo

LOAD = {}                                            # (node, port) -> utilisation ratio
DOWN = set()
UPLINK = {}                                          # POP router -> download utilisation of its ISP uplink
CAP = controller.TOPO["capacity_bps"]


def jitter(v):
    return max(0, v + random.uniform(-0.01, 0.01)) if v else 0


def bps_rows(direction):
    """Fake link:out_bps / link:in_bps: what one end sends, the other end receives."""
    rows = {}
    for l in controller.LINKS.values():
        a, b = (l["a"], l["a_port"]), (l["b"], l["b_port"])
        rows[a] = LOAD.get(a if direction == "out" else b, 0) * CAP
        rows[b] = LOAD.get(b if direction == "out" else a, 0) * CAP
    for u in controller.UPLINKS:
        down = UPLINK.get(u["node"], 0) * u["capacity_bps"]
        rows[(u["node"], u["port"])] = down if direction == "in" else down * 0.08
    return [(k, jitter(v / CAP) * CAP) for k, v in rows.items()]


def set_load(after):
    LOAD.clear()
    for l in controller.LINKS.values():
        if l["kind"] == "carrier":
            LOAD[(l["a"], l["a_port"])] = random.uniform(0.18, 0.42)
            LOAD[(l["b"], l["b_port"])] = random.uniform(0.02, 0.06)
        else:
            LOAD[(l["a"], l["a_port"])] = LOAD[(l["b"], l["b_port"])] = random.uniform(0.03, 0.12)
    LOAD[("POP01-R01", "1/1/c3/1")] = 0.0
    LOAD[("POP01-R01", "1/1/c2/1")] = 0.49 if after else 0.95
    LOAD[("POP01-R01", "1/1/c4/1")] = 0.47 if after else 0.01
    LOAD[("DC02-IGW01", "1/1/c5/1")] = 0.47 if after else 0.04
    UPLINK.update({"POP01-R01": 0.48, "POP01-R02": 0.31, "POP02-R01": 0.66, "POP02-R02": 0.22})
    DOWN.update({("POP01-R01", "1/1/c3/1"), ("DC01-IGW01", "1/1/c3/1")})


class FakeProm(BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("query", [""])[0]
        if q.startswith("link:util:ratio"):
            rows = [(k, jitter(v)) for k, v in LOAD.items()]
        elif q.startswith("link:out_bps") or q.startswith("link:in_bps"):
            rows = bps_rows("out" if "out" in q else "in")
        else:
            rows = [(k, 0) for k in DOWN]
        result = [{"metric": {"source": n.lower(), "port_port_id": p}, "value": [time.time(), str(v)]}
                  for (n, p), v in rows]
        body = json.dumps({"status": "success", "data": {"result": result}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    random.seed(7)
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", FAKE_PROM_PORT), FakeProm).serve_forever,
                     daemon=True).start()
    set_load(after=False)
    controller.handle_congestion("POP01-R01", "1/1/c2/1")      # the real decision logic
    set_load(after=True)
    controller.event("resolved", "POP01-R01 port 1/1/c2/1: congestion cleared", node="POP01-R01")
    port = int(os.environ.get("PORT", "8080"))
    print(f"demo page: http://localhost:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), controller.Handler).serve_forever()
