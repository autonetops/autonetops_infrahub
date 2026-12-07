# BGP in Infrahub: the model and the artifacts that render it

BGP has two sources in this repository.

- **Routing contracts** (`IntentRoutingContract`): sessions are derived from
  the intent and the addressing plan. Nothing about a session is stored.
  See `docs/workshop.md`.
- **BGP objects** (`RoutingBGPSession`, `RoutingBGPPeerGroup`): a session is
  stored as it is configured on one device. This page is about them.

The objects are for what no contract describes: a network that was configured
before Infrahub knew it (the bootcamp data centres), and an overlay written
session by session (the vpn-ipv4 mesh between the lab's PEs and their route
reflector).

## The model

Schema: `schemas/routing_bgp.yml`, plus one attribute in `schemas/ipam_vrf.yml`.

| Kind | What it holds |
| --- | --- |
| `DcimDevice` | `asn`, `bgp_keepalive` + `bgp_hold_time`, `bgp_redistribute` (global table) |
| `RoutingBGPPeerGroup` | settings several neighbors of one device share (`DcimDevice.bgp_peer_groups`) |
| `RoutingBGPSession` | one neighbor of one device (`DcimDevice.bgp_sessions`) |
| `IpamVRFRouteDistinguisher` | the VRF on one PE: its RD and `bgp_redistribute` for that VRF; `import_rt` / `export_rt` only where this PE differs from the VRF |
| `IpamVRF` | the route targets of the VRF (`import_rt`, `export_rt`) |

A route target set on a PE's `IpamVRFRouteDistinguisher` replaces the VRF's
for that PE, one direction at a time. A VRF whose PEs disagree keeps none of
its own: `s100` exports 20:100 and imports 20:199 on the four RRs, and only
imports 20:100 on the PEs, so each of its records carries its own.
| `RoutingPolicyBGP` | a route map or prefix list a neighbor names, by name only |

A session and a peer group have the same settings:

| Field | Meaning |
| --- | --- |
| `device` | the device the object is configuration of |
| `remote_ip` (session) | the neighbor's address, an `IpamIPAddress` |
| `remote_as` | the neighbor's AS, a `RoutingAutonomousSystem` |
| `peer_group` (session) | a group of the same device |
| `vrf` | empty for the global routing table |
| `afi_safis` | `ipv4-unicast`, `ipv6-unicast`, `vpn-ipv4`, `vpn-ipv6`. Empty means `ipv4-unicast` |
| `update_source` | an interface of the same device |
| `send_community`, `send_community_extended` | standard / extended communities |
| `route_reflector_client` | the neighbor is a client of this device |
| `maximum_routes` | prefix limit per address family |
| `import_routing_policies`, `export_routing_policies` | `RoutingPolicyBGP` objects |
| `password` | a `{{vault:<path>#<field>}}` reference, never the secret |
| `description` | written to the device |
| `status` | only `active` objects are rendered |

Rules the schema enforces:

- one session per device and neighbor address;
- a peer group name is unique per device;
- a peer group's `update_source` is an interface of the group's device;
- `password` matches the vault reference format, so a secret typed into it is
  refused.

One rule the schema cannot enforce in Infrahub 1.12: that a session's
`peer_group` and `update_source` belong to the session's own device. The
artifact fails when they do not (`transforms/bgp.py`), with a message that
names both devices. `schemas/routing_bgp.yml` says why at the session's
`device` relationship.

A neighbor takes what it does not set from its peer group. One set of settings
applies to every address family of the neighbor: a neighbor that needs a
different policy per family cannot be expressed.

## What renders it

`transforms/bgp.py` reads the objects into one view and spells it per platform.

| Platform (`DcimPlatform.name`) | Artifact | What else the artifact holds |
| --- | --- | --- |
| `IOS`, `cisco_iosxe` | `ios-configuration` | hostname, VRF definitions, interfaces |
| `cisco_iosxe` | `device-configuration` | the IOS-XE intent shape; the objects open its `router bgp` block |
| `arista_eos` | `device-configuration` | the complete EOS configuration |
| `IOSXR` | `device-configuration` | hostname, interfaces, OSPF (and LDP with the `mpls` capability) |
| `nokia_srlinux` | `device-configuration` | interfaces and the default network-instance |

`ios-configuration` (`transforms/ios_config.py`, `templates/cisco_ios.j2`)
derives nothing. It says what Infrahub holds for the device, in the words of
`show running-config`, so the device and the artifact can be compared line by
line. Its targets are the members of the group `ios_devices`.

Platform decisions the renderers own:

- **IOS** writes `no bgp default ipv4-unicast` and activates each neighbor in
  the families of its `afi_safis`.
- **EOS** activates a peer in ipv4 by itself, so a peer without `ipv4-unicast`
  gets `no neighbor <peer> activate` there. A VRF the PE has a record of is
  configured (`vrf instance`) whether it has a neighbor or not. Its RD and
  route targets live inside `router bgp` on EOS and are written once the VRF
  takes part in BGP on that PE (a neighbor in it, or `bgp_redistribute`), so
  the change that adds the first neighbor carries them.
- **IOS-XR** sends communities to an internal neighbor without being told. It
  drops every route of an external neighbor that has no route policy, so such
  a session without an import and an export policy fails the artifact.
- **SR Linux** has no neighbor outside a group: a neighbor with no peer group
  goes into one named after its peer AS (`as65010`). An external neighbor
  without a policy is set to accept and advertise BGP routes
  (`ebgp-default-policy`), which is what the other platforms do by default.

A request a platform cannot honor fails the artifact with a message that names
the device and the neighbor. Today: BGP in a VRF, a password, `maximum_routes`
and `bgp_redistribute` on SR Linux; BGP in a VRF and a prefix list as filter on
IOS-XR.

## Loading a router that is already configured

```bash
export CLI_USERNAME=... CLI_PASSWORD=...
export INFRAHUB_ADDRESS=http://localhost:8000 INFRAHUB_API_TOKEN=...
python scripts/vrf_instances_from_device.py --device DC02-PE-LL3-01 --host 10.10.10.127 --branch <branch> --apply
python scripts/bgp_from_device.py --device DC02-PE-LL3-01 --host 10.10.10.127 --branch <branch> --create-addresses --apply
```

`bgp_from_device.py` reads the `router bgp` section (IOS / IOS-XE) and upserts
the peer groups, the sessions, the timers and the redistribution. Without
`--apply` it prints what it would write. It never copies a password, and it
loads a neighbor that is activated in no address family as `disabled`.

Then add the device to the group `ios_devices`. Its `ios-configuration`
artifact should hold no line the device lacks.

## What is not modelled

- The statements of a route map or a prefix list. A neighbor names them; they
  are defined on the device.
- Route targets per device. `IpamVRF` has one import and one export target for
  the whole VRF. A hub-and-spoke VRF (the bootcamp `s100`) has different
  targets on its hubs and its spokes, so its targets are left empty and the
  artifact writes none.
- A neighbor description per address family, `local-as`, BFD, multihop,
  per-neighbor timers, `allowas-in`, `as-override`, `next-hop-self`.
- The IGP, LDP, static routes and HSRP of an IOS device (`ios-configuration`
  does not render them).

## Delivery

dbcli rollouts send the lines a proposed change adds to an artifact. They
deliver the definitions named in `agents.rollout_artifact_definitions`, and
one artifact per device and proposed change: the first definition in that list
whose artifact of the device changed.

A line that leaves the artifact is not removed from the device unless the
rollout is told to send removals.
