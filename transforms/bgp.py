"""BGP of one device, read from its RoutingBGPSession / RoutingBGPPeerGroup
objects and spelled for a platform.

``parse`` turns the objects into one platform-neutral view; one function per
platform spells that view as configuration lines:

    ios_lines      Cisco IOS / IOS-XE   (templates/cisco_ios.j2)
    eos_lines      Arista EOS           (templates/arista_eos.j2)
    iosxr_lines    Cisco IOS-XR         (templates/cisco_iosxr.j2)
    srlinux_lines  Nokia SR Linux       (render_nokia_srlinux)

The model is in schemas/routing_bgp.yml. What matters here:

* A neighbor takes what it does not set from its peer group. ``own`` is what
  the neighbor itself says, ``effective`` is what applies to it.
* ``families`` uses the vocabulary of IntentRoutingContract.afi_safis
  (ipv4-unicast, vpn-ipv4, ...); every platform spells them its own way.
* One set of settings per neighbor: it applies to every family of the neighbor.
* Only objects whose status is ``active`` are rendered.

Lines are written the way the platform prints its running configuration, one
fact per line, so a device can be compared with its artifact and a change in
the objects is a change of whole lines.

A request the platform spelling cannot honor (a prefix list on IOS-XR, a VRF
neighbor on SR Linux) raises ValueError: the artifact fails where the change
is reviewed instead of rendering something else.
"""

import ipaddress

FAMILIES = ("ipv4-unicast", "ipv6-unicast", "vpn-ipv4", "vpn-ipv6")
FAMILY_ALIASES = {
    "ipv4": "ipv4-unicast",
    "ipv6": "ipv6-unicast",
    "vpnv4": "vpn-ipv4",
    "vpnv4-unicast": "vpn-ipv4",
    "vpnv6": "vpn-ipv6",
    "vpnv6-unicast": "vpn-ipv6",
}
REDISTRIBUTE = ("connected", "static", "ospf")
LOOPBACK_PREFIXES = ("loopback", "system", "lo")


def _v(attr):
    return attr.get("value") if attr else None


def _node(rel):
    return rel.get("node") if rel else None


def _edges(rel):
    return [e["node"] for e in rel["edges"]] if rel else []


def _host(cidr):
    return cidr.split("/")[0] if cidr else None


def _ip_key(address):
    ip = ipaddress.ip_address(address)
    return (ip.version, int(ip))


def families(values, where):
    """Address families in the order of FAMILIES, aliases resolved."""
    found = []
    for value in values or []:
        family = FAMILY_ALIASES.get(str(value).strip().lower(), str(value).strip().lower())
        if family not in FAMILIES:
            raise ValueError(f"{where}: unknown address family '{value}' (known: {', '.join(FAMILIES)})")
        if family not in found:
            found.append(family)
    return [f for f in FAMILIES if f in found]


def redistribute(values, where):
    found = []
    for value in values or []:
        source = str(value).strip().lower()
        if source not in REDISTRIBUTE:
            raise ValueError(f"{where}: cannot redistribute '{value}' into BGP (known: {', '.join(REDISTRIBUTE)})")
        if source not in found:
            found.append(source)
    return [s for s in REDISTRIBUTE if s in found]


def route_target(name):
    """An IpamRouteTarget name as devices write it: ``target:65010:1203`` -> ``65010:1203``."""
    return name.removeprefix("target:") if name else None


def _policies(rel):
    return sorted(
        ({"name": _v(p["name"]), "type": _v(p.get("filter_type")) or "route-map"} for p in _edges(rel)),
        key=lambda p: (p["type"], p["name"]),
    )


def _community(node):
    standard, extended = bool(_v(node.get("send_community"))), bool(_v(node.get("send_community_extended")))
    return {(True, True): "both", (True, False): "standard", (False, True): "extended"}.get((standard, extended))


