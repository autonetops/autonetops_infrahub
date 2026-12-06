"""Offline tests for transforms/bgp.py (no Infrahub needed).

The expected texts of the IOS cases are what the bootcamp routers print in
`show running-config`: the artifact is compared with the device line by line.
"""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from bgp_fixtures import LOOPBACK, device, group, interface_ref, policy, session  # noqa: E402
from transforms import bgp  # noqa: E402

LO0 = interface_ref("Loopback0", "10.0.0.1/32")


def reflector():
    """A route reflector as DC02-RR-01 is configured: two peer groups, vpnv4 only."""
    return device(
        "RR", 20,
        group("EDGE-IBGP-MESH", remote_as=20, source=LO0, families=["vpn-ipv4"], ext_community=True),
        group("EDGE-RR-CLIENT", remote_as=20, source=LO0, families=["vpn-ipv4"], ext_community=True, rr_client=True),
        session("10.245.245.253/32", group="EDGE-IBGP-MESH"),
        session("10.245.246.251/32", group="EDGE-RR-CLIENT", description="DC02-PE-LL3-01"),
        session("10.245.246.246/32", group="EDGE-RR-CLIENT", description="DC02-PE-VPN-L2-01"),
        keepalive=8, hold_time=24,
    )


def test_ios_route_reflector():
    view = bgp.parse(reflector(), LOOPBACK, {"s100": {"rd": "10.0.0.1:100", "redistribute": ["static"]}})
    assert bgp.ios_lines(view) == [
        "router bgp 20",
        " bgp router-id 10.0.0.1",
        " bgp log-neighbor-changes",
        " no bgp default ipv4-unicast",
        " timers bgp 8 24",
        " neighbor EDGE-IBGP-MESH peer-group",
        " neighbor EDGE-IBGP-MESH remote-as 20",
        " neighbor EDGE-IBGP-MESH update-source Loopback0",
        " neighbor EDGE-RR-CLIENT peer-group",
        " neighbor EDGE-RR-CLIENT remote-as 20",
        " neighbor EDGE-RR-CLIENT update-source Loopback0",
        " neighbor 10.245.245.253 peer-group EDGE-IBGP-MESH",
        " neighbor 10.245.246.246 peer-group EDGE-RR-CLIENT",
        " neighbor 10.245.246.246 description DC02-PE-VPN-L2-01",
        " neighbor 10.245.246.251 peer-group EDGE-RR-CLIENT",
        " neighbor 10.245.246.251 description DC02-PE-LL3-01",
        " !",
        " address-family vpnv4",
        "  neighbor EDGE-IBGP-MESH send-community extended",
        "  neighbor EDGE-RR-CLIENT send-community extended",
        "  neighbor EDGE-RR-CLIENT route-reflector-client",
        "  neighbor 10.245.245.253 activate",
        "  neighbor 10.245.246.246 activate",
        "  neighbor 10.245.246.251 activate",
        " exit-address-family",
        " !",
        " address-family ipv4 vrf s100",
        "  redistribute static",
        " exit-address-family",
    ]


def test_ios_provider_edge_with_a_customer_in_a_vrf():
    pe = device(
        "PE", 20,
        session("10.245.246.253/32", remote_as=20, source=LO0, families=["vpn-ipv4"], ext_community=True,
                description="RR-DC2-01", password="{{vault:network/bgp#as20}}"),
        session("172.32.91.6/32", vrf="v211", remote_as=1170, description="customer-y",
                imports=[policy("external-ip-v211", "prefix-list")], exports=[policy("public-100", "prefix-list")]),
        redistribute=["static"],
    )
    assert bgp.ios_lines(bgp.parse(pe, LOOPBACK)) == [
        "router bgp 20",
        " bgp router-id 10.0.0.1",
        " bgp log-neighbor-changes",
        " no bgp default ipv4-unicast",
        " neighbor 10.245.246.253 remote-as 20",
        " neighbor 10.245.246.253 description RR-DC2-01",
        " neighbor 10.245.246.253 password {{vault:network/bgp#as20}}",
        " neighbor 10.245.246.253 update-source Loopback0",
        " !",
        " address-family ipv4",
        "  redistribute static",
        " exit-address-family",
        " !",
        " address-family vpnv4",
        "  neighbor 10.245.246.253 activate",
        "  neighbor 10.245.246.253 send-community extended",
        " exit-address-family",
        " !",
        " address-family ipv4 vrf v211",
        "  neighbor 172.32.91.6 remote-as 1170",
        "  neighbor 172.32.91.6 description customer-y",
        "  neighbor 172.32.91.6 activate",
        "  neighbor 172.32.91.6 prefix-list external-ip-v211 in",
        "  neighbor 172.32.91.6 prefix-list public-100 out",
        " exit-address-family",
    ]


