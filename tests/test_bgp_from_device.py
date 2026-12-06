"""Offline tests for scripts/bgp_from_device.py (no device, no Infrahub)."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

from bgp_from_device import Sot, parse_bgp, sync  # noqa: E402

REFLECTOR = """\
hostname RR
!
router bgp 20
 bgp router-id 10.245.246.254
 bgp log-neighbor-changes
 no bgp default ipv4-unicast
 timers bgp 8 24
 neighbor EDGE-IBGP-MESH peer-group
 neighbor EDGE-IBGP-MESH remote-as 20
 neighbor EDGE-IBGP-MESH password 0 secret
 neighbor EDGE-IBGP-MESH update-source Loopback0
 neighbor EDGE-RR-CLIENT peer-group
 neighbor EDGE-RR-CLIENT remote-as 20
 neighbor EDGE-RR-CLIENT update-source Loopback0
 neighbor 10.245.245.253 peer-group EDGE-IBGP-MESH
 neighbor 10.245.245.254 peer-group EDGE-IBGP-MESH
 neighbor 10.245.245.254 description DC01-RR-02
 neighbor 10.245.246.251 peer-group EDGE-RR-CLIENT
 !
 address-family ipv4
 exit-address-family
 !
 address-family vpnv4
  neighbor EDGE-IBGP-MESH send-community extended
  neighbor EDGE-RR-CLIENT send-community extended
  neighbor EDGE-RR-CLIENT route-reflector-client
  neighbor 10.245.245.254 activate
  neighbor 10.245.246.251 activate
 exit-address-family
 !
 address-family ipv4 vrf s100
  redistribute static
 exit-address-family
 !
 address-family ipv4 vrf v211
  neighbor 172.32.91.6 remote-as 1170
  neighbor 172.32.91.6 description customer-y
  neighbor 172.32.91.6 activate
  neighbor 172.32.91.6 prefix-list external-ip-v211 in
  neighbor 172.32.91.6 route-map SET-LP in
  neighbor 172.32.91.6 prefix-list public-100 out
  neighbor 172.32.91.6 maximum-prefix 100 80 warning-only
  neighbor 172.32.91.6 soft-reconfiguration inbound
 exit-address-family
