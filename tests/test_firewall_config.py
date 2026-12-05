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
        "service_objects": edges(*kw.get("svc_objects", [])),
        "source_address_objects": edges(*kw.get("src_objects", [])),
        "destination_address_objects": edges(*kw.get("dst_objects", [])),
        "source_zones": edges(*({"name": v(z)} for z in kw.get("src_zones", []))),
        "destination_zones": edges(*({"name": v(z)} for z in kw.get("dst_zones", []))),
    }


def address(name, value, kind="ip-netmask", description=None):
    return {"__typename": "FirewallAddress", "name": v(name), "description": v(description),
            "address_type": v(kind), "value": v(value)}


def group(name, *members):
    return {"__typename": "FirewallAddressGroup", "name": v(name), "description": v(None), "members": edges(*members)}


def service(name, *ports, protocol="TCP"):
    return {"name": v(name), "description": v(None), "ports": edges(*(
        {"__typename": "FirewallServicePort", "protocols": {"node": {"name": v(protocol)}}, "port": v(p)}
        if isinstance(p, int) else
        {"__typename": "FirewallServiceRange", "protocols": {"node": {"name": v(p[2] if len(p) > 2 else protocol)}},
         "start": v(p[0]), "end": v(p[1])}
        for p in ports))}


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


def test_named_addresses_are_written_before_the_rules_that_name_them():
    web1, web2 = address("web-1", "10.1.1.10/32", description="front"), address("web-2", "10.1.1.11/32")
    out = lines(render(rule("in", 1, src_objects=[address("partner net", "198.51.100.0/24")], source=["any", "192.0.2.7"],
                            dst_objects=[group("web", web2, web1)])))
    assert out[:7] == [
        'set address "partner net" ip-netmask 198.51.100.0/24',
        "set address web-1 ip-netmask 10.1.1.10/32", 'set address web-1 description "front"',
        "set address web-2 ip-netmask 10.1.1.11/32",
        "set address-group web static web-1", "set address-group web static web-2",
        "set rulebase security rules in from any",
    ]
    rule_lines = [ln for ln in out if ln.startswith("set rulebase security rules in ")]
    assert 'set rulebase security rules in source "partner net"' in rule_lines
    assert "set rulebase security rules in source 192.0.2.7" in rule_lines
    assert "set rulebase security rules in source any" not in rule_lines  # any means "names nothing else"
    assert [ln for ln in rule_lines if " destination " in ln] == ["set rulebase security rules in destination web"]


def test_a_firewall_without_named_addresses_renders_as_before():
    assert render(DNS).splitlines()[:2] == [
        "# FW1 - firewall configuration, rendered by Infrahub (firewall-configuration)",
        "# security rulebase, in evaluation order",
    ]


def test_an_empty_address_group_fails_the_artifact():
    import pytest

    with pytest.raises(ValueError, match="no members"):
        render(rule("in", 1, dst_objects=[group("empty")]))


def test_a_named_service_is_one_line_and_replaces_application_default():
    out = lines(render(rule("in", 1, services=["application-default"], svc_objects=[service("web", 443, 80, (8000, 8080))])))
    assert out[0] == "set service web protocol tcp port 80,443,8000-8080"
    assert [ln for ln in out if " service " in ln and "rulebase" in ln] == ["set rulebase security rules in service web"]
    # no object and nothing in the list: application-default, as before
    assert "set rulebase security rules in service application-default" in lines(render(rule("in", 1)))
    assert "set rulebase security rules in service any" in lines(render(rule("in", 1, services=["any"])))


def test_a_service_of_two_protocols_or_none_fails_the_artifact():
    import pytest

    with pytest.raises(ValueError, match="exactly one protocol"):
        render(rule("in", 1, svc_objects=[service("dns", 53, (53, 53, "UDP"))]))
    with pytest.raises(ValueError, match="no port"):
        render(rule("in", 1, svc_objects=[service("empty")]))
