#!/usr/bin/env python3
"""Map every VPC in an NSX project (VCF 9.x) to its Edge nodes.

Chain: VPC -> VPC attachment -> VPC connectivity profile -> Transit Gateway
       -> TGW state (TGW Active/Standby Edge nodes)
       -> TGW attachment -> external connection -> Tier-0 -> Tier-0 state

Read-only: this script sends GET requests only.
Both the TGW SR nodes (from the TGW state API) and the Tier-0 SR nodes are
reported. If the TGW runs on a different Edge cluster than its Tier-0, the
row gets a warning in the Note column.

Password: NSX_PASSWORD environment variable, or a hidden prompt.
"""
import argparse
import csv
import getpass
import json
import os
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

HEADERS = [
    "Project", "VPC Name", "VPC ID", "Private CIDR", "Transit GW", "Type",
    "TGW Edge Cluster", "TGW Active Nodes", "TGW Standby Nodes",
    "TGW Other Nodes", "Tier-0 GW", "Edge Cluster", "T0 Active Nodes", "T0 Standby Nodes",
    "T0 Other Nodes", "Note",
]


class NsxClient:
    def __init__(self, manager, user, password, verify, timeout, dump_dir=None):
        if not manager.startswith("http"):
            manager = f"https://{manager}"
        self.base = manager.rstrip("/")
        self.timeout = timeout
        self.dump_dir = Path(dump_dir) if dump_dir else None
        if self.dump_dir:
            self.dump_dir.mkdir(parents=True, exist_ok=True)
        self.cache = {}
        self.session = requests.Session()
        self.session.auth = (user, password)
        self.session.verify = verify
        self.session.headers.update({"Accept": "application/json"})
        retry = Retry(total=3, backoff_factor=1,
                      status_forcelist=[429, 502, 503, 504],
                      allowed_methods=["GET"])
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def get(self, path, prefix="/policy/api/v1", params=None):
        key = (prefix, path, tuple(sorted((params or {}).items())))
        if key in self.cache:
            return self.cache[key]
        resp = self.session.get(f"{self.base}{prefix}{path}",
                                params=params, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if self.dump_dir:
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{path}_{len(self.cache)}")
            (self.dump_dir / f"{name[-180:]}.json").write_text(
                json.dumps(data, indent=2), encoding="utf-8")
        self.cache[key] = data
        return data

    def get_all(self, path):
        """Return all results of a list API (follows the cursor)."""
        results, params = [], {}
        while True:
            data = self.get(path, params=params)
            results.extend(data.get("results", []))
            cursor = data.get("cursor")
            if not cursor:
                return results
            params = {"cursor": cursor}

    def name_of(self, path):
        try:
            return self.get(path).get("display_name") or path.split("/")[-1]
        except requests.RequestException:
            return path.split("/")[-1]

    def transport_node_name(self, node_id):
        try:
            data = self.get(f"/transport-nodes/{node_id}", prefix="/api/v1")
            return data.get("display_name") or node_id
        except requests.RequestException:
            return node_id


def join(values):
    return ", ".join(sorted(set(v for v in values if v))) or "-"


def edge_node_name(nsx, node):
    """Display name of one per_node_status entry (Tier-0 or TGW state)."""
    node_id = node.get("transport_node_id", "").split("/")[-1]
    if node_id:
        return nsx.transport_node_name(node_id)
    edge_path = node.get("edge_path", "")
    return nsx.name_of(edge_path) if edge_path else "unknown"


def parse_node_status(nsx, per_node_status, preferred=()):
    """Group per_node_status entries by HA state; also return the Edge clusters."""
    nodes = {"ACTIVE": [], "STANDBY": [], "OTHER": []}
    clusters = set()
    for node in per_node_status:
        edge_path = node.get("edge_path", "")
        ha = node.get("high_availability_status", "UNKNOWN")
        label = edge_node_name(nsx, node)
        if edge_path in preferred:
            label += "*"
        if "/edge-nodes/" in edge_path:
            clusters.add(edge_path.split("/edge-nodes/")[0])
        if ha in ("ACTIVE", "STANDBY"):
            nodes[ha].append(label)
        else:
            nodes["OTHER"].append(f"{label}({ha})")
    return nodes, clusters


def get_tgw_state(nsx, tgw_path):
    """TGW SR nodes from GET <tgw_path>/state (empty for a distributed TGW)."""
    nodes, clusters = parse_node_status(
        nsx, nsx.get(f"{tgw_path}/state").get("per_node_status", []))
    return {
        "clusters": clusters,
        "active": join(nodes["ACTIVE"]),
        "standby": join(nodes["STANDBY"]),
        "other": join(nodes["OTHER"]),
        "empty": not any(nodes.values()),
    }


def get_tier0_info(nsx, t0_path):
    locale_services = nsx.get_all(f"{t0_path}/locale-services")
    preferred, configured = set(), set()
    for ls in locale_services:
        if ls.get("edge_cluster_path"):
            configured.add(ls["edge_cluster_path"])
        preferred.update(ls.get("preferred_edge_paths", []))

    status = nsx.get(f"{t0_path}/state").get("tier0_status", {})
    nodes, actual = parse_node_status(
        nsx, status.get("per_node_status", []), preferred)

    return {
        "name": nsx.name_of(t0_path),
        "clusters": actual or configured,
        "active": join(nodes["ACTIVE"]),
        "standby": join(nodes["STANDBY"]),
        "other": join(nodes["OTHER"]),
        "empty": not any(nodes.values()),
    }


def get_tgw_connections(nsx, tgw_path):
    """Return the external connection paths attached to a Transit Gateway."""
    return [a["connection_path"]
            for a in nsx.get_all(f"{tgw_path}/attachments")
            if a.get("connection_path")]


def get_ctgw_clusters(nsx, tgw_path):
    """Edge clusters set on the CTGW itself (verify the field with --dump-json)."""
    clusters = set()
    for cfg in nsx.get_all(f"{tgw_path}/centralized-configs"):
        clusters.update(cfg.get("edge_cluster_paths", []))
    return clusters


def map_tgw(nsx, tgw_path):
    """Return a list of partial rows for one Transit Gateway."""
    base = {"Transit GW": nsx.name_of(tgw_path)}
    tgw_notes = []
    try:
        tgw = get_tgw_state(nsx, tgw_path)
        base.update({
            "TGW Edge Cluster": join(nsx.name_of(p) for p in tgw["clusters"]),
            "TGW Active Nodes": tgw["active"],
            "TGW Standby Nodes": tgw["standby"],
            "TGW Other Nodes": tgw["other"],
        })
    except requests.RequestException as exc:
        tgw = None
        tgw_notes.append(f"TGW state lookup failed: {exc}")
    connections = get_tgw_connections(nsx, tgw_path)
    if not connections:
        return [{**base, "Type": "No external connection",
                 "Note": "; ".join(tgw_notes)}]

    central = [c for c in connections if "/gateway-connections/" in c]
    if not central:
        if all("/distributed-" in c for c in connections):
            return [{**base, "Type": "Distributed",
                     "Note": "; ".join(tgw_notes + [
                         "No Tier-0 path. Check VNA separately if services are used."])}]
        return [{**base, "Type": "Unknown",
                 "Note": "; ".join(tgw_notes + [
                     f"Unknown connection: {join(connections)}"])}]

    rows = []
    for conn_path in central:
        t0_path = nsx.get(conn_path).get("tier0_path")
        if not t0_path:
            rows.append({**base, "Type": "Centralized",
                         "Note": "; ".join(tgw_notes + [
                             f"No tier0_path in {conn_path}"])})
            continue
        t0 = get_tier0_info(nsx, t0_path)
        notes = list(tgw_notes)
        if t0["empty"]:
            notes.append("Tier-0 state returned no nodes")
        if tgw and tgw["empty"]:
            notes.append("TGW state returned no nodes")
        # Prefer the clusters the TGW actually runs on; fall back to its config.
        ctgw = tgw["clusters"] if tgw else set()
        if not ctgw:
            try:
                ctgw = get_ctgw_clusters(nsx, tgw_path)
            except requests.RequestException as exc:
                notes.append(f"CTGW config lookup failed: {exc}")
        if not ctgw:
            notes.append("CTGW Edge cluster not confirmed")
        elif ({p.split('/')[-1] for p in ctgw}
              != {p.split('/')[-1] for p in t0["clusters"]}):
            notes.append("WARNING: CTGW cluster differs from Tier-0 cluster: "
                         + join(nsx.name_of(p) for p in ctgw))
        rows.append({
            **base,
            "Type": "Centralized",
            "Tier-0 GW": t0["name"],
            "Edge Cluster": join(nsx.name_of(p) for p in t0["clusters"]),
            "T0 Active Nodes": t0["active"],
            "T0 Standby Nodes": t0["standby"],
            "T0 Other Nodes": t0["other"],
            "Note": "; ".join(notes),
        })
    return rows


def map_vpc(nsx, project_path, vpc):
    attachments = nsx.get_all(f"{project_path}/vpcs/{vpc['id']}/attachments")
    profiles = {a.get("vpc_connectivity_profile") for a in attachments}
    profiles.add(vpc.get("vpc_connectivity_profile"))
    profiles.discard(None)
    if not profiles:
        return [{"Type": "Not connected", "Note": "No connectivity profile found"}]

    rows = []
    for profile_path in sorted(profiles):
        tgw_path = nsx.get(profile_path).get("transit_gateway_path")
        if not tgw_path:
            rows.append({"Type": "No TGW",
                         "Note": f"No transit_gateway_path in {profile_path}"})
        else:
            rows.extend(map_tgw(nsx, tgw_path))
    return rows


def choose_projects(nsx, org, requested, all_projects):
    projects = nsx.get_all(f"/orgs/{org}/projects")
    if all_projects:
        return projects
    if requested:
        selected = []
        for item in requested:
            matches = [p for p in projects
                       if item in (p.get("id"), p.get("display_name"))]
            if len(matches) != 1:
                sys.exit(f"[!] Project '{item}': {len(matches)} matches")
            selected.append(matches[0])
        return selected
    if not sys.stdin.isatty():
        sys.exit("[!] Use --project or --all-projects in non-interactive mode")
    if not projects:
        sys.exit("[!] No projects found")
    for i, p in enumerate(projects, 1):
        print(f"  {i}) {p.get('display_name')}  (id: {p.get('id')})")
    answer = input("Select numbers (e.g. 1,3) or 'all': ").strip().lower()
    if answer == "all":
        return projects
    try:
        numbers = [int(x) for x in answer.split(",")]
        if any(n < 1 or n > len(projects) for n in numbers):
            raise ValueError
    except ValueError:
        sys.exit("[!] Invalid selection")
    return [projects[n - 1] for n in numbers]


def width(text):
    """Terminal width of a string (Korean characters take two columns)."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def print_table(rows):
    columns = ["Project", "VPC Name", "Transit GW", "TGW Active Nodes",
               "TGW Standby Nodes", "Tier-0 GW", "T0 Active Nodes",
               "T0 Standby Nodes"]
    table = [columns] + [[str(r[c]) for c in columns] for r in rows]
    widths = [max(width(line[i]) for line in table) + 2
              for i in range(len(columns))]
    for n, line in enumerate(table):
        print("".join(v + " " * (w - width(v)) for v, w in zip(line, widths)))
        if n == 0:
            print("-" * sum(widths))
    for r in rows:
        if r["Note"] != "-":
            print(f"  [note] {r['VPC Name']}: {r['Note']}")


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("-m", "--manager", default=os.getenv("NSX_MANAGER"),
                   help="NSX Manager FQDN (env: NSX_MANAGER)")
    p.add_argument("-u", "--user", default=os.getenv("NSX_USER"),
                   help="user name (env: NSX_USER)")
    p.add_argument("--org", default="default")
    scope = p.add_mutually_exclusive_group()
    scope.add_argument("-p", "--project", action="append",
                       help="project ID or name (repeatable)")
    scope.add_argument("--all-projects", action="store_true")
    p.add_argument("-o", "--output", help="CSV file name")
    tls = p.add_mutually_exclusive_group()
    tls.add_argument("--ca-bundle", help="CA certificate file (PEM)")
    tls.add_argument("-k", "--insecure", action="store_true",
                     help="skip TLS certificate check")
    p.add_argument("--timeout", type=int, default=30)
    p.add_argument("--dump-json", metavar="DIR",
                   help="save raw API responses for checking")
    return p.parse_args()


def main():
    args = parse_args()
    manager = args.manager or input("NSX Manager FQDN: ").strip()
    user = args.user or input("User name [admin]: ").strip() or "admin"
    password = os.getenv("NSX_PASSWORD") or getpass.getpass("Password: ")

    verify = args.ca_bundle or True
    if args.insecure:
        verify = False
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    nsx = NsxClient(manager, user, password, verify, args.timeout, args.dump_json)
    projects = choose_projects(nsx, args.org, args.project, args.all_projects)

    rows, errors = [], 0
    for project in projects:
        project_path = f"/orgs/{args.org}/projects/{project['id']}"
        project_name = project.get("display_name", project["id"])
        try:
            vpcs = nsx.get_all(f"{project_path}/vpcs")
        except requests.RequestException as exc:
            print(f"[!] {project_name}: {exc}", file=sys.stderr)
            errors += 1
            continue
        print(f"[*] {project_name}: {len(vpcs)} VPC(s)")
        for vpc in vpcs:
            common = {
                "Project": project_name,
                "VPC Name": vpc.get("display_name", vpc["id"]),
                "VPC ID": vpc["id"],
                "Private CIDR": ";".join(vpc.get("private_ips", [])),
            }
            try:
                partial = map_vpc(nsx, project_path, vpc)
            except (requests.RequestException, ValueError) as exc:
                partial = [{"Type": "ERROR", "Note": str(exc)}]
                errors += 1
            for part in partial:
                row = {**common, **part}
                rows.append({h: row.get(h) or "-" for h in HEADERS})

    if rows:
        print("\n(* = preferred Edge node in the Tier-0 locale service)\n")
        print_table(rows)
        output = args.output or f"vpc_edge_map_{datetime.now():%Y%m%d_%H%M%S}.csv"
        with open(output, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=HEADERS)
            writer.writeheader()
            writer.writerows(rows)
        print(f"\n[+] {len(rows)} row(s) saved to {output}")
    else:
        print("[-] No VPCs found")
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except requests.HTTPError as exc:
        sys.exit(f"[API error] HTTP {exc.response.status_code}: {exc.response.text}")
    except requests.RequestException as exc:
        sys.exit(f"[Connection error] {exc}")
