# IGW TE lab: congestion-driven LSPs with open-source tools

A lab copy of the POP-to-CORE carrier network (8 Nokia SR OS 22 vSIMs in EVE-NG) with an
open-source closed loop that does what the NSP PCE proposal does at a basic level:

```
vSIM --gNMI--> gnmic --> Prometheus --alert--> Alertmanager --webhook--> controller --SSH MD-CLI--> head-end POP router
                              |
                           Grafana
```

When a carrier link from a POP router passes 80 % for 30 s, the controller finds the LSP
destinations using that link, picks the least-loaded alternative path from live telemetry,
and adds one RSVP LSP with strict hops on the head-end. The VPRN auto-bind ECMP then spreads
flows over the old and new LSPs.

**Status: nothing here has run against a real vSIM yet.** The controller logic is tested in
dry-run. The SR OS syntax and the gNMI metric names are written from knowledge of release 22
and must be checked on the first node (section 3 and 5).

> **CLI mode:** the routers now run in **classic CLI** mode (model-driven mode made the vSIMs
> reload). The files in `configs/` are still in MD-CLI syntax and were applied before the
> switch. Telemetry needs only gRPC, and the controller pushes classic CLI commands
> (`CLI_MODE: classic` in `monitoring/docker-compose.yml`).

## 1. Design

| Item | Value |
|---|---|
| IGP | IS-IS level 2, area 49.0001, SR-MPLS enabled (SRGB 20000-29999, node SID index = last loopback octet) |
| Transport | RSVP-TE LSPs from every POP router to every IGW (download direction) |
| Service | VPRN `INTERNET` (id 100) on all nodes, `auto-bind-tunnel` RSVP, ECMP 16 |
| BGP | AS 65000, iBGP full mesh, VPN-IPv4 |
| Scale | **2 Mbit/s in the lab = one 10G carrier link** (`LINK_CAPACITY_BPS` in `gen_lab.py`) |

| Node | Loopback | Mgmt (BOF) | iperf subnet on 1/1/c6/1 |
|---|---|---|---|
| DC01-IGW01 | 10.255.0.1 | 192.168.100.101 | 100.64.1.0/24 |
| DC01-IGW02 | 10.255.0.2 | 192.168.100.102 | 100.64.2.0/24 |
| DC02-IGW01 | 10.255.0.3 | 192.168.100.103 | 100.64.3.0/24 |
| DC02-IGW02 | 10.255.0.4 | 192.168.100.104 | 100.64.4.0/24 |
| POP01-R01 | 10.255.0.11 | 192.168.100.111 | 172.16.11.0/24 |
| POP01-R02 | 10.255.0.12 | 192.168.100.112 | 172.16.12.0/24 |
| POP02-R01 | 10.255.0.21 | 192.168.100.121 | 172.16.21.0/24 |
| POP02-R02 | 10.255.0.22 | 192.168.100.122 | 172.16.22.0/24 |

Links are cabled exactly as in the drawing. The nodes are 7750 SR-1s, so connector *N* in the
drawing (p1/1/N) is port `1/1/cN/1` in the configs and in the telemetry labels. Link *n* uses 10.0.*n*.0/31;
the full list with IPs is in `controller/topology.json`. Base LSPs: one LSP pinned to each
direct carrier link, one loose CSPF LSP towards IGWs with no direct link.

If your management network is not 192.168.100.0/24, change `MGMT_PREFIX` in `gen_lab.py`
and run `python gen_lab.py` again. It rewrites `configs/`, `controller/topology.json` and
`monitoring/gnmic.yml`.

## 2. Why the traffic is scaled down

A vSIM is a control-plane simulator, rate-limited to about 250 packets/s per port. Measured
on this lab: 20 Mbit/s offered, 2.8 Mbit/s delivered, 252 packets/s on the ingress port. The
loop only needs a utilisation percentage, so the lab treats **2 Mbit/s as a full 10G link**
(0.2 Mbit/s per "Gbit") and always sends 1400-byte packets. To change the scale, edit
`LINK_CAPACITY_BPS` in `gen_lab.py` and `2e6` in `monitoring/rules.yml`. Keep the total sent
into any one port below about 2.5 Mbit/s or the vSIM itself drops the excess.

## 3. Build the routers in EVE-NG

1. Add 8 Nokia vSIM nodes named as in the table, 4 to 5 GB RAM each, with at least 7 NICs
   (management + 6 ports), chassis **7750 SR-1s** as you already run it. Provision the power
   shelf, power modules, card and MDA by hand until `show card state` and `show mda` are up;
   the generated configs do not touch them. They only add the connector breakout
   (`c1-10g`, variable `BREAKOUT` in `gen_lab.py`) and everything above it.
2. Cable connectors 1 to 5 as in the drawing; connector 6 goes to the iperf VM. Connect every management port and the
   monitoring VM to one management cloud/bridge.
3. On each node set the BOF management address from the table, then switch to model-driven mode:
   ```
   bof address 192.168.100.111/24 active
   bof save
   configure system management-interface configuration-mode model-driven
   admin save
   logout
   ```
4. Log in again (MD-CLI prompt `[/]`), then:
   ```
   edit-config exclusive
   <paste configs/POP01-R01.cfg>
   commit
   admin save
   ```
   Do **one node first**. If a line is rejected, send me the error and I will fix the generator.
5. Check after all 8 are done:
   ```
   show router isis adjacency
   show router mpls lsp
   show router bgp summary
   show router 100 route-table
   show router tunnel-table
   ```

## 4. Traffic generators

