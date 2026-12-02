#!/usr/bin/env python3
"""Generate the IGW TE lab: SR OS 22 MD-CLI configs, controller topology, gnmic targets.

Edit the variables in the PARAMETERS block, then run:  python gen_lab.py
Outputs: configs/<node>.cfg, controller/topology.json, monitoring/gnmic.yml, monitoring/rules.yml
"""
import json
from pathlib import Path

# ----------------------------- PARAMETERS ---------------------------------
ASN = 65000
MGMT_PREFIX = "192.168.100."      # management network of the EVE-NG lab (BOF address of each vSIM)
MGMT_USER = "admin"
MGMT_PASS = "admin"               # lab default; change here if your vSIMs use another one
# Lab scale: the vSIM forwards only ~250 packets/s per port (measured: 2.8 Mbit/s with 1400-byte packets).
# So 2 Mbit/s represents a full 10G carrier link, i.e. 0.2 Mbit/s per 'Gbit'.
LINK_CAPACITY_BPS = 2_000_000
# Chassis 7750 SR-1s: faceplate connector N (drawn as p1/1/N) becomes port 1/1/cN/1 after breakout.
# Power shelf, card and MDA provisioning are done by hand on the vSIM and are not generated here.
BREAKOUT = "c1-10g"
HOST_CONNECTOR = "1/1/6"          # connector towards the iperf Linux VM
UTIL_THRESHOLD = 0.8              # alert level for carrier links and ISP uplinks

# ISP uplinks: the Internet-facing ports of the POP routers. They are MONITORED ONLY (Grafana, topology
# page, alerts); the controller never acts on them, they are tuned by hand with BGP (prepend on the IGW side).
# In the lab the port towards the iperf VM plays the uplink, because that is where 'Internet' traffic enters.
# (router, connector, ISP name, capacity in bit/s). Lab scale: 4 Mbit/s stands for a 2 x 10G uplink.
UPLINK_CAPACITY_BPS = 4_000_000
UPLINKS = [
    ("POP01-R01", HOST_CONNECTOR, "ISP-A", UPLINK_CAPACITY_BPS),
    ("POP01-R02", HOST_CONNECTOR, "ISP-B", UPLINK_CAPACITY_BPS),
    ("POP02-R01", HOST_CONNECTOR, "ISP-C", UPLINK_CAPACITY_BPS),
    ("POP02-R02", HOST_CONNECTOR, "ISP-D", UPLINK_CAPACITY_BPS),
]

# name: (last octet of loopback / SID index / mgmt offset, role)
NODES = {
    "DC01-IGW01": (1, "igw"), "DC01-IGW02": (2, "igw"),
    "DC02-IGW01": (3, "igw"), "DC02-IGW02": (4, "igw"),
    "POP01-R01": (11, "pop"), "POP01-R02": (12, "pop"),
    "POP02-R01": (21, "pop"), "POP02-R02": (22, "pop"),
}
# (a, a_port, b, b_port, isis metric, kind)
LINKS = [
    ("POP01-R01", "1/1/1", "POP01-R02", "1/1/1", 10, "pop"),
    ("POP02-R01", "1/1/1", "POP02-R02", "1/1/1", 10, "pop"),
    ("POP01-R01", "1/1/2", "DC01-IGW01", "1/1/2", 100, "carrier"),
    ("POP01-R01", "1/1/3", "DC01-IGW01", "1/1/3", 100, "carrier"),
    ("POP01-R02", "1/1/2", "DC01-IGW02", "1/1/2", 100, "carrier"),
    ("POP01-R02", "1/1/3", "DC01-IGW02", "1/1/3", 100, "carrier"),
    ("POP02-R01", "1/1/2", "DC02-IGW01", "1/1/2", 100, "carrier"),
    ("POP02-R01", "1/1/3", "DC02-IGW01", "1/1/3", 100, "carrier"),
    ("POP02-R02", "1/1/2", "DC02-IGW02", "1/1/2", 100, "carrier"),
    ("POP02-R02", "1/1/3", "DC02-IGW02", "1/1/3", 100, "carrier"),
    ("POP01-R01", "1/1/4", "DC02-IGW01", "1/1/4", 100, "carrier"),
    ("POP01-R02", "1/1/4", "DC02-IGW02", "1/1/4", 100, "carrier"),
    ("POP02-R01", "1/1/4", "DC01-IGW01", "1/1/4", 100, "carrier"),
    ("POP02-R02", "1/1/4", "DC01-IGW02", "1/1/4", 100, "carrier"),
    ("DC01-IGW01", "1/1/1", "DC01-IGW02", "1/1/1", 20, "core"),
    ("DC02-IGW01", "1/1/1", "DC02-IGW02", "1/1/1", 20, "core"),
    ("DC01-IGW01", "1/1/5", "DC02-IGW01", "1/1/5", 50, "core"),
    ("DC01-IGW02", "1/1/5", "DC02-IGW02", "1/1/5", 50, "core"),
]
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent


