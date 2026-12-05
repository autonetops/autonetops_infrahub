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
* rule order is ``move`` lines, each naming the rule before it.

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
    rules, pushed, last = [], [], {}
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
            "source": _members(_v(r["source_addresses"])),
            "destination": _members(_v(r["destination_addresses"])),
            "source_user": _members(_v(r["source_users"])),
            "category": _members(_v(r["url_categories"])),
            "application": _members(_v(r["applications"])),
            "service": _members(_v(r["services"]), "application-default"),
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
