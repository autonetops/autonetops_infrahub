"""F5 BIG-IP LTM as tmsh commands, for delivery by line difference.

The same view as f5_config.py (one query, one set of vendor decisions) in
another form. dbcli rollouts compare the artifact of a proposed change with
the one on main and type the lines the change adds on the box. So:

* every line is a whole tmsh command, valid by itself, in dependency order
  (monitors, nodes, pools, SNAT pools, virtual servers);
* an object is a ``create`` line and a ``modify`` line. ``create`` only puts
  the object in place (a virtual server is created disabled). ``modify``
  carries every setting, so the box checks them together and a changed
  setting sends the whole line again. A pool's members are a second
  ``modify`` line;
* lists are ``replace-all-with``: a member or a profile taken out in Infrahub
  leaves the box with the same line.

An object deleted in Infrahub loses its lines. dbcli reads a ``create`` line
that is gone as ``delete`` of that object, last created first, and sends it
only when the rollout includes removals. A node is listed for that reason: the
box would create it with its first member and keep it after the last.

What a line difference cannot deliver: a monitor setting that is cleared. The
line goes out without it and the box keeps the old value.
"""

import pathlib
import sys

from infrahub_sdk.transforms import InfrahubTransform

# sibling import that works under Infrahub's loader and pytest alike
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from f5_config import build_view  # noqa: E402

SOURCE_TRANSLATION = {
    "snat": "{{ type snat pool {pool} }}",
    "automap": "{{ type automap pool none }}",
    "none": "{{ type none pool none }}",
}


def text(value):
    """A free-text value as tmsh takes it; ``none`` clears the setting."""
    if value in (None, ""):
        return "none"
    # a bare `?` opens help in an interactive tmsh, so it is written `\?`: LB-DC2 took it and lists the string back the same way
    return '"' + " ".join(str(value).split()).replace('"', '\\"').replace("?", "\\?") + '"'


def items(values):
    values = list(values)
    return "replace-all-with { " + " ".join(values) + " }" if values else "none"


def monitor_lines(path, monitor):
    # tmsh names the type with a hyphen (gateway-icmp), the built-in parent with an underscore
    kind = monitor["parent"].rsplit("/", 1)[1].replace("_", "-")
    words = ["description none"]  # always one setting, so the object always has a modify line
    for key, word, form in (("interval", "interval", str), ("timeout", "timeout", str), ("send", "send", text), ("receive", "recv", text)):
        if key in monitor:
            words.append(f"{word} {form(monitor[key])}")
    return [f"create ltm monitor {kind} {path}", f"modify ltm monitor {kind} {path} {' '.join(words)}"]


def node_lines(path, node):
    return [f"create ltm node {path} address {node['address']}", f"modify ltm node {path} monitor {node['monitor']}"]


def pool_lines(path, pool):
    members = []
    for name, m in pool["members"].items():
        # /Partition/<address>:<port>, IPv6 as <address>.<port>
        address = name.rsplit("/", 1)[1].rsplit("." if name.count(":") > 1 else ":", 1)[0]
        members.append(
            f"{name} {{ address {address} ratio {m['ratio']} priority-group {m['priority_group']} "
            f"connection-limit {m['connection_limit']} session user-{m['state']} }}"
        )
    return [
        f"create ltm pool {path}",
        f"modify ltm pool {path} description {text(pool['description'])} "
        f"load-balancing-mode {pool['load_balancing_mode']} min-active-members {pool['minimum_active_members']} "
        f"slow-ramp-time {pool['slow_ramp_time']} service-down-action {pool['service_down_action']} "
        f"reselect-tries {pool['reselect_tries']} allow-snat {pool['allow_snat']} allow-nat {pool['allow_nat']} "
        f"monitor {' and '.join(pool['monitors']) or 'none'}",
        f"modify ltm pool {path} members {items(members)}",
    ]


def snatpool_lines(path, snatpool):
    members = " ".join(snatpool["members"])
    # a SNAT pool cannot exist without a member, so `create` names them too
    return [
        f"create ltm snatpool {path} members add {{ {members} }}",
        f"modify ltm snatpool {path} members replace-all-with {{ {members} }}",
    ]


def virtual_lines(path, vs):
    destination = f"{vs['destination']}{'.' if ':' in vs['destination'] else ':'}{vs['port']}"
    # every profile in braces of its own: tmsh gives a block to all the bare names before it
    # (LB-DC2 read `http tcp clientssl { context clientside }` as three client-side profiles and refused it)
    profiles = (
        [f"{p} {{ }}" for p in vs["profiles"]]
        + [f"{p} {{ context clientside }}" for p in vs["client_profiles"]]
        + [f"{p} {{ context serverside }}" for p in vs["server_profiles"]]
    )
    words = [
        f"description {text(vs['description'])}",
        f"destination {destination} mask {vs['mask']} source {vs['source']} ip-protocol {vs['ip_protocol']}",
        f"pool {vs['pool'] or 'none'}",
        f"profiles {items(profiles)}",
        f"persist {items(f'{p} {{ default yes }}' for p in vs['persistence_profiles'])}",
        f"rules {'{ ' + ' '.join(vs['irules']) + ' }' if vs['irules'] else 'none'}",
        f"source-address-translation {SOURCE_TRANSLATION[vs['source_address_translation']].format(pool=vs['snatpool'])}",
        f"translate-address {vs['translate_address']} translate-port {vs['translate_port']}",
        f"vlans {items(vs['vlans'])} {'vlans-enabled' if vs['vlans_enabled'] else 'vlans-disabled'}",
        f"connection-limit {vs['connection_limit']} source-port {vs['source_port']}",
        vs["state"],  # last: the settings before it are in place when it starts to listen
    ]
    return [f"create ltm virtual {path} destination {destination} disabled", f"modify ltm virtual {path} {' '.join(words)}"]


def render(view):
    device = view["device"]
    out = [
        f"# {device['name']} (cluster {device['cluster']}) - F5 LTM as tmsh commands, rendered by Infrahub (f5-ltm-tmsh)",
        "# `create` puts an object in place, `modify` carries every setting of it.",
    ]
    for title, key, lines in (
        ("monitors", "monitors", monitor_lines),
        ("nodes", "nodes", node_lines),
        ("pools", "pools", pool_lines),
        ("SNAT pools", "snatpools", snatpool_lines),
        ("virtual servers", "virtual_servers", virtual_lines),
    ):
        if view[key]:
            out += ["#", f"# {title}"]
        for path, obj in view[key].items():
            out += lines(path, obj)
    return "\n".join(out) + "\n"


class F5TmshTransform(InfrahubTransform):
    query = "f5_config"

    async def transform(self, data):
        return render(build_view(data))
