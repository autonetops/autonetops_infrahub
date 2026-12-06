"""Offline tests for the BGP that transforms/device_config.py renders from a
device's own session objects (no Infrahub needed): the vpn-ipv4 overlay of
the lab on Arista EOS, Cisco IOS-XR and Nokia SR Linux."""

import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from bgp_fixtures import device, edges, group, interface_ref, node, session, v  # noqa: E402
from transforms.device_config import DeviceConfigTransform  # noqa: E402


def iface(name, *ips, role=None, description=None):
    return {"name": v(name), "description": v(description), "role": v(role),
            "ip_addresses": edges(*[{"address": v(ip)} for ip in ips])}


def vrf_record(name, rd, members=(), rt=None, redistribute=None):
    return {
        "route_distinguisher": v(rd),
        "bgp_redistribute": v(redistribute),
        "vrf": node({"name": v(name), "import_rt": node({"name": v(rt)}) if rt else node(None),
                     "export_rt": node({"name": v(rt)}) if rt else node(None)}),
        "interfaces": edges(*[{"name": v(m)} for m in members]),
    }


def render(dev, platform, interfaces, vrfs=(), capabilities=(), role="edge", contracts=()):
    dev.update({
        "role": v(role),
        "platform": node({"name": v(platform), "netmiko_device_type": v(None)}),
        "device_type": node({"name": v("lab"), "capabilities": edges(*[{"name": v(c), "category": v("x")} for c in capabilities])}),
        "primary_address": node(None),
        "vrf_instances": edges(*vrfs),
        "interfaces": edges(*interfaces),
    })
    data = {
        "DcimDevice": edges(dev),
        "IntentRoutingContract": edges(*contracts),
        "IntentTenant": edges(),
        "IntentSecurityContract": edges(),
        "IpamIPAddress": edges(),
    }
    return asyncio.run(DeviceConfigTransform.transform(None, data))


def block(text, header):
    out, inside = [], False
    for line in text.splitlines():
        if line == header:
            inside = True
        elif inside and not line.startswith(" "):
            break
        if inside:
            out.append(line)
    return out


LO0 = interface_ref("Loopback0", "10.255.0.1/32")
PE_INTERFACES = [
    iface("Ethernet1", "10.100.0.0/31", role="core", description="to core-p"),
    iface("Ethernet2", "10.84.255.1/30", role="cust", description="to ce-custc-01"),
    iface("Loopback0", "10.255.0.1/32", description="router-id"),
]


def provider_edge():
    return device(
        "PE-EMEA-01", 65010,
        session("10.255.0.4/32", remote_as=65010, source=LO0, families=["vpn-ipv4"], ext_community=True,
                description="RR-01"),
        session("10.84.255.2/30", vrf="CUSTC-PROD", remote_as=65123, description="ce-custc-01"),
    )


def test_eos_provider_edge_of_an_l3vpn():
    text = render(provider_edge(), "arista_eos", PE_INTERFACES, vrfs=[
        vrf_record("CUSTC-PROD", "10.255.0.1:1203", members=["Ethernet2"], rt="target:65010:1203",
                   redistribute=["connected"])])
    # the VRF this PE carries exists on it, and its attachment port is in it
    assert "vrf instance CUSTC-PROD" in text and "ip routing vrf CUSTC-PROD" in text
    assert " vrf CUSTC-PROD" in block(text, "interface Ethernet2")
    assert block(text, "router bgp 65010") == [
        "router bgp 65010",
        " router-id 10.255.0.1",
        " neighbor 10.255.0.4 remote-as 65010",
        " neighbor 10.255.0.4 update-source Loopback0",
        " neighbor 10.255.0.4 description RR-01",
        " neighbor 10.255.0.4 send-community extended",
        " !",
        " address-family ipv4",
        "  no neighbor 10.255.0.4 activate",
        " !",
        " address-family vpn-ipv4",
        "  neighbor 10.255.0.4 activate",
        " !",
        " vrf CUSTC-PROD",
        "  rd 10.255.0.1:1203",
        "  route-target import vpn-ipv4 65010:1203",
        "  route-target export vpn-ipv4 65010:1203",
        "  neighbor 10.84.255.2 remote-as 65123",
        "  neighbor 10.84.255.2 description ce-custc-01",
        "  redistribute connected",
        "  !",
        "  address-family ipv4",
        "   neighbor 10.84.255.2 activate",
        " !",
    ]


