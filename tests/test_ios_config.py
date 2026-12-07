"""Offline tests for transforms/ios_config.py (no Infrahub needed).

The artifact says what Infrahub holds, in the words of `show running-config`:
the expected lines are the ones the bootcamp routers print.
"""

import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from bgp_fixtures import device, edges, interface_ref, node, session, v  # noqa: E402
from transforms.ios_config import IosConfigTransform, vlan_list  # noqa: E402


def iface(name, *addresses, kind="InterfacePhysical", **kw):
    """An interface node; an address is "10.0.0.1/24" or ("10.0.0.1/24", "vrf")."""
    ips = []
    for address in addresses:
        cidr, vrf = address if isinstance(address, tuple) else (address, None)
        ips.append({"address": v(cidr), "vrf": node({"name": v(vrf)}) if vrf else node(None)})
    return {
        "__typename": kind,
        "name": v(name),
        "description": v(kw.get("description")),
        "mtu": v(kw.get("mtu", 1514)),
        "l2_mode": v(kw.get("l2_mode")),
        "untagged_vlan": node({"vlan_id": v(kw["native"])}) if kw.get("native") else node(None),
        "tagged_vlan": edges(*[{"vlan_id": v(i)} for i in kw.get("tagged", [])]),
        "dot1q_id": v(kw.get("dot1q")),
        "ip_addresses": edges(*ips),
    }


def vrf_record(name, rd=None, members=(), import_rt=None, export_rt=None, redistribute=None, pe_import=None, pe_export=None):
    return {
        "route_distinguisher": v(rd),
        "bgp_redistribute": v(redistribute),
        "import_rt": node({"name": v(pe_import)}) if pe_import else node(None),
        "export_rt": node({"name": v(pe_export)}) if pe_export else node(None),
        "vrf": node({
            "name": v(name),
            "import_rt": node({"name": v(import_rt)}) if import_rt else node(None),
            "export_rt": node({"name": v(export_rt)}) if export_rt else node(None),
        }),
        "interfaces": edges(*[{"name": v(m)} for m in members]),
    }


def render(interfaces=(), vrfs=(), protocols=(), asn=None, platform="IOS", **kw):
    dev = device("DC02-PE-LL3-01", asn, *protocols, **kw)
    dev.update({
        "platform": node({"name": v(platform)}),
        "vrf_instances": edges(*vrfs),
        "interfaces": edges(*interfaces),
    })
    return asyncio.run(IosConfigTransform.transform(None, {"DcimDevice": edges(dev)}))


def block(text, header):
    """The lines of one top-level section, without its closing `!`."""
    lines, out, inside = text.splitlines(), [], False
    for line in lines:
        if line == header:
            inside = True
        elif inside and not line.startswith(" "):
            break
        if inside:
            out.append(line)
    return out


def test_routed_interfaces_as_the_router_prints_them():
    text = render(interfaces=[
        iface("GigabitEthernet0/0", ("10.10.10.127/24", "oob")),
        iface("GigabitEthernet0/1", description="DC02-RR-01-G1/0", mtu=4400),
        iface("GigabitEthernet0/1.183", ("172.32.91.11/29", "v183"), kind="InterfaceVirtual",
              description="solution-v183 DC02-RR-01-G1/0", dot1q=183),
        iface("GigabitEthernet0/2", "10.245.142.34/30", description="DC02-RR-02-G0/2", mtu=4400),
        iface("Loopback0", "10.245.246.251/32", kind="InterfaceVirtual", description="iBGP"),
    ], vrfs=[vrf_record("v183", "10.245.246.251:183", members=["GigabitEthernet0/1.183"])])
    assert text.splitlines()[1] == "hostname DC02-PE-LL3-01"
    assert block(text, "interface GigabitEthernet0/0") == [
        "interface GigabitEthernet0/0", " vrf forwarding oob", " ip address 10.10.10.127 255.255.255.0"]
    assert block(text, "interface GigabitEthernet0/1") == [
        "interface GigabitEthernet0/1", " description DC02-RR-01-G1/0", " mtu 4400"]
    assert block(text, "interface GigabitEthernet0/1.183") == [
        "interface GigabitEthernet0/1.183",
        " description solution-v183 DC02-RR-01-G1/0",
        " encapsulation dot1Q 183",
        " vrf forwarding v183",
        " ip address 172.32.91.11 255.255.255.248",
    ]
    assert block(text, "interface GigabitEthernet0/2") == [
        "interface GigabitEthernet0/2", " description DC02-RR-02-G0/2", " mtu 4400",
        " ip address 10.245.142.34 255.255.255.252"]


def test_vrf_definitions():
    text = render(
        interfaces=[iface("GigabitEthernet4", ("10.10.10.124/24", "oob")),
                    iface("Tunnel300", kind="InterfaceVirtual", description="External Connection v300")],
        vrfs=[vrf_record("v300", "10.245.246.246:300", members=["Tunnel300"], import_rt="20:100", export_rt="20:199")],
    )
    # the VRF this device has a record of: its RD and the service's route targets
    assert block(text, "vrf definition v300") == [
        "vrf definition v300",
        " rd 10.245.246.246:300",
        " !",
        " address-family ipv4",
        "  route-target export 20:199",
        "  route-target import 20:100",
        " exit-address-family",
    ]
    # a VRF only an address names (management) has no RD and no targets
    assert block(text, "vrf definition oob") == [
        "vrf definition oob", " !", " address-family ipv4", " exit-address-family"]
    assert " vrf forwarding v300" in block(text, "interface Tunnel300")


