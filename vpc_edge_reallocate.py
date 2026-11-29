#!/usr/bin/env python3
"""Move one VPC's service router to other Edge nodes (VCF 9.x / NSX).

Uses the gateway reallocation API:
    POST /policy/api/v1/orgs/{org}/projects/{project}/infra/gateways/action/reallocate
    {"gateway_path": "<vpc path>", "preferred_edge_paths": [<active>, <standby>]}

  * The new nodes must be in the Edge (or VNA) cluster the VPC already uses.
  * An active-standby VPC needs two nodes: --active and --standby.
  * --rebalance sends gateway_path only and lets NSX pick the nodes.

THIS IS DISRUPTIVE: VPC traffic through the service router is interrupted
and the gateway statistics are reset. Without --apply the script only shows
the current state and the plan (dry run). With --apply it asks for
confirmation (skip with --yes), sends the request, and then polls
GET .../vpcs/{vpc}/state until the VPC runs on the requested nodes.

Password: NSX_PASSWORD environment variable, or a hidden prompt.
"""
import argparse
import getpass
import json
import os
import re
import sys
import time

import requests
import urllib3

NODE_SPLIT = re.compile(r"/(edge-nodes|virtual-network-appliances)/")


class NsxClient:
    def __init__(self, manager, user, password, verify, timeout):
        if not manager.startswith("http"):
            manager = f"https://{manager}"
        self.base = manager.rstrip("/") + "/policy/api/v1"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.auth = (user, password)
        self.session.verify = verify
        self.session.headers.update({"Accept": "application/json"})

    def get(self, path, params=None):
        resp = self.session.get(f"{self.base}{path}", params=params,
                                timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def get_all(self, path):
        results, params = [], {}
        while True:
            data = self.get(path, params=params)
            results.extend(data.get("results", []))
            if not data.get("cursor"):
                return results
            params = {"cursor": data["cursor"]}

    def post(self, path, body):
        resp = self.session.post(f"{self.base}{path}", json=body,
                                 timeout=self.timeout)
        resp.raise_for_status()
        return resp.json() if resp.content else {}


def find_one(items, key, what):
    matches = [i for i in items if key in (i.get("id"), i.get("display_name"),
                                           i.get("path"))]
    if len(matches) != 1:
        names = ", ".join(i.get("display_name", i.get("id")) for i in items)
        sys.exit(f"[!] {what} '{key}': {len(matches)} matches. Available: {names}")
    return matches[0]


def read_state(nsx, vpc_path, names):
    """Return [(ha_status, edge_path), ...] from the VPC state API."""
    state = nsx.get(f"{vpc_path}/state")
    nodes = []
    for n in state.get("per_node_status", []):
        path = n.get("edge_path", "")
        if path and path not in names:
            try:
                names[path] = nsx.get(path).get("display_name") or path
            except requests.RequestException:
                names[path] = path.split("/")[-1]
        nodes.append((n.get("high_availability_status", "UNKNOWN"), path))
    return nodes


def show_state(title, nodes, names):
    print(title)
    if not nodes:
        print("    (no service router nodes)")
    for ha, path in sorted(nodes):
        print(f"    {ha:<8} {names.get(path, path)}")


def cluster_members(nsx, cluster_path, kind):
    sub = "edge-nodes" if kind == "edge-nodes" else "virtual-network-appliances"
    return nsx.get_all(f"{cluster_path}/{sub}")


def parse_args():
    p = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  %(prog)s -m nsx.example -k -p default --vpc vpc01 "
               "--active edge01 --standby edge02\n"
               "  %(prog)s -m nsx.example -k -p default --vpc vpc01 "
               "--active edge01 --standby edge02 --apply\n"
               "  %(prog)s -m nsx.example -k -p default --vpc vpc01 "
               "--rebalance --apply")
    p.add_argument("-m", "--manager", default=os.getenv("NSX_MANAGER"))
    p.add_argument("-u", "--user", default=os.getenv("NSX_USER"))
    p.add_argument("--org", default="default")
    p.add_argument("-p", "--project", required=True, help="project ID or name")
    p.add_argument("--vpc", required=True, help="VPC ID or name")
    p.add_argument("--active", help="Edge node for the ACTIVE SR (name/ID/path)")
    p.add_argument("--standby", help="Edge node for the STANDBY SR (name/ID/path)")
    p.add_argument("--rebalance", action="store_true",
                   help="let NSX choose the nodes (no preferred_edge_paths)")
    p.add_argument("--apply", action="store_true",
                   help="really send the reallocation (default: dry run)")
    p.add_argument("-y", "--yes", action="store_true",
                   help="do not ask for confirmation with --apply")
    p.add_argument("--wait", type=int, default=180,
                   help="seconds to wait for the new state (default 180)")
    tls = p.add_mutually_exclusive_group()
    tls.add_argument("--ca-bundle")
    tls.add_argument("-k", "--insecure", action="store_true")
    p.add_argument("--timeout", type=int, default=60)
    args = p.parse_args()
    if args.rebalance and (args.active or args.standby):
        p.error("--rebalance cannot be used with --active/--standby")
    if not args.rebalance and not args.active:
        p.error("give --active (and --standby), or --rebalance")
    return args