def test_a_member_repeats_nothing_its_group_says():
    dev = device(
        "RR", 20,
        group("CLIENTS", remote_as=20, families=["vpn-ipv4"], ext_community=True, rr_client=True),
        session("10.0.0.2/32", group="CLIENTS", families=["vpn-ipv4"], ext_community=True, rr_client=True),
    )
    lines = bgp.ios_lines(bgp.parse(dev, LOOPBACK))
    assert "  neighbor 10.0.0.2 activate" in lines
    assert not [line for line in lines if line.startswith("  neighbor 10.0.0.2 ") and "activate" not in line]


def test_a_neighbor_with_no_family_is_an_ipv4_one():
    dev = device("R", 65000, session("192.0.2.2/31", remote_as=65001))
    view = bgp.parse(dev, LOOPBACK)
    assert view["tables"][0]["neighbors"][0]["effective"]["families"] == ["ipv4-unicast"]
    assert view["tables"][0]["neighbors"][0]["internal"] is False
    assert " address-family ipv4" in bgp.ios_lines(view)


def test_family_aliases_and_order():
    assert bgp.families(["vpnv4", "IPv4-Unicast"], "x") == ["ipv4-unicast", "vpn-ipv4"]
    with pytest.raises(ValueError, match="unknown address family 'evpn'"):
        bgp.families(["evpn"], "R: neighbor 1.1.1.1")


def test_only_active_objects_are_rendered():
    dev = device("R", 65000, session("192.0.2.2/31", remote_as=65001, status="disabled"))
    view = bgp.parse(dev, LOOPBACK)
    assert view["configured"] is False
    assert bgp.ios_lines(view) == []


def test_a_device_with_no_bgp_at_all():
    assert bgp.parse(device("SW", None), []) is None
    assert bgp.ios_lines(None) == []
    assert bgp.eos_lines(None) == {"global": [], "vrfs": {}}


@pytest.mark.parametrize("dev, message", [
    (device("R", None, session("192.0.2.2/31", remote_as=65001)), "no autonomous system"),
    (device("R", 65000, session("192.0.2.2/31")), "no remote AS"),
    (device("R", 65000, session("192.0.2.2/31", remote_as=65001), keepalive=8), "set together"),
    (device("R", 65000, session("192.0.2.2/31", remote_as=65001), redistribute=["rip"]), "cannot redistribute 'rip'"),
    (device("R", 65000, group("G", remote_as=65001, status="disabled"), session("192.0.2.2/31", group="G")),
     "peer group G is not active"),
    (device("R", 65000, group("G", remote_as=65001), session("192.0.2.2/31", group="G", vrf="red")),
     "its peer group G is not"),
    (device("R", 65000, session("192.0.2.2/31", remote_as=65001, vrf="red", families=["vpn-ipv4"])),
     "carries ipv4-unicast / ipv6-unicast only"),
])
def test_what_fails_the_artifact(dev, message):
    with pytest.raises(ValueError, match=message):
        bgp.parse(dev, LOOPBACK)


def test_a_session_uses_only_what_its_own_device_has():
    """The schema cannot tie a session's peer group and update source to its
    device, so the artifact fails when they are another device's."""
    dev = device("R1", 65000, group("G", remote_as=65001), session("192.0.2.2/31", group="G", group_owner="R2"))
    with pytest.raises(ValueError, match="its peer group G belongs to R2, not to R1"):
        bgp.parse(dev, LOOPBACK)
    dev = device("R1", 65000, session("192.0.2.2/31", remote_as=65001,
                                      source=interface_ref("Loopback0", "10.9.9.9/32", owner="R2")))
    with pytest.raises(ValueError, match="its update source Loopback0 belongs to R2, not to R1"):
        bgp.parse(dev, LOOPBACK)
    own = device("R1", 65000, group("G", remote_as=65001),
                 session("192.0.2.2/31", group="G", group_owner="R1",
                         source=interface_ref("Loopback0", "10.0.0.1/32", owner="R1")))
    assert bgp.parse(own, LOOPBACK)["tables"][0]["neighbors"][0]["group"] == "G"


def test_two_route_maps_in_one_direction_fail():
    dev = device("R", 65000, session("192.0.2.2/31", remote_as=65001, imports=[policy("A"), policy("B")]))
    with pytest.raises(ValueError, match="one route-map per direction"):
        bgp.ios_lines(bgp.parse(dev, LOOPBACK))


