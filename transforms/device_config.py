"""Intent compiler: device configuration renderer.

One vendor-agnostic intent graph in, one platform-specific configuration
out. The intent model never mentions Junos/XR/EOS knobs - the renderer
selected by ``DcimPlatform.name`` owns every vendor-specific decision.

Intent is stable; renderers change.

Renderer selection is data-driven: adding a vendor means adding one
render function and one platform record in the SoT - the schema, the
checks and every other renderer stay untouched.

Registered renderers: IOS-XE, EOS, SR Linux, IOS-XR, Junos, FRR. Which
*shape* a renderer emits (provider edge vs customer edge) also follows from
the contract graph rather than from a flag on the device.

BGP has a second source besides the contracts: the RoutingBGPSession and
RoutingBGPPeerGroup objects of the device (schemas/routing_bgp.yml), read by
transforms/bgp.py and spelled per platform. They hold a session no contract
describes - the vpn-ipv4 overlay between the PEs and their route reflector,
a PE-CE session in a VRF - together with the VRFs the device carries
(IpamVRFRouteDistinguisher). EOS, IOS-XE, SR Linux and IOS-XR render them;
IOS-XR renders nothing else, it has no contract-derived shape. A neighbor
named by both sources fails the artifact.

``core-rr-01`` was a vJunos router until the lab had to run on hosts
without CPU virtualization; it is SR Linux now. Nothing in the intent
model moved - one `DcimPlatform` field in the SoT did. The Junos renderer
below stays registered and unchanged, which is what makes moving back a
one-field edit rather than a rewrite.
"""

import importlib.util
import ipaddress
import pathlib
import re

import jinja2
from infrahub_sdk.transforms import InfrahubTransform


def _sibling(name):
    """A module that sits next to this file, loaded from this file's own commit.

    Infrahub imports a transform under a module name that carries its commit,
    so every commit gets its own copy. A plain ``import topology`` would not: it
    is cached under that one name for the life of the worker process, and a
    worker that has rendered before would go on running the module of an
    older commit against the query of the new one.
    """
    path = pathlib.Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_{abs(hash(str(path)))}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# works under Infrahub's loader and the orchestrator's spec_from_file_location
# loader alike: neither needs this directory on sys.path
bgp = _sibling("bgp")
topology = _sibling("topology")

LOOPBACK_PREFIXES = ("loopback", "system", "lo")

# Hybrid rendering: Python owns the decisions, Jinja2 owns the vendor
# syntax. Renderers that have moved to a template build a flat view and
# hand it to templates/<platform>.j2; StrictUndefined turns a view/template
# mismatch into a failed artifact instead of a silently blank line.
TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "templates"
_JINJA = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATE_DIR)),
    undefined=jinja2.StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


def render_template(name, view):
    return _JINJA.get_template(name).render(**view)


# EOS access baseline - box-local, not intent (like SRL_LABEL_RANGE).
# The PE artifacts must survive a full `configure replace`, so they carry
# what keeps the box reachable: the management port, its default route, the
# admin account and the management APIs the delivery/telemetry stack uses.
# The secret is the sha512 crypt of the lab admin/admin password; a fixed
# hash (rather than `secret 0`) keeps the config diff stable across pushes.
EOS_MGMT_INTERFACE = "Management0"
EOS_ADMIN_USER = "admin"
EOS_ADMIN_SECRET_SHA512 = (
    "$6$hywdiPd2Ong5XKfc$oSYu.ACZ7.CxW9tW8y7jb/lqSZGt21/kt7WhCE8/"
    "p6oI2gJkdQdH/y840upBTdlytlyw7Bf98f/Q.op0r169m."
)


def mgmt_gateway(cidr):
    """First host of the management subnet - the containerlab mgmt bridge
    convention (172.20.20.1). The SoT models the management prefix but no
    gateway, so it is derived, never a new intent field."""
    if not cidr:
        return None
    net = ipaddress.ip_interface(cidr).network
    return str(next(net.hosts()))

# SR Linux spells the BGP address families differently from the intent
# vocabulary: a contract says `vpn-ipv4`, the box says
# `l3vpn-ipv4-unicast`. That translation is renderer-owned vendor
# knowledge - it must never leak back into IntentRoutingContract.
SRL_AFI_SAFI = {
    "ipv4-unicast": "ipv4-unicast",
    "ipv6-unicast": "ipv6-unicast",
    "vpn-ipv4": "l3vpn-ipv4-unicast",
    "vpn-ipv6": "l3vpn-ipv6-unicast",
}

# LDP on SR Linux refuses to start without a dynamic label range to draw
# from, and the range is not derivable from intent - it is a box-local
# resource, like a line number.
SRL_LABEL_BLOCK = "ldp-labels"
SRL_LABEL_RANGE = (10000, 20000)


# --------------------------------------------------------------------------
# Intent-graph extraction helpers
# --------------------------------------------------------------------------

def _v(attr):
    return attr.get("value") if attr else None


def _node(rel):
    return rel.get("node") if rel else None


def _edges(rel):
    return [e["node"] for e in rel["edges"]] if rel else []


def _iface_ips(iface):
    ips = iface.get("ip_addresses")
    return [_v(ip["address"]) for ip in _edges(ips)] if ips else []


def parse_device(data):
    node = data["DcimDevice"]["edges"][0]["node"]
    platform = _node(node.get("platform")) or {}
    # far ends come from the addressing plan (point-to-point subnets),
    # not from cables - see transforms/topology.py
    peers = topology.link_peers(topology.address_index(data))
    interfaces = []
    for iface in _edges(node["interfaces"]):
        remote = peers.get((_v(node["name"]), _v(iface["name"])))
        interfaces.append({
            "name": _v(iface["name"]),
            "description": _v(iface.get("description")),
            "role": _v(iface.get("role")),
            "ips": _iface_ips(iface),
            "remote": remote,
        })
    asn = _node(node.get("asn"))
    primary = _node(node.get("primary_address"))
    vrf_instances = parse_vrf_instances(node)
    return {
        "vrf_instances": vrf_instances,
        # the device's BGP session / peer group objects, platform-neutral
        "bgp": bgp.parse(node, interfaces, vrf_instances),
        "name": _v(node["name"]),
        "role": _v(node.get("role")),
        # the out-of-band management address (CIDR) - not an interface in
        # the intent model, but a config replace without it locks you out
        "primary_address": _v(primary["address"]) if primary else None,
        "platform": _v(platform.get("name")),
        "capabilities": {
            _v(c["name"])
            for c in _edges((_node(node.get("device_type")) or {}).get("capabilities"))
        },
        "asn": _v(asn["asn"]) if asn else None,
        "interfaces": interfaces,
    }