def main():
    args = parse_args()
    manager = args.manager or input("NSX Manager FQDN: ").strip()
    user = args.user or input("User name [admin]: ").strip() or "admin"
    password = os.getenv("NSX_PASSWORD") or getpass.getpass("Password: ")
    verify = args.ca_bundle or True
    if args.insecure:
        verify = False
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    nsx = NsxClient(manager, user, password, verify, args.timeout)

    project = find_one(nsx.get_all(f"/orgs/{args.org}/projects"),
                       args.project, "Project")
    project_path = f"/orgs/{args.org}/projects/{project['id']}"
    vpc = find_one(nsx.get_all(f"{project_path}/vpcs"), args.vpc, "VPC")
    vpc_path = vpc.get("path") or f"{project_path}/vpcs/{vpc['id']}"
    print(f"[*] VPC: {vpc.get('display_name')}  ({vpc_path})")

    names = {}
    before = read_state(nsx, vpc_path, names)
    show_state("[*] Current state:", before, names)
    if not before:
        sys.exit("[!] This VPC has no service router; nothing to reallocate.")

    # The cluster the VPC already runs on; new nodes must come from it.
    clusters = set()
    for _, path in before:
        parts = NODE_SPLIT.split(path, maxsplit=1)
        if len(parts) == 3:
            clusters.add((parts[0], parts[1]))
    if len(clusters) != 1:
        sys.exit(f"[!] Cannot decide the cluster from state: {clusters}")
    cluster_path, kind = clusters.pop()
    members = cluster_members(nsx, cluster_path, kind)
    for m in members:
        names.setdefault(m["path"], m.get("display_name", m["id"]))
    print(f"[*] Cluster: {cluster_path.split('/')[-1]}  members: "
          + ", ".join(m.get("display_name", m["id"]) for m in members))

    body = {"gateway_path": vpc_path}
    wanted = {}
    if not args.rebalance:
        active = find_one(members, args.active, "Active node")
        preferred = [active["path"]]
        wanted[active["path"]] = "ACTIVE"
        ha_nodes = [n for n in before if n[0] in ("ACTIVE", "STANDBY")]
        if args.standby:
            standby = find_one(members, args.standby, "Standby node")
            if standby["path"] == active["path"]:
                sys.exit("[!] --active and --standby must be different nodes")
            preferred.append(standby["path"])
            wanted[standby["path"]] = "STANDBY"
        elif len(ha_nodes) > 1:
            sys.exit("[!] This VPC is active-standby; give --standby as well "
                     "(the API needs two nodes to keep HA).")
        body["preferred_edge_paths"] = preferred
        if set(preferred) == {p for _, p in before} and all(
                wanted.get(p) == ha for ha, p in before):
            print("[=] The VPC already runs on the requested nodes. Nothing to do.")
            return 0

    url = f"{project_path}/infra/gateways/action/reallocate"
    print("[*] Request:")
    print(f"    POST /policy/api/v1{url}")
    print("    " + json.dumps(body, indent=2).replace("\n", "\n    "))
    if wanted:
        print("[*] Plan: " + ", ".join(
            f"{names.get(p) or p.split('/')[-1]}={ha}" for p, ha in wanted.items()))

    if not args.apply:
        print("\n[dry run] Nothing was changed. Add --apply to send the request.")
        return 0

    print("\n[!] WARNING: this interrupts traffic through the VPC service router"
          " and resets its statistics.")
    if not args.yes:
        if not sys.stdin.isatty():
            sys.exit("[!] Use --yes with --apply in non-interactive mode")
        if input(f"Type the VPC name '{vpc.get('display_name')}' to continue: "
                 ).strip() != vpc.get("display_name"):
            sys.exit("[-] Cancelled")

    result = nsx.post(url, body)
    print("[+] Reallocation request accepted"
          + (f": {json.dumps(result)}" if result else ""))

    # Poll the VPC state until it shows the requested nodes.
    deadline = time.time() + args.wait
    after = []
    while time.time() < deadline:
        time.sleep(5)
        try:
            after = read_state(nsx, vpc_path, names)
        except requests.RequestException as exc:
            print(f"    state not ready yet: {exc}")
            continue
        if not wanted:  # rebalance: wait until the placement changes
            if sorted(after) != sorted(before) and any(
                    h == "ACTIVE" for h, _ in after):
                break
        elif {p for _, p in after} == set(wanted):
            break
    show_state("[*] New state:", after, names)

    if not wanted and sorted(after) == sorted(before):
        print("[=] Placement unchanged; NSX kept the same nodes "
              "(or the change is not visible yet).")
        return 0

    if wanted:
        got = {p: ha for ha, p in after}
        if set(got) != set(wanted):
            print("[!] The VPC is not on the requested nodes yet. "
                  "Check the state again later.")
            return 1
        if got != wanted:
            print("[!] Nodes moved, but the ACTIVE/STANDBY roles differ from "
                  "the request (NSX decides the roles).")
    print("[+] Done")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except requests.HTTPError as exc:
        sys.exit(f"[API error] HTTP {exc.response.status_code}: {exc.response.text}")
    except requests.RequestException as exc:
        sys.exit(f"[Connection error] {exc}")
