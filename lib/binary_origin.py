"""Read-only Mach-O names and local distribution provenance."""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
from collections import Counter
from pathlib import Path

STABS = {0x20: "GSYM", 0x22: "FNAME", 0x24: "FUN", 0x26: "STSYM", 0x2e: "BNSYM",
         0x64: "SO", 0x66: "OSO", 0x4e: "ENSYM"}
MACH64 = {0xfeedfacf: "<", 0xcffaedfe: ">"}


def finding(label, value, evidence):
    return {"label": label, "value": value, "evidence": evidence}


def version(number):
    major, minor, patch = number >> 16, (number >> 8) & 255, number & 255
    return f"{major}.{minor}" + (f".{patch}" if patch else "")


def parse_macho(data):
    if len(data) < 32 or int.from_bytes(data[:4], "little") not in MACH64:
        raise ValueError("not a supported thin 64-bit Mach-O file")
    endian = MACH64[int.from_bytes(data[:4], "little")]
    _, cpu, _, _, ncmds, size, _, _ = struct.unpack_from(endian + "IiiIIIII", data)
    if 32 + size > len(data):
        raise ValueError("load commands extend beyond file")
    info = {"architecture": {0x100000c: "arm64", 0x1000007: "x86_64"}.get(cpu, str(cpu)),
            "header_end": 32, "load_end": 32 + size, "commands": []}
    offset = 32
    for _ in range(ncmds):
        if offset + 8 > info["load_end"]:
            raise ValueError("truncated load command")
        cmd, length = struct.unpack_from(endian + "II", data, offset)
        if length < 8 or offset + length > info["load_end"]:
            raise ValueError("invalid load command length")
        info["commands"].append((cmd, offset, length))
        parse_command(info, data, endian, cmd, offset, length)
        offset += length
    if offset != info["load_end"]:
        raise ValueError("load command size mismatch")
    if "signature" in info:
        start, size = info["signature"]
        if start < info["load_end"] or start + size > len(data):
            raise ValueError("invalid code-signature region")
    return info


def parse_command(info, data, endian, cmd, off, length):
    if cmd == 2 and length >= 24:
        info["symoff"], info["nsyms"], info["stroff"], info["strsize"] = struct.unpack_from(endian + "4I", data, off + 8)
    elif cmd == 11 and length >= 80:
        fields = struct.unpack_from(endian + "18I", data, off + 8)
        info.update(zip(("ilocalsym", "nlocalsym", "iextdefsym", "nextdefsym",
                         "iundefsym", "nundefsym"), fields[:6]))
    elif cmd == 0x1b and length >= 24:
        raw = data[off + 8:off + 24].hex().upper()
        info["uuid"] = f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"
    elif cmd == 0x32 and length >= 24:
        _, minimum, sdk, _ = struct.unpack_from(endian + "4I", data, off + 8)
        info.update(minimum_os=version(minimum), sdk=version(sdk))
    elif cmd == 0x24 and length >= 16:
        # LC_VERSION_MIN_MACOSX: older binaries carry their deployment target here.
        # LC_BUILD_VERSION (0x32) wins when a file carries both.
        minimum, sdk = struct.unpack_from(endian + "2I", data, off + 8)
        info.setdefault("minimum_os", version(minimum))
        info.setdefault("sdk", version(sdk))
    elif cmd == 0x1d and length >= 16:
        info["signature"] = struct.unpack_from(endian + "2I", data, off + 8)
    elif cmd == 0x19 and length >= 72:
        section_count = struct.unpack_from(endian + "I", data, off + 64)[0]
        if 72 + 80 * section_count > length:
            raise ValueError("invalid section count")
        section_names = [data[off + 72 + i * 80:off + 88 + i * 80].split(b"\0")[0] for i in range(section_count)]
        info["dwarf"] = info.get("dwarf", False) or any(name.startswith(b"__debug_") for name in section_names)


