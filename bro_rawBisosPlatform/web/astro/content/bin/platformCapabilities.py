#!/usr/bin/env python

"""Snapshot this platform's CBM tree as content/data/capabilities.json, for platform.internal.

Read-only. For every leaf under /bisos/platform/sys/cbm/<realm>[/<subRealm>...]/<capabilityType>/<name>/
that has a cbmProc.spcs, it records the gate (cbmProc.control), the last line of its cbmProc.status (kept
under /bisos/var/cbm/, not in the leaf), the CBS the leaf points at, the .internal name, IP and port from
bisos.banna, and the HTTP status of http://<name>.internal/ as probed now. cbmProc.spcs is parsed as text,
not executed. A leaf's group is the path above it (e.g. platform/virt/sysd). The order is the walk's:
the first entry of sys/cbm/cbmWalkOrder.spcs that reaches the leaf (also parsed as text), then
branchesOrdered of each ftoBranchProc.spcs below that entry, then by name.
Each leaf also gets its verdict from the latest fullyVerify report (bisos.capability,
/bisos/var/cbm/verify/latest/report.json), when there is one: ok, fail, skip, disqualified (its CBS
does not qualify on this platform, so it installs nothing), unchecked or notRun.

The site is a snapshot: rerun this (cbm/platform-assemble.cs -i siteBuild runs every content/bin
script) to refresh it. sysCbmManage.cs -i fullyMaterialize does so last, after its fullyVerify.

Usage: platformCapabilities.py [--cbmBase DIR] [--out FILE] [--noProbe] [--verifyReport FILE]
"""

import argparse
import datetime
import json
import os
import pathlib
import re
import socket
import sys
import urllib.error
import urllib.request

from bisos.banna import tcpPorts
from bisos.capability import cbmProc_seedInfo
try:
    from bisos.capability import cbmWalkOrder_seedInfo
except ImportError:                 # a bisos.capability from before the walk order (0.34 and earlier)
    cbmWalkOrder_seedInfo = None
    from bisos.capability import sysCbmManage_csu

thisDir = pathlib.Path(__file__).resolve().parent
defaultOut = thisDir.parent / "data" / "capabilities.json"   # content/data/, read by site/ as @content
defaultCbmBase = pathlib.Path("/bisos/platform/sys/cbm")
defaultVerifyReport = pathlib.Path("/bisos/var/cbm/verify/latest/report.json")

# Where a capability's .internal name differs from its capability name.
hereNameOf = {
    "gatsbyBxSidebar": "starterSidebar",
}

# One line for leaves whose banna port has no description (or no port at all).
descriptionOf = {
    "nginx": "nginx, the web server every .internal vhost needs",
    "reactPlus": "Node.js and the React/Gatsby toolchain (sbom only, no units)",
    "gatsbyBxSidebar": "the ByStar nested-sidebar Gatsby starter, as a site",
    "kafka": "Apache Kafka, single-node KRaft; kafka.internal is its web UI, Kafbat UI",
    "platform": "this site: the platform's capabilities and their .internal links",
}

thisSiteName = "platform"
gates = ("enabled", "available", "disabled")
defaultGate = "available"   # bisos.capability.cbmProc_seedInfo.DEFAULT_CONTROL


def _setupArg(text: str, name: str) -> str:
    m = re.search(rf'^\s*{name}\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    return m.group(1) if m else ""


def _branchesOrdered(branchDir: pathlib.Path) -> list[str]:
    branchProc = branchDir / "ftoBranchProc.spcs"
    if not branchProc.is_file():
        return []
    m = re.search(r"^branchesOrdered\s*=\s*\[(.*?)\]", branchProc.read_text(), re.MULTILINE | re.DOTALL)
    return re.findall(r'^\s*"([^"]+)"', m.group(1), re.MULTILINE) if m else []


def _repoOf(cbsSpec: str) -> tuple[str, str]:
    """(package or repo name, its GitHub URL) from where the CBS lives."""
    path = cbsSpec.replace("/bisos/git/auth/bxRepos/", "/bisos/git/bxRepos/")
    m = re.match(r"/bisos/git/bxRepos/([^/]+)/([^/]+)/", path)
    if not m:
        return ("", "")
    org, repo = m.groups()
    name = f"bisos.{repo}" if org == "bisos-pip" else repo
    return (name, f"https://github.com/{org}/{repo}")


def _probe(url: str) -> int | str | None:
    """The status of url; "no vhost" when nginx's default page answered (any name without a vhost)."""
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            if b"<title>Welcome to nginx!</title>" in resp.read(4096):
                return "no vhost"
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return None


def _verifyByLeaf(path: pathlib.Path) -> tuple[dict, dict | None]:
    """The leaves of a fullyVerify report, keyed by leafRel (the leaf's path under bxRepos), and the report's
    summary."""
    try:
        rep = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}, None
    byLeaf = {leaf["leafRel"]: leaf for leaf in rep.get("leaves", [])}
    summary = {k: rep.get(k) for k in ("generatedAt", "verdict", "counts", "platformProblems", "maskedFailures")}
    summary["report"] = str(path.resolve())
    return byLeaf, summary


def _leaves(cbmBase: pathlib.Path) -> list[pathlib.Path]:
    """Every directory under cbmBase with a cbmProc.spcs, at any depth, symlinked directories followed."""
    found = []
    for dirPath, dirNames, fileNames in os.walk(cbmBase, followlinks=True):
        dirNames[:] = sorted(d for d in dirNames if not d.startswith((".", "__")))
        if "cbmProc.spcs" in fileNames:
            found.append(pathlib.Path(dirPath))
    return found