def _settings(node, where):
    """What a peer group or a neighbor says itself. None / False / [] = not said."""
    source = _node(node.get("update_source"))
    remote_as = _node(node.get("remote_as"))
    return {
        "description": _v(node.get("description")) or None,
        "remote_as": _v(remote_as["asn"]) if remote_as else None,
        "update_source": _v(source["name"]) if source else None,
        # the address SR Linux sources the session from: the interface's first IPv4
        "source_address": next(
            (_host(_v(ip["address"])) for ip in _edges(source.get("ip_addresses")) if ":" not in _v(ip["address"])),
            None,
        ) if source else None,
        "password": _v(node.get("password")) or None,
        "families": families(_v(node.get("afi_safis")), where),
        "send_community": _community(node),
        "route_reflector_client": bool(_v(node.get("route_reflector_client"))),
        "maximum_routes": _v(node.get("maximum_routes")),
        "import_policies": _policies(node.get("import_routing_policies")),
        "export_policies": _policies(node.get("export_routing_policies")),
    }


def _effective(own, group):
    """A neighbor's settings with its peer group's behind them."""
    if not group:
        merged = dict(own)
    else:
        merged = {key: own[key] or group[key] for key in own}
        communities = {own["send_community"], group["send_community"]} - {None}
        if len(communities) > 1 or "both" in communities:
            merged["send_community"] = "both"
    merged["families"] = merged["families"] or ["ipv4-unicast"]
    return merged


def router_id(interfaces):
    """Loopback0's IPv4 address, else the first loopback's. ``interfaces`` are
    ``{"name", "ips"}``."""
    loopbacks = sorted(
        (i for i in interfaces if (i["name"] or "").lower().startswith(LOOPBACK_PREFIXES)),
        key=lambda i: (i["name"].lower() != "loopback0", i["name"]),
    )
    for iface in loopbacks:
        for ip in iface["ips"]:
            if ":" not in ip:
                return _host(ip)
    return None


