#!/usr/bin/env python3
"""Load one router's BGP into Infrahub from its running config (IOS / IOS-XE).

Brownfield onboarding for the BGP model (schemas/routing_bgp.yml): reads the
`router bgp` section, and upserts the device's RoutingBGPPeerGroup and
RoutingBGPSession objects, its BGP timers and what it redistributes. After
it, the ios-configuration artifact of the device says what the device runs.

What it writes:
* DcimDevice: asn (when empty), bgp_keepalive / bgp_hold_time, bgp_redistribute
* IpamVRFRouteDistinguisher.bgp_redistribute, for `redistribute` in a VRF
* RoutingBGPPeerGroup, one per `neighbor <name> peer-group`
* RoutingBGPSession, one per neighbor address
* RoutingPolicyBGP, for a route map or prefix list a neighbor names (the
  name only: statements are not modelled)

What it never writes: a password. A neighbor that has one on the device is
listed; give it a `{{vault:<path>#<field>}}` reference by hand.

Skipped, with a note: a neighbor whose remote AS or address Infrahub does
not know (an address is created with --create-addresses), an update source
that is not an interface of the device in Infrahub, `redistribute` in a VRF
the device has no record of.

Read-only on the device (one show command). Dry run unless --apply.

    export CLI_USERNAME=cisco CLI_PASSWORD=...           # device credentials
    export INFRAHUB_ADDRESS=http://localhost:8000 INFRAHUB_API_TOKEN=...
    python scripts/bgp_from_device.py --device DC02-RR-01 --host 10.10.10.126 \\
        --branch bgp-onboarding [--create-addresses] [--apply]

    # or from a saved configuration instead of a login:
    python scripts/bgp_from_device.py --device DC02-RR-01 --config-file rr01.cfg
"""

import argparse
import ipaddress
import os
import re
import sys

FAMILY = {"ipv4": "ipv4-unicast", "ipv6": "ipv6-unicast", "vpnv4": "vpn-ipv4", "vpnv6": "vpn-ipv6"}
REDISTRIBUTE = ("connected", "static", "ospf")


# --------------------------------------------------------------------------
# The device's side
# --------------------------------------------------------------------------

def bgp_section(config):
    """The `router bgp` block of a running configuration, as (asn, lines)."""
    asn, lines = None, []
    for raw in config.replace("\r", "").splitlines():
        if asn is None:
            if m := re.match(r"^router bgp (\d+)\s*$", raw):
                asn = int(m[1])
            continue
        if raw and not raw.startswith(" "):
            break
        lines.append(raw)
    return asn, lines


def _peer():
    return {
        "remote_as": None, "description": None, "password": False, "update_source": None, "group": None,
        # families: where `activate` is said; settled: where the peer has a per-family setting
        "families": [], "settled": [], "inactive": False,
        "send_community": set(), "route_reflector_client": False, "maximum_routes": None,
        "import": {}, "export": {},
    }