def symbol_names(data, info):
    count, start = info.get("nsyms", 0), info.get("symoff", 0)
    strings_start, strings_size = info.get("stroff", 0), info.get("strsize", 0)
    if start + count * 16 > len(data) or strings_start + strings_size > len(data):
        raise ValueError("symbol or string table extends beyond file")
    types, names = Counter(), []
    endian = MACH64[int.from_bytes(data[:4], "little")]
    for index in range(count):
        strx, kind = struct.unpack_from(endian + "IB", data, start + index * 16)
        if kind & 0xe0:
            types[STABS.get(kind, f"0x{kind:02x}")] += 1
        if strx < strings_size:
            pos = strings_start + strx
            end = data.find(b"\0", pos, strings_start + strings_size)
            names.append(data[pos:end if end >= 0 else strings_start + strings_size].decode("utf-8", "replace"))
    return dict(sorted(types.items())), names


def run_tool(name, args, timeout=20, env=None, merge=False):
    """Return (stdout, None) on success, or (None, error text).

    merge=True adds stderr to the output, for codesign, which prints its
    details there. Every other caller reads a path, a token or JSON from
    stdout, so a warning on stderr must never reach that value."""
    if not shutil.which(name):
        return None, f"{name} is missing"
    try:
        result = subprocess.run([name, *map(str, args)], capture_output=True,
                                text=True, timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, (result.stdout + result.stderr).strip() or f"{name} exited {result.returncode}"
    return (result.stdout + result.stderr if merge else result.stdout), None


def readable_strings(path):
    output, error = run_tool("strings", ["-a", path])
    return (output or "", error)


def name_clues(text):
    roots = sorted(set(re.findall(r"/(?:Users/[^/\s]+/Library/Caches|private/tmp/[^/\s]+|opt/[^/\s]+/Cellar/rust/[^/\s]+)", text)))
    accounts = sorted(set(re.findall(r"/Users/([^/\s]+)", text)))
    commits = sorted(set(re.findall(r"/rustc/([0-9a-f]{40})", text)))
    crates = sorted(set(re.findall(r"registry/src/index\.crates\.io-[0-9a-f]+/([A-Za-z0-9_-]+-[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+-]*)", text)))
    return roots, accounts, commits, crates


def signature(path):
    details, detail_error = run_tool("codesign", ["-dv", "--verbose=4", path], merge=True)
    _, verify_error = run_tool("codesign", ["--verify", "--strict", "--verbose=2", path])
    if detail_error:
        return finding("unconfirmed", None, detail_error)
    match = re.search(r"^Identifier=(.+)$", details, re.M)
    authority = re.search(r"^Authority=(.+)$", details, re.M)
    adhoc = "Signature=adhoc" in details or "(adhoc)" in details
    value = {"identifier": match.group(1) if match else None, "ad_hoc": adhoc,
             "signer": None if adhoc or not authority else authority.group(1),
             "verifies": verify_error is None if shutil.which("codesign") else None}
    evidence = "codesign -dv --verbose=4; codesign --verify --strict --verbose=2; ad hoc names no signer"
    if verify_error:
        evidence += f"; verification: {verify_error}"
    return finding("confirmed", value, evidence)


def last_line(text):
    """The last non-empty line of a brew subcommand's stdout, which holds the
    value. run_tool keeps brew's stderr warnings out of that output."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else ""


def brew_location(path):
    prefix = os.environ.get("HOMEBREW_PREFIX")
    if not prefix:
        prefix, _ = run_tool("brew", ["--prefix"])
        prefix = last_line(prefix) if prefix else prefix
    if not prefix:
        return None, None, "Homebrew prefix unavailable"
    base = Path(prefix.strip()) / "Cellar"
    try:
        relative = path.relative_to(base)
    except ValueError:
        return None, None, "file is outside the Homebrew Cellar"
    if len(relative.parts) < 3:
        return None, None, "file is not inside a Homebrew keg"
    return base / relative.parts[0] / relative.parts[1], relative, None


def brew_cache():
    cache = os.environ.get("HOMEBREW_CACHE")
    if not cache:
        cache, _ = run_tool("brew", ["--cache"])
        cache = last_line(cache) if cache else cache
    return Path(cache.strip()) / "downloads" if cache else None


def read_record(path):
    try:
        return json.loads(path.read_text()), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


def spdx_escape(formula):
    """Mirror Homebrew's Sbom.spdx_id (Library/Homebrew/sbom.rb): every character
    outside [A-Za-z0-9-] becomes its lowercase two-digit hex byte between dots, so
    "openssl@3" becomes "openssl.40.3"."""
    return "".join(c if re.match(r"[A-Za-z0-9-]", c) else f".{ord(c):02x}." for c in formula)


def sbom_bottle(sbom, formula):
    targets = {f"SPDXRef-Bottle-{spdx_escape(formula)}", f"SPDXRef-Bottle-{formula}"}
    checksums = (checksum for package in sbom.get("packages", [])
                 if package.get("SPDXID") in targets
                 for checksum in package.get("checksums", []))
    return next((c.get("checksumValue") for c in checksums if c.get("algorithm") == "SHA256"), None)


def cached_bottle(cache, formula, release, recorded=None):
    if cache is None or not cache.is_dir():
        return None
    matches = sorted(cache.glob(f"*--{formula}--{release}.*.bottle*.tar.gz"))
    if len(matches) == 1:
        return matches[0]
    if recorded:
        matches = [item for item in matches if hashlib.sha256(item.read_bytes()).hexdigest() == recorded]
    return matches[0] if len(matches) == 1 else None


def bottle_member(bottle, relative):
    wanted = "/".join(relative.parts)
    with tarfile.open(bottle, "r:gz") as archive:
        member = archive.getmember(wanted)
        if not member.isfile():
            raise ValueError("bottle entry is not a regular file")
        handle = archive.extractfile(member)
        if handle is None:
            raise ValueError("bottle entry could not be read")
        return handle.read()


def byte_accounting(left, right):
    a, b = parse_macho(left), parse_macho(right)
    counts = {"header": 0, "load_commands": 0, "signature_blob": 0, "everything_else": 0}
    total = max(len(left), len(right))
    for position in range(total):
        if position < len(left) and position < len(right) and left[position] == right[position]:
            continue
        region = byte_region(position, a, b)
        counts[region] += 1
    counts["total"] = sum(counts.values())
    counts["sizes"] = [len(left), len(right)]
    counts["unexpected_differences"] = counts["everything_else"] > 0
    return counts


def byte_region(position, a, b):
    if position < 32:
        return "header"
    if position < max(a["load_end"], b["load_end"]):
        return "load_commands"
    for info in (a, b):
        offset, size = info.get("signature", (0, 0))
        if offset <= position < offset + size and size:
            return "signature_blob"
    return "everything_else"


def homebrew_findings(path, installed):
    keg, relative, reason = brew_location(path)
    if reason:
        return {key: finding("unconfirmed", None, reason) for key in ("receipt", "sbom", "bottle", "byte_comparison")}, None
    receipt, rerr = read_record(keg / "INSTALL_RECEIPT.json")
    sbom, serr = read_record(keg / "sbom.spdx.json")
    result = {"receipt": finding("confirmed", receipt, str(keg / "INSTALL_RECEIPT.json")) if receipt else finding("unconfirmed", None, rerr),
              "sbom": finding("confirmed", sbom, str(keg / "sbom.spdx.json")) if sbom else finding("unconfirmed", None, serr)}
    recorded = sbom_bottle(sbom, relative.parts[0]) if sbom else None
    bottle = cached_bottle(brew_cache(), relative.parts[0], relative.parts[1], recorded)
    if not bottle:
        result.update({key: finding("unconfirmed", None, "no unique cached bottle") for key in ("bottle", "byte_comparison")})
        return result, None
    digest = hashlib.sha256(bottle.read_bytes()).hexdigest()
    label = "confirmed" if recorded and digest == recorded else "unconfirmed"
    result["bottle"] = finding(label, {"path": str(bottle), "sha256": digest,
                                     "sbom_sha256": recorded, "matches_sbom": digest == recorded if recorded else None},
                               "cached archive SHA-256 compared with the keg SBOM" if recorded else "SBOM bottle checksum unavailable")
    try:
        archived = bottle_member(bottle, relative)
        counts = byte_accounting(archived, installed)
        counts["bottle_file_sha256"] = hashlib.sha256(archived).hexdigest()
        result["byte_comparison"] = finding("confirmed", counts, "direct byte comparison; every differing offset classified against both Mach-O layouts")
    except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
        result["byte_comparison"] = finding("unconfirmed", None, str(exc))
    return result, bottle


def origin_finding(homebrew):
    receipt = homebrew["receipt"]["value"]
    bottle = homebrew["bottle"]["value"]
    comparison = homebrew["byte_comparison"]["value"]
    if not receipt or not bottle or not comparison:
        return finding("unconfirmed", None, "receipt, cached bottle or byte comparison unavailable")
    if bottle["matches_sbom"] is not True:
        return finding("unconfirmed", None, "cached bottle does not match the SBOM checksum")
    if comparison["unexpected_differences"]:
        return finding("unconfirmed", None, "installed file differs outside header, load commands and signature blob")
    if receipt.get("poured_from_bottle") is not True:
        return finding("unconfirmed", None, "receipt does not say the bottle was poured")
    return finding("likely", "installed from the cached Homebrew bottle",
                   "receipt says poured; bottle hash matches SBOM; all installed-file differences fall inside "
                   "the Mach-O header, load-command table or signature blob -- the byte regions a codesign/strip "
                   "pass legitimately touches; this counts bytes by region and does NOT verify that any "
                   "individual load-command field (e.g. a dependency path) is unchanged, and local records do "
                   "not prove who performed the installation")


def online_finding(bottle, enabled, temporary):
    if not enabled:
        return finding("unconfirmed", None, "offline mode; no network call attempted")
    if bottle is None:
        return finding("unconfirmed", None, "no cached bottle to verify")
    # Isolate writable state (cache, any new config writes) in a scratch dir, but
    # keep the operator's existing `gh auth login` working: pulling the token
    # from the REAL environment first and passing it as GH_TOKEN means the
    # isolated GH_CONFIG_DIR below no longer hides a saved login that carries
    # no GH_TOKEN/GITHUB_TOKEN env var.
    token, _ = run_tool("gh", ["auth", "token"])
    env = dict(os.environ, GH_CONFIG_DIR=str(temporary), XDG_CACHE_HOME=str(temporary))
    if token:
        env["GH_TOKEN"] = token.strip()
    output, error = run_tool("gh", ["attestation", "verify", bottle, "--repo", "Homebrew/homebrew-core", "--format", "json"], timeout=90, env=env)
    if error:
        return finding("unconfirmed", None, error)
    try:
        records = json.loads(output)
        digest = hashlib.sha256(bottle.read_bytes()).hexdigest()
        matched = [(item, subject) for item in records for subject in item.get("verificationResult", {}).get("statement", {}).get("subject", []) if subject.get("digest", {}).get("sha256") == digest]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return finding("unconfirmed", None, f"invalid attestation response: {exc}")
    certificate = matched[0][0].get("verificationResult", {}).get("signature", {}).get("certificate", {}) if matched else {}
    value = {"subject_matches_bottle": bool(matched), "subject_names": [s.get("name") for _, s in matched],
             "publisher_workflow": certificate.get("buildSignerURI"), "issuer": certificate.get("issuer"),
             "run": certificate.get("runInvocationURI")}
    label = "confirmed" if matched else "unconfirmed"
    return finding(label, value, "gh verified publication provenance; this does not identify the builder or prove source equivalence")


def inspect(path, online=False):
    target = Path(path).expanduser().resolve(strict=True)
    data = target.read_bytes()
    result = {"identity": finding("confirmed", {"path": str(target), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}, "resolved path and direct file bytes")}
    try:
        layout = parse_macho(data)
        if any(key not in layout for key in ("nsyms", "nlocalsym", "nextdefsym", "nundefsym")):
            raise ValueError("symbol count load commands are missing")
        stabs, names = symbol_names(data, layout)
        result["identity"]["value"].update({key: layout.get(key) for key in ("architecture", "uuid", "sdk", "minimum_os")})
        result["names"] = finding("confirmed", {key: layout.get(key) for key in ("nsyms", "nlocalsym", "nextdefsym", "nundefsym")}, "LC_SYMTAB and LC_DYSYMTAB")
        result["names"]["value"].update(stabs=stabs, dwarf_sections=layout.get("dwarf", False), local_symbols_stripped=layout.get("nlocalsym") == 0)
    except ValueError as exc:
        result["names"] = finding("unconfirmed", None, str(exc))
        result["identity"]["label"] = "unconfirmed"
        result["identity"]["evidence"] += f"; Mach-O layout: {exc}"
        names = []
    strings, error = readable_strings(target)
    roots, accounts, commits, crates = name_clues(strings + "\n" + "\n".join(names))
    clues = {"build_roots": roots, "account_names_in_paths": accounts,
             "compiler_commits": commits, "registry_dependencies": crates}
    result["reveals"] = finding("likely" if not error else "unconfirmed", clues,
                                "paths and versions embedded in strings and symbol names; account paths do not prove who built the file" if not error else error)
    result["signature"] = signature(target)
    with tempfile.TemporaryDirectory(prefix="grip-binary-origin-") as workspace:
        result["homebrew"], bottle = homebrew_findings(target, data)
        result["online"] = online_finding(bottle, online, Path(workspace))
    result["origin"] = origin_finding(result["homebrew"])
    result["source_match"] = finding("unconfirmed", None, "machine code matching public source needs a reproducible rebuild")
    return result


def report(result):
    identity = result["identity"]["value"]
    names = result["names"]
    lines = [f"Identity [{result['identity']['label']}]: {identity['path']} · {identity['size']} bytes · sha256 {identity['sha256']}"]
    lines.append(f"Architecture {identity.get('architecture')} · UUID {identity.get('uuid')} · SDK {identity.get('sdk')} · minimum OS {identity.get('minimum_os')}; evidence: {result['identity']['evidence']}")
    if names["label"] == "confirmed":
        value = names["value"]
        lines.append(f"Names [confirmed]: nsyms {value['nsyms']}; nlocalsym {value['nlocalsym']}; nextdefsym {value['nextdefsym']}; nundefsym {value['nundefsym']}; stabs {sum(value['stabs'].values())} {value['stabs']}; DWARF sections {value['dwarf_sections']}; evidence: {names['evidence']}")
        lines.append("Local symbols stripped: " + ("yes" if value["local_symbols_stripped"] else "no"))
    else:
        lines.append(f"Names [unconfirmed]: {names['evidence']}")
    clues = result["reveals"]
    lines.append(f"Build clues [{clues['label']}]: {len(clues['value']['build_roots'])} roots; {len(clues['value']['account_names_in_paths'])} account names in paths; {len(clues['value']['compiler_commits'])} compiler commits; {len(clues['value']['registry_dependencies'])} registry dependencies; evidence: {clues['evidence']}")
    sig = result["signature"]
    lines.append(f"Signature [{sig['label']}]: {sig['value'] if sig['value'] is not None else sig['evidence']}; evidence: {sig['evidence']}")
    for key, item in result["homebrew"].items():
        value = item["value"]
        if key == "receipt" and value:
            value = {k: value.get(k) for k in ("poured_from_bottle", "built_as_bottle", "arch", "compiler")}
        if key == "sbom" and value:
            value = {"bottle_sha256": next((c.get("checksumValue") for p in value.get("packages", []) if str(p.get("SPDXID", "")).startswith("SPDXRef-Bottle-") for c in p.get("checksums", []) if c.get("algorithm") == "SHA256"), None), "created": value.get("creationInfo", {}).get("created")}
        lines.append(f"Homebrew {key} [{item['label']}]: {value if value is not None else item['evidence']}; evidence: {item['evidence']}")
        if key == "byte_comparison" and value and value["everything_else"]:
            lines.append(f"ALERT: {value['everything_else']} differing bytes in everything else")
        if key == "bottle" and value and value["matches_sbom"] is False:
            lines.append("ALERT: cached bottle checksum differs from SBOM")
    lines.append(f"Online [{result['online']['label']}]: {result['online']['value'] or result['online']['evidence']}; evidence: {result['online']['evidence']}")
    lines.append(f"Origin [{result['origin']['label']}]: {result['origin']['value'] or result['origin']['evidence']}; evidence: {result['origin']['evidence']}")
    lines.append(f"Source match [unconfirmed]: {result['source_match']['evidence']}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--online", action="store_true")
    args = parser.parse_args()
    try:
        result = inspect(args.path, online=args.online)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"grip-binary-origin: {exc}\n")
    print(json.dumps(result, indent=2) if args.json else report(result))


if __name__ == "__main__":
    main()
