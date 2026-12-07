"""Cisco IOS / IOS-XE configuration of one device, from the objects Infrahub
holds for it.

Unlike device_config.py, nothing here is derived from intent: the artifact
says what the inventory, IPAM and routing objects of the device say, in the
words its running configuration uses. It is made for routers that were
configured before Infrahub knew them (the bootcamp data centres): load what
the device runs, and the artifact and the device agree line for line.

Sections, each from one part of the model:

    hostname          DcimDevice.name
    vrf definition    IpamVRFRouteDistinguisher (the RD of this device) and
                      the route targets of its IpamVRF; a VRF only an address
                      or a neighbor names (a management VRF) is defined bare
    interface         description, mtu, dot1Q tag, VRF, IPv4 address,
                      switchport mode and VLANs
    router bgp        RoutingBGPPeerGroup / RoutingBGPSession (transforms/bgp.py)

Not rendered, because the model does not hold it: the IGP, LDP, static
routes, HSRP, port channels membership, prefix lists and route maps (a
neighbor names them, their statements are not modelled), crypto, AAA.

The artifact is delivered by line difference (dbcli rollouts send the lines
a change adds), so it is a partial configuration on purpose: a line that is
not here is not removed from the device.
"""

import importlib.util
import ipaddress
import pathlib

import jinja2
from infrahub_sdk.transforms import InfrahubTransform


def _sibling(name):
    """A module that sits next to this file, loaded from this file's own commit.

    Infrahub imports a transform under a module name that carries its commit,
    so every commit gets its own copy. A plain ``import bgp`` would not: it
    is cached under that one name for the life of the worker process, and a
    worker that has rendered before would go on running the module of an
    older commit against the query of the new one.
    """
    path = pathlib.Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_{abs(hash(str(path)))}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bgp = _sibling("bgp")

TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "templates"
_JINJA = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATE_DIR)),
    undefined=jinja2.StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)

# DcimPlatform.name -> template. Both speak the same configuration language.
TEMPLATES = {"IOS": "cisco_ios.j2", "cisco_ios": "cisco_ios.j2", "cisco_iosxe": "cisco_ios.j2"}

# DcimInterface.mtu is 1514 unless someone sets it, and 1500 is what IOS has
# by itself: neither is a configured MTU.
DEFAULT_MTUS = (None, 1500, 1514)


def _v(attr):
    return attr.get("value") if attr else None


def _node(rel):
    return rel.get("node") if rel else None


def _edges(rel):
    return [e["node"] for e in rel["edges"]] if rel else []


def vlan_list(vlan_ids):
    """VLAN ids as IOS prints an allowed list: three or more in a row become
    a range (``100,197,198`` but ``196-198``)."""
    ids = sorted({int(v) for v in vlan_ids if v is not None})
    out, i = [], 0
    while i < len(ids):
        j = i
        while j + 1 < len(ids) and ids[j + 1] == ids[j] + 1:
            j += 1
        out += [f"{ids[i]}-{ids[j]}"] if j - i >= 2 else [str(n) for n in ids[i : j + 1]]
        i = j + 1
    return ",".join(out)


def _switchport(iface):
    """Layer 2 lines of an interface, in the order IOS prints them."""
    mode = _v(iface.get("l2_mode"))
    if not mode:
        return []
    native = _v((_node(iface.get("untagged_vlan")) or {}).get("vlan_id"))
    tagged = [_v(v.get("vlan_id")) for v in _edges(iface.get("tagged_vlan"))]
    if mode == "access":
        return ([f"switchport access vlan {native}"] if native else []) + ["switchport mode access"]
    lines = []
    if mode == "trunk" and tagged:
        lines.append(f"switchport trunk allowed vlan {vlan_list(tagged)}")
    if native:
        lines.append(f"switchport trunk native vlan {native}")
    return lines + ["switchport mode trunk"]