def parse(device, interfaces, vrf_instances=None):
    """The device's BGP as every renderer reads it, or None when it has no
    BGP object and no AS.

    ``device`` is the DcimDevice node of the query (with ``bgp_peer_groups``
    and ``bgp_sessions``), ``interfaces`` its
    interfaces as ``{"name", "ips"}``, ``vrf_instances`` its
    IpamVRFRouteDistinguisher records by VRF name
    (``{"rd", "import_rt", "export_rt", "redistribute"}``).
    """
    name = _v(device["name"])
    asn_node = _node(device.get("asn"))
    asn = _v(asn_node["asn"]) if asn_node else None
    vrf_instances = vrf_instances or {}

    def active(rel):
        for node in _edges(device.get(rel)):
            if (_v(node.get("status")) or "active") == "active":
                vrf = _node(node.get("vrf"))
                yield node, _v(vrf["name"]) if vrf else None

    groups = {}
    for node, vrf in active("bgp_peer_groups"):
        group = _settings(node, f"{name}: peer group {_v(node['name'])}")
        group.update({"name": _v(node["name"]), "vrf": vrf})
        groups[group["name"]] = group
    sessions = list(active("bgp_sessions"))

    keepalive, hold_time = _v(device.get("bgp_keepalive")), _v(device.get("bgp_hold_time"))
    if bool(keepalive) != bool(hold_time):
        raise ValueError(f"{name}: bgp_keepalive and bgp_hold_time are set together or not at all")
    global_redistribute = redistribute(_v(device.get("bgp_redistribute")), f"{name}: bgp_redistribute")
    vrf_redistribute = {
        vrf: redistribute(inst.get("redistribute"), f"{name}: VRF {vrf} bgp_redistribute")
        for vrf, inst in vrf_instances.items()
    }

    has_bgp = bool(groups or sessions or global_redistribute or any(vrf_redistribute.values()))
    if not has_bgp and not asn:
        return None
    if has_bgp and not asn:
        raise ValueError(f"{name}: the device has BGP objects but no autonomous system (asn)")

    tables = {}

    def table(vrf):
        if vrf not in tables:
            inst = vrf_instances.get(vrf) or {}
            tables[vrf] = {
                "vrf": vrf,
                "rd": inst.get("rd"),
                "import_rt": route_target(inst.get("import_rt")),
                "export_rt": route_target(inst.get("export_rt")),
                "redistribute": vrf_redistribute.get(vrf, []) if vrf else global_redistribute,
                "groups": [],
                "neighbors": [],
            }
        return tables[vrf]

    table(None)
    for vrf, sources in vrf_redistribute.items():
        if sources:
            table(vrf)
    for group in groups.values():
        table(group["vrf"])["groups"].append(group)

    for node, vrf in sessions:
        remote = _node(node.get("remote_ip"))
        address = _host(_v(remote["address"])) if remote else None
        if not address:
            raise ValueError(f"{name}: a BGP session has no remote IP")
        where = f"{name}: neighbor {address}"
        own = _settings(node, where)
        group_node = _node(node.get("peer_group"))
        # The schema cannot tie a session's peer group and update source to
        # the session's device (schemas/routing_bgp.yml), so it is checked here.
        for label, peer in (("peer group", group_node), ("update source", _node(node.get("update_source")))):
            owner = _node((peer or {}).get("device"))
            if owner and _v(owner["name"]) != name:
                raise ValueError(f"{where}: its {label} {_v(peer['name'])} belongs to {_v(owner['name'])}, not to {name}")
        group = None
        if group_node:
            group = groups.get(_v(group_node["name"]))
            if group is None:
                raise ValueError(f"{where}: its peer group {_v(group_node['name'])} is not active")
            if group["vrf"] != vrf:
                raise ValueError(
                    f"{where}: it is in {'VRF ' + vrf if vrf else 'the global table'}, "
                    f"its peer group {group['name']} is not"
                )
        effective = _effective(own, group)
        if not effective["remote_as"]:
            raise ValueError(f"{where}: no remote AS, on the session or on its peer group")
        if vrf and set(effective["families"]) - {"ipv4-unicast", "ipv6-unicast"}:
            raise ValueError(f"{where}: a neighbor in VRF {vrf} carries ipv4-unicast / ipv6-unicast only")
        far = _node(((_node(remote.get("interface")) or {}).get("device")))
        table(vrf)["neighbors"].append({
            "address": address,
            "group": group["name"] if group else None,
            "own": own,
            "effective": effective,
            "internal": effective["remote_as"] == asn,
            "remote_device": _v(far["name"]) if far else None,
        })

    for entry in tables.values():
        entry["groups"].sort(key=lambda g: g["name"])
        entry["neighbors"].sort(key=lambda n: _ip_key(n["address"]))
        # a group with no member still exists on the device: its families are its own
        for group in entry["groups"]:
            members = [n for n in entry["neighbors"] if n["group"] == group["name"]]
            group["families"] = group["families"] or (
                [f for f in FAMILIES if any(f in n["effective"]["families"] for n in members)] or ["ipv4-unicast"]
            )
            group["internal"] = group["remote_as"] == asn if group["remote_as"] else None

    ordered = [tables[None]] + [tables[vrf] for vrf in sorted(v for v in tables if v)]
    return {
        "device": name,
        "asn": asn,
        "router_id": router_id(interfaces),
        "keepalive": keepalive or None,
        "hold_time": hold_time or None,
        "tables": ordered,
        # every family a neighbor of the global table is activated in
        "families": [
            f for f in FAMILIES
            if any(f in n["effective"]["families"] for n in tables[None]["neighbors"])
            or any(f in g["families"] for g in tables[None]["groups"])
        ],
        "configured": has_bgp,
    }