# --- Arista EOS ----------------------------------------------------------

def provider_edge():
    """A PE of the lab: vpn-ipv4 to the route reflector, a customer in a VRF."""
    return device(
        "PE-EMEA-01", 65010,
        session("10.255.0.4/32", remote_as=65010, source=LO0, families=["vpn-ipv4"], ext_community=True,
                description="RR-01"),
        session("10.84.255.2/30", vrf="CUSTC-PROD", remote_as=65123, description="ce-custc-01"),
    )


def test_eos_provider_edge():
    view = bgp.parse(provider_edge(), LOOPBACK, {"CUSTC-PROD": {"rd": "10.0.0.1:1203", "redistribute": ["connected"]}})
    assert bgp.eos_lines(view) == {
        "global": [
            "neighbor 10.255.0.4 remote-as 65010",
            "neighbor 10.255.0.4 update-source Loopback0",
            "neighbor 10.255.0.4 description RR-01",
            "neighbor 10.255.0.4 send-community extended",
            "!",
            "address-family ipv4",
            " no neighbor 10.255.0.4 activate",
            "!",
            "address-family vpn-ipv4",
            " neighbor 10.255.0.4 activate",
        ],
        "vrfs": {
            "CUSTC-PROD": [
                "neighbor 10.84.255.2 remote-as 65123",
                "neighbor 10.84.255.2 description ce-custc-01",
                "redistribute connected",
                "!",
                "address-family ipv4",
                " neighbor 10.84.255.2 activate",
            ],
        },
    }


def test_eos_peer_group_is_activated_once_for_its_members():
    view = bgp.parse(reflector(), LOOPBACK)
    lines = bgp.eos_lines(view)["global"]
    assert "timers bgp 8 24" in lines
    assert "neighbor EDGE-RR-CLIENT peer group" in lines
    assert "neighbor EDGE-RR-CLIENT route-reflector-client" in lines
    assert "neighbor 10.245.246.251 peer group EDGE-RR-CLIENT" in lines
    assert lines[lines.index("address-family vpn-ipv4") + 1:] == [
        " neighbor EDGE-IBGP-MESH activate",
        " neighbor EDGE-RR-CLIENT activate",
    ]
    assert " no neighbor EDGE-RR-CLIENT activate" in lines


# --- Cisco IOS-XR ---------------------------------------------------------

def test_iosxr_route_reflector():
    rr = device(
        "RR-01", 65010,
        group("RR-CLIENTS", remote_as=65010, source=interface_ref("Loopback0", "10.255.0.4/32"),
              families=["vpn-ipv4"], rr_client=True, ext_community=True),
        session("10.255.0.1/32", group="RR-CLIENTS", description="PE-EMEA-01"),
        session("10.255.0.2/32", group="RR-CLIENTS", description="PE-EMEA-02"),
    )
    view = bgp.parse(rr, [{"name": "Loopback0", "ips": ["10.255.0.4/32"]}])
    assert bgp.iosxr_lines(view) == [
        "router bgp 65010",
        " bgp router-id 10.255.0.4",
        " address-family vpnv4 unicast",
        " !",
        " neighbor-group RR-CLIENTS",
        "  remote-as 65010",
        "  update-source Loopback0",
        "  address-family vpnv4 unicast",
        "   route-reflector-client",
        "  !",
        " !",
        " neighbor 10.255.0.1",
        "  use neighbor-group RR-CLIENTS",
        "  description PE-EMEA-01",
        " !",
        " neighbor 10.255.0.2",
        "  use neighbor-group RR-CLIENTS",
        "  description PE-EMEA-02",
        " !",
    ]


def test_iosxr_neighbor_without_a_group():
    rr = device("RR-01", 65010, session("10.255.0.1/32", remote_as=65010, source=LO0, families=["vpn-ipv4"],
                                        rr_client=True, max_routes=1000))
    assert bgp.iosxr_lines(bgp.parse(rr, LOOPBACK))[4:] == [
        " neighbor 10.255.0.1",
        "  remote-as 65010",
        "  update-source Loopback0",
        "  address-family vpnv4 unicast",
        "   route-reflector-client",
        "   maximum-prefix 1000 75",
        "  !",
        " !",
    ]