def parse_vrf_instances(node):
    """This PE's IpamVRFRouteDistinguisher per VRF name: its own RD plus its routed
    attachment interfaces (each gets ``vrf forwarding``). Members are L3
    only - checks/vrf_instance_integrity.py rejects switchports.

    With it: the route targets of the VRF (they are the service's, the same
    on every PE) and what this PE redistributes into the VRF's BGP table."""
    instances = {}
    for inst in _edges(node.get("vrf_instances")):
        vrf = _node(inst.get("vrf"))
        if not vrf:
            continue
        instances[_v(vrf["name"])] = {
            "rd": _v(inst.get("route_distinguisher")),
            "interfaces": {_v(i["name"]) for i in _edges(inst.get("interfaces"))},
            "import_rt": _v((_node(inst.get("import_rt")) or _node(vrf.get("import_rt")) or {}).get("name")),
            "export_rt": _v((_node(inst.get("export_rt")) or _node(vrf.get("export_rt")) or {}).get("name")),
            "redistribute": _v(inst.get("bgp_redistribute")) or [],
        }
    return instances


def vrf_rd(device, vrf_name):
    """The RD of ``vrf_name`` on this PE - always the PE's own instance,
    never a VRF-wide value: one RD per PE is what keeps both paths of a
    dual-homed site alive through the route reflector."""
    inst = device["vrf_instances"].get(vrf_name)
    if not inst or not inst["rd"]:
        raise ValueError(
            f"{device['name']}: VRF {vrf_name} has no IpamVRFRouteDistinguisher with a "
            f"route_distinguisher on this device - create the instance and "
            f"run the vrf_rd generator"
        )
    return inst["rd"]


def interface_vrf(device, iface, cust_vrf_by_neighbor_dev):
    """The VRF an L3 interface forwards in.

    An explicit IpamVRFRouteDistinguisher binding wins. Without one, fall back to the
    contract-derived rule: a ``cust`` interface facing a CE of a tenant
    contract sits in that tenant's VRF."""
    for vrf_name, inst in device["vrf_instances"].items():
        if iface["name"] in inst["interfaces"]:
            return vrf_name
    remote_dev = iface["remote"]["device"] if iface["remote"] else None
    vrf_name = cust_vrf_by_neighbor_dev.get(remote_dev)
    return vrf_name if vrf_name and iface["role"] == "cust" else None


def _invariant_type(typename):
    """The invariant's kind IS its type (ADR-0017 D3):
    IntentNoLeakInvariant -> no_leak."""
    stem = typename.removeprefix("Intent").removesuffix("Invariant")
    return re.sub(r"(?<!^)(?=[A-Z])", "_", stem).lower()


def _contract_intent(node):
    """A contract's intent context: (invariant types, tenant node).

    Contracts hang straight off their intent; the invariants that
    guarantee it are referenced on the same node:
    contract -> intent -> tenant and contract -> intent -> invariants.
    """
    intent = _node(node.get("intent")) or {}
    tenant = _node(intent.get("tenant"))
    invariants = [
        _invariant_type(i["__typename"])
        for i in _edges(intent.get("invariants"))
    ]
    return invariants, tenant


def parse_contracts(data):
    contracts = []
    for node in _edges(data["IntentRoutingContract"]):
        invariants, tenant = _contract_intent(node)
        vrf = None
        if tenant:
            vrfs = _edges(tenant.get("vrfs"))
            if vrfs:
                v = vrfs[0]
                import_rt = _node(v.get("import_rt"))
                export_rt = _node(v.get("export_rt"))
                # no RD here: it is per PE (IpamVRFRouteDistinguisher), see vrf_rd()
                vrf = {
                    "name": _v(v["name"]),
                    "import_rt": _v(import_rt["name"]) if import_rt else None,
                    "export_rt": _v(export_rt["name"]) if export_rt else None,
                }
        contracts.append({
            "name": _v(node["name"]),
            "role": _v(node["role"]),
            "peer_asn": _v(node["peer_asn"]),
            "afi_safis": _v(node["afi_safis"]) or [],
            "max_prefixes_ipv4": _v(node.get("max_prefixes_ipv4")),
            "max_prefixes_ipv6": _v(node.get("max_prefixes_ipv6")),
            "local_preference": _v(node.get("local_preference")),
            "require_communities": _v(node.get("require_communities")) or [],
            "attach_communities": _v(node.get("attach_communities")) or [],
            "zone": _v((_node(node.get("zone")) or {}).get("name")),
            "export_deny_zones": [
                _v(z["name"]) for z in _edges(node.get("export_deny_zones"))
            ],
            "export_tenants": [
                _v(t["name"]) for t in _edges(node.get("export_tenants"))
            ],
            "tenant": _v(tenant["name"]) if tenant else None,
            "tenant_community": _v(tenant.get("tenant_community")) if tenant else None,
            "vrf": vrf,
            "pe_devices": _parse_contract_devices(node.get("pe_devices")),
            "ce_devices": _parse_contract_devices(node.get("ce_devices")),
            "allowed_prefixes": [
                _v(p["prefix"]) for p in _edges(node.get("allowed_prefixes"))
            ],
            "invariants": invariants,
        })
    return contracts


def _parse_contract_devices(rel):
    devices = []
    for node in _edges(rel):
        asn = _node(node.get("asn"))
        devices.append({
            "name": _v(node["name"]),
            # the far-side ASN: renderers whose CLI has no `remote-as
            # external` (IOS-XE) read it off the modeled peer device
            "asn": _v(asn["asn"]) if asn else None,
            "interfaces": [
                {"name": _v(i["name"]), "ips": _iface_ips(i)}
                for i in _edges(node.get("interfaces"))
            ],
        })
    return devices


def parse_security(data, device_role):
    policies = []
    for node in _edges(data.get("IntentSecurityContract") or {"edges": []}):
        if _v(node["attach_device_role"]) != device_role:
            continue
        rules = []
        for rule in _edges(node.get("rules")):
            src_zone = _node(rule.get("src_zone"))
            rules.append({
                "name": _v(rule["name"]),
                "index": _v(rule["index"]),
                "action": _v(rule["action"]),
                "protocol": _v(rule["protocol"]),
                "dst_ports": _v(rule.get("dst_ports")) or [],
                "src_zone": _v(src_zone["name"]) if src_zone else None,
                "dst_prefixes": [
                    _v(p["prefix"]) for p in _edges(rule.get("dst_prefixes"))
                ],
            })
        rules.sort(key=lambda r: r["index"] or 0)
        _, tenant = _contract_intent(node)
        policies.append({
            "name": _v(node["name"]),
            "ddos_profile": _v(node["ddos_profile"]),
            "attach_interface_role": _v(node["attach_interface_role"]),
            "tenant": _v(tenant["name"]) if tenant else None,
            "rules": rules,
        })
    return policies


def loopback_iface(interfaces):
    """First loopback-ish interface carrying an address."""
    for iface in interfaces:
        name = (iface["name"] or "").lower()
        if name.startswith(LOOPBACK_PREFIXES) and iface["ips"]:
            return iface
    return None


def loopback_ip(interfaces):
    """First loopback-ish interface address, without the mask."""
    iface = loopback_iface(interfaces)
    return iface["ips"][0].split("/")[0] if iface else None