def conn(p): return "1/1/c" + p.rsplit("/", 1)[1]          # 1/1/2 -> 1/1/c2
def port(p): return conn(p) + "/1"                         # 1/1/2 -> 1/1/c2/1
HOST_PORT = port(HOST_CONNECTOR)


def loopback(n): return f"10.255.0.{NODES[n][0]}"
def mgmt(n): return f"{MGMT_PREFIX}{100 + NODES[n][0]}"


def host_net(n):
    """iperf-facing subnet: POP side = 'Internet' sources, IGW side = customers."""
    idx, role = NODES[n]
    return f"172.16.{idx}" if role == "pop" else f"100.64.{idx}"


def build_topology():
    links = []
    for i, (a, ap, b, bp, metric, kind) in enumerate(LINKS, start=1):
        links.append({"id": i, "a": a, "a_port": port(ap), "a_ip": f"10.0.{i}.0",
                      "b": b, "b_port": port(bp), "b_ip": f"10.0.{i}.1",
                      "metric": metric, "kind": kind})
    lsps = []
    for head, (_, role) in NODES.items():
        if role != "pop":
            continue
        for dst, (_, drole) in NODES.items():
            if drole != "igw":
                continue
            direct = [l for l in links if l["a"] == head and l["b"] == dst]
            if direct:   # one LSP pinned to each direct carrier link
                for n, l in enumerate(direct, start=1):
                    lsps.append({"name": f"to-{dst}-{n}", "head": head, "dst": dst,
                                 "path": f"via-{l['a_port'].replace('/', '-')}", "links": [l["id"]]})
            else:        # no direct link: one loose CSPF LSP
                lsps.append({"name": f"to-{dst}-1", "head": head, "dst": dst,
                             "path": "loose", "links": None})
    nodes = {n: {"loopback": loopback(n), "mgmt": mgmt(n), "role": r} for n, (_, r) in NODES.items()}
    uplinks = [{"node": n, "port": port(c), "isp": isp, "capacity_bps": cap} for n, c, isp, cap in UPLINKS]
    return {"capacity_bps": LINK_CAPACITY_BPS, "nodes": nodes, "links": links, "lsps": lsps, "uplinks": uplinks}