def _one_policy(policies, direction, where, kinds=("route-map", "prefix-list")):
    """At most one policy of each kind per direction: what IOS, EOS and IOS-XR take."""
    out = []
    for kind in ("route-map", "prefix-list"):
        named = [p["name"] for p in policies if p["type"] == kind]
        if not named:
            continue
        if kind not in kinds:
            raise ValueError(f"{where}: a prefix list cannot be a neighbor's {direction} filter on this platform")
        if len(named) > 1:
            raise ValueError(f"{where}: one {kind} per direction, it has {len(named)} ({direction}): {', '.join(named)}")
        out.append((kind, named[0]))
    return out


# --------------------------------------------------------------------------
# Cisco IOS / IOS-XE
# --------------------------------------------------------------------------

IOS_FAMILY = {"ipv4-unicast": "ipv4", "ipv6-unicast": "ipv6", "vpn-ipv4": "vpnv4", "vpn-ipv6": "vpnv6"}
IOS_COMMUNITY = {"standard": "send-community", "extended": "send-community extended", "both": "send-community both"}


def _ios_session(peer, settings, where):
    """Lines of the neighbor (or peer group) itself, outside any family."""
    lines = []
    if settings["remote_as"]:
        lines.append(f"neighbor {peer} remote-as {settings['remote_as']}")
    if settings["description"]:
        lines.append(f"neighbor {peer} description {settings['description']}")
    if settings["password"]:
        lines.append(f"neighbor {peer} password {settings['password']}")
    if settings["update_source"]:
        lines.append(f"neighbor {peer} update-source {settings['update_source']}")
    return lines


def _ios_policy(peer, settings, where):
    """Lines of the neighbor (or peer group) inside one family."""
    lines = []
    if settings["send_community"]:
        lines.append(f"neighbor {peer} {IOS_COMMUNITY[settings['send_community']]}")
    if settings["route_reflector_client"]:
        lines.append(f"neighbor {peer} route-reflector-client")
    for kind, policy in _one_policy(settings["import_policies"], "import", where):
        lines.append(f"neighbor {peer} {kind} {policy} in")
    for kind, policy in _one_policy(settings["export_policies"], "export", where):
        lines.append(f"neighbor {peer} {kind} {policy} out")
    if settings["maximum_routes"]:
        lines.append(f"neighbor {peer} maximum-prefix {settings['maximum_routes']}")
    return lines


def _ios_own_policy(neighbor, group):
    """What the neighbor adds to its group inside a family."""
    own = dict(neighbor["own"])
    if group:
        if own["send_community"] == group["send_community"]:
            own["send_community"] = None
        if group["route_reflector_client"]:
            own["route_reflector_client"] = False
    return own