def remote_asn(contract, side, device_name):
    """ASN of a named device on one side of a contract.

    A contract's ``peer_asn`` is written from the provider's point of view,
    so a CE cannot read the provider's ASN off it. Renderers whose CLI has
    no ``remote-as external`` (IOS-XE) read it off the modeled peer device
    instead - still derived, never a new intent field.
    """
    for device in contract[side]:
        if device["name"] == device_name:
            return device["asn"]
    return None


def is_customer_side(device, contracts):
    """True when the device only ever sits on the ``ce_devices`` side.

    Dispatching on this rather than on ``role`` keeps the renderer honest:
    the PEs are ce_devices of the core contract (they are RR *clients*) and
    pe_devices of the tenant contract, so only a device that is never a
    pe_device is a customer/peer endpoint.
    """
    name = device["name"]
    on_ce = any(name in {d["name"] for d in c["ce_devices"]} for c in contracts)
    on_pe = any(name in {d["name"] for d in c["pe_devices"]} for c in contracts)
    return on_ce and not on_pe


def is_route_reflector(device, contracts):
    """True when the device is a ``pe_device`` of a ``core`` contract.

    The reflector reflects a contract but terminates no tenant VRF, so it
    is neither a provider edge nor a customer edge - it needs its own
    shape. In this lab only ``core-rr-01`` matches; the PEs sit on the
    ``ce_devices`` side of the core contract (they are RR *clients*).
    """
    return any(
        c["role"] == "core"
        and device["name"] in {d["name"] for d in c["pe_devices"]}
        for c in contracts
    )


def edge_sessions(device, contract, local_side):
    """Derive BGP sessions from the modeled point-to-point links.

    Walks the device's interfaces: any interface linked to a device on
    the *other* side of the contract yields one session (local ip,
    neighbor ip). No session objects are modeled - sessions are a
    consequence of the contract plus the topology.
    """
    remote_side = "ce_devices" if local_side == "pe_devices" else "pe_devices"
    local_names = {d["name"] for d in contract[local_side]}
    remote_names = {d["name"] for d in contract[remote_side]}
    if device["name"] not in local_names:
        return []

    sessions = []
    for iface in device["interfaces"]:
        remote = iface["remote"]
        if not remote or remote["device"] not in remote_names:
            continue
        if not iface["ips"] or not remote["ips"]:
            continue
        sessions.append({
            "interface": iface["name"],
            "local_ip": iface["ips"][0].split("/")[0],
            "neighbor_ip": remote["ips"][0].split("/")[0],
            "neighbor_device": remote["device"],
        })
    return sessions


def denied_communities(contracts, peering_contract):
    """Tenant communities that must be filtered outbound on a peering
    contract: every no-leak tenant that denies this contract's zone and is
    not explicitly exported here."""
    denied = []
    for other in contracts:
        if not other["tenant"] or "no_leak" not in other["invariants"]:
            continue
        if peering_contract["zone"] not in other["export_deny_zones"]:
            continue
        if other["tenant"] in peering_contract["export_tenants"]:
            continue
        if other["tenant_community"]:
            denied.append((other["tenant"], other["tenant_community"]))
    return sorted(set(denied))


def _wildcard(prefix):
    net = ipaddress.ip_network(prefix)
    return f"{net.network_address} {net.hostmask}"


# --------------------------------------------------------------------------
# Renderers - one per platform, freely replaceable
# --------------------------------------------------------------------------

def _contract_owns_bgp(device, owner):
    """One source of BGP per device where a contract shape writes the whole
    BGP block: session objects next to it would be left out without a word."""
    if (device["bgp"] or {}).get("configured"):
        raise ValueError(
            f"{device['name']}: its BGP is compiled from {owner} and it also has BGP session "
            f"objects - keep one"
        )


def _no_bgp_objects(device, platform):
    """Platforms whose renderer reads contracts only."""
    if (device["bgp"] or {}).get("configured"):
        raise ValueError(
            f"{device['name']}: BGP session objects are not rendered for {platform} - "
            f"describe its BGP with a routing contract"
        )


def render_cisco_iosxe(device, contracts, policies):
    """IOS-XE has three shapes in this lab.

    Route reflector: an IGP/LDP core underlay plus a vpnv4 reflector
    session per client. Provider edge: VRFs, vpnv4 to the route reflector,
    per-tenant address families. Customer edge: advertise exactly the
    prefixes the contract authorizes and nothing else. Which one is
    rendered follows from the contract graph, not from a flag on the
    device - ``core-rr-01`` moved here from SR Linux because the free
    7220 IXR chassis has no MPLS, and nothing in the intent model changed.
    """
    if is_route_reflector(device, contracts):
        _contract_owns_bgp(device, "a core contract")
        return _iosxe_route_reflector(device, contracts)
    if is_customer_side(device, contracts):
        _contract_owns_bgp(device, "a customer-edge contract")
        return _iosxe_customer_edge(device, contracts)
    return _iosxe_provider_edge(device, contracts, policies)


def _iosxe_route_reflector(device, contracts):
    """iBGP vpnv4 route reflector.

    The reflector is the OSPF transit between the two PEs (they meet only
    through it), so it runs area 0 on both core links and advertises its
    own loopback; LDP labels the client loopbacks so the reflected vpnv4
    next-hops resolve. Clients are the core contract's ``ce_devices`` -
    the PEs - exactly the inverse of the RR-client block the PE renderers
    emit toward this device's loopback.
    """
    lo = loopback_ip(device["interfaces"])
    lines = [
        "! Compiled by InfraHub - intent artifact, do not hand-edit",
        f"hostname {device['name']}",
        "ip cef",
        "mpls label protocol ldp",
        "!",
    ]

    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        addr = ipaddress.ip_interface(iface["ips"][0])
        lines.append(f"interface {iface['name']}")
        if iface["description"]:
            lines.append(f" description {iface['description']}")
        lines.append(f" ip address {addr.ip} {addr.netmask}")
        if iface["role"] == "core":
            lines += [" ip ospf 1 area 0", " mpls ip"]
        elif iface["name"].lower().startswith(LOOPBACK_PREFIXES):
            lines.append(" ip ospf 1 area 0")
        lines += [" no shutdown", "!"]

    lines += [
        "router ospf 1",
        f" router-id {lo}",
        " passive-interface Loopback0",
        "!",
        "mpls ldp router-id Loopback0 force",
        "!",
    ]

    lines.append(f"router bgp {device['asn']}")
    lines += [f" bgp router-id {lo}", " bgp log-neighbor-changes"]

    for c in contracts:
        if c["role"] != "core":
            continue
        if device["name"] not in {d["name"] for d in c["pe_devices"]}:
            continue
        clients = []
        for client in c["ce_devices"]:
            client_lo = loopback_ip(
                [{"name": i["name"], "ips": i["ips"]} for i in client["interfaces"]]
            )
            if not client_lo:
                continue
            clients.append(client_lo)
            lines += [
                f" neighbor {client_lo} remote-as {c['peer_asn']}",
                f" neighbor {client_lo} update-source Loopback0",
            ]
        lines.append(" !")
        lines.append(" address-family vpnv4")
        for client_lo in clients:
            lines += [
                f"  neighbor {client_lo} activate",
                f"  neighbor {client_lo} send-community extended",
                f"  neighbor {client_lo} route-reflector-client",
            ]
        lines.append(" exit-address-family")
    lines.append("!")

    return "\n".join(lines) + "\n"