def node_config(n, topo):
    idx, role = NODES[n]
    B = '/configure router "Base"'
    V = '/configure service vprn "INTERNET"'
    c = [f"# {n} - SR OS 22 MD-CLI (paste after 'edit-config exclusive', then 'commit')",
         f'/configure system name "{n}"',
         "/configure system load-balancing l4-load-balancing true",
         "/configure system grpc admin-state enable",
         "/configure system grpc allow-unsecure-connection",
         "/configure system grpc gnmi admin-state enable",
         f'/configure system security user-params local-user user "{MGMT_USER}" access grpc true',
         f"{B} autonomous-system {ASN}",
         f"{B} router-id {loopback(n)}",
         f"{B} ecmp 16",
         f'{B} interface "system" ipv4 primary address {loopback(n)} prefix-length 32',
         f"{B} mpls-labels sr-labels start 20000 end 29999"]
    ifs = []
    for l in topo["links"]:
        for me, peer, prt, pport, ip in ((l["a"], l["b"], l["a_port"], l["b_port"], l["a_ip"]),
                                          (l["b"], l["a"], l["b_port"], l["a_port"], l["b_ip"])):
            if me != n:
                continue
            name = f"to-{peer}-{prt.replace('/', '-')}"
            ifs.append((name, l["metric"]))
            c += connector_commands(prt) + [f"/configure port {prt} admin-state enable",
                  f'/configure port {prt} description "{l["kind"]} link {l["id"]} to {peer} {pport}"',
                  f'{B} interface "{name}" port {prt}',
                  f'{B} interface "{name}" ipv4 primary address {ip} prefix-length 31']
    c += [f"{B} isis 0 admin-state enable",
          f"{B} isis 0 level-capability 2",
          f"{B} isis 0 area-address [49.0001]",
          f"{B} isis 0 traffic-engineering true",
          f"{B} isis 0 advertise-router-capability as",
          f"{B} isis 0 level 2 wide-metrics-only true",
          f"{B} isis 0 segment-routing prefix-sid-range global",
          f"{B} isis 0 segment-routing admin-state enable",
          f'{B} isis 0 interface "system" passive true',
          f'{B} isis 0 interface "system" ipv4-node-sid index {idx}',
          f"{B} mpls admin-state enable",
          f'{B} mpls interface "system" admin-state enable',
          f"{B} rsvp admin-state enable",
          f'{B} rsvp interface "system" admin-state enable']
    for name, metric in ifs:
        c += [f'{B} isis 0 interface "{name}" interface-type point-to-point',
              f'{B} isis 0 interface "{name}" level 2 metric {metric}',
              f'{B} mpls interface "{name}" admin-state enable',
              f'{B} rsvp interface "{name}" admin-state enable']
    # iBGP full mesh, VPN-IPv4
    c += [f"{B} bgp admin-state enable",
          f'{B} bgp group "IBGP" type internal',
          f'{B} bgp group "IBGP" peer-as {ASN}',
          f'{B} bgp group "IBGP" family vpn-ipv4 true']
    c += [f'{B} bgp neighbor "{loopback(p)}" group "IBGP"' for p in NODES if p != n]
    # RSVP LSPs (download direction: POP -> IGW)
    my_lsps = [l for l in topo["lsps"] if l["head"] == n]
    if my_lsps:
        c += lsp_commands_loose_path()
    for l in my_lsps:
        hops = [link_far_ip(topo, n, l["links"])] if l["links"] else []
        c += lsp_commands(l["name"], l["path"], loopback(l["dst"]), hops)
    # Internet VPRN + port to the iperf VM
    net = host_net(n)
    c += connector_commands(HOST_PORT) + [f"/configure port {HOST_PORT} admin-state enable",
          f'/configure port {HOST_PORT} description "iperf host"',
          f"/configure port {HOST_PORT} ethernet mode access",
          f"{V} admin-state enable", f"{V} service-id 100", f'{V} customer "1"', f"{V} ecmp 16",
          f"{V} bgp-ipvpn mpls admin-state enable",
          f'{V} bgp-ipvpn mpls route-distinguisher "{ASN}:{100 + idx}"',
          f'{V} bgp-ipvpn mpls vrf-target community "target:{ASN}:100"',
          f"{V} bgp-ipvpn mpls auto-bind-tunnel resolution filter",
          f"{V} bgp-ipvpn mpls auto-bind-tunnel resolution-filter rsvp true",
          # return direction (IGW -> POP) has no RSVP LSPs: it rides the IS-IS SR tunnels.
          # POP -> IGW keeps using RSVP because RSVP has the better tunnel-table preference.
          f"{V} bgp-ipvpn mpls auto-bind-tunnel resolution-filter sr-isis true",
          f"{V} bgp-ipvpn mpls auto-bind-tunnel ecmp 16",
          f'{V} interface "to-host" ipv4 primary address {net}.1 prefix-length 24',
          f'{V} interface "to-host" sap {HOST_PORT}']
    return "\n".join(c) + "\n"