def ios_lines(view):
    """The ``router bgp`` block of an IOS / IOS-XE device.

    Written with ``no bgp default ipv4-unicast``: a neighbor is active in the
    families the objects name and in no other.
    """
    if not view or not view["configured"]:
        return []
    name = view["device"]
    lines = [f"router bgp {view['asn']}"]
    if view["router_id"]:
        lines.append(f" bgp router-id {view['router_id']}")
    lines += [" bgp log-neighbor-changes", " no bgp default ipv4-unicast"]
    if view["keepalive"]:
        lines.append(f" timers bgp {view['keepalive']} {view['hold_time']}")

    main = view["tables"][0]
    groups = {g["name"]: g for g in main["groups"]}
    for group in main["groups"]:
        lines.append(f" neighbor {group['name']} peer-group")
        lines += [f" {line}" for line in _ios_session(group["name"], group, f"{name}: peer group {group['name']}")]
    for neighbor in main["neighbors"]:
        if neighbor["group"]:
            lines.append(f" neighbor {neighbor['address']} peer-group {neighbor['group']}")
        lines += [
            f" {line}" for line in _ios_session(neighbor["address"], neighbor["own"], f"{name}: neighbor {neighbor['address']}")
        ]

    for family in FAMILIES:
        members = [n for n in main["neighbors"] if family in n["effective"]["families"]]
        family_groups = [g for g in main["groups"] if family in g["families"]]
        sources = main["redistribute"] if family == "ipv4-unicast" else []
        if not (members or family_groups or sources):
            continue
        lines += [" !", f" address-family {IOS_FAMILY[family]}"]
        lines += [f"  redistribute {source}{' 1' if source == 'ospf' else ''}" for source in sources]
        for group in family_groups:
            lines += [f"  {line}" for line in _ios_policy(group["name"], group, f"{name}: peer group {group['name']}")]
        for neighbor in members:
            where = f"{name}: neighbor {neighbor['address']}"
            lines.append(f"  neighbor {neighbor['address']} activate")
            own = _ios_own_policy(neighbor, groups.get(neighbor["group"]))
            lines += [f"  {line}" for line in _ios_policy(neighbor["address"], own, where)]
        lines.append(" exit-address-family")

    for table in view["tables"][1:]:
        if table["groups"]:
            raise ValueError(f"{name}: a peer group in VRF {table['vrf']} is not rendered for IOS; put the group in the global table")
        for family in ("ipv4-unicast", "ipv6-unicast"):
            members = [n for n in table["neighbors"] if family in n["effective"]["families"]]
            sources = table["redistribute"] if family == "ipv4-unicast" else []
            if not (members or sources):
                continue
            lines += [" !", f" address-family {IOS_FAMILY[family]} vrf {table['vrf']}"]
            lines += [f"  redistribute {source}{' 1' if source == 'ospf' else ''}" for source in sources]
            for neighbor in members:
                where = f"{name}: neighbor {neighbor['address']}"
                if neighbor["group"]:
                    lines.append(f"  neighbor {neighbor['address']} peer-group {neighbor['group']}")
                lines += [f"  {line}" for line in _ios_session(neighbor["address"], neighbor["own"], where)]
                lines.append(f"  neighbor {neighbor['address']} activate")
                own = _ios_own_policy(neighbor, groups.get(neighbor["group"]))
                lines += [f"  {line}" for line in _ios_policy(neighbor["address"], own, where)]
            lines.append(" exit-address-family")
    return lines


# --------------------------------------------------------------------------
# Arista EOS
# --------------------------------------------------------------------------

EOS_FAMILY = {"ipv4-unicast": "ipv4", "ipv6-unicast": "ipv6", "vpn-ipv4": "vpn-ipv4", "vpn-ipv6": "vpn-ipv6"}
EOS_COMMUNITY = {
    "standard": "send-community standard",
    "extended": "send-community extended",
    "both": "send-community standard extended",
}


def _eos_peer(peer, settings, where):
    """Every line of a neighbor or a peer group but its activation: on EOS they
    all sit at the ``router bgp`` (or ``vrf``) level."""
    lines = []
    if settings["remote_as"]:
        lines.append(f"neighbor {peer} remote-as {settings['remote_as']}")
    if settings["update_source"]:
        lines.append(f"neighbor {peer} update-source {settings['update_source']}")
    if settings["description"]:
        lines.append(f"neighbor {peer} description {settings['description']}")
    if settings["password"]:
        lines.append(f"neighbor {peer} password {settings['password']}")
    if settings["route_reflector_client"]:
        lines.append(f"neighbor {peer} route-reflector-client")
    if settings["send_community"]:
        lines.append(f"neighbor {peer} {EOS_COMMUNITY[settings['send_community']]}")
    for kind, policy in _one_policy(settings["import_policies"], "import", where):
        lines.append(f"neighbor {peer} {kind} {policy} in")
    for kind, policy in _one_policy(settings["export_policies"], "export", where):
        lines.append(f"neighbor {peer} {kind} {policy} out")
    if settings["maximum_routes"]:
        lines.append(f"neighbor {peer} maximum-routes {settings['maximum_routes']}")
    return lines


def _eos_activation(table, family):
    """``neighbor ... activate`` lines of one family. A member follows its
    group; EOS activates every neighbor in ipv4 by itself, so a peer that is
    not an ipv4-unicast one is switched off there."""
    lines = []
    peers = [(g["name"], g["families"]) for g in table["groups"]]
    peers += [(n["address"], n["effective"]["families"]) for n in table["neighbors"] if not n["group"]]
    for peer, active in peers:
        if family in active:
            lines.append(f"neighbor {peer} activate")
        elif family == "ipv4-unicast":
            lines.append(f"no neighbor {peer} activate")
    return lines