def _iosxe_customer_edge(device, contracts):
    lines = [
        "! Compiled by InfraHub - intent artifact, do not hand-edit",
        f"hostname {device['name']}",
        "ip cef",
        "!",
    ]

    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        addr = ipaddress.ip_interface(iface["ips"][0])
        lines.append(f"interface {iface['name']}")
        if iface["description"]:
            lines.append(f" description {iface['description']}")
        lines += [
            f" ip address {addr.ip} {addr.netmask}",
            " no shutdown",
            "!",
        ]

    my_contracts = [
        c for c in contracts
        if device["name"] in {d["name"] for d in c["ce_devices"]}
        and c["role"] in ("customer_edge", "internet_peering", "transit")
    ]

    # anchor routes so the `network` statements have something to advertise
    v4_prefixes = []
    for c in my_contracts:
        for prefix in c["allowed_prefixes"]:
            net = ipaddress.ip_network(prefix)
            if net.version == 4:
                v4_prefixes.append(net)
    for net in v4_prefixes:
        lines.append(f"ip route {net.network_address} {net.netmask} Null0")
    lines.append("!")

    if not device["asn"]:
        return "\n".join(lines) + "\n"

    lines.append(f"router bgp {device['asn']}")
    lines.append(" bgp log-neighbor-changes")

    # neighbors are declared globally on IOS-XE, activated per AF below
    sessions = []
    for c in my_contracts:
        for session in edge_sessions(device, c, "ce_devices"):
            asn = remote_asn(c, "pe_devices", session["neighbor_device"])
            lines.append(f" neighbor {session['neighbor_ip']} remote-as {asn}")
            sessions.append(session)
    lines.append(" !")

    lines.append(" address-family ipv4")
    for net in v4_prefixes:
        lines.append(f"  network {net.network_address} mask {net.netmask}")
    for session in sessions:
        lines.append(f"  neighbor {session['neighbor_ip']} activate")
    lines += [" exit-address-family", "!"]

    return "\n".join(lines) + "\n"


def _iosxe_provider_edge(device, contracts, policies):
    lines = [
        f"! Compiled by InfraHub - intent artifact, do not hand-edit",
        f"hostname {device['name']}",
        "ip cef",
        "mpls label protocol ldp",
        "!",
    ]

    # VRFs for tenant contracts attached here
    my_edge = [
        c for c in contracts
        if c["role"] == "customer_edge" and c["vrf"]
        and device["name"] in {d["name"] for d in c["pe_devices"]}
    ]
    for c in my_edge:
        vrf = c["vrf"]
        lines += [
            f"vrf definition {vrf['name']}",
            f" rd {vrf_rd(device, vrf['name'])}",
            " address-family ipv4",
            f"  route-target import {vrf['import_rt']}",
            f"  route-target export {vrf['export_rt']}",
            " exit-address-family",
            "!",
        ]

    # Interfaces
    cust_vrf_by_neighbor_dev = {}
    for c in my_edge:
        for d in c["ce_devices"]:
            cust_vrf_by_neighbor_dev[d["name"]] = c["vrf"]["name"]

    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        addr = ipaddress.ip_interface(iface["ips"][0])
        lines.append(f"interface {iface['name']}")
        if iface["description"]:
            lines.append(f" description {iface['description']}")
        vrf_name = interface_vrf(device, iface, cust_vrf_by_neighbor_dev)
        if vrf_name:
            lines.append(f" vrf forwarding {vrf_name}")
        lines.append(f" ip address {addr.ip} {addr.netmask}")
        if iface["role"] == "core":
            lines += [" ip ospf 1 area 0", " mpls ip"]
        elif iface["name"].lower().startswith(LOOPBACK_PREFIXES):
            # the iBGP/LDP anchor: without an area the loopback is never
            # advertised and every loopback-sourced session stays Idle
            lines.append(" ip ospf 1 area 0")
        acl = _iosxe_acl_name(policies, iface["role"])
        if acl:
            lines.append(f" ip access-group {acl} in")
        lines += [" no shutdown", "!"]

    lines += [
        "router ospf 1",
        f" router-id {loopback_ip(device['interfaces'])}",
        " passive-interface Loopback0",
        "!",
    ]

    # Security ACLs
    for policy in policies:
        lines += _iosxe_acl(policy)

    # BGP: the device's session objects first (they open the block and name
    # its neighbors), then what the contracts add
    lo = loopback_ip(device["interfaces"])
    modelled = bgp.ios_lines(device["bgp"])
    if modelled:
        lines += modelled
    else:
        lines.append(f"router bgp {device['asn']}")
        lines.append(f" bgp router-id {lo}")

    # iBGP vpnv4 to route reflector(s) - derived from the core contract
    for c in contracts:
        if c["role"] != "core":
            continue
        if device["name"] in {d["name"] for d in c["ce_devices"]}:
            for rr in c["pe_devices"]:
                rr_lo = loopback_ip(
                    [{"name": i["name"], "ips": i["ips"]} for i in rr["interfaces"]]
                )
                lines += [
                    f" neighbor {rr_lo} remote-as {c['peer_asn']}",
                    f" neighbor {rr_lo} update-source Loopback0",
                ]
                lines += [
                    " address-family vpnv4",
                    f"  neighbor {rr_lo} activate",
                    f"  neighbor {rr_lo} send-community extended",
                    " exit-address-family",
                ]

    # per-tenant VRF address families
    for c in my_edge:
        pfx_list = f"{c['name'].upper()}-IN-V4"
        rm_in = f"{c['name'].upper()}-IN"
        for session in edge_sessions(device, c, "pe_devices"):
            lines += [
                f" address-family ipv4 vrf {c['vrf']['name']}",
                f"  neighbor {session['neighbor_ip']} remote-as {c['peer_asn']}",
                f"  neighbor {session['neighbor_ip']} activate",
                f"  neighbor {session['neighbor_ip']} send-community both",
                f"  neighbor {session['neighbor_ip']} route-map {rm_in} in",
            ]
            if c["max_prefixes_ipv4"]:
                lines.append(
                    f"  neighbor {session['neighbor_ip']} maximum-prefix "
                    f"{c['max_prefixes_ipv4']} 80 warning-only"
                )
            lines.append(" exit-address-family")
    lines.append("!")

    # Prefix authorization + attribute policy
    for c in my_edge:
        pfx_list = f"{c['name'].upper()}-IN-V4"
        rm_in = f"{c['name'].upper()}-IN"
        seq = 5
        for prefix in c["allowed_prefixes"]:
            if ipaddress.ip_network(prefix).version != 4:
                continue
            lines.append(f"ip prefix-list {pfx_list} seq {seq} permit {prefix}")
            seq += 5
        communities = " ".join(c["require_communities"] + c["attach_communities"])
        lines += [
            f"route-map {rm_in} permit 10",
            f" match ip address prefix-list {pfx_list}",
        ]
        if communities:
            lines.append(f" set community {communities} additive")
        if c["local_preference"]:
            lines.append(f" set local-preference {c['local_preference']}")
        lines += [f"route-map {rm_in} deny 20", "!"]

    return "\n".join(lines) + "\n"


