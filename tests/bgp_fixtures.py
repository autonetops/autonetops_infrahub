"""Query-shaped nodes for the BGP tests: what queries/ios_config.gql and
queries/device_config.gql return for a device's BGP objects
(``bgp_peer_groups`` and ``bgp_sessions``)."""


def v(value):
    return {"value": value}


def edges(*nodes):
    return {"edges": [{"node": n} for n in nodes]}


def node(n):
    return {"node": n}


def policy(name, kind="route-map"):
    return {"name": v(name), "filter_type": v(kind)}


def interface_ref(name, *ips, owner=None):
    """An update source. ``owner``: the device the interface belongs to."""
    ref = {"name": v(name), "ip_addresses": edges(*[{"address": v(ip)} for ip in ips])}
    if owner:
        ref["device"] = node({"name": v(owner)})
    return node(ref)


def _settings(kw):
    return {
        "description": v(kw.get("description")),
        "status": v(kw.get("status", "active")),
        "vrf": node({"name": v(kw["vrf"])}) if kw.get("vrf") else node(None),
        "afi_safis": v(kw.get("families")),
        "send_community": v(kw.get("community", False)),
        "send_community_extended": v(kw.get("ext_community", False)),
        "route_reflector_client": v(kw.get("rr_client", False)),
        "maximum_routes": v(kw.get("max_routes")),
        "password": v(kw.get("password")),
        "remote_as": node({"asn": v(kw["remote_as"])}) if kw.get("remote_as") else node(None),
        "update_source": kw.get("source") or node(None),
        "import_routing_policies": edges(*kw.get("imports", [])),
        "export_routing_policies": edges(*kw.get("exports", [])),
    }


def group(name, **kw):
    return {"kind": "group", "name": v(name), **_settings(kw)}


def session(address, **kw):
    far = kw.get("far")
    peer_group = node(None)
    if kw.get("group"):
        peer_group = node({"name": v(kw["group"])})
        if kw.get("group_owner"):
            peer_group["node"]["device"] = node({"name": v(kw["group_owner"])})
    return {
        "kind": "session",
        "remote_ip": node({
            "address": v(address),
            "interface": node({"device": node({"name": v(far)})} if far else None),
        }),
        "peer_group": peer_group,
        **_settings(kw),
    }


def device(name, asn, *protocols, **kw):
    """A DcimDevice node as the config queries return it. ``protocols`` are
    its peer groups and sessions, in any order."""
    return {
        "name": v(name),
        "asn": node({"asn": v(asn)}) if asn else node(None),
        "bgp_keepalive": v(kw.get("keepalive")),
        "bgp_hold_time": v(kw.get("hold_time")),
        "bgp_redistribute": v(kw.get("redistribute")),
        "bgp_peer_groups": edges(*[p for p in protocols if p["kind"] == "group"]),
        "bgp_sessions": edges(*[p for p in protocols if p["kind"] == "session"]),
    }


LOOPBACK = [{"name": "Loopback0", "ips": ["10.0.0.1/32"]}]
