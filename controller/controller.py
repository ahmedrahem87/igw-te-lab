#!/usr/bin/env python3
"""Congestion-driven LSP controller (open-source stand-in for the NSP PCE closed loop).

Alertmanager posts CarrierLinkCongested here. For every LSP destination that uses the
congested link, the controller picks the least-utilised alternative path (live utilisation
from Prometheus) and adds one RSVP LSP with strict hops on the head-end router. The VPRN
auto-bind ECMP then spreads flows over the old and the new LSPs.

Endpoints:  POST /alert   Alertmanager webhook
            GET  /state   LSPs created by the controller
            POST /cleanup remove every LSP created by the controller
            POST /reset   forget the recorded LSPs without touching the routers
Test without Alertmanager:  python controller.py --test POP01-R01 1/1/c2/1
"""
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOPO = json.loads((HERE / "topology.json").read_text())
PROM_URL = os.environ.get("PROM_URL", "http://localhost:9090")
DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
CLI_MODE = os.environ.get("CLI_MODE", "classic")      # "classic" or "md" (model-driven)
USER = os.environ.get("SROS_USER", "admin")
PASS = os.environ.get("SROS_PASS", "admin")
THRESHOLD = float(os.environ.get("UTIL_THRESHOLD", "0.8"))
MAX_AUTO = int(os.environ.get("MAX_AUTO_LSPS", "2"))
MAX_HOPS = int(os.environ.get("MAX_HOPS", "4"))
COOLDOWN = int(os.environ.get("COOLDOWN_SECONDS", "60"))
STATE_FILE = Path(os.environ.get("STATE_FILE", HERE / "state.json"))

LINKS = {l["id"]: l for l in TOPO["links"]}
LOCK = threading.Lock()
last_action = {}          # (node, port) -> time of the last action


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ------------------------------ state --------------------------------------
def load_state():
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"auto_lsps": []}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1))


# ------------------------------ telemetry ----------------------------------
def prom(query):
    url = f"{PROM_URL}/api/v1/query?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)["data"]["result"]


def live_view():
    """Return (util, down): util[(node, port)] = out ratio, down = set of (node, port)."""
    util, down = {}, set()
    try:
        for s in prom("link:util:ratio"):
            util[(s["metric"]["source"].upper(), s["metric"]["port_port_id"])] = float(s["value"][1])
        for s in prom("state_port_oper_state == 0"):
            down.add((s["metric"]["source"].upper(), s["metric"]["port_port_id"]))
    except Exception as e:                      # keep working on topology only
        log(f"WARN Prometheus not reachable ({e}); assuming idle links")
    return util, down


# ------------------------------ topology -----------------------------------
def out_end(link, node):
    """(port, far node, far ip) of `link` as seen when leaving `node`."""
    if link["a"] == node:
        return link["a_port"], link["b"], link["b_ip"]
    return link["b_port"], link["a"], link["a_ip"]


def link_up(link, down):
    return (link["a"], link["a_port"]) not in down and (link["b"], link["b_port"]) not in down


def links_of(node, down):
    return [l for l in LINKS.values() if node in (l["a"], l["b"]) and link_up(l, down)]


def distances(src, down):
    dist, todo = {src: 0}, [src]
    while todo:
        todo.sort(key=dist.get)
        u = todo.pop(0)
        for l in links_of(u, down):
            v = out_end(l, u)[1]
            if dist[u] + l["metric"] < dist.get(v, 1e18):
                dist[v] = dist[u] + l["metric"]
                todo.append(v)
    return dist


def on_shortest_path(link, node, head, dst, down):
    """True if leaving `node` over `link` lies on an IGP shortest path head -> dst."""
    if not link_up(link, down):
        return False
    far = out_end(link, node)[1]
    dh, dd = distances(head, down), distances(dst, down)
    return dst in dh and dh.get(node, 1e18) + link["metric"] + dd.get(far, 1e18) == dh[dst]


def all_paths(head, dst, down):
    """Every loop-free path head -> dst as a list of (link, from_node), up to MAX_HOPS."""
    out = []

    def walk(node, seen, path):
        if node == dst:
            out.append(path)
            return
        if len(path) == MAX_HOPS:
            return
        for l in links_of(node, down):
            far = out_end(l, node)[1]
            if far not in seen:
                walk(far, seen | {far}, path + [(l, node)])

    walk(head, {head}, [])
    return out