def _iosxe_acl_name(policies, iface_role):
    for policy in policies:
        if policy["attach_interface_role"] == iface_role and policy["rules"]:
            return policy["name"].upper()
    return None


def _iosxe_acl(policy):
    if not policy["rules"]:
        return []
    lines = [f"ip access-list extended {policy['name'].upper()}"]
    if policy["ddos_profile"] != "none":
        lines.append(f" remark ddos-profile: {policy['ddos_profile']}")
    for rule in policy["rules"]:
        proto = "ip" if rule["protocol"] == "any" else rule["protocol"]
        action = "permit" if rule["action"] == "allow" else "deny"
        lines.append(f" remark {rule['name']} (src-zone: {rule['src_zone'] or 'any'})")
        dsts = rule["dst_prefixes"] or ["0.0.0.0/0"]
        for dst in dsts:
            if ipaddress.ip_network(dst).version != 4:
                continue
            dst_part = _wildcard(dst)
            if rule["dst_ports"] and proto in ("tcp", "udp"):
                for port in rule["dst_ports"]:
                    lines.append(f" {action} {proto} any {dst_part} eq {port}")
            else:
                lines.append(f" {action} {proto} any {dst_part}")
    lines += [" permit ip any any", "!"]
    return lines


def render_arista_eos(device, contracts, policies):
    """Arista EOS provider edge: Python decides, ``templates/arista_eos.j2``
    spells it.

    Everything that needs the graph (sessions from cabling, the no-leak
    community filters, ACL entries, sequence numbers) is resolved here into
    a flat view; the template holds no logic beyond loops and guards. The
    output is a complete config that survives ``configure replace`` - see
    the access baseline constants at the top of the module.
    """
    return render_template("arista_eos.j2", eos_view(device, contracts, policies))


def eos_view(device, contracts, policies):
    my_edge = [
        c for c in contracts
        if c["role"] == "customer_edge" and c["vrf"]
        and device["name"] in {d["name"] for d in c["pe_devices"]}
    ]
    my_peering = [
        c for c in contracts
        if c["role"] in ("internet_peering", "transit")
        and device["name"] in {d["name"] for d in c["pe_devices"]}
    ]

    cust_vrf_by_neighbor_dev = {}
    for c in my_edge:
        for d in c["ce_devices"]:
            cust_vrf_by_neighbor_dev[d["name"]] = c["vrf"]["name"]

    interfaces = []
    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        name = iface["name"]
        is_loopback = name.lower().startswith(LOOPBACK_PREFIXES)
        interfaces.append({
            "name": name,
            "description": iface["description"],
            "routed": (
                not name.lower().startswith(("loopback", "management"))
                and iface["role"] != "management"
            ),
            "vrf": interface_vrf(device, iface, cust_vrf_by_neighbor_dev),
            "address": iface["ips"][0],
            # EOS: passive-interface alone does not advertise the loopback;
            # it still needs an area assignment to enter OSPF at all
            "ospf": iface["role"] == "core" or is_loopback,
            "mpls": iface["role"] == "core",
            "acl": _iosxe_acl_name(policies, iface["role"]),
        })

    rr_neighbors = []
    for c in contracts:
        if c["role"] != "core":
            continue
        if device["name"] in {d["name"] for d in c["ce_devices"]}:
            for rr in c["pe_devices"]:
                rr_lo = loopback_ip(
                    [{"name": i["name"], "ips": i["ips"]} for i in rr["interfaces"]]
                )
                rr_neighbors.append({"ip": rr_lo, "remote_as": c["peer_asn"]})

    peering_sessions = []
    for c in my_peering:
        for session in edge_sessions(device, c, "pe_devices"):
            peering_sessions.append({
                "ip": session["neighbor_ip"],
                "remote_as": c["peer_asn"],
                "rm_in": f"{c['name'].upper()}-IN",
                "rm_out": f"{c['name'].upper()}-OUT",
                "max_routes": c["max_prefixes_ipv4"],
            })

    bgp_vrfs = []
    for c in my_edge:
        bgp_vrfs.append({
            "name": c["vrf"]["name"],
            "rd": vrf_rd(device, c["vrf"]["name"]),
            "import_rt": c["vrf"]["import_rt"].replace("target:", ""),
            "export_rt": c["vrf"]["export_rt"].replace("target:", ""),
            "neighbors": [
                {
                    "ip": session["neighbor_ip"],
                    "remote_as": c["peer_asn"],
                    "rm_in": f"{c['name'].upper()}-IN",
                    "max_routes": c["max_prefixes_ipv4"],
                }
                for session in edge_sessions(device, c, "pe_devices")
            ],
            "lines": [],
        })

    # The device's own BGP objects and VRF records. A VRF this PE carries
    # exists on it (`vrf instance`) whether or not a contract attaches a
    # customer to it. EOS keeps the RD and the route targets inside
    # `router bgp`: they are written once the VRF takes part in BGP here, a
    # neighbor in it or something redistributed into it. A change that adds
    # the first neighbor then carries everything that neighbor needs.
    modelled = bgp.eos_lines(device["bgp"])
    derived = {rr["ip"] for rr in rr_neighbors} | {s["ip"] for s in peering_sessions}
    derived |= {n["ip"] for vrf in bgp_vrfs for n in vrf["neighbors"]}
    for table in (device["bgp"] or {}).get("tables", []):
        for neighbor in table["neighbors"]:
            if neighbor["address"] in derived:
                raise ValueError(
                    f"{device['name']}: neighbor {neighbor['address']} comes from a routing contract "
                    f"and from a BGP session object - keep one"
                )
    by_name = {vrf["name"]: vrf for vrf in bgp_vrfs}
    for vrf_name in sorted(set(device["vrf_instances"]) | set(modelled["vrfs"])):
        inst = device["vrf_instances"].get(vrf_name) or {}
        if vrf_name not in by_name:
            if vrf_name not in modelled["vrfs"]:
                continue
            by_name[vrf_name] = {
                "name": vrf_name,
                "rd": inst.get("rd"),
                "import_rt": bgp.route_target(inst.get("import_rt")),
                "export_rt": bgp.route_target(inst.get("export_rt")),
                "neighbors": [],
                "lines": [],
            }
            bgp_vrfs.append(by_name[vrf_name])
        by_name[vrf_name]["lines"] = modelled["vrfs"].get(vrf_name, [])
    vrf_names = [c["vrf"]["name"] for c in my_edge]
    vrf_names += [n for n in sorted(set(device["vrf_instances"]) | set(modelled["vrfs"])) if n not in vrf_names]

    edge_policies = [
        {
            "prefix_list": f"{c['name'].upper()}-IN-V4",
            "prefixes": _v4_prefix_seq(c["allowed_prefixes"]),
            "rm_in": f"{c['name'].upper()}-IN",
            "communities": " ".join(
                c["require_communities"] + c["attach_communities"]
            ),
            "local_preference": c["local_preference"],
        }
        for c in my_edge
    ]

    peering_policies = []
    for c in my_peering:
        denied = denied_communities(contracts, c)
        peering_policies.append({
            "prefix_list": f"{c['name'].upper()}-IN-V4",
            "prefixes": _v4_prefix_seq(c["allowed_prefixes"]),
            "rm_in": f"{c['name'].upper()}-IN",
            "rm_out": f"{c['name'].upper()}-OUT",
            "deny_out": [
                (10 * (i + 1), f"DENY-TENANT-{tenant.upper()}")
                for i, (tenant, _community) in enumerate(denied)
            ],
            "permit_seq": 10 * (len(denied) + 1),
        })

    lo = loopback_ip(device["interfaces"])
    return {
        "hostname": device["name"],
        "access": {"user": EOS_ADMIN_USER, "secret_sha512": EOS_ADMIN_SECRET_SHA512},
        "mgmt": {
            "interface": EOS_MGMT_INTERFACE,
            "address": device.get("primary_address"),
            "gateway": mgmt_gateway(device.get("primary_address")),
        },
        "vrfs": vrf_names,
        "interfaces": interfaces,
        "router_id": lo,
        "acls": [
            {"name": p["name"].upper(), "entries": _eos_acl_entries(p)}
            for p in policies if p["rules"]
        ],
        "community_lists": [
            {"name": f"DENY-TENANT-{tenant.upper()}", "community": community}
            for c in my_peering
            for tenant, community in denied_communities(contracts, c)
        ],
        "bgp": {
            "asn": device["asn"],
            "rr_neighbors": rr_neighbors,
            "peering_sessions": peering_sessions,
            "lines": modelled["global"],
            "vrfs": bgp_vrfs,
        },
        "edge_policies": edge_policies,
        "peering_policies": peering_policies,
    }