def connector_commands(p):
    c = p.rsplit("/", 1)[0]                                   # 1/1/c2/1 -> 1/1/c2
    return [f"/configure port {c} admin-state enable", f"/configure port {c} connector breakout {BREAKOUT}"]


def link_far_ip(topo, head, link_ids):
    l = next(x for x in topo["links"] if x["id"] == link_ids[0])
    return l["b_ip"] if l["a"] == head else l["a_ip"]


def lsp_commands_loose_path():
    return ['/configure router "Base" mpls path "loose" admin-state enable']


def lsp_commands(name, path, to, strict_hops):
    """MD-CLI lines for one RSVP LSP. Also used (same syntax) by the controller."""
    M = '/configure router "Base" mpls'
    c = []
    if strict_hops:
        c.append(f'{M} path "{path}" admin-state enable')
        for i, ip in enumerate(strict_hops, start=1):
            c += [f'{M} path "{path}" hop {i} ip-address {ip}', f'{M} path "{path}" hop {i} type strict']
    c += [f'{M} lsp "{name}" admin-state enable',
          f'{M} lsp "{name}" type p2p-rsvp',
          f'{M} lsp "{name}" to {to}',
          f'{M} lsp "{name}" path-computation-method local-cspf',
          f'{M} lsp "{name}" primary "{path}" admin-state enable']
    return c


def gnmic_config(topo):
    t = "\n".join(f'  {n}:\n    address: "{v["mgmt"]}:57400"' for n, v in topo["nodes"].items())
    return f"""# generated by gen_lab.py
username: {MGMT_USER}
password: {MGMT_PASS}
insecure: true
encoding: json
log: true

targets:
{t}

subscriptions:
  ports:
    paths:
      - /state/port[port-id=*]/statistics/in-octets
      - /state/port[port-id=*]/statistics/out-octets
      - /state/port[port-id=*]/oper-state
    mode: stream
    stream-mode: sample
    sample-interval: 5s

outputs:
  prom:
    type: prometheus
    listen: :9804
    path: /metrics
    event-processors:
      - oper-state-num
      - counters-to-int

processors:
  oper-state-num:
    event-strings:
      value-names: [".*oper-state$"]
      transforms:
        - replace: {{apply-on: "value", old: "^up$", new: "1"}}
        - replace: {{apply-on: "value", old: "^(down|link-up|lower-layer-down|failed|ghost)$", new: "0"}}
  counters-to-int:
    event-convert:
      value-names: [".*octets$", ".*oper-state$"]
      type: int
"""