def test_route_targets_of_this_pe_replace_the_vrfs():
    # s100 as DC02-RR-01 runs it (the VRF holds none) and v300 with only its import replaced
    text = render(vrfs=[
        vrf_record("s100", "10.245.246.253:100", pe_import="20:199", pe_export="20:100"),
        vrf_record("v300", "10.245.246.246:300", import_rt="20:100", export_rt="20:199", pe_import="20:111"),
    ])
    assert block(text, "vrf definition s100")[4:6] == ["  route-target export 20:100", "  route-target import 20:199"]
    assert block(text, "vrf definition v300")[4:6] == ["  route-target export 20:199", "  route-target import 20:111"]


def test_a_vrf_only_a_bgp_neighbor_names_is_defined():
    text = render(asn=20, protocols=[session("172.32.91.6/32", vrf="v211", remote_as=1170)])
    assert "vrf definition v211" in text
    assert " address-family ipv4 vrf v211" in text


def test_switchports():
    text = render(interfaces=[
        iface("GigabitEthernet1/0", l2_mode="trunk", tagged=[183, 146], description="DC02-PE-LL3-01-Gi1"),
        iface("GigabitEthernet1/1", l2_mode="trunk_all", native=3),
        iface("GigabitEthernet1/3", l2_mode="access", native=10),
        iface("Vlan100", ("10.245.140.19/29", "s100"), kind="InterfaceVirtual", native=100, dot1q=100),
    ])
    assert block(text, "interface GigabitEthernet1/0")[2:] == [
        " switchport trunk allowed vlan 146,183", " switchport mode trunk"]
    assert block(text, "interface GigabitEthernet1/1")[1:] == [
        " switchport trunk native vlan 3", " switchport mode trunk"]
    assert block(text, "interface GigabitEthernet1/3")[1:] == [" switchport access vlan 10", " switchport mode access"]
    # an SVI is routed: its VLAN is in its name, it gets no dot1Q tag and no switchport line
    assert block(text, "interface Vlan100") == [
        "interface Vlan100", " vrf forwarding s100", " ip address 10.245.140.19 255.255.255.248"]


def test_vlan_list_ranges_like_ios():
    assert vlan_list([100, 198, 197]) == "100,197,198"
    assert vlan_list([196, 197, 198, 100]) == "100,196-198"
    assert vlan_list([10, 11, 12, 13, 20]) == "10-13,20"


def test_an_interface_the_model_says_nothing_about_is_left_out():
    text = render(interfaces=[iface("NVI0", kind="InterfaceVirtual"), iface("GigabitEthernet0/2")])
    assert "interface" not in text


def test_two_addresses_are_not_guessed():
    text = render(interfaces=[iface("Vlan1", "192.0.2.1/24", "198.51.100.1/24", kind="InterfaceVirtual")])
    assert "ip address" not in text
    assert " ! 2 IPv4 addresses in Infrahub, none written: the primary one is not modelled" in text


def test_an_interface_in_two_vrfs_fails():
    with pytest.raises(ValueError, match="in more than one VRF: oob, v183"):
        render(interfaces=[iface("GigabitEthernet0/1", ("10.0.0.1/24", "oob"))],
               vrfs=[vrf_record("v183", "1.1.1.1:183", members=["GigabitEthernet0/1"])])


def test_bgp_block_and_router_id_from_loopback0():
    text = render(
        interfaces=[iface("Loopback0", "10.245.246.251/32", kind="InterfaceVirtual"),
                    iface("Loopback10", "192.0.2.10/32", kind="InterfaceVirtual")],
        asn=20, keepalive=8, hold_time=24,
        protocols=[session("10.245.246.253/32", remote_as=20, families=["vpn-ipv4"], ext_community=True,
                           source=interface_ref("Loopback0", "10.245.246.251/32"), description="RR-DC2-01")],
    )
    assert block(text, "router bgp 20") == [
        "router bgp 20",
        " bgp router-id 10.245.246.251",
        " bgp log-neighbor-changes",
        " no bgp default ipv4-unicast",
        " timers bgp 8 24",
        " neighbor 10.245.246.253 remote-as 20",
        " neighbor 10.245.246.253 description RR-DC2-01",
        " neighbor 10.245.246.253 update-source Loopback0",
        " !",
        " address-family vpnv4",
        "  neighbor 10.245.246.253 activate",
        "  neighbor 10.245.246.253 send-community extended",
        " exit-address-family",
    ]


def test_a_switch_without_bgp_has_no_router_block():
    text = render(interfaces=[iface("Ethernet0/1", l2_mode="trunk_all")])
    assert "router bgp" not in text


def test_same_template_for_ios_xe_and_a_note_for_anything_else():
    assert "hostname DC02-PE-LL3-01" in render(platform="cisco_iosxe")
    assert render(platform="arista_eos") == (
        "! No IOS template for platform 'arista_eos' (device DC02-PE-LL3-01).\n")
    assert asyncio.run(IosConfigTransform.transform(None, {"DcimDevice": edges()})) == "! device not found\n"


def test_sibling_modules_are_loaded_from_the_transforms_own_directory():
    """Infrahub's workers live across commits. `import bgp` would be cached
    under that one name and outlive the commit it was read from; the
    transforms load it by path instead, next to themselves."""
    import transforms.device_config as device_config
    import transforms.ios_config as ios_config

    here = pathlib.Path(ios_config.__file__).resolve().parent
    for module in (ios_config.bgp, device_config.bgp, device_config.topology):
        assert pathlib.Path(module.__file__).resolve().parent == here
        assert module.__name__ not in ("bgp", "topology")
    assert "bgp" not in sys.modules