def test_eos_vrf_record_alone_makes_the_vrf_and_no_bgp_block():
    """Before any neighbor exists: the PE carries the VRF, so it is configured.
    Its RD and route targets live inside `router bgp` on EOS and come with the
    first thing the VRF does in BGP - so the change that adds a neighbor
    carries them, whatever the device was sent before."""
    text = render(device("PE-EMEA-01", 65010), "arista_eos", PE_INTERFACES,
                  vrfs=[vrf_record("CUSTC-PROD", "10.255.0.1:1203", members=["Ethernet2"], rt="target:65010:1203")])
    assert "vrf instance CUSTC-PROD" in text and "ip routing vrf CUSTC-PROD" in text
    assert " vrf CUSTC-PROD" in block(text, "interface Ethernet2")
    assert block(text, "router bgp 65010") == ["router bgp 65010", " router-id 10.255.0.1"]


def test_eos_redistribution_alone_is_bgp_in_the_vrf():
    text = render(device("PE-EMEA-01", 65010), "arista_eos", PE_INTERFACES, vrfs=[
        vrf_record("CUSTC-PROD", "10.255.0.1:1203", rt="target:65010:1203", redistribute=["connected"])])
    assert block(text, "router bgp 65010") == [
        "router bgp 65010",
        " router-id 10.255.0.1",
        " vrf CUSTC-PROD",
        "  rd 10.255.0.1:1203",
        "  route-target import vpn-ipv4 65010:1203",
        "  route-target export vpn-ipv4 65010:1203",
        "  redistribute connected",
        " !",
    ]


def test_eos_core_router_without_sessions_is_unchanged():
    text = render(device("CORE-P", 65010), "arista_eos",
                  [iface("Ethernet1", "10.100.0.1/31", role="core"), iface("Loopback0", "10.255.0.3/32")], role="core")
    assert block(text, "router bgp 65010") == ["router bgp 65010", " router-id 10.255.0.3"]
    assert "vrf instance" not in text


def test_iosxr_route_reflector():
    rr = device(
        "RR-01", 65010,
        group("RR-CLIENTS", remote_as=65010, source=interface_ref("Loopback0", "10.255.0.4/32"),
              families=["vpn-ipv4"], rr_client=True),
        session("10.255.0.1/32", group="RR-CLIENTS", description="PE-EMEA-01"),
        session("10.255.0.2/32", group="RR-CLIENTS", description="PE-EMEA-02"),
    )
    text = render(rr, "IOSXR", [
        iface("GigabitEthernet0/0/0/0", "10.100.0.5/31", role="core", description="to core-p"),
        iface("Loopback0", "10.255.0.4/32", description="router-id"),
        iface("MgmtEth0/RP0/CPU0/0", "172.20.20.14/24"),
        iface("Null0"),
    ], role="router")
    assert text.splitlines()[1] == "hostname RR-01"
    assert block(text, "interface GigabitEthernet0/0/0/0") == [
        "interface GigabitEthernet0/0/0/0", " description to core-p", " ipv4 address 10.100.0.5 255.255.255.254"]
    assert "interface Null0" not in text
    # the underlay follows the rule of every platform: core links and the loopback in area 0
    assert block(text, "router ospf 1") == [
        "router ospf 1",
        " router-id 10.255.0.4",
        " area 0.0.0.0",
        "  interface GigabitEthernet0/0/0/0",
        "  !",
        "  interface Loopback0",
        "   passive enable",
        "  !",
        " !",
    ]
    # no `mpls` capability on the device type: no LDP
    assert "mpls ldp" not in text
    assert block(text, "router bgp 65010")[:6] == [
        "router bgp 65010",
        " bgp router-id 10.255.0.4",
        " address-family vpnv4 unicast",
        " !",
        " neighbor-group RR-CLIENTS",
        "  remote-as 65010",
    ]
    assert "  use neighbor-group RR-CLIENTS" in text


def test_iosxr_ldp_only_with_the_mpls_capability():
    text = render(device("P", 65010), "cisco_iosxr", [
        iface("GigabitEthernet0/0/0/0", "10.100.0.5/31", role="core"), iface("Loopback0", "10.255.0.4/32")],
        capabilities=["mpls"])
    assert block(text, "mpls ldp") == ["mpls ldp", " router-id 10.255.0.4", " interface GigabitEthernet0/0/0/0", " !"]
    assert "router bgp" not in text


CE_INTERFACES = [iface("ethernet-1/1", "10.84.255.2/30", role="cust", description="to pe-emea-01"), iface("mgmt0")]


