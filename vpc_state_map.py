#!/usr/bin/env python3
"""Show where every VPC service router runs (VCF 9.x / NSX VPC state API).

For each VPC it calls
    GET /policy/api/v1/orgs/{org}/projects/{project}/vpcs/{vpc}/state
and reads per_node_status: the Edge node (or VNA) and its HA status
(ACTIVE / STANDBY / other). A VPC with no service router returns no nodes.

Read-only: this script sends GET requests only.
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
    "Project", "VPC Name", "VPC ID", "Network Stack", "Cluster",
    "Active Nodes", "Standby Nodes", "Other Nodes", "Note",
]
# Edge node paths end in /edge-nodes/<id>; VNA paths end in
# /virtual-network-appliances/<id>. The part before is the cluster path.
NODE_SPLIT = re.compile(r"/(edge-nodes|virtual-network-appliances)/")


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

    def get(self, path, params=None):
        key = (path, tuple(sorted((params or {}).items())))
        if key in self.cache:
            return self.cache[key]
        resp = self.session.get(f"{self.base}/policy/api/v1{path}",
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


def join(values):
    return ", ".join(sorted(set(v for v in values if v))) or "-"


def vpc_state_row(nsx, vpc_path):
    state = nsx.get(f"{vpc_path}/state")
    nodes = {"ACTIVE": [], "STANDBY": [], "OTHER": []}
    clusters = set()
    for node in state.get("per_node_status", []):
        edge_path = node.get("edge_path", "")
        ha = node.get("high_availability_status", "UNKNOWN")
        label = nsx.name_of(edge_path) if edge_path else "unknown"
        parts = NODE_SPLIT.split(edge_path, maxsplit=1)
        if len(parts) == 3:
            clusters.add(parts[0])
        if ha in ("ACTIVE", "STANDBY"):
            nodes[ha].append(label)
        else:
            nodes["OTHER"].append(f"{label}({ha})")

    notes = []
    if not any(nodes.values()):
        notes.append("No service router nodes (no centralized VPC services)")
    elif nodes["STANDBY"] == [] and nodes["ACTIVE"]:
        notes.append("No STANDBY node")
    elif not nodes["ACTIVE"] and nodes["STANDBY"]:
        notes.append("WARNING: no ACTIVE node")
    return {
        "Network Stack": state.get("network_stack"),
        "Cluster": join(nsx.name_of(p) for p in clusters),
        "Active Nodes": join(nodes["ACTIVE"]),
        "Standby Nodes": join(nodes["STANDBY"]),
        "Other Nodes": join(nodes["OTHER"]),
        "Note": "; ".join(notes),
    }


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
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def print_table(rows):
    columns = ["Project", "VPC Name", "Cluster", "Active Nodes",
               "Standby Nodes", "Other Nodes"]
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
            row = {
                "Project": project_name,
                "VPC Name": vpc.get("display_name", vpc["id"]),
                "VPC ID": vpc["id"],
            }
            try:
                row.update(vpc_state_row(nsx, f"{project_path}/vpcs/{vpc['id']}"))
            except (requests.RequestException, ValueError) as exc:
                row["Note"] = f"ERROR: {exc}"
                errors += 1
            rows.append({h: row.get(h) or "-" for h in HEADERS})

    if rows:
        print()
        print_table(rows)
        output = args.output or f"vpc_state_map_{datetime.now():%Y%m%d_%H%M%S}.csv"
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