def _v4_prefix_seq(prefixes):
    """IPv4 prefixes numbered 5, 10, 15... for a prefix-list."""
    v4 = [p for p in prefixes if ipaddress.ip_network(p).version == 4]
    return [(5 * (i + 1), p) for i, p in enumerate(v4)]


def _eos_acl_entries(policy):
    entries = []
    seq = 10
    for rule in policy["rules"]:
        proto = "ip" if rule["protocol"] == "any" else rule["protocol"]
        action = "permit" if rule["action"] == "allow" else "deny"
        dsts = rule["dst_prefixes"] or ["0.0.0.0/0"]
        for dst in dsts:
            if ipaddress.ip_network(dst).version != 4:
                continue
            if rule["dst_ports"] and proto in ("tcp", "udp"):
                for port in rule["dst_ports"]:
                    entries.append(f"{seq} {action} {proto} any {dst} eq {port}")
                    seq += 10
            else:
                entries.append(f"{seq} {action} {proto} any {dst}")
                seq += 10
    entries.append(f"{seq} permit ip any any")
    return entries


def render_juniper_junos(device, contracts, policies):
    _no_bgp_objects(device, "Junos")
    lo_iface = loopback_iface(device["interfaces"])
    lo_name = lo_iface["name"] if lo_iface else "lo0"
    lo = loopback_ip(device["interfaces"])

    lines = [
        "# Compiled by InfraHub - intent artifact, do not hand-edit",
        "# Apply with: configure; load set terminal < this file; commit",
        f"set system host-name {device['name']}",
    ]

    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        name = iface["name"]
        if iface["description"]:
            lines.append(f'set interfaces {name} description "{iface["description"]}"')
        lines.append(
            f"set interfaces {name} unit 0 family inet address {iface['ips'][0]}"
        )
        if iface["role"] == "core":
            lines.append(f"set interfaces {name} unit 0 family mpls")

    lines += [
        f"set routing-options router-id {lo}",
        f"set routing-options autonomous-system {device['asn']}",
    ]

    core_ifaces = [
        i for i in device["interfaces"] if i["role"] == "core" and i["ips"]
    ]
    for iface in core_ifaces:
        lines.append(
            f"set protocols ospf area 0.0.0.0 interface {iface['name']}.0 "
            f"interface-type p2p"
        )
    lines.append(f"set protocols ospf area 0.0.0.0 interface {lo_name}.0 passive")
    for iface in core_ifaces:
        lines.append(f"set protocols mpls interface {iface['name']}.0")
        lines.append(f"set protocols ldp interface {iface['name']}.0")

    # Route-reflector role: clients derived from the core contract
    for c in contracts:
        if c["role"] != "core":
            continue
        if device["name"] not in {d["name"] for d in c["pe_devices"]}:
            continue
        lines += [
            "set protocols bgp group rr-clients type internal",
            f"set protocols bgp group rr-clients local-address {lo}",
            f"set protocols bgp group rr-clients cluster {lo}",
        ]
        if "vpn-ipv4" in c["afi_safis"]:
            lines.append(
                "set protocols bgp group rr-clients family inet-vpn unicast"
            )
        for client in c["ce_devices"]:
            client_lo = loopback_ip(client["interfaces"])
            lines.append(
                f"set protocols bgp group rr-clients neighbor {client_lo}"
            )

    return "\n".join(lines) + "\n"


def render_nokia_srlinux(device, contracts, policies):
    """SR Linux has three shapes in this lab.

    Customer edge: eBGP to the PE, advertising exactly the prefixes the
    contract authorizes. Route reflector: an OSPF/LDP core underlay plus a
    vpn-ipv4 reflector session per client. Which one is rendered follows
    from the contract graph, not from a flag on the device.

    A device no routing contract names gets neither: its interfaces, and
    the BGP its own session objects describe (``_srl_modelled``). That is
    how the customer edges run today - their eBGP session to the PE is a
    RoutingBGPSession, not a contract.

    ``core-rr-01`` used to be the reflector here, until the lab had to run
    on a host without a Nokia chassis license: the free 7220 IXR image has
    no MPLS at all, so the reflector moved to Cisco IOL and SR Linux took
    over the customer edges (which need only plain eBGP). The reflector
    body below stays registered and unchanged - dormant, like the Junos
    renderer - so moving a reflector back onto a licensed 7250 chassis is
    one field in the SoT and nothing here.
    """
    if is_customer_side(device, contracts):
        _contract_owns_bgp(device, "a customer-edge contract")
        return _srl_customer_edge(device, contracts)
    if is_route_reflector(device, contracts):
        _contract_owns_bgp(device, "a core contract")
        return _srl_route_reflector(device, contracts, policies)
    return _srl_modelled(device)