# ------------------------------ decision -----------------------------------
def plan(node, port, state):
    """Return the list of new LSPs to create for a congested link (node, port)."""
    link = next((l for l in LINKS.values() if (l["a"], l["a_port"]) == (node, port)
                 or (l["b"], l["b_port"]) == (node, port)), None)
    if link is None:
        log(f"unknown link {node} {port}")
        return []
    util, down = live_view()
    util[(node, port)] = max(util.get((node, port), 0), THRESHOLD)     # the alert says it is hot
    known = TOPO["lsps"] + state["auto_lsps"]

    affected = set()                                  # (head, dst) pairs using the link
    for lsp in known:
        if lsp["links"]:
            uses = link["id"] in lsp["links"] and node in path_nodes(lsp)
        else:
            uses = on_shortest_path(link, node, lsp["head"], lsp["dst"], down)
        if uses:
            affected.add((lsp["head"], lsp["dst"]))

    new = []
    for head, dst in sorted(affected):
        mine = [l for l in known if (l["head"], l["dst"]) == (head, dst)]
        autos = [l for l in state["auto_lsps"] if (l["head"], l["dst"]) == (head, dst)]
        if len(autos) >= MAX_AUTO:
            log(f"{head}->{dst}: already {len(autos)} auto LSPs, limit reached")
            continue
        used = {tuple(l["links"]) for l in mine if l["links"]}
        # a loose (CSPF) LSP sits on some IGP shortest path: never duplicate one of those
        shortest = distances(head, down).get(dst) if any(not l["links"] for l in mine) else None
        best = None
        for path in all_paths(head, dst, down):
            ids = tuple(l["id"] for l, _ in path)
            worst = max(util.get((frm, out_end(l, frm)[0]), 0.0) for l, frm in path)
            if ids in used or worst >= THRESHOLD or sum(l["metric"] for l, _ in path) == shortest:
                continue
            key = (round(worst, 2), len(path), ids)
            if best is None or key < best[0]:
                best = (key, path)
        if best is None:
            log(f"{head}->{dst}: no alternative path below {THRESHOLD:.0%}")
            continue
        (worst, hops, ids), path = best
        n = 1 + max([int(l["name"].rsplit("-", 1)[1]) for l in autos] or [0])
        name = f"auto-{dst}-{n}"
        # The VPRN only load-shares over tunnels with the SAME metric, and a detour is longer than
        # the direct path. So give the new LSP the metric of the best LSP already in use.
        costs = [existing_metric(l, down) for l in mine]
        metric = min([c for c in costs if c] or [sum(l["metric"] for l, _ in path)])
        new.append({"name": name, "path": name, "head": head, "dst": dst, "links": list(ids), "metric": metric,
                    "hops": [out_end(l, frm)[2] for l, frm in path],
                    "via": " > ".join([head] + [out_end(l, frm)[1] for l, frm in path]),
                    "reason": f"{node} {port} congested", "created": time.strftime("%F %T")})
        log(f"{head}->{dst}: new LSP {name} via {new[-1]['via']} (max util {worst:.0%}, {hops} hops)")
    return new


def existing_metric(lsp, down):
    """Tunnel metric of an LSP that is up now, else None."""
    if lsp.get("metric"):
        return lsp["metric"]
    if lsp["links"]:
        if all(link_up(LINKS[i], down) for i in lsp["links"]):
            return sum(LINKS[i]["metric"] for i in lsp["links"])
        return None
    return distances(lsp["head"], down).get(lsp["dst"])


def path_nodes(lsp):
    return {lsp["head"]} | {n for i in lsp["links"] for n in (LINKS[i]["a"], LINKS[i]["b"])}


# ------------------------------ router push --------------------------------
def create_cmds(lsp):
    to = TOPO["nodes"][lsp["dst"]]["loopback"]
    if CLI_MODE == "classic":
        P, L = f'/configure router mpls path "{lsp["path"]}"', f'/configure router mpls lsp "{lsp["name"]}"'
        return ([f"{P} hop {i} {ip} strict" for i, ip in enumerate(lsp["hops"], start=1)]
                + [f"{P} no shutdown", f"{L} to {to}", f"{L} path-computation-method local-cspf",
                   f"{L} metric {lsp['metric']}", f'{L} primary "{lsp["path"]}"', f"{L} no shutdown"])
    M = '/configure router "Base" mpls'
    c = [f'{M} path "{lsp["path"]}" admin-state enable']
    for i, ip in enumerate(lsp["hops"], start=1):
        c += [f'{M} path "{lsp["path"]}" hop {i} ip-address {ip}',
              f'{M} path "{lsp["path"]}" hop {i} type strict']
    return c + [f'{M} lsp "{lsp["name"]}" admin-state enable',
                f'{M} lsp "{lsp["name"]}" type p2p-rsvp',
                f'{M} lsp "{lsp["name"]}" to {to}',
                f'{M} lsp "{lsp["name"]}" path-computation-method local-cspf',
                f'{M} lsp "{lsp["name"]}" metric {lsp["metric"]}',
                f'{M} lsp "{lsp["name"]}" primary "{lsp["path"]}" admin-state enable']