def build_view(data):
    """The device as the template reads it, or None when it is not found."""
    found = data["DcimDevice"]["edges"]
    if not found:
        return None
    device = found[0]["node"]
    name = _v(device["name"])

    # VRFs this device carries, with what it says about each
    instances, bound = {}, {}
    for inst in _edges(device.get("vrf_instances")):
        vrf = _node(inst.get("vrf"))
        if not vrf:
            continue
        vrf_name = _v(vrf["name"])
        instances[vrf_name] = {
            "rd": _v(inst.get("route_distinguisher")),
            "import_rt": _v((_node(inst.get("import_rt")) or _node(vrf.get("import_rt")) or {}).get("name")),
            "export_rt": _v((_node(inst.get("export_rt")) or _node(vrf.get("export_rt")) or {}).get("name")),
            "redistribute": _v(inst.get("bgp_redistribute")) or [],
        }
        for member in _edges(inst.get("interfaces")):
            bound.setdefault(_v(member["name"]), set()).add(vrf_name)

    interfaces, plain, named_vrfs = [], [], set()
    for iface in sorted(_edges(device.get("interfaces")), key=lambda i: _v(i["name"])):
        iface_name = _v(iface["name"])
        addresses = _edges(iface.get("ip_addresses"))
        v4 = [a for a in addresses if ":" not in _v(a["address"])]
        plain.append({"name": iface_name, "ips": [_v(a["address"]) for a in addresses]})

        vrfs = set(bound.get(iface_name, ()))
        vrfs |= {_v(_node(a["vrf"])["name"]) for a in v4 if _node(a.get("vrf"))}
        if len(vrfs) > 1:
            raise ValueError(f"{name}: interface {iface_name} is in more than one VRF: {', '.join(sorted(vrfs))}")
        vrf = next(iter(vrfs), None)
        if vrf:
            named_vrfs.add(vrf)

        notes, address = [], None
        if len(v4) == 1:
            ip = ipaddress.ip_interface(_v(v4[0]["address"]))
            address = f"{ip.ip} {ip.netmask}"
        elif len(v4) > 1:
            # which one is primary is not modelled: say so instead of guessing
            notes.append(f"{len(v4)} IPv4 addresses in Infrahub, none written: the primary one is not modelled")

        mtu = _v(iface.get("mtu"))
        dot1q = _v(iface.get("dot1q_id")) if "." in iface_name else None
        entry = {
            "name": iface_name,
            "description": _v(iface.get("description")),
            "mtu": mtu if mtu not in DEFAULT_MTUS else None,
            "dot1q": dot1q,
            "vrf": vrf,
            "address": address,
            "switchport": _switchport(iface),
            "notes": notes,
        }
        # an interface the model says nothing about is left out: naming it would create it
        if any(entry[key] for key in ("description", "mtu", "dot1q", "vrf", "address", "switchport", "notes")):
            interfaces.append(entry)

    view = bgp.parse(device, plain, instances)
    for table in (view or {}).get("tables", [])[1:]:
        named_vrfs.add(table["vrf"])

    vrfs = []
    for vrf_name in sorted(set(instances) | named_vrfs):
        inst = instances.get(vrf_name) or {}
        vrfs.append({
            "name": vrf_name,
            "rd": inst.get("rd"),
            "import_rt": bgp.route_target(inst.get("import_rt")),
            "export_rt": bgp.route_target(inst.get("export_rt")),
        })

    return {
        "hostname": name,
        "platform": _v((_node(device.get("platform")) or {}).get("name")) or "",
        "vrfs": vrfs,
        "interfaces": interfaces,
        "bgp": bgp.ios_lines(view),
    }


class IosConfigTransform(InfrahubTransform):
    query = "ios_config"

    async def transform(self, data: dict) -> str:
        view = build_view(data)
        if view is None:
            return "! device not found\n"
        template = TEMPLATES.get(view["platform"])
        if template is None:
            return f"! No IOS template for platform '{view['platform']}' (device {view['hostname']}).\n"
        return _JINJA.get_template(template).render(**view)