def parse_bgp(config):
    """What the `router bgp` block says, or None when the device has none.

    ``{"asn", "router_id", "keepalive", "hold_time", "redistribute": {vrf: [..]},
       "groups": {name: peer}, "neighbors": {(vrf, address): peer}}`` with vrf
    None for the global table. A peer's ``import`` / ``export`` map a filter
    kind (route-map, prefix-list) to its name. A neighbor that is activated
    in no address family, itself or through its group, is ``inactive``.
    """
    asn, lines = bgp_section(config)
    if asn is None:
        return None
    out = {"asn": asn, "router_id": None, "keepalive": None, "hold_time": None,
           "redistribute": {}, "groups": {}, "neighbors": {}, "notes": []}
    family, vrf = None, None
    default_ipv4 = True  # IOS activates a neighbor in ipv4 unicast unless told not to

    def settle(p):
        if family and family not in p["settled"]:
            p["settled"].append(family)

    def peer(name):
        if name in out["groups"]:
            return out["groups"][name]
        try:
            ipaddress.ip_address(name)
        except ValueError:
            # named before its `peer-group` line, or a group used without one
            return out["groups"].setdefault(name, _peer())
        return out["neighbors"].setdefault((vrf, name), _peer())

    for raw in lines:
        line = raw.strip()
        if not line or line == "!":
            continue
        if m := re.match(r"^address-family (\S+)(?: unicast)?(?: vrf (\S+))?$", line):
            family, vrf = FAMILY.get(m[1]), m[2]
            if family is None:
                out["notes"].append(f"address-family {m[1]}: not modelled, skipped")
            continue
        if line == "exit-address-family":
            family, vrf = None, None
            continue
        if m := re.match(r"^bgp router-id (\S+)$", line):
            out["router_id"] = m[1]
        elif m := re.match(r"^timers bgp (\d+) (\d+)", line):
            out["keepalive"], out["hold_time"] = int(m[1]), int(m[2])
        elif m := re.match(r"^redistribute (\S+)", line):
            if family == "ipv4-unicast" and m[1] in REDISTRIBUTE:
                out["redistribute"].setdefault(vrf, []).append(m[1])
            else:
                out["notes"].append(f"{line}: not modelled, skipped")
        elif m := re.match(r"^neighbor (\S+) (.+)$", line):
            name, rest = m[1], m[2]
            if rest == "peer-group":
                out["groups"].setdefault(name, _peer())
                continue
            p = peer(name)
            if n := re.match(r"^peer-group (\S+)$", rest):
                p["group"] = n[1]
            elif n := re.match(r"^remote-as (\d+)$", rest):
                p["remote_as"] = int(n[1])
            elif n := re.match(r"^description (.+)$", rest):
                p["description"] = n[1].strip()
            elif rest.startswith("password "):
                p["password"] = True
            elif n := re.match(r"^update-source (\S+)$", rest):
                p["update_source"] = n[1]
            elif rest == "activate":
                if family and family not in p["families"]:
                    p["families"].append(family)
            elif n := re.match(r"^send-community(?: (extended|both|standard))?$", rest):
                p["send_community"] |= {"standard", "extended"} if n[1] == "both" else {n[1] or "standard"}
                settle(p)
            elif rest == "route-reflector-client":
                p["route_reflector_client"] = True
                settle(p)
            elif n := re.match(r"^(route-map|prefix-list) (\S+) (in|out)$", rest):
                p["import" if n[3] == "in" else "export"][n[1]] = n[2]
                settle(p)
            elif n := re.match(r"^maximum-prefix (\d+)", rest):
                p["maximum_routes"] = int(n[1])
                settle(p)
            else:
                out["notes"].append(f"neighbor {name} {rest}: not modelled, skipped")
        elif line == "no bgp default ipv4-unicast":
            default_ipv4 = False
        elif line == "bgp log-neighbor-changes":
            pass  # what the renderer always writes
        else:
            out["notes"].append(f"{line}: not modelled, skipped")

    # Where each neighbor is active: where it says `activate`, where its group
    # does, and in ipv4 unicast by itself on a device that leaves that default on.
    activated = {name: list(group["families"]) for name, group in out["groups"].items()}
    for group in out["groups"].values():
        # the group's families in the model: where its members are meant to be
        group["families"] = [f for f in FAMILY.values() if f in group["families"] + group["settled"]]
    for (in_vrf, _address), neighbor in out["neighbors"].items():
        group = out["groups"].get(neighbor["group"])
        active = set(neighbor["families"]) | set(activated.get(neighbor["group"], []))
        if default_ipv4 and in_vrf is None:
            active.add("ipv4-unicast")
        neighbor["inactive"] = not active
        # a member names its families only where they differ from its group's
        same = group is not None and active == set(group["families"])
        neighbor["families"] = [] if same or not active else [f for f in FAMILY.values() if f in active]
    return out