Two small Linux VMs with `iperf3` are enough to start: `INET1` on POP01-R01 port 1/1/c6/1 and
`CUST1` on DC01-IGW01 port 1/1/c6/1.

```bash
# INET1 (the Internet side)
ip addr add 172.16.11.2/24 dev eth1 && ip link set eth1 up
ip route add 100.64.0.0/16 via 172.16.11.1

# CUST1 (the customer side)
ip addr add 100.64.1.2/24 dev eth1 && ip link set eth1 up
ip route add 172.16.0.0/16 via 100.64.1.1
iperf3 -s

# INET1: 96 UDP flows, about 1.8 Mbit/s in total = "9G" of download
# (measured: 51 % / 49 % over the two carrier links; 32 flows gave only 34 % / 66 %)
iperf3 -c 100.64.1.2 -u -b 19k -P 96 -l 1400 -t 900
```

Many small flows matter: ECMP is per flow, so one big flow can never be split.

## 5. Monitoring stack and controller

On a Linux VM with Docker that reaches the management network, copy the whole `igw-te-lab`
folder and run:

```bash
cd igw-te-lab/monitoring
docker compose up -d --build
```

| Tool | URL |
|---|---|
| Grafana (dashboard "IGW TE Lab - Carrier Links") | http://VM:3000 |
| Prometheus | http://VM:9090 |
| Alertmanager | http://VM:9093 |
| gnmic metrics | http://VM:9804/metrics |
| Controller page: live topology, event history, active automatic LSPs, remove button | http://VM:8080 |

First check http://VM:9804/metrics. The rules expect `state_port_statistics_out_octets` and
`state_port_oper_state` with labels `source` and `port_port_id`. If the names differ on your
release, send me a few lines of that page and I will adjust `rules.yml`.

The controller starts with `DRY_RUN=1`: it only logs the commands it would send
(`docker compose logs -f controller`). When the commands look right, set `DRY_RUN: "0"` in
`docker-compose.yml` and run `docker compose up -d`.

### Controller page

`http://VM:8080` shows what the controller sees and does, without reading logs or code:

- **Live topology:** every link coloured by utilisation, failed links dotted, routers without
  telemetry dimmed, and each automatic LSP drawn as a moving purple line along its path.
- **Event history:** one plain-language line per event (congestion, LSP created, push failed,
  congestion cleared) with the exact commands sent to the router.
- **Active automatic LSPs** with a "Remove all" button (same as `POST /cleanup`).

Grafana marks each LSP creation as a purple line on the graphs. To see the page with simulated
data on any PC with Python (no routers needed): `python controller/demo.py`, then open
http://localhost:8080.

The page has no login. That is fine in the lab; in production it must sit behind authentication,
because the button changes router configuration.

### ISP uplinks (monitored only)

The Internet-facing ports of the POP routers are shown in Grafana and on the controller page, with their own
alerts (`IspUplinkHighUtilisation`, `IspUplinkDown`). The controller never acts on them: they are balanced by
hand with BGP (prepend on the IGW side). Only `CarrierLinkCongested` is routed to the controller.

In the lab the port towards the iperf VM (`1/1/c6/1`) plays the uplink, because that is where the "Internet"
traffic enters. The list is `UPLINKS` in `gen_lab.py`: router, connector, ISP name, capacity. Edit it, run
`python gen_lab.py` (it rewrites `controller/topology.json` and `monitoring/rules.yml`), then `bash setup-vm.sh`.
Download is traffic coming in from the ISP, upload is traffic going out to it.

## 6. Test scenario

1. Start the iperf3 flow. Grafana shows about 45 % on POP01-R01 1/1/c2/1 and 1/1/c3/1 (two pinned LSPs).
2. Fail one carrier link: on POP01-R01, `configure port 1/1/c3/1 admin-state disable` + `commit`.
   LSP `to-DC01-IGW01-2` goes down and all traffic moves to 1/1/c2/1, about 90 %.
3. After 30 s `CarrierLinkCongested` fires. The controller creates `auto-DC01-IGW01-1` via
   POP01-R01 > DC02-IGW01 > DC01-IGW01 (cross link 1/1/c4/1, then the DC interconnect).
4. Traffic splits again: about 45 % on 1/1/c2/1 and 45 % on 1/1/c4/1. The alert resolves.
5. If the link is still congested after 3 minutes, the controller adds a second LSP
   (limit `MAX_AUTO_LSPS` per head-end/destination).
6. Restore the port, then remove the automatic LSPs: `curl -X POST http://VM:8080/cleanup`.

Manual trigger without Alertmanager: `docker compose exec controller python controller.py --test POP01-R01 1/1/c2/1`

## 7. Differences from the Nokia NSP PCE proposal

| NSP PCE | This lab |
|---|---|
| Topology from BGP-LS / IGP | Static `topology.json` plus port state from telemetry |
| LSP control via PCEP, LSPs delegated | Controller pushes MD-CLI config over SSH |
| Moves existing LSPs (STAR weight, global optimisation) | Adds an LSP on the least-loaded path; ECMP shifts a share of the flows |
| Per-LSP bandwidth from telemetry | Per-link utilisation only |
| Automatic re-optimisation when load drops | Manual `/cleanup` |

Known limits: the controller cannot see the real path of the loose LSPs (it assumes an IGP
shortest path), and removal of automatic LSPs is manual to avoid flapping. Natural next steps
are reading actual LSP hops from the routers, per-LSP statistics, and a real PCEP PCE
(for example OpenDaylight BGPCEP) once the basic loop works.