def _eos_table(table, device):
    lines = []
    for group in table["groups"]:
        lines.append(f"neighbor {group['name']} peer group")
        lines += _eos_peer(group["name"], group, f"{device}: peer group {group['name']}")
    for neighbor in table["neighbors"]:
        if neighbor["group"]:
            lines.append(f"neighbor {neighbor['address']} peer group {neighbor['group']}")
        lines += _eos_peer(neighbor["address"], neighbor["own"], f"{device}: neighbor {neighbor['address']}")
    lines += [f"redistribute {source}" for source in table["redistribute"]]
    return lines


def eos_lines(view):
    """EOS lines of the objects, to go inside ``router bgp``:
    ``{"global": [...], "vrfs": {name: [...]}}``, indented from that level."""
    out = {"global": [], "vrfs": {}}
    if not view or not view["configured"]:
        return out
    name = view["device"]
    main = view["tables"][0]
    if view["keepalive"]:
        out["global"].append(f"timers bgp {view['keepalive']} {view['hold_time']}")
    out["global"] += _eos_table(main, name)
    for family in FAMILIES:
        activation = _eos_activation(main, family)
        if activation:
            out["global"] += ["!", f"address-family {EOS_FAMILY[family]}"] + [f" {line}" for line in activation]
    for table in view["tables"][1:]:
        lines = _eos_table(table, name)
        for family in ("ipv4-unicast", "ipv6-unicast"):
            activation = [line for line in _eos_activation(table, family) if not line.startswith("no ")]
            if activation:
                lines += ["!", f"address-family {EOS_FAMILY[family]}"] + [f" {line}" for line in activation]
        out["vrfs"][table["vrf"]] = lines
    return out


# --------------------------------------------------------------------------
# Cisco IOS-XR
# --------------------------------------------------------------------------

XR_FAMILY = {
    "ipv4-unicast": "ipv4 unicast",
    "ipv6-unicast": "ipv6 unicast",
    "vpn-ipv4": "vpnv4 unicast",
    "vpn-ipv6": "vpnv6 unicast",
}


def _xr_peer(settings, family_list, internal, where, group=None):
    """Lines inside ``neighbor`` / ``neighbor-group``. ``group``: the group a
    neighbor uses, so only what it adds is written under the family."""
    lines = []
    if settings["remote_as"]:
        lines.append(f"remote-as {settings['remote_as']}")
    if group:
        lines.append(f"use neighbor-group {group['name']}")
    if settings["description"]:
        lines.append(f"description {settings['description']}")
    if settings["password"]:
        lines.append(f"password clear {settings['password']}")
    if settings["update_source"]:
        lines.append(f"update-source {settings['update_source']}")
    for family in family_list:
        inside = []
        if settings["route_reflector_client"] and not (group and group["route_reflector_client"]):
            inside.append("route-reflector-client")
        # IOS-XR sends communities to an internal neighbor without being told
        if internal is False and settings["send_community"] in ("standard", "both"):
            inside.append("send-community-ebgp")
        if internal is False and settings["send_community"] in ("extended", "both"):
            inside.append("send-extended-community-ebgp")
        for _kind, policy in _one_policy(settings["import_policies"], "import", where, kinds=("route-map",)):
            inside.append(f"route-policy {policy} in")
        for _kind, policy in _one_policy(settings["export_policies"], "export", where, kinds=("route-map",)):
            inside.append(f"route-policy {policy} out")
        if settings["maximum_routes"]:
            inside.append(f"maximum-prefix {settings['maximum_routes']} 75")
        lines.append(f"address-family {XR_FAMILY[family]}")
        lines += [f" {line}" for line in inside]
        lines.append("!")
    return lines