def read_device(host, device_type):
    from netmiko import ConnectHandler  # only needed for a login

    conn = ConnectHandler(
        device_type=device_type, host=host,
        username=os.environ["CLI_USERNAME"], password=os.environ["CLI_PASSWORD"],
        timeout=30,
    )
    try:
        return conn.send_command("show running-config | section ^router bgp")
    finally:
        conn.disconnect()


# --------------------------------------------------------------------------
# Infrahub's side
# --------------------------------------------------------------------------

STATE = """
query ($device: String!) {
  DcimDevice(name__value: $device) { edges { node { id
    asn { node { id asn { value } } }
    bgp_keepalive { value } bgp_hold_time { value } bgp_redistribute { value }
    interfaces { edges { node { id name { value }
      ... on InterfaceLayer3 { ip_addresses { edges { node { address { value } ip_namespace { node { id } } } } } } } } }
    vrf_instances { edges { node { id bgp_redistribute { value } vrf { node { id name { value } } } } } }
    routing_protocols { edges { node { id __typename
      ... on RoutingBGPPeerGroup { name { value } }
      ... on RoutingBGPSession { remote_ip { node { address { value } } } } } } }
  } } }
  RoutingAutonomousSystem { edges { node { id asn { value } } } }
  RoutingPolicyBGP { edges { node { id name { value } filter_type { value } policy_type { value } } } }
  IpamVRF { edges { node { id name { value } } } }
  IpamIPAddress { edges { node { id address { value } } } }
}
"""


class Sot:
    """What Infrahub holds for the device, and the writes."""

    def __init__(self, execute, device, apply):
        self.execute, self.device, self.apply, self.log = execute, device, apply, []
        data = execute(STATE, {"device": device})
        found = data["DcimDevice"]["edges"]
        if not found:
            raise SystemExit(f"Device {device} not found in Infrahub")
        node = found[0]["node"]
        self.id = node["id"]
        self.node = node
        self.asns = {e["node"]["asn"]["value"]: e["node"]["id"] for e in data["RoutingAutonomousSystem"]["edges"]}
        self.policies = {e["node"]["name"]["value"]: e["node"] for e in data["RoutingPolicyBGP"]["edges"]}
        self.vrfs = {e["node"]["name"]["value"]: e["node"]["id"] for e in data["IpamVRF"]["edges"]}
        self.addresses = {
            e["node"]["address"]["value"].split("/")[0]: e["node"]["id"] for e in data["IpamIPAddress"]["edges"]
        }
        self.interfaces = {e["node"]["name"]["value"]: e["node"] for e in node["interfaces"]["edges"]}
        self.instances = {
            e["node"]["vrf"]["node"]["name"]["value"]: e["node"] for e in node["vrf_instances"]["edges"]
        }
        self.groups, self.sessions = {}, {}
        for edge in node["routing_protocols"]["edges"]:
            item = edge["node"]
            if item["__typename"] == "RoutingBGPPeerGroup":
                self.groups[item["name"]["value"]] = item["id"]
            elif item["__typename"] == "RoutingBGPSession":
                self.sessions[item["remote_ip"]["node"]["address"]["value"].split("/")[0]] = item["id"]

    def write(self, kind, op, data, label):
        self.log.append(f"{op.lower():6} {kind:22} {label}")
        if not self.apply:
            return f"(dry-run {kind} {label})"
        query = f"mutation ($d: {kind}{op}Input!) {{ {kind}{op}(data: $d) {{ ok object {{ id }} }} }}"
        return self.execute(query, {"d": data})[f"{kind}{op}"]["object"]["id"]

    def namespace(self):
        """The IP namespace of the device's loopback (else of any address it has)."""
        ordered = sorted(self.interfaces.values(), key=lambda i: not i["name"]["value"].lower().startswith("loopback"))
        for iface in ordered:
            for ip in (iface.get("ip_addresses") or {}).get("edges", []):
                if (ip["node"].get("ip_namespace") or {}).get("node"):
                    return ip["node"]["ip_namespace"]["node"]["id"]
        return None


def V(value):
    return {"value": value}