def _srl_modelled(device):
    """SR Linux device outside every routing contract: interfaces, the
    default network-instance, and BGP as its session objects describe it
    (transforms/bgp.py). No IGP and no LDP: nothing asks for them."""
    lines = [
        "# Compiled by InfraHub - intent artifact, do not hand-edit",
        "# Apply with: sr_cli --candidate-mode < this file, then `commit stay`",
    ]
    lines += _srl_interfaces_and_netinst(device)
    lines += bgp.srlinux_lines(device["bgp"], router_id=_srl_router_id(device))
    return "\n".join(lines) + "\n"


def _srl_interfaces_and_netinst(device):
    """The interface + default network-instance scaffolding both SR Linux
    shapes share: every addressed port up with an ipv4 subinterface, then
    bound into the default network-instance."""
    lines = []
    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        name = iface["name"]
        lines.append(f"set / interface {name} admin-state enable")
        if iface["description"]:
            lines.append(
                f'set / interface {name} description "{iface["description"]}"'
            )
        lines += [
            f"set / interface {name} subinterface 0 admin-state enable",
            f"set / interface {name} subinterface 0 ipv4 admin-state enable",
            f"set / interface {name} subinterface 0 ipv4 address {iface['ips'][0]}",
        ]

    lines += [
        "set / network-instance default type default",
        "set / network-instance default admin-state enable",
    ]
    for iface in device["interfaces"]:
        if iface["ips"]:
            lines.append(
                f"set / network-instance default interface {iface['name']}.0"
            )
    return lines


def _srl_router_id(device):
    """A CE carries no loopback, so its BGP router-id is the first
    non-management interface address; a reflector uses its loopback."""
    lo = loopback_ip(device["interfaces"])
    if lo:
        return lo
    for iface in device["interfaces"]:
        if iface["role"] != "management" and iface["ips"]:
            return iface["ips"][0].split("/")[0]
    return None


def _srl_customer_edge(device, contracts):
    """SR Linux customer edge.

    The customer prefixes are not on any interface, so they are anchored
    as blackhole statics and released by an export policy that also tags
    the contract communities - the same shape ``render_frr`` uses, in SR
    Linux's routing-policy grammar. IPv4 only, matching the other CE
    renderers. Validated against SR Linux 24.10.1 on a 7220 IXR-D3L.
    """
    my_contracts = [
        c for c in contracts
        if device["name"] in {d["name"] for d in c["ce_devices"]}
        and c["role"] in ("customer_edge", "internet_peering", "transit")
    ]

    lines = [
        "# Compiled by InfraHub - intent artifact, do not hand-edit",
        "# Apply with: sr_cli --candidate-mode < this file, then `commit stay`",
    ]
    lines += _srl_interfaces_and_netinst(device)

    if not device["asn"]:
        return "\n".join(lines) + "\n"

    v4_prefixes = []
    for c in my_contracts:
        for prefix in c["allowed_prefixes"]:
            if ipaddress.ip_network(prefix).version == 4 and prefix not in v4_prefixes:
                v4_prefixes.append(prefix)

    communities = []
    for c in my_contracts:
        for comm in c["require_communities"] + c["attach_communities"]:
            if comm not in communities:
                communities.append(comm)

    prefix_set, comm_set, policy = "customer-prefixes", "customer-comms", "export-customer"

    if v4_prefixes:
        lines.append(
            "set / network-instance default next-hop-groups group blackhole blackhole"
        )
        for prefix in v4_prefixes:
            lines += [
                f"set / network-instance default static-routes route {prefix} "
                f"admin-state enable",
                f"set / network-instance default static-routes route {prefix} "
                f"next-hop-group blackhole",
                f"set / routing-policy prefix-set {prefix_set} prefix {prefix} "
                f"mask-length-range exact",
            ]
    if communities:
        lines.append(
            f"set / routing-policy community-set {comm_set} member "
            f"[ {' '.join(communities)} ]"
        )
    lines.append(
        f"set / routing-policy policy {policy} default-action policy-result reject"
    )
    if v4_prefixes:
        lines += [
            f"set / routing-policy policy {policy} statement 10 match "
            f"prefix-set {prefix_set}",
            f"set / routing-policy policy {policy} statement 10 action "
            f"policy-result accept",
        ]
        if communities:
            lines.append(
                f"set / routing-policy policy {policy} statement 10 action "
                f"bgp communities add {comm_set}"
            )

    bgp = "set / network-instance default protocols bgp"
    lines += [
        f"{bgp} admin-state enable",
        f"{bgp} autonomous-system {device['asn']}",
        f"{bgp} router-id {_srl_router_id(device)}",
        f"{bgp} afi-safi ipv4-unicast admin-state enable",
    ]

    # one eBGP group toward the provider; neighbors follow modeled cabling
    sessions = []
    for c in my_contracts:
        for session in edge_sessions(device, c, "ce_devices"):
            asn = remote_asn(c, "pe_devices", session["neighbor_device"])
            sessions.append((session["neighbor_ip"], asn))
    if sessions:
        lines += [
            f"{bgp} group to-pe admin-state enable",
            f"{bgp} group to-pe peer-as {sessions[0][1]}",
            f"{bgp} group to-pe export-policy [ {policy} ]",
            f"{bgp} group to-pe afi-safi ipv4-unicast admin-state enable",
        ]
        for neighbor_ip, _ in sessions:
            lines += [
                f"{bgp} neighbor {neighbor_ip} admin-state enable",
                f"{bgp} neighbor {neighbor_ip} peer-group to-pe",
            ]

    return "\n".join(lines) + "\n"