def _walkRoots(cbmBase: pathlib.Path) -> list[pathlib.Path]:
    """The entries of the walk order (sys/cbm/cbmWalkOrder.spcs), in order; before it, sysCbmManage's roots."""
    if cbmWalkOrder_seedInfo is None:
        return [pathlib.Path(r) for r, _ in sysCbmManage_csu.verifyWalkRoots]
    try:
        walkOrder, afterVerify = cbmWalkOrder_seedInfo.orderRead(cbmBase / cbmWalkOrder_seedInfo.WALK_ORDER_FILENAME)
    except OSError:
        return []
    return [cbmBase / e.path for e in walkOrder + afterVerify]


def _walkKey(roots: list[pathlib.Path], cbmBase: pathlib.Path, leaf: pathlib.Path) -> tuple:
    """The leaf's place in a full materialization: the first walk-order entry that reaches it, then its
    place in each branch's branchesOrdered below that entry, then by name."""
    under = [i for i, r in enumerate(roots) if leaf == r or r in leaf.parents]
    rootIx = under[0] if under else len(roots)
    start = roots[rootIx] if under else cbmBase
    key: list = [rootIx]
    branch = start
    for part in leaf.relative_to(start).parts:
        order = _branchesOrdered(branch)
        key.append((order.index(part) if part in order else len(order), part))
        branch = branch / part
    return tuple(key)


def capabilities(cbmBase: pathlib.Path, probe: bool = True, verifyBy: dict | None = None) -> list[dict]:
    ports = tcpPorts.tcpPortsAssignedList.tcpPortsList
    hereNames = {name: (ip, portNu) for ip, name, portNu in tcpPorts.hereEntries()}
    roots = _walkRoots(cbmBase)
    result = []
    for leaf in _leaves(cbmBase):
        parts = leaf.relative_to(cbmBase).parts
        if len(parts) < 3:          # not <realm>/.../<capabilityType>/<name>
            continue
        realm, capabilityType, leafName = parts[0], parts[-2], parts[-1]
        group = "/".join(parts[:-1])
        text = (leaf / "cbmProc.spcs").read_text()
        name = _setupArg(text, "capabilityName") or leafName
        cbsSpec = _setupArg(text, "cbsSpec")

        control = leaf / "cbmProc.control"
        gate = control.read_text().strip() if control.is_file() else defaultGate
        # The status is the host's record, under /bisos/var/cbm/<leafRel>/ (since 2026-11-24).
        plantDir = leaf.resolve()
        statusLines = cbmProc_seedInfo.statusRead(plantDir).splitlines()
        lastStatus = statusLines[-1] if statusLines else ""

        hereName = hereNameOf.get(name, name)
        hereIp, portNu = hereNames.get(hereName, (None, None))
        url = f"http://{tcpPorts.hereFqdn(hereName)}/" if hereIp else None
        port = ports.get(hereName)
        description = descriptionOf.get(name) or (port.portDescription if port else "")
        package, repoUrl = _repoOf(cbsSpec)

        result.append({
            "realm": realm,
            "subRealms": list(parts[1:-2]),
            "capabilityType": capabilityType,
            "group": group,
            "name": name,
            "gate": gate,
            "lastStatus": lastStatus,
            "cbsSpec": cbsSpec,
            "package": package,
            "repoUrl": repoUrl,
            "hereName": hereName if hereIp else None,
            "url": url,
            "hereIp": hereIp,
            "portNu": portNu,
            "description": description,
            # This site is snapshotted before its own vhost exists: not probed.
            "isThisSite": name == thisSiteName,
            "httpStatus": _probe(url) if (url and probe and name != thisSiteName) else None,
            "walkKey": _walkKey(roots, cbmBase, leaf),
            "leaf": str(leaf),
            "slug": f"/capabilities/{group}/{name}/",
            "verify": _verifyOf((verifyBy or {}).get(str(cbmProc_seedInfo.leafRel(plantDir)))),
        })
    result.sort(key=lambda c: c["walkKey"])
    for c in result:
        del c["walkKey"]
    return result


def _verifyOf(leaf: dict | None) -> dict | None:
    if not leaf:
        return None
    return {k: leaf.get(k) for k in ("verdict", "detail", "at", "rcAgrees", "materializeRc")}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cbmBase", type=pathlib.Path, default=defaultCbmBase)
    parser.add_argument("--out", type=pathlib.Path, default=defaultOut)
    parser.add_argument("--noProbe", action="store_true", help="do not probe the .internal URLs")
    parser.add_argument("--verifyReport", type=pathlib.Path, default=defaultVerifyReport,
                        help="the fullyVerify report whose verdicts the site shows")
    args = parser.parse_args()

    verifyBy, verifySummary = _verifyByLeaf(args.verifyReport)
    caps = capabilities(args.cbmBase, probe=not args.noProbe, verifyBy=verifyBy)
    snapshot = {
        "generatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "cbmBase": str(args.cbmBase),
        "probed": not args.noProbe,
        "counts": {g: sum(c["gate"] == g for c in caps) for g in gates},
        "verify": verifySummary,
        "capabilities": caps,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, indent=2) + "\n")
    print(f"{args.out}: {len(caps)} capabilities, {snapshot['counts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
