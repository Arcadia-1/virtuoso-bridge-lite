"""Ordered electrical connections for the native schematic manifest."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import re
from typing import Any


NATIVE_MANIFEST_SCHEMA = "virtuoso-bridge-exact-schematic-v2"
_NAME = re.compile(r"([^<>,():\s]+)(?:<(-?\d+)(?::(-?\d+))?>)?")
_DIRECTIONS = {
    "input": "input",
    "output": "output",
    "inputOutput": "inputOutput",
    "inout": "inputOutput",
}


def member_names(name: str, count: int, field: str) -> tuple[str, ...]:
    """Check a declared OA name against its supplied width."""
    match = _NAME.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        raise ValueError(f"{field} is not a native schematic name: {name!r}")
    base, start, stop = match.groups()
    width = abs(int(stop) - int(start)) + 1 if stop is not None else 1
    if count != width:
        raise ValueError(f"{field} {name!r} has width {width}; expected {count}")
    if stop is None:
        return (name,)
    first, last = int(start), int(stop)
    step = 1 if last >= first else -1
    return tuple(f"{base}<{index}>" for index in range(first, last + step, step))


def net_members(expression: str) -> tuple[str, ...]:
    return tuple(expression.split(","))


def carries_net(declared: str, net: str) -> bool:
    """A scalar tap can address a member of an aggregate drawing contact."""
    return declared == net or ("," not in net and net in net_members(declared))


def _connection(row: dict[str, Any], nets: set[str], field: str) -> tuple[str, ...]:
    if "netNames" in row:
        values = row.pop("netNames")
        if "netName" in row or not isinstance(values, list) or len(values) < 2:
            raise ValueError(f"{field} needs either netName or two or more netNames")
    else:
        values = [row.get("netName")]
    for value in values:
        if not isinstance(value, str) or value not in nets:
            raise ValueError(f"{field} references unknown scalar net {value!r}")
    row["netName"] = ",".join(values)
    return tuple(values)


def _rows(value: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError(f"{field} must be a list of objects")
    return value


def _keyed(rows: list[dict[str, Any]], key: str, field: str) -> dict[str, dict[str, Any]]:
    result = {}
    for row in rows:
        name = row.get(key)
        if not isinstance(name, str) or not name or name in result:
            raise ValueError(f"{field} needs unique {key} values; got {name!r}")
        result[name] = row
    return result


def _node_key(row: Mapping[str, Any]) -> tuple[str, str]:
    return row["sourcePinName"], row["pinName"]


def _native_arrays(
    instances: dict[str, dict[str, Any]], groups: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, tuple[str, ...]]]:
    followers: dict[str, str] = {}
    occupied = set()
    array_members = {}
    references = set(_keyed(list(instances.values()), "reference", "instances"))
    for group_id, group in _keyed(groups, "id", "instanceGroups").items():
        field = f"instance group {group_id!r}"
        ids = group.get("memberIds")
        if (
            not isinstance(ids, list) or len(ids) < 2
            or not all(isinstance(key, str) and key in instances for key in ids)
            or len(set(ids)) != len(ids)
            or occupied.intersection(ids)
            or group.get("leaderId") != ids[0]
        ):
            raise ValueError(f"{field} needs distinct member IDs, starting with its leader")
        if group.get("collapsed") is not True:
            raise ValueError(f"{field} must declare collapsed placement for a native array")
        reference = group.get("reference")
        members = member_names(reference, len(ids), field)
        if reference in references:
            raise ValueError(f"{field} duplicates instance reference {reference!r}")
        references.add(reference)
        occupied.update(ids)
        leader_id, *rest = ids
        leader = instances[leader_id]
        followers.update((key, leader_id) for key in rest)
        if leader.get("sourcePosition") is None:
            raise ValueError(f"{field} leader {leader_id!r} has no placement")
        leader_nodes = {_node_key(row): row for row in leader["nodes"]}
        ordered = {key: list(net_members(row["netName"])) for key, row in leader_nodes.items()}
        uniform = (
            "deviceClass", "kind", "targetLibrary", "targetCell", "targetView",
            "sourceTarget", "sourceSubcircuit", "sourceInvocationKind", "sourceLengthUnit",
            "sourceParameters",
        )
        for key in rest:
            follower = instances[key]
            if follower.get("sourcePosition") is not None or follower.get("sourceTransform") is not None:
                raise ValueError(f"{field} member {key!r} has a separate placement")
            if any(follower.get(name) != leader.get(name) for name in uniform):
                raise ValueError(f"{field} member {key!r} has a different master or parameters")
            follower_nodes = {_node_key(row): row for row in follower["nodes"]}
            if follower_nodes.keys() != leader_nodes.keys():
                raise ValueError(f"{field} member {key!r} has a different terminal interface")
            for pin, row in follower_nodes.items():
                ordered[pin].extend(net_members(row["netName"]))
        for pin, row in leader_nodes.items():
            row["netName"] = ",".join(ordered[pin])
        leader["reference"] = reference
        array_members[reference] = members
    return [row for key, row in instances.items() if key not in followers], followers, array_members


def _geometry_connections(
    geometry: dict[str, Any], ports: dict[str, dict[str, Any]],
    nets: set[str], followers: dict[str, str],
) -> list[str]:
    expressions = []
    for index, row in enumerate(_rows(geometry.get("portOccurrences", []), "portOccurrences")):
        field = f"portOccurrences[{index}]"
        name = row.get("name")
        port = ports.get(name) if isinstance(name, str) else None
        if port is None:
            raise ValueError(f"{field} refers to an unknown port")
        if "netName" not in row and "netNames" not in row:
            row["netName"] = port["netName"]
        elif _connection(row, nets, field) != net_members(port["netName"]):
            raise ValueError(f"{field} has a different connection from its logical port")
        expressions.append(row["netName"])

    def remap(endpoint: Any) -> None:
        if isinstance(endpoint, dict) and endpoint.get("kind") == "instance":
            key = endpoint.get("instanceId")
            if isinstance(key, str) and key in followers:
                endpoint["instanceId"] = followers[key]

    for category in ("junctions", "routes", "contacts"):
        for index, row in enumerate(_rows(geometry.get(category, []), category)):
            values = _connection(row, nets, f"{category}[{index}]")
            expressions.append(",".join(values))
            if category == "routes":
                remap(row.get("start"))
                for endpoint in row.get("steps", []):
                    remap(endpoint)
            elif category == "contacts":
                for endpoint in row.get("endpoints", []):
                    remap(endpoint)
    return expressions


def project_native_circuit(circuit: Mapping[str, Any]) -> dict[str, Any]:
    """Lower ordered connections to native net expressions for the geometry solver."""
    source = copy.deepcopy(dict(circuit))
    if source.get("nativeConnectivity") is not True:
        raise ValueError("native manifest circuits must declare nativeConnectivity: true")
    names = source.get("nets")
    if not isinstance(names, list):
        raise ValueError("native manifest nets must list scalar OA signal names")
    for name in names:
        member_names(name, 1, "scalar net")
    if len(set(names)) != len(names):
        raise ValueError("native manifest has duplicate scalar net names")
    nets = set(names)
    aliases = source.get("netAliases", {})
    if not isinstance(aliases, dict):
        raise ValueError("netAliases must map canonical net names to additional names")
    claimed = set(nets)
    for name, alternate in aliases.items():
        if name not in nets or not isinstance(alternate, list):
            raise ValueError(f"invalid aliases for scalar net {name!r}")
        for alias in alternate:
            member_names(alias, 1, "net alias")
            if alias in claimed:
                raise ValueError(f"net alias {alias!r} is already assigned")
            claimed.add(alias)

    expressions = list(names)
    ports = _keyed(_rows(source.get("ports"), "ports"), "name", "ports")
    for name, port in ports.items():
        values = _connection(port, nets, f"port {name}")
        member_names(name, len(values), "port")
        direction = port.get("direction", "inputOutput")
        direction = _DIRECTIONS.get(direction) if isinstance(direction, str) else None
        if direction is None:
            raise ValueError(f"port {name!r} has an invalid direction")
        port["direction"] = direction
        expressions.append(port["netName"])

    instances = _keyed(_rows(source.get("instances"), "instances"), "id", "instances")
    for key, item in instances.items():
        nodes = _rows(item.get("nodes"), f"instance {key!r} nodes")
        _keyed(nodes, "sourcePinName", f"instance {key!r} nodes")
        _keyed(nodes, "pinName", f"instance {key!r} nodes")
        for node in nodes:
            values = _connection(node, nets, f"instance {key!r}.{node['pinName']}")
            member_names(node["pinName"], len(values), f"instance {key!r} pin")
    source["instances"], followers, source["nativeArrayMembers"] = _native_arrays(
        instances, _rows(source.get("instanceGroups", []), "instanceGroups"),
    )
    for item in source["instances"]:
        expressions.extend(row["netName"] for row in item["nodes"])
    geometry = source.get("sourceGeometry")
    if not isinstance(geometry, dict):
        raise ValueError("sourceGeometry must be an object")
    expressions.extend(_geometry_connections(geometry, ports, nets, followers))
    source["nets"] = list(dict.fromkeys(expressions))
    return source