def _srl_route_reflector(device, contracts, policies):
    """SR Linux vpn-ipv4 route reflector - dormant since core-rr-01 moved
    to Cisco IOL, kept so a reflector can return to a licensed 7250 chassis
    as a one-field SoT change.

    LDP is emitted only where the device type claims the ``mpls`` capability.
    No contract asks for LDP - it is a mechanism this renderer picks to
    satisfy an MPLS forwarding plane, so a platform that cannot run it
    simply gets a config without it.

    The l3vpn address family is the opposite case: ``afi_safis`` names it
    in the contract, so it is always emitted. Point this renderer at a
    chassis that has no l3vpn support (any 7220 IXR fixed-form box) and
    the commit fails - loudly, which is correct. Intent that the hardware
    cannot honor is a violation to surface, not a line to drop.
    """
    lo = loopback_ip(device["interfaces"])
    lo_iface = loopback_iface(device["interfaces"])
    core_ifaces = [
        i for i in device["interfaces"] if i["role"] == "core" and i["ips"]
    ]

    lines = [
        "# Compiled by InfraHub - intent artifact, do not hand-edit",
        "# Apply with: sr_cli --candidate-mode < this file, then `commit stay`",
    ]
    lines += _srl_interfaces_and_netinst(device)

    ospf = "set / network-instance default protocols ospf instance main"
    lines += [
        f"{ospf} admin-state enable",
        f"{ospf} version ospf-v2",
        f"{ospf} router-id {lo}",
    ]
    for iface in core_ifaces:
        lines.append(
            f"{ospf} area 0.0.0.0 interface {iface['name']}.0 "
            f"interface-type point-to-point"
        )
    if lo_iface:
        lines.append(f"{ospf} area 0.0.0.0 interface {lo_iface['name']}.0 passive true")

    if "mpls" in device["capabilities"] and core_ifaces:
        start, end = SRL_LABEL_RANGE
        ldp = "set / network-instance default protocols ldp"
        lines += [
            f"set / system mpls label-ranges dynamic {SRL_LABEL_BLOCK} "
            f"start-label {start} end-label {end}",
            f"{ldp} dynamic-label-block {SRL_LABEL_BLOCK}",
            f"{ldp} admin-state enable",
        ]
        for iface in core_ifaces:
            lines.append(
                f"{ldp} discovery interfaces interface {iface['name']}.0 "
                f"ipv4 admin-state enable"
            )

    if not device["asn"]:
        return "\n".join(lines) + "\n"

    bgp = "set / network-instance default protocols bgp"
    lines += [
        f"{bgp} admin-state enable",
        f"{bgp} autonomous-system {device['asn']}",
        f"{bgp} router-id {lo}",
        f"{bgp} afi-safi ipv4-unicast admin-state enable",
    ]

    # Route-reflector role: clients derived from the core contract
    for c in contracts:
        if c["role"] != "core":
            continue
        if device["name"] not in {d["name"] for d in c["pe_devices"]}:
            continue
        families = [
            SRL_AFI_SAFI[afi]
            for afi in c["afi_safis"]
            if afi in SRL_AFI_SAFI and SRL_AFI_SAFI[afi] != "ipv4-unicast"
        ]
        for family in families:
            lines.append(f"{bgp} afi-safi {family} admin-state enable")
        lines += [
            f"{bgp} group rr-clients admin-state enable",
            f"{bgp} group rr-clients peer-as {c['peer_asn']}",
            f"{bgp} group rr-clients route-reflector cluster-id {lo}",
            f"{bgp} group rr-clients route-reflector client true",
            f"{bgp} group rr-clients transport local-address {lo}",
        ]
        for family in families:
            lines.append(
                f"{bgp} group rr-clients afi-safi {family} admin-state enable"
            )
        for client in c["ce_devices"]:
            client_lo = loopback_ip(
                [{"name": i["name"], "ips": i["ips"]} for i in client["interfaces"]]
            )
            lines += [
                f"{bgp} neighbor {client_lo} admin-state enable",
                f"{bgp} neighbor {client_lo} peer-group rr-clients",
            ]

    return "\n".join(lines) + "\n"


def render_cisco_iosxr(device, contracts, policies):
    """Cisco IOS-XR: Python decides, ``templates/cisco_iosxr.j2`` spells it.

    The underlay follows the same rule as on every other platform (area 0
    on the core links and the loopback, LDP only where the device type
    claims ``mpls``). BGP is what the device's session objects say and
    nothing else: IOS-XR has no contract-derived shape, so a route
    reflector here is a peer group of clients, not a ``core`` contract.
    """
    lo = loopback_ip(device["interfaces"])
    interfaces, ospf, core = [], [], []
    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        addr = ipaddress.ip_interface(iface["ips"][0])
        name = iface["name"]
        is_loopback = name.lower().startswith(LOOPBACK_PREFIXES)
        interfaces.append({
            "name": name,
            "description": iface["description"],
            "vrf": interface_vrf(device, iface, {}),
            "address": f"{addr.ip} {addr.netmask}",
        })
        if is_loopback:
            ospf.append({"name": name, "passive": True})
        elif iface["role"] == "core":
            ospf.append({"name": name, "passive": False})
            core.append(name)
    return render_template("cisco_iosxr.j2", {
        "hostname": device["name"],
        "interfaces": interfaces,
        "router_id": lo,
        "ospf": ospf if lo else [],
        "ldp": core if "mpls" in device["capabilities"] else [],
        "bgp": bgp.iosxr_lines(device["bgp"]),
    })


def render_frr(device, contracts, policies):
    _no_bgp_objects(device, "FRR")
    lines = [
        "! Compiled by InfraHub - intent artifact, do not hand-edit",
        "frr defaults traditional",
        f"hostname {device['name']}",
        "!",
    ]

    for iface in device["interfaces"]:
        if not iface["ips"]:
            continue
        lines.append(f"interface {iface['name']}")
        if iface["description"]:
            lines.append(f" description {iface['description']}")
        lines.append(f" ip address {iface['ips'][0]}")
        lines.append("!")

    # CE / peer role: advertise exactly the prefixes the contract authorizes
    my_contracts = [
        c for c in contracts
        if device["name"] in {d["name"] for d in c["ce_devices"]}
        and c["role"] in ("customer_edge", "internet_peering", "transit")
    ]

    # anchor routes so `network` statements activate
    for c in my_contracts:
        for prefix in c["allowed_prefixes"]:
            if ipaddress.ip_network(prefix).version == 4:
                lines.append(f"ip route {prefix} blackhole")
    lines.append("!")

    if device["asn"]:
        lines.append(f"router bgp {device['asn']}")
        lo = loopback_ip(device["interfaces"])
        if lo:
            lines.append(f" bgp router-id {lo}")
        for c in my_contracts:
            # the provider-side ASN is not part of a CE-scoped contract view;
            # eBGP with `remote-as external` keeps the CE config mechanism-free
            for session in edge_sessions(device, c, "ce_devices"):
                lines.append(
                    f" neighbor {session['neighbor_ip']} remote-as external"
                )
        lines.append(" address-family ipv4 unicast")
        for c in my_contracts:
            for prefix in c["allowed_prefixes"]:
                if ipaddress.ip_network(prefix).version == 4:
                    lines.append(f"  network {prefix}")
            for session in edge_sessions(device, c, "ce_devices"):
                lines.append(f"  neighbor {session['neighbor_ip']} activate")
        lines += [" exit-address-family", "!"]

    lines += ["line vty", "!"]
    return "\n".join(lines) + "\n"


# juniper_junos has no device today; it stays registered so re-platforming a
# node back onto vJunos is one field in the SoT and nothing here.
RENDERERS = {
    "cisco_iosxe": render_cisco_iosxe,
    "arista_eos": render_arista_eos,
    "nokia_srlinux": render_nokia_srlinux,
    # the SoT spells this platform "IOSXR"; the netmiko-style name works too
    "IOSXR": render_cisco_iosxr,
    "cisco_iosxr": render_cisco_iosxr,
    "juniper_junos": render_juniper_junos,
    "frr": render_frr,
}


class DeviceConfigTransform(InfrahubTransform):
    query = "device_config"

    async def transform(self, data):
        device = parse_device(data)
        contracts = parse_contracts(data)
        policies = parse_security(data, "pe" if device["role"] == "edge" else device["role"])

        renderer = RENDERERS.get(device["platform"] or "")
        if renderer is None:
            return (
                f"# No renderer registered for platform "
                f"'{device['platform']}' (device {device['name']}).\n"
                f"# Intent stays stable - add a renderer, not a schema field.\n"
            )
        return renderer(device, contracts, policies)