!
ip forward-protocol nd
"""


def test_parse_reflector():
    parsed = parse_bgp(REFLECTOR)
    assert (parsed["asn"], parsed["router_id"], parsed["keepalive"], parsed["hold_time"]) == (20, "10.245.246.254", 8, 24)
    assert parsed["redistribute"] == {"s100": ["static"]}
    mesh, clients = parsed["groups"]["EDGE-IBGP-MESH"], parsed["groups"]["EDGE-RR-CLIENT"]
    assert (mesh["remote_as"], mesh["update_source"], mesh["password"]) == (20, "Loopback0", True)
    assert mesh["families"] == ["vpn-ipv4"] and mesh["send_community"] == {"extended"}
    assert clients["route_reflector_client"] is True and clients["password"] is False
    member = parsed["neighbors"][(None, "10.245.245.254")]
    # a member repeats neither its group's remote AS nor its families
    assert (member["group"], member["remote_as"], member["families"], member["description"]) == (
        "EDGE-IBGP-MESH", None, [], "DC01-RR-02")
    assert member["inactive"] is False


def test_a_neighbor_activated_nowhere_is_inactive():
    parsed = parse_bgp(REFLECTOR)
    assert parsed["neighbors"][(None, "10.245.245.253")]["inactive"] is True


def test_parse_vrf_neighbor_and_what_is_not_modelled():
    parsed = parse_bgp(REFLECTOR)
    ce = parsed["neighbors"][("v211", "172.32.91.6")]
    assert (ce["remote_as"], ce["families"], ce["maximum_routes"]) == (1170, ["ipv4-unicast"], 100)
    assert ce["import"] == {"prefix-list": "external-ip-v211", "route-map": "SET-LP"}
    assert ce["export"] == {"prefix-list": "public-100"}
    assert parsed["notes"] == ["neighbor 172.32.91.6 soft-reconfiguration inbound: not modelled, skipped"]


def test_default_ipv4_activation_and_no_bgp():
    parsed = parse_bgp("router bgp 65001\n neighbor 192.0.2.1 remote-as 65002\n!\n")
    assert parsed["neighbors"][(None, "192.0.2.1")]["families"] == ["ipv4-unicast"]
    assert parse_bgp("hostname SW\n!\ninterface Vlan1\n") is None


class FakeInfrahub:
    """Answers the state query and records every mutation."""

    def __init__(self):
        self.writes = []
        self.state = {
            "DcimDevice": {"edges": [{"node": {
                "id": "dev", "asn": {"node": None},
                "bgp_keepalive": {"value": None}, "bgp_hold_time": {"value": None}, "bgp_redistribute": {"value": None},
                "interfaces": {"edges": [{"node": {"id": "lo0", "name": {"value": "Loopback0"}, "ip_addresses": {
                    "edges": [{"node": {"address": {"value": "10.245.246.254/32"}, "ip_namespace": {"node": {"id": "ns"}}}}]}}}]},
                "vrf_instances": {"edges": [{"node": {"id": "s100-rr", "bgp_redistribute": {"value": None},
                                                       "vrf": {"node": {"id": "vrf-s100", "name": {"value": "s100"}}}}}]},
                "routing_protocols": {"edges": [{"node": {"id": "old-group", "__typename": "RoutingBGPPeerGroup",
                                                          "name": {"value": "EDGE-RR-CLIENT"}}}]},
            }}]},
            "RoutingAutonomousSystem": {"edges": [{"node": {"id": "as20", "asn": {"value": 20}}}]},
            "RoutingPolicyBGP": {"edges": []},
            "IpamVRF": {"edges": [{"node": {"id": "vrf-s100", "name": {"value": "s100"}}},
                                  {"node": {"id": "vrf-v211", "name": {"value": "v211"}}}]},
            "IpamIPAddress": {"edges": [{"node": {"id": f"ip-{a}", "address": {"value": f"{a}/32"}}}
                                        for a in ("10.245.245.253", "10.245.245.254", "10.245.246.251")]},
        }

    def __call__(self, query, variables):
        if query.lstrip().startswith("query"):
            return self.state
        kind_op = query.split("{")[1].split("(")[0].strip()
        self.writes.append((kind_op, variables["d"]))
        return {kind_op: {"object": {"id": f"new-{len(self.writes)}"}}}


def test_sync_writes_what_the_device_says():
    infrahub = FakeInfrahub()
    sot = Sot(infrahub, "RR", apply=True)
    notes = sync(parse_bgp(REFLECTOR), sot)
    writes = dict((f"{op}:{d.get('name', {}).get('value') or d.get('id')}", d) for op, d in infrahub.writes if "Session" not in op)
    assert writes["DcimDeviceUpdate:dev"] == {
        "id": "dev", "asn": {"id": "as20"}, "bgp_keepalive": {"value": 8}, "bgp_hold_time": {"value": 24}}
    assert writes["IpamVRFRouteDistinguisherUpdate:s100-rr"]["bgp_redistribute"] == {"value": ["static"]}
    # a group Infrahub already has is updated, a new one created
    assert "RoutingBGPPeerGroupCreate:EDGE-IBGP-MESH" in writes
    assert writes["RoutingBGPPeerGroupUpdate:old-group"]["route_reflector_client"] == {"value": True}
    mesh = writes["RoutingBGPPeerGroupCreate:EDGE-IBGP-MESH"]
    assert mesh["update_source"] == {"id": "lo0"} and mesh["remote_as"] == {"id": "as20"}
    assert mesh["afi_safis"] == {"value": ["vpn-ipv4"]} and "password" not in mesh

    sessions = {d["remote_ip"]["id"]: d for op, d in infrahub.writes if op == "RoutingBGPSessionCreate"}
    assert sessions["ip-10.245.245.254"]["peer_group"] == {"id": "new-3"}
    assert sessions["ip-10.245.245.254"]["status"] == {"value": "active"}
    assert sessions["ip-10.245.245.253"]["status"] == {"value": "disabled"}
    # 172.32.91.6 is not an address Infrahub knows, and AS 1170 is not known either
    assert len(sessions) == 3
    assert "neighbor 172.32.91.6 (VRF v211): AS 1170 is not a RoutingAutonomousSystem, remote AS not set" in notes
    assert "peer group EDGE-IBGP-MESH: has a password on the device - not copied, set a vault reference" in notes
    assert "neighbor 10.245.245.253: activated in no address family on the device - loaded as disabled" in notes


def test_dry_run_writes_nothing():
    infrahub = FakeInfrahub()
    sot = Sot(infrahub, "RR", apply=False)
    sync(parse_bgp(REFLECTOR), sot)
    assert infrahub.writes == []
    assert any(line.startswith("create RoutingBGPPeerGroup") for line in sot.log)