def test_iosxr_external_neighbor_needs_policies():
    dev = device("XR", 65010, session("192.0.2.2/31", remote_as=65001))
    with pytest.raises(ValueError, match="drops every route of an external neighbor"):
        bgp.iosxr_lines(bgp.parse(dev, LOOPBACK))
    dev = device("XR", 65010, session("192.0.2.2/31", remote_as=65001, community=True,
                                      imports=[policy("IN")], exports=[policy("OUT")]))
    lines = bgp.iosxr_lines(bgp.parse(dev, LOOPBACK))
    assert lines[lines.index("  address-family ipv4 unicast") + 1:][:3] == [
        "   send-community-ebgp", "   route-policy IN in", "   route-policy OUT out",
    ]


def test_iosxr_refuses_what_it_does_not_render():
    with pytest.raises(ValueError, match="a prefix list cannot be"):
        bgp.iosxr_lines(bgp.parse(device("XR", 65010, session(
            "192.0.2.2/31", remote_as=65001, imports=[policy("P", "prefix-list")], exports=[policy("O")])), LOOPBACK))
    with pytest.raises(ValueError, match="not rendered for IOS-XR yet"):
        bgp.iosxr_lines(bgp.parse(device("XR", 65010, session("192.0.2.2/31", remote_as=65001, vrf="red")), LOOPBACK))


# --- Nokia SR Linux -------------------------------------------------------

BGP = "set / network-instance default protocols bgp"


def test_srlinux_customer_edge():
    ce = device("ce-custc-01", 65123, session("10.84.255.1/30", remote_as=65010, description="PE-EMEA-01"))
    assert bgp.srlinux_lines(bgp.parse(ce, []), router_id="10.84.255.2") == [
        f"{BGP} admin-state enable",
        f"{BGP} autonomous-system 65123",
        f"{BGP} router-id 10.84.255.2",
        f"{BGP} afi-safi ipv4-unicast admin-state enable",
        f"{BGP} ebgp-default-policy import-reject-all false",
        f"{BGP} ebgp-default-policy export-reject-all false",
        f"{BGP} group as65010 admin-state enable",
        f"{BGP} group as65010 peer-as 65010",
        f"{BGP} group as65010 afi-safi ipv4-unicast admin-state enable",
        f"{BGP} neighbor 10.84.255.1 admin-state enable",
        f'{BGP} neighbor 10.84.255.1 description "PE-EMEA-01"',
        f"{BGP} neighbor 10.84.255.1 peer-group as65010",
    ]


def test_srlinux_named_group_and_policies():
    ce = device(
        "ce", 65123,
        group("to-pe", remote_as=65010, imports=[policy("from-pe")], exports=[policy("export-customer")]),
        session("10.84.255.1/30", group="to-pe"),
    )
    lines = bgp.srlinux_lines(bgp.parse(ce, []), router_id="10.84.255.2")
    assert f"{BGP} group to-pe import-policy [ from-pe ]" in lines
    assert f"{BGP} group to-pe export-policy [ export-customer ]" in lines
    assert f"{BGP} neighbor 10.84.255.1 peer-group to-pe" in lines
    # both directions have a policy: the default stays "reject"
    assert not [line for line in lines if "ebgp-default-policy" in line]


def test_srlinux_reflector_sources_from_the_interface_address():
    rr = device("rr", 65010, group("rr-clients", remote_as=65010, rr_client=True, families=["vpn-ipv4"],
                                   source=interface_ref("system0", "10.255.0.3/32")),
                session("10.255.0.1/32", group="rr-clients"))
    lines = bgp.srlinux_lines(bgp.parse(rr, [{"name": "system0", "ips": ["10.255.0.3/32"]}]))
    assert f"{BGP} group rr-clients transport local-address 10.255.0.3" in lines
    assert f"{BGP} group rr-clients route-reflector client true" in lines
    assert f"{BGP} afi-safi l3vpn-ipv4-unicast admin-state enable" in lines


@pytest.mark.parametrize("dev, message", [
    (device("ce", 65123, session("10.84.255.1/30", remote_as=65010, vrf="red")), "not rendered for SR Linux yet"),
    (device("ce", 65123, session("10.84.255.1/30", remote_as=65010, password="{{vault:a#b}}")), "needs a keychain"),
    (device("ce", 65123, session("10.84.255.1/30", remote_as=65010), redistribute=["static"]), "export policy"),
    (device("ce", 65123, session("10.84.255.1/30", remote_as=65010, imports=[policy("P", "prefix-list")])),
     "not with a prefix list"),
])
def test_srlinux_refuses_what_it_does_not_render(dev, message):
    with pytest.raises(ValueError, match=message):
        bgp.srlinux_lines(bgp.parse(dev, []), router_id="10.84.255.2")
