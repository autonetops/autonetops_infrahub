"""Offline tests for transforms/f5_tmsh.py (no Infrahub needed).

The artifact is delivered by line difference, so what matters is which
lines a change adds. Fixtures are the ones of test_f5_config.py: both
transforms read the same query.
"""

import asyncio
import copy
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from test_f5_config import data, edges, member, v, vip  # noqa: E402

from transforms.f5_tmsh import F5TmshTransform, text  # noqa: E402

SNAT = {
    "name": v("out"),
    "partition": v("Common"),
    "description": v(None),
    "addresses": edges({"address": v("192.0.2.9/32")}),
}


def lines(d):
    out = asyncio.run(F5TmshTransform.transform(None, d))
    return [ln for ln in out.splitlines() if not ln.startswith("#")]


def added(before, after):
    return [ln for ln in lines(after) if ln not in lines(before)]


def test_every_object_is_a_create_and_its_settings_in_dependency_order():
    d = data([vip("app", "10.0.0.10/32", 443, protocol="https", attached_profiles=["/Common/tcp"], client_http_profile="http",
                  client_ssl_profile="clientssl, extra-ssl",
                  persistence_type="cookie", irules=["/Common/r1"], snat_type="snat_pool",
                  snat_pool={"name": v("out"), "partition": v("Common")})], snat_pools=[SNAT])  # fmt: skip
    assert lines(d) == [
        "create ltm monitor http /Common/hc_http",
        'modify ltm monitor http /Common/hc_http description none interval 5 timeout 16 '
        'send "GET /health HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n" recv "200 OK"',
        "create ltm node /Common/10.1.1.10 address 10.1.1.10",
        "modify ltm node /Common/10.1.1.10 monitor default",
        "create ltm node /Common/10.1.1.11 address 10.1.1.11",
        "modify ltm node /Common/10.1.1.11 monitor default",
        "create ltm pool /Common/web",
        "modify ltm pool /Common/web description none load-balancing-mode least-connections-member "
        "min-active-members 0 slow-ramp-time 10 service-down-action reset reselect-tries 0 allow-snat yes "
        "allow-nat no monitor /Common/hc_http",
        "modify ltm pool /Common/web members replace-all-with { "
        "/Common/10.1.1.10:80 { address 10.1.1.10 ratio 1 priority-group 0 connection-limit 0 session user-enabled } "
        "/Common/10.1.1.11:80 { address 10.1.1.11 ratio 3 priority-group 0 connection-limit 0 session user-disabled } }",
        "create ltm snatpool /Common/out members add { /Common/192.0.2.9 }",
        "modify ltm snatpool /Common/out members replace-all-with { /Common/192.0.2.9 }",
        "create ltm virtual /Common/app destination 10.0.0.10:443 disabled",
        "modify ltm virtual /Common/app description none destination 10.0.0.10:443 mask 255.255.255.255 "
        "source 0.0.0.0/0 ip-protocol tcp pool /Common/web "
        "profiles replace-all-with { /Common/http { } /Common/tcp { } /Common/clientssl { context clientside } "
        "/Common/extra-ssl { context clientside } } "
        "persist replace-all-with { /Common/cookie { default yes } } rules { /Common/r1 } "
        "source-address-translation { type snat pool /Common/out } translate-address enabled translate-port enabled "
        "vlans none vlans-disabled connection-limit 0 source-port preserve enabled",
    ]


def test_a_changed_setting_sends_that_objects_settings_and_nothing_else():
    before = data([vip("app", "10.0.0.10/32", 80)])
    after = copy.deepcopy(before)
    pool = after["DcimLoadBalancer"]["edges"][0]["node"]["cluster"]["node"]["pools"]["edges"][0]["node"]
    pool["slow_ramp_time"] = v(30)
    assert [ln.split(" description")[0] for ln in added(before, after)] == ["modify ltm pool /Common/web"]


def test_a_member_taken_out_leaves_with_the_members_line_and_its_node_is_no_longer_created():
    before = data([vip("app", "10.0.0.10/32", 80)])
    after = copy.deepcopy(before)
    pool = after["DcimLoadBalancer"]["edges"][0]["node"]["cluster"]["node"]["pools"]["edges"][0]["node"]
    pool["members"]["edges"].pop()
    (line,) = added(before, after)
    assert line.startswith("modify ltm pool /Common/web members replace-all-with { /Common/10.1.1.10:80 ")
    assert "10.1.1.11" not in line
    # dbcli deletes what is no longer created, after the pool stopped using it
    assert [ln for ln in lines(before) if ln not in lines(after) and ln.startswith("create ")] == [
        "create ltm node /Common/10.1.1.11 address 10.1.1.11"
    ]


def test_a_moved_virtual_server_keeps_one_way_to_its_new_address():
    # `create` names the address, so it is sent again; the box answers that the
    # object exists and the settings line moves it.
    moved = added(data([vip("app", "10.0.0.10/32", 80)]), data([vip("app", "10.0.0.11/32", 80)]))
    assert [ln.split(" disabled")[0].split(" description")[0] for ln in moved] == [
        "create ltm virtual /Common/app destination 10.0.0.11:80",
        "modify ltm virtual /Common/app",
    ]


def test_ipv6_route_domain_automap_and_vlans():
    d = data([vip("v6", "2001:db8::10/128", 443, admin_enabled=False, vlans=["/Common/ext"]),
              vip("rd", "10.0.0.10/24", 0, route_domain=2, protocol="any", snat_type="none", vlans=["int"], vlans_enabled=False)],
             pools=[{**data([])["DcimLoadBalancer"]["edges"][0]["node"]["cluster"]["node"]["pools"]["edges"][0]["node"],
                     "health_check": {"node": None}, "members": edges(member("2001:db8::20", 8443))}])  # fmt: skip
    out = "\n".join(lines(d))
    assert "/Common/2001:db8::20.8443 { address 2001:db8::20 " in out
    assert "monitor none" in out
    assert "create ltm virtual /Common/v6 destination 2001:db8::10.443 disabled" in out
    assert "source-address-translation { type automap pool none }" in out
    assert "vlans replace-all-with { /Common/ext } vlans-enabled" in out and out.endswith("source-port preserve disabled")
    assert "destination 10.0.0.10%2:0 mask 255.255.255.0 source 0.0.0.0/0 ip-protocol any" in out
    assert "source-address-translation { type none pool none }" in out
    assert "vlans replace-all-with { /Common/int } vlans-disabled" in out


def test_free_text_is_one_quoted_word_for_tmsh():
    assert text(None) == "none" and text("") == "none"
    assert text('say "hi"\nnow?') == '"say \\"hi\\" now\\?"'
