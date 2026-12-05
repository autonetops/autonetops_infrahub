"""Offline tests for transforms/firewall_config.py (no Infrahub needed).

The artifact is delivered by line difference, so what matters is which
lines a change adds.
"""

import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from transforms.firewall_config import FirewallConfigTransform  # noqa: E402


def v(value):
    return {"value": value}


def edges(*nodes):
    return {"edges": [{"node": n} for n in nodes]}


def rule(name, position, **kw):
    return {
        "__typename": "FirewallPolicyRule",
        "name": v(name),
        "position": v(position),
        "vsys": v(kw.get("vsys", "vsys1")),
        "rulebase": v(kw.get("rulebase", "local")),
        "action": v(kw.get("action", "allow")),
        "disabled": v(kw.get("disabled", False)),
        "description": v(kw.get("description")),
        "source_addresses": v(kw.get("source", ["any"])),
        "destination_addresses": v(kw.get("destination", ["any"])),
        "source_users": v(None),
        "applications": v(kw.get("applications", ["any"])),
        "services": v(kw.get("services", [])),
        "url_categories": v(None),
        "rule_tags": v(kw.get("tags")),
        "log_start": v(False),
        "log_end": v(True),
        "log_setting": v(None),
        "profile_setting": v(kw.get("profile")),
        "source_zones": edges(*({"name": v(z)} for z in kw.get("src_zones", []))),
        "destination_zones": edges(*({"name": v(z)} for z in kw.get("dst_zones", []))),
    }


def render(*rules, platform="paloalto_panos"):
    data = {"DcimFirewall": edges({"name": v("FW1"), "platform": {"node": {"name": v(platform)}}, "rules": edges(*rules)})}
    return asyncio.run(FirewallConfigTransform.transform(None, data))


def lines(text):
    return [ln for ln in text.splitlines() if ln and not ln.startswith("#")]


WEB = rule("web in", 10, src_zones=["Untrust"], dst_zones=["Trust"], destination=["web-1", "web-2"],
           applications=["ssl", "web-browsing"], profile="default", tags=["dmz"])
DNS = rule("dns", 20, source=["10.0.0.0/8"], applications=["dns"])


def test_one_fact_per_line_in_rule_order():
    out = lines(render(DNS, WEB))  # given out of order
    base = 'set rulebase security rules "web in"'
    assert out[:9] == [
        f"{base} from Untrust", f"{base} to Trust", f"{base} source any",
        f"{base} destination web-1", f"{base} destination web-2",
        f"{base} source-user any", f"{base} category any",
        f"{base} application ssl", f"{base} application web-browsing",
    ]
    assert f"{base} service application-default" in out
    assert f"{base} disabled no" in out and f"{base} tag dmz" in out
    assert f"{base} profile-setting group default" in out
    assert out[-2:] == ['move rulebase security rules "web in" top', 'move rulebase security rules dns after "web in"']


def test_a_change_is_only_added_lines():
    before = set(lines(render(WEB)))
    # a new member, a setting flipped, a rule put in front
    after = lines(render(rule("first", 1), dict(WEB, disabled=v(True), destination_addresses=v(["web-1", "web-2", "web-3"]))))
    added = [ln for ln in after if ln not in before]
    web = 'rulebase security rules "web in"'
    assert f"set {web} destination web-3" in added and f"set {web} disabled yes" in added
    assert "move rulebase security rules first top" in added and f"move {web} after first" in added
    assert not [ln for ln in added if ln.startswith(f"set {web}")][2:]  # nothing else of the old rule is resent


def test_not_set_here():
    out = render(rule("from-panorama", 1, rulebase="pre"), rule("v2", 2, vsys="vsys2"))
    assert "# pushed from Panorama, not set here: pre-rulebase from-panorama" in out
    assert lines(out)[0] == "set vsys vsys2 rulebase security rules v2 from any"
    assert lines(out)[-1] == "move vsys vsys2 rulebase security rules v2 top"
    assert render(platform="fortios") == "# No template for platform 'fortios' (firewall FW1).\n"
    assert lines(render()) == []