def iosxr_lines(view):
    """The ``router bgp`` block of an IOS-XR device (global table)."""
    if not view or not view["configured"]:
        return []
    name = view["device"]
    if len(view["tables"]) > 1:
        raise ValueError(
            f"{name}: BGP in a VRF ({', '.join(t['vrf'] for t in view['tables'][1:])}) is not rendered for IOS-XR yet"
        )
    main = view["tables"][0]
    lines = [f"router bgp {view['asn']}"]
    if view["router_id"]:
        lines.append(f" bgp router-id {view['router_id']}")
    if view["keepalive"]:
        lines.append(f" timers bgp {view['keepalive']} {view['hold_time']}")
    # a family is switched on for the process before a neighbor can use it
    enabled = [f for f in FAMILIES if f in view["families"] or (f == "ipv4-unicast" and main["redistribute"])]
    for family in enabled:
        lines.append(f" address-family {XR_FAMILY[family]}")
        if family == "ipv4-unicast":
            lines += [f"  redistribute {source}{' 1' if source == 'ospf' else ''}" for source in main["redistribute"]]
        lines.append(" !")
    groups = {g["name"]: g for g in main["groups"]}
    for group in main["groups"]:
        where = f"{name}: peer group {group['name']}"
        lines.append(f" neighbor-group {group['name']}")
        lines += [f"  {line}" for line in _xr_peer(group, group["families"], group["internal"], where)]
        lines.append(" !")
    for neighbor in main["neighbors"]:
        where = f"{name}: neighbor {neighbor['address']}"
        effective, group = neighbor["effective"], groups.get(neighbor["group"])
        if not neighbor["internal"] and not (effective["import_policies"] and effective["export_policies"]):
            raise ValueError(
                f"{where}: IOS-XR drops every route of an external neighbor that has no route policy; "
                f"give it an import and an export policy"
            )
        # under its group a neighbor repeats a family only to add to it
        own_families = neighbor["own"]["families"] if group else effective["families"]
        if group and not own_families and (
            (neighbor["own"]["route_reflector_client"] and not group["route_reflector_client"])
            or neighbor["own"]["import_policies"] or neighbor["own"]["export_policies"]
            or neighbor["own"]["maximum_routes"]
        ):
            own_families = effective["families"]
        lines.append(f" neighbor {neighbor['address']}")
        lines += [
            f"  {line}"
            for line in _xr_peer(neighbor["own"], own_families, neighbor["internal"], where, group=group)
        ]
        lines.append(" !")
    return lines


# --------------------------------------------------------------------------
# Nokia SR Linux
# --------------------------------------------------------------------------

SRL_FAMILY = {
    "ipv4-unicast": "ipv4-unicast",
    "ipv6-unicast": "ipv6-unicast",
    "vpn-ipv4": "l3vpn-ipv4-unicast",
    "vpn-ipv6": "l3vpn-ipv6-unicast",
}


def _srl_unsupported(settings, where):
    if settings["password"]:
        raise ValueError(f"{where}: a BGP password is not rendered for SR Linux (it needs a keychain)")
    if settings["maximum_routes"]:
        raise ValueError(f"{where}: maximum_routes is not rendered for SR Linux")
    for direction in ("import_policies", "export_policies"):
        if any(p["type"] == "prefix-list" for p in settings[direction]):
            raise ValueError(f"{where}: SR Linux filters a neighbor with a routing policy, not with a prefix list")