def sync(parsed, sot, create_addresses=False):
    """Bring the device's BGP objects in line with ``parsed``. Returns notes."""
    notes = list(parsed["notes"])
    device = {}
    if not (sot.node.get("asn") or {}).get("node"):
        if parsed["asn"] in sot.asns:
            device["asn"] = {"id": sot.asns[parsed["asn"]]}
        else:
            notes.append(f"AS {parsed['asn']} is not a RoutingAutonomousSystem: the device's asn is not set")
    elif sot.node["asn"]["node"]["asn"]["value"] != parsed["asn"]:
        notes.append(f"the device runs AS {parsed['asn']}, Infrahub says {sot.node['asn']['node']['asn']['value']}: not changed")
    for attr, value in (("bgp_keepalive", parsed["keepalive"]), ("bgp_hold_time", parsed["hold_time"]),
                        ("bgp_redistribute", parsed["redistribute"].get(None) or None)):
        if (sot.node.get(attr) or {}).get("value") != value:
            device[attr] = V(value)
    if device:
        sot.write("DcimDevice", "Update", {"id": sot.id, **device}, f"{sot.device} ({', '.join(device)})")

    for vrf, sources in parsed["redistribute"].items():
        if vrf is None:
            continue
        inst = sot.instances.get(vrf)
        if not inst:
            notes.append(f"redistribute {', '.join(sources)} in VRF {vrf}: the device has no VRF record for it, skipped")
        elif (inst.get("bgp_redistribute") or {}).get("value") != sources:
            sot.write("IpamVRFRouteDistinguisher", "Update", {"id": inst["id"], "bgp_redistribute": V(sources)},
                      f"{vrf} on {sot.device} (bgp_redistribute)")

    def policies(peer, where):
        out = {}
        for direction, rel in (("import", "import_routing_policies"), ("export", "export_routing_policies")):
            ids = []
            for kind, name in sorted(peer[direction].items()):
                known = sot.policies.get(name)
                if known is None:
                    new_id = sot.write("RoutingPolicyBGP", "Create", {
                        "name": V(name), "filter_type": V(kind), "policy_type": V(f"{direction}-policy"),
                        "description": V(f"{kind} named by a BGP neighbor; its statements are not modelled"),
                    }, f"{name} ({kind})")
                    known = sot.policies[name] = {"id": new_id, "filter_type": V(kind), "policy_type": V(f"{direction}-policy")}
                elif known["filter_type"]["value"] != kind:
                    notes.append(f"{where}: {name} is a {known['filter_type']['value']} in Infrahub, a {kind} here")
                ids.append({"id": known["id"]})
            out[rel] = ids
        return out

    def settings(peer, where, vrf):
        data = {
            "description": V(peer["description"]),
            "afi_safis": V(peer["families"] or None),
            "send_community": V("standard" in peer["send_community"]),
            "send_community_extended": V("extended" in peer["send_community"]),
            "route_reflector_client": V(peer["route_reflector_client"]),
            "maximum_routes": V(peer["maximum_routes"]),
            **policies(peer, where),
        }
        if peer["remote_as"] is not None:
            if peer["remote_as"] in sot.asns:
                data["remote_as"] = {"id": sot.asns[peer["remote_as"]]}
            else:
                notes.append(f"{where}: AS {peer['remote_as']} is not a RoutingAutonomousSystem, remote AS not set")
        if peer["update_source"]:
            source = sot.interfaces.get(peer["update_source"])
            if source:
                data["update_source"] = {"id": source["id"]}
            else:
                notes.append(f"{where}: update source {peer['update_source']} is not an interface in Infrahub, not set")
        if vrf:
            if vrf in sot.vrfs:
                data["vrf"] = {"id": sot.vrfs[vrf]}
            else:
                notes.append(f"{where}: VRF {vrf} is not in Infrahub")
                return None
        if peer["password"]:
            notes.append(f"{where}: has a password on the device - not copied, set a vault reference")
        if peer["inactive"]:
            # configured, and exchanging nothing: kept, and left out of the artifact
            data["status"] = V("disabled")
            notes.append(f"{where}: activated in no address family on the device - loaded as disabled")
        else:
            data["status"] = V("active")
        return data

    for name, group in sorted(parsed["groups"].items()):
        where = f"peer group {name}"
        data = settings(group, where, None)
        if name in sot.groups:
            sot.write("RoutingBGPPeerGroup", "Update", {"id": sot.groups[name], **data}, name)
        else:
            sot.groups[name] = sot.write(
                "RoutingBGPPeerGroup", "Create", {"name": V(name), "device": {"id": sot.id}, **data}, name)

    for (vrf, address), neighbor in sorted(parsed["neighbors"].items(), key=lambda kv: (kv[0][0] or "", kv[0][1])):
        where = f"neighbor {address}" + (f" (VRF {vrf})" if vrf else "")
        data = settings(neighbor, where, vrf)
        if data is None:
            continue
        if neighbor["group"]:
            if neighbor["group"] not in sot.groups:
                notes.append(f"{where}: peer group {neighbor['group']} is not defined, skipped")
                continue
            data["peer_group"] = {"id": sot.groups[neighbor["group"]]}
        elif neighbor["remote_as"] is None or "remote_as" not in data:
            notes.append(f"{where}: no usable remote AS, skipped")
            continue
        if address not in sot.addresses:
            if not create_addresses:
                notes.append(f"{where}: {address} is not an IpamIPAddress (--create-addresses makes it), skipped")
                continue
            host = f"{address}/{128 if ':' in address else 32}"
            new = {"address": V(host), "description": V(f"BGP neighbor of {sot.device}")}
            if sot.namespace():
                new["ip_namespace"] = {"id": sot.namespace()}
            sot.addresses[address] = sot.write("IpamIPAddress", "Create", new, host)
        if address in sot.sessions:
            sot.write("RoutingBGPSession", "Update", {"id": sot.sessions[address], **data}, where)
        else:
            sot.sessions[address] = sot.write("RoutingBGPSession", "Create", {
                "device": {"id": sot.id}, "remote_ip": {"id": sot.addresses[address]}, **data}, where)
    return notes


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--device", required=True, help="DcimDevice name in Infrahub")
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument("--host", help="address to log in to (needs CLI_USERNAME / CLI_PASSWORD)")
    source.add_argument("--config-file", help="a saved running configuration to read instead")
    ap.add_argument("--branch", default=os.environ.get("INFRAHUB_BRANCH", "main"))
    ap.add_argument("--device-type", default="cisco_ios", help="netmiko device_type (default cisco_ios)")
    ap.add_argument("--create-addresses", action="store_true",
                    help="create a neighbor address Infrahub does not know, as a host address")
    ap.add_argument("--apply", action="store_true", help="write to Infrahub (default: dry run)")
    args = ap.parse_args()

    from infrahub_sdk import Config, InfrahubClientSync

    config = open(args.config_file).read() if args.config_file else read_device(args.host, args.device_type)
    parsed = parse_bgp(config)
    if parsed is None:
        print(f"{args.device}: no `router bgp` in its configuration, nothing to do")
        return 0

    client = InfrahubClientSync(
        address=os.environ.get("INFRAHUB_ADDRESS", "http://localhost:8000"),
        config=Config(api_token=os.environ.get("INFRAHUB_API_TOKEN")),
    )

    def execute(query, variables):
        return client.execute_graphql(query=query, variables=variables, branch_name=args.branch)

    sot = Sot(execute, args.device, args.apply)
    notes = sync(parsed, sot, create_addresses=args.create_addresses)
    print(f"{args.device} on branch {args.branch}: AS {parsed['asn']}, {len(parsed['groups'])} peer groups, "
          f"{len(parsed['neighbors'])} neighbors{'' if args.apply else '  (dry run, nothing written)'}")
    for line in sot.log:
        print(f"  {line}")
    for note in notes:
        print(f"  note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