def delete_cmds(lsp):
    if CLI_MODE == "classic":
        M = "/configure router mpls"
        return [f'{M} lsp "{lsp["name"]}" shutdown', f'{M} no lsp "{lsp["name"]}"',
                f'{M} path "{lsp["path"]}" shutdown', f'{M} no path "{lsp["path"]}"']
    M = '/configure router "Base" mpls'
    return [f'{M} delete lsp "{lsp["name"]}"', f'{M} delete path "{lsp["path"]}"']


def push(node, cmds):
    for c in cmds:
        log(f"  [{node}] {c}")
    if DRY_RUN:
        log(f"  [{node}] DRY_RUN=1, nothing sent")
        return
    from netmiko import ConnectHandler
    with ConnectHandler(device_type="nokia_sros", host=TOPO["nodes"][node]["mgmt"],
                        username=USER, password=PASS) as conn:
        if CLI_MODE == "classic":                 # classic CLI applies each line immediately
            for c in cmds:
                out = conn.send_command_timing(c)
                if "Error" in out or "MINOR" in out or "MAJOR" in out:
                    raise RuntimeError(f"{node} rejected '{c}': {out.strip()}")
        else:
            conn.send_config_set(cmds, exit_config_mode=False)
            conn.commit()
            conn.exit_config_mode()
    log(f"  [{node}] applied")


# ------------------------------ actions ------------------------------------
def handle_congestion(node, port):
    with LOCK:
        if time.time() - last_action.get((node, port), 0) < COOLDOWN:
            log(f"{node} {port}: in cooldown, ignored")
            return []
        state = load_state()
        new = plan(node, port, state)
        done = []
        for lsp in new:
            try:                                  # one unreachable head-end must not block the others
                push(lsp["head"], create_cmds(lsp))
            except Exception as e:
                log(f"  [{lsp['head']}] FAILED, LSP {lsp['name']} not created: {e!r}")
                continue
            state["auto_lsps"].append(lsp)
            done.append(lsp)
        if done:
            last_action[(node, port)] = time.time()
            if not DRY_RUN:                       # a dry run creates nothing, so it must remember nothing
                save_state(state)
        return done


def cleanup():
    with LOCK:
        state = load_state()
        for lsp in state["auto_lsps"]:
            try:
                push(lsp["head"], delete_cmds(lsp))
            except Exception as e:                # already gone or router offline: forget it anyway
                log(f"  [{lsp['head']}] could not remove {lsp['name']}: {e!r}")
        removed = len(state["auto_lsps"])
        save_state({"auto_lsps": []})
        return removed


class Handler(BaseHTTPRequestHandler):
    def reply(self, obj, code=200):
        body = json.dumps(obj, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(load_state() if self.path == "/state" else {"ok": True})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/cleanup":
            return self.reply({"removed": cleanup()})
        if self.path == "/reset":                 # forget recorded LSPs without touching the routers
            with LOCK:
                save_state({"auto_lsps": []})
                last_action.clear()
            return self.reply({"reset": True})
        if self.path != "/alert":
            return self.reply({"error": "not found"}, 404)
        created = []
        for a in json.loads(body or b"{}").get("alerts", []):
            lab = a.get("labels", {})
            if lab.get("alertname") != "CarrierLinkCongested":
                continue
            log(f"alert {a.get('status')}: {lab.get('source')} {lab.get('port_port_id')}")
            if a.get("status") == "firing":
                try:
                    created += handle_congestion(lab["source"].upper(), lab["port_port_id"])
                except Exception as e:
                    log(f"ERROR {e!r}")
        self.reply({"created": [l["name"] for l in created]})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--test":
        handle_congestion(sys.argv[2], sys.argv[3])
    else:
        log(f"controller on :8080  cli={CLI_MODE}  dry_run={DRY_RUN}  prometheus={PROM_URL}")
        HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
