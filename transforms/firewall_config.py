"""Firewall configuration renderer.

Python builds a flat view of one firewall's FirewallPolicyRule objects;
templates/<platform>.j2 owns the vendor syntax (the split device_config.py
uses). One platform is registered today: paloalto_panos.

The artifact is written for delivery by line difference (dbcli rollouts
send the lines a change adds, nothing else):

* one fact per line, every line complete by itself (no sections);
* list members one per line, so a new member is one new line;
* every single-valued setting is always written (``disabled no`` too), so
  changing it back is a new line, not a missing one;
* rule order is ``move`` lines, each naming the rule before it;
* the address objects, address groups and service objects a firewall's rules
  name are written before the rules, so a rule never names something the
  firewall lacks.

What a line difference cannot deliver: taking something away (a member, a
rule). That needs ``delete`` on the device and is not rendered here.
"""

import pathlib

import jinja2
from infrahub_sdk.transforms import InfrahubTransform

TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "templates"
_JINJA = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATE_DIR)),
    undefined=jinja2.StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)

DEFAULT_VSYS = "vsys1"


def _v(attr):
    return (attr or {}).get("value")


def _names(conn):
    return [e["node"]["name"]["value"] for e in (conn or {}).get("edges", [])]


def _quote(name):
    name = str(name)
    return f'"{name}"' if any(c.isspace() for c in name) else name


def _members(items, default="any"):
    items = [str(i) for i in (items or []) if str(i).strip()] or [default]
    return [_quote(i) for i in items]


def _named(named, literals, alone=("any",)):
    """What a rule names in one field: its objects, then its literals. A word
    of ``alone`` (any, application-default) is kept only when it names
    nothing else, and the first of them is what an empty field means."""
    literal = [str(i) for i in (literals or []) if str(i).strip()]
    both = sorted(named) + [i for i in literal if i not in alone]
    return [_quote(i) for i in both or literal[:1] or alone[:1]]


def _addresses(conn, base, addresses, groups):
    """The address objects and groups one side of a rule names, noted for the
    firewall by where they live."""
    named = []
    for edge in (conn or {}).get("edges", []):
        node = edge["node"]
        name = _v(node["name"])
        named.append(name)
        if node["__typename"] != "FirewallAddressGroup":
            addresses[(base, name)] = node
            continue
        members = [m["node"] for m in node["members"]["edges"]]
        if not members:
            # PAN-OS refuses an empty group at commit: fail here, where the change is reviewed.
            raise ValueError(f"Address group '{name}' has no members.")
        groups[(base, name)] = sorted(_v(m["name"]) for m in members)
        for member in members:
            addresses[(base, _v(member["name"]))] = member
    return named


def _services(conn, base, services):
    """The service objects a rule names. A PAN-OS service is one protocol
    and its ports, so one that mixes protocols (or has no port) fails here."""
    named = []
    for edge in (conn or {}).get("edges", []):
        node = edge["node"]
        name = _v(node["name"])
        named.append(name)
        ports = [p["node"] for p in node["ports"]["edges"]]
        protocols = {str(_v(p["protocols"]["node"]["name"])).lower() for p in ports}
        if len(protocols) != 1 or not protocols <= {"tcp", "udp", "sctp"}:
            raise ValueError(
                f"Service '{name}' needs ports of exactly one protocol (tcp, udp or sctp); it has: "
                f"{', '.join(sorted(protocols)) or 'no port'}."
            )
        spans = sorted(
            (_v(p["port"]), _v(p["port"])) if p["__typename"] == "FirewallServicePort" else (_v(p["start"]), _v(p["end"]))
            for p in ports
        )
        services[(base, name)] = {
            "protocol": protocols.pop(),
            "port": ",".join(str(a) if a == b else f"{a}-{b}" for a, b in spans),
            "description": (_v(node["description"]) or "").replace('"', "'"),
        }
    return named


def build_view(data):
    """The firewall as the template reads it, or None when it is not found."""
    edges = data["DcimFirewall"]["edges"]
    if not edges:
        return None
    fw = edges[0]["node"]
    found = sorted(
        (e["node"] for e in fw["rules"]["edges"] if e["node"]["__typename"] == "FirewallPolicyRule"),
        key=lambda r: (_v(r["vsys"]) or DEFAULT_VSYS, _v(r["position"]) or 0, _v(r["name"])),
    )
    rules, pushed, last, addresses, groups, services = [], [], {}, {}, {}, {}
    for r in found:
        name, vsys = _v(r["name"]), _v(r["vsys"]) or DEFAULT_VSYS
        if (_v(r["rulebase"]) or "local") != "local":
            # A Panorama pre/post rule is pushed from Panorama, not set here.
            pushed.append(f"{_v(r['rulebase'])}-rulebase {name}")
            continue
        # A single-vsys firewall has no vsys level in its CLI.
        base = "" if vsys == DEFAULT_VSYS else f"vsys {_quote(vsys)} "
        rules.append({
            "name": name,
            "path": f"{base}rulebase security rules {_quote(name)}",
            "after": last.get(vsys),
            "from": _members(_names(r["source_zones"])),
            "to": _members(_names(r["destination_zones"])),
            "source": _named(_addresses(r["source_address_objects"], base, addresses, groups), _v(r["source_addresses"])),
            "destination": _named(
                _addresses(r["destination_address_objects"], base, addresses, groups), _v(r["destination_addresses"])
            ),
            "source_user": _members(_v(r["source_users"])),
            "category": _members(_v(r["url_categories"])),
            "application": _members(_v(r["applications"])),
            "service": _named(
                _services(r["service_objects"], base, services), _v(r["services"]), ("application-default", "any")
            ),
            "tag": [_quote(t) for t in _v(r["rule_tags"]) or []],
            "action": _v(r["action"]),
            "disabled": bool(_v(r["disabled"])),
            "log_start": bool(_v(r["log_start"])),
            "log_end": bool(_v(r["log_end"])),
            "description": (_v(r["description"]) or "").replace('"', "'"),
            "log_setting": _quote(_v(r["log_setting"]) or ""),
            "profile_group": _quote(_v(r["profile_setting"]) or ""),
        })
        last[vsys] = _quote(name)
    return {
        "name": _v(fw["name"]),
        "platform": _v(((fw.get("platform") or {}).get("node") or {}).get("name")) or "",
        "addresses": [
            {
                "path": f"{base}address {_quote(name)}",
                "type": _v(node["address_type"]),
                "value": _v(node["value"]),
                "description": (_v(node["description"]) or "").replace('"', "'"),
            }
            for (base, name), node in sorted(addresses.items())
        ],
        "groups": [
            {"path": f"{base}address-group {_quote(name)}", "members": [_quote(m) for m in members]}
            for (base, name), members in sorted(groups.items())
        ],
        "services": [{"path": f"{base}service {_quote(name)}", **s} for (base, name), s in sorted(services.items())],
        "rules": rules,
        "pushed": pushed,
    }


class FirewallConfigTransform(InfrahubTransform):
    query = "firewall_config"

    async def transform(self, data: dict) -> str:
        view = build_view(data)
        if view is None:
            return "# firewall not found\n"
        try:
            template = _JINJA.get_template(f"{view['platform']}.j2")
        except jinja2.TemplateNotFound:
            return f"# No template for platform '{view['platform']}' (firewall {view['name']}).\n"
        return template.render(**view)