def rules_config(topo):
    """Prometheus rules. Uplinks and carrier links get named series so the dashboards need no port lists."""
    def sel(node, prt): return f'{{source=~"(?i){node}", port_port_id="{prt}"}}'
    r = [f"# generated by gen_lab.py - edit the PARAMETERS there, not this file",
         f"# Lab scale: {LINK_CAPACITY_BPS:g} bit/s represents a 10G carrier link (vSIM limit is ~250 packets/s per port).",
         "groups:",
         "  - name: igw-te",
         "    rules:",
         "      - record: link:out_bps",
         "        expr: rate(state_port_statistics_out_octets[30s]) * 8",
         "      - record: link:in_bps",
         "        expr: rate(state_port_statistics_in_octets[30s]) * 8",
         "      - record: link:util:ratio",
         f"        expr: link:out_bps / {LINK_CAPACITY_BPS:g}",
         "",
         "      # Download direction: POP routers send towards the IGWs on the carrier ports.",
         "      # This alert is the only one that reaches the controller.",
         "      - alert: CarrierLinkCongested",
         f'        expr: link:util:ratio{{source=~"(?i)pop.*", port_port_id=~"1/1/c[234]/1"}} > {UTIL_THRESHOLD}',
         "        for: 30s",
         "        labels:",
         "          severity: critical",
         "        annotations:",
         '          summary: "{{ $labels.source }} port {{ $labels.port_port_id }} at {{ $value | humanizePercentage }}"',
         "",
         "      - alert: CarrierLinkDown",
         '        expr: state_port_oper_state{source=~"(?i)pop.*", port_port_id=~"1/1/c[234]/1"} == 0',
         "        for: 10s",
         "        labels:",
         "          severity: warning",
         "        annotations:",
         '          summary: "{{ $labels.source }} port {{ $labels.port_port_id }} is down"',
         "",
         "  # Carrier links by name (download direction = out of the POP router).",
         "  - name: carrier-links",
         "    rules:"]
    count = {}
    for l in topo["links"]:
        if l["kind"] != "carrier":
            continue
        count[(l["a"], l["b"])] = n = count.get((l["a"], l["b"]), 0) + 1
        labels = f'{{link: "{l["a"]} > {l["b"]} #{n}", pop: "{l["a"]}", igw: "{l["b"]}"}}'
        s = sel(l["a"], l["a_port"])
        r += [f"      - record: carrier:down_bps\n        expr: link:out_bps{s}\n        labels: {labels}",
              f"      - record: carrier:up_bps\n        expr: link:in_bps{s}\n        labels: {labels}",
              f"      - record: carrier:util:ratio\n        expr: link:util:ratio{s}\n        labels: {labels}",
              f"      - record: carrier:oper_state\n        expr: state_port_oper_state{s}\n        labels: {labels}"]
    r += ["",
          "  # ISP uplinks: monitored only, the controller never acts on them.",
          "  # Download = traffic coming IN from the ISP, upload = traffic going OUT to the ISP.",
          "  - name: isp-uplinks",
          "    rules:"]
    for u in topo["uplinks"]:
        labels = f'{{isp: "{u["isp"]}", pop: "{u["node"]}"}}'
        s = sel(u["node"], u["port"])
        r += [f"      - record: uplink:down_bps\n        expr: link:in_bps{s}\n        labels: {labels}",
              f"      - record: uplink:up_bps\n        expr: link:out_bps{s}\n        labels: {labels}",
              f"      - record: uplink:down:ratio\n        expr: link:in_bps{s} / {u['capacity_bps']:g}\n        labels: {labels}",
              f"      - record: uplink:up:ratio\n        expr: link:out_bps{s} / {u['capacity_bps']:g}\n        labels: {labels}",
              f"      - record: uplink:oper_state\n        expr: state_port_oper_state{s}\n        labels: {labels}"]
    r += ["",
          "      - alert: IspUplinkHighUtilisation",
          f"        expr: uplink:down:ratio > {UTIL_THRESHOLD} or uplink:up:ratio > {UTIL_THRESHOLD}",
          "        for: 1m",
          "        labels:",
          "          severity: warning",
          "        annotations:",
          '          summary: "{{ $labels.isp }} on {{ $labels.pop }} at {{ $value | humanizePercentage }} (adjust by hand with BGP)"',
          "",
          "      - alert: IspUplinkDown",
          "        expr: uplink:oper_state == 0",
          "        for: 10s",
          "        labels:",
          "          severity: critical",
          "        annotations:",
          '          summary: "{{ $labels.isp }} on {{ $labels.pop }} is down"']
    return "\n".join(r) + "\n"


def main():
    topo = build_topology()
    (ROOT / "configs").mkdir(exist_ok=True)
    for n in NODES:
        (ROOT / "configs" / f"{n}.cfg").write_text(node_config(n, topo), encoding="utf-8")
    (ROOT / "controller").mkdir(exist_ok=True)
    (ROOT / "controller" / "topology.json").write_text(json.dumps(topo, indent=1), encoding="utf-8")
    (ROOT / "monitoring").mkdir(exist_ok=True)
    (ROOT / "monitoring" / "gnmic.yml").write_text(gnmic_config(topo), encoding="utf-8")
    (ROOT / "monitoring" / "rules.yml").write_text(rules_config(topo), encoding="utf-8", newline="\n")
    print(f"{len(NODES)} configs, {len(topo['links'])} links, {len(topo['lsps'])} base LSPs written")


if __name__ == "__main__":
    main()