def test_srlinux_customer_edge_from_its_session_object():
    ce = device("ce-custc-01", 65123, session("10.84.255.1/30", remote_as=65010, description="PE-EMEA-01",
                                              families=["ipv4-unicast"]))
    text = render(ce, "nokia_srlinux", CE_INTERFACES, role="cpe")
    bgp = "set / network-instance default protocols bgp"
    assert [line for line in text.splitlines() if " protocols " in line] == [
        f"{bgp} admin-state enable",
        f"{bgp} autonomous-system 65123",
        f"{bgp} router-id 10.84.255.2",
        f"{bgp} afi-safi ipv4-unicast admin-state enable",
        f"{bgp} ebgp-default-policy import-reject-all false",
        f"{bgp} ebgp-default-policy export-reject-all false",
        f"{bgp} group as65010 admin-state enable",
        f"{bgp} group as65010 peer-as 65010",
        f"{bgp} group as65010 afi-safi ipv4-unicast admin-state enable",
        f"{bgp} neighbor 10.84.255.1 admin-state enable",
        f'{bgp} neighbor 10.84.255.1 description "PE-EMEA-01"',
        f"{bgp} neighbor 10.84.255.1 peer-group as65010",
    ]
    assert "set / network-instance default interface ethernet-1/1.0" in text


def test_srlinux_device_no_contract_names_gets_no_igp():
    """It used to fall through to the route-reflector shape and get an OSPF
    instance with `router-id None`."""
    text = render(device("ce-custc-01", 65123), "nokia_srlinux", CE_INTERFACES, role="cpe")
    assert "ospf" not in text and "None" not in text
    assert "protocols bgp" not in text


def _core_contract(reflector, client):
    def side(name):
        return edges({"name": v(name), "asn": node({"asn": v(65010)}),
                      "interfaces": edges({"name": v("system0"), "ip_addresses": edges({"address": v("10.255.0.9/32")})})})
    return {
        "name": v("ibgp-core-rr"), "role": v("core"), "peer_asn": v(65010), "afi_safis": v(["vpn-ipv4"]),
        "max_prefixes_ipv4": v(None), "max_prefixes_ipv6": v(None), "local_preference": v(None),
        "require_communities": v(None), "attach_communities": v(None), "zone": node(None),
        "export_deny_zones": edges(), "export_tenants": edges(), "intent": node(None),
        "pe_devices": side(reflector), "ce_devices": side(client), "allowed_prefixes": edges(),
    }


def test_one_source_of_bgp_on_a_contract_shaped_srlinux():
    rr = device("core-rr-01", 65010, session("10.255.0.1/32", remote_as=65010))
    with pytest.raises(ValueError, match="compiled from a core contract and it also has BGP session objects"):
        render(rr, "nokia_srlinux", [iface("system0", "10.255.0.3/32")], contracts=[_core_contract("core-rr-01", "pe-1")])


def test_eos_neighbor_from_a_contract_and_from_an_object_fails():
    pe = device("pe-1", 65010, session("10.255.0.9/32", remote_as=65010, families=["vpn-ipv4"]))
    with pytest.raises(ValueError, match="comes from a routing contract and from a BGP session object"):
        render(pe, "arista_eos", PE_INTERFACES, contracts=[_core_contract("core-rr-01", "pe-1")])


def test_iosxe_provider_edge_opens_its_bgp_block_with_the_objects():
    pe = device("DC02-PE-VPN-L2-01", 20,
                session("10.245.246.253/32", remote_as=20, source=LO0, families=["vpn-ipv4"], ext_community=True),
                keepalive=8, hold_time=24, redistribute=["static"])
    text = render(pe, "cisco_iosxe", [iface("Loopback0", "10.245.246.246/32")])
    assert block(text, "router bgp 20") == [
        "router bgp 20",
        " bgp router-id 10.245.246.246",
        " bgp log-neighbor-changes",
        " no bgp default ipv4-unicast",
        " timers bgp 8 24",
        " neighbor 10.245.246.253 remote-as 20",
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
    ]
    # and without objects it is the block it always was
    bare = render(device("DC01-PE-VPN-L2-01", 20), "cisco_iosxe", [iface("Loopback0", "10.245.245.246/32")])
    assert block(bare, "router bgp 20") == ["router bgp 20", " bgp router-id 10.245.245.246"]


@pytest.mark.parametrize("platform, name", [("juniper_junos", "Junos"), ("frr", "FRR")])
def test_platforms_that_read_contracts_only_say_so(platform, name):
    dev = device("r1", 65010, session("192.0.2.2/31", remote_as=65001))
    with pytest.raises(ValueError, match=f"BGP session objects are not rendered for {name}"):
        render(dev, platform, [iface("lo0", "10.0.0.1/32")])
    # nothing changes for a device without objects
    assert "hostname r1" in render(device("r1", 65010), "frr", [iface("lo0", "10.0.0.1/32")])