def srlinux_lines(view, router_id=None):
    """``set`` lines of BGP in the default network-instance.

    SR Linux has no neighbor outside a group: a neighbor with no peer group
    goes into one named after its peer AS (``as65010``). An external neighbor
    with no policy would exchange nothing (SR Linux rejects by default); it
    is set to do what the other platforms do, accept and advertise BGP routes.
    """
    if not view or not view["configured"]:
        return []
    name = view["device"]
    if len(view["tables"]) > 1:
        raise ValueError(
            f"{name}: BGP in a VRF ({', '.join(t['vrf'] for t in view['tables'][1:])}) is not rendered for SR Linux yet"
        )
    main = view["tables"][0]
    if main["redistribute"]:
        raise ValueError(f"{name}: bgp_redistribute is not rendered for SR Linux (it takes an export policy)")
    if view["keepalive"]:
        raise ValueError(f"{name}: bgp_keepalive / bgp_hold_time are not rendered for SR Linux")

    groups = {g["name"]: dict(g) for g in main["groups"]}
    members = []
    for neighbor in main["neighbors"]:
        if neighbor["group"]:
            members.append((neighbor, neighbor["group"], neighbor["own"]))
            continue
        # no group on the neighbor: one per peer AS holds what its neighbors share
        group_name = f"as{neighbor['effective']['remote_as']}"
        if group_name in groups and not groups[group_name].get("made"):
            raise ValueError(f"{name}: peer group {group_name} is also the name made for neighbors without a group")
        made = groups.setdefault(group_name, {
            "name": group_name, "made": True, "description": None, "password": None, "maximum_routes": None,
            "remote_as": neighbor["effective"]["remote_as"], "internal": neighbor["internal"],
            "update_source": None, "source_address": None, "families": [], "send_community": None,
            "route_reflector_client": False, "import_policies": [], "export_policies": [],
        })
        made["families"] = [f for f in FAMILIES if f in made["families"] + neighbor["effective"]["families"]]
        # the made group says the peer AS and the families for its neighbors
        members.append((neighbor, group_name, {**neighbor["own"], "remote_as": None, "families": []}))

    bgp = "set / network-instance default protocols bgp"
    lines = [
        f"{bgp} admin-state enable",
        f"{bgp} autonomous-system {view['asn']}",
        f"{bgp} router-id {router_id or view['router_id']}",
    ]
    used = [f for f in FAMILIES if any(f in g["families"] for g in groups.values())]
    lines += [f"{bgp} afi-safi {SRL_FAMILY[f]} admin-state enable" for f in used]

    external = [n for n in main["neighbors"] if not n["internal"]]
    if any(not n["effective"]["import_policies"] for n in external):
        lines.append(f"{bgp} ebgp-default-policy import-reject-all false")
    if any(not n["effective"]["export_policies"] for n in external):
        lines.append(f"{bgp} ebgp-default-policy export-reject-all false")

    def peer(prefix, settings, where, family_list):
        _srl_unsupported(settings, where)
        out = [f"{prefix} admin-state enable"]
        if settings["remote_as"]:
            out.append(f"{prefix} peer-as {settings['remote_as']}")
        if settings["description"]:
            out.append(f'{prefix} description "{settings["description"]}"')
        if settings["update_source"]:
            if not settings["source_address"]:
                raise ValueError(f"{where}: update source {settings['update_source']} has no IPv4 address")
            out.append(f"{prefix} transport local-address {settings['source_address']}")
        if settings["route_reflector_client"]:
            out += [
                f"{prefix} route-reflector cluster-id {router_id or view['router_id']}",
                f"{prefix} route-reflector client true",
            ]
        if settings["import_policies"]:
            out.append(f"{prefix} import-policy [ {' '.join(p['name'] for p in settings['import_policies'])} ]")
        if settings["export_policies"]:
            out.append(f"{prefix} export-policy [ {' '.join(p['name'] for p in settings['export_policies'])} ]")
        out += [f"{prefix} afi-safi {SRL_FAMILY[f]} admin-state enable" for f in family_list]
        return out

    for group in sorted(groups.values(), key=lambda g: g["name"]):
        lines += peer(f"{bgp} group {group['name']}", group, f"{name}: peer group {group['name']}", group["families"])
    for neighbor, group_name, own in members:
        prefix = f"{bgp} neighbor {neighbor['address']}"
        lines += peer(prefix, own, f"{name}: neighbor {neighbor['address']}", own["families"])
        lines.append(f"{prefix} peer-group {group_name}")
    return lines
