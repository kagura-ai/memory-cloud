"""Build the Microsoft 365 Copilot app package (#3167).

Reads the templates of one variant (``connector/`` by default, ``agent/`` for
the declarative-agent alternative), substitutes the build inputs, checks the
result, validates every JSON file against the official schema its ``$schema``
names, and writes a zip with the files at its root.

Build inputs (environment variables, all required):

- ``MCP_SERVER_URL``: the full MCP URL, ``https://<host>/mcp?profile=microsoft``.
- ``OAUTH_REGISTRATION_ID``: the Teams Developer Portal OAuth client
  registration ID.
- ``APP_ID``: the app's GUID (keep it across versions of the same app).
- ``APP_VERSION``: the package version, ``MAJOR.MINOR.PATCH``.

Usage (see README.md):

    integrations/microsoft-365/build.sh [--variant connector|agent] [--offline] [--out DIR]

``--offline`` skips the schema download and validation (every other check
still runs) and says so in the output; a package built that way has not been
schema-checked.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
VARIANTS = ("connector", "agent")
VARIABLES = ("MCP_SERVER_URL", "OAUTH_REGISTRATION_ID", "APP_ID", "APP_VERSION")
ICONS = ("color.png", "outline.png")
PLACEHOLDER = re.compile(r"\$\{([A-Za-z0-9_]+)\}")
GUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SCHEMA_HOST = "https://developer.microsoft.com/json-schemas/"
# Plugin manifest v2.4: characters beyond these may be ignored by Copilot.
PLUGIN_SOFT_LIMITS = {"name_for_human": 20, "description_for_human": 100}
# A fixed timestamp keeps the zip byte-identical for identical inputs.
ZIP_DATE = (1980, 1, 1, 0, 0, 0)


class BuildError(Exception):
    """One or more checks failed; ``args[0]`` is the list of messages."""


# ------------------------------------------------------------------ inputs


def read_inputs(environ: dict[str, str]) -> dict[str, str]:
    """The four build inputs, each checked; every problem is reported at once."""
    errors: list[str] = []
    values: dict[str, str] = {}
    for name in VARIABLES:
        value = environ.get(name, "").strip()
        if not value:
            errors.append(f"{name} is not set")
            continue
        if "${" in value or (value.startswith("<") and value.endswith(">")):
            errors.append(f"{name} is still a placeholder: {value!r}")
            continue
        values[name] = value

    url = values.get("MCP_SERVER_URL")
    if url is not None:
        parts = urlsplit(url)
        # Blank values kept: the server reads them too (first value wins), so
        # ``tools=`` or ``profile=&profile=microsoft`` would break discovery.
        query = parse_qs(parts.query, keep_blank_values=True)
        profiles = query.get("profile", [])
        if parts.scheme != "https" or not parts.netloc:
            errors.append(f"MCP_SERVER_URL must be an https URL: {url!r}")
        elif len(profiles) > 1:
            errors.append(
                f"MCP_SERVER_URL must carry exactly one profile= parameter: {url!r}"
            )
        elif profiles != ["microsoft"]:
            errors.append(
                f"MCP_SERVER_URL must select the view with ?profile=microsoft: {url!r}"
            )
        elif "tools" in query:
            errors.append(
                "MCP_SERVER_URL must not carry tools= (an allowlist replaces the "
                f"microsoft view): {url!r}"
            )
        if len(url) > 2048:
            errors.append("MCP_SERVER_URL is longer than 2048 characters")

    registration = values.get("OAUTH_REGISTRATION_ID")
    if registration is not None and (
        len(registration) > 128 or re.search(r"\s", registration)
    ):
        errors.append(
            "OAUTH_REGISTRATION_ID must be at most 128 characters without spaces"
        )

    app_id = values.get("APP_ID")
    if app_id is not None and not GUID.match(app_id):
        errors.append(f"APP_ID must be a GUID: {app_id!r}")

    version = values.get("APP_VERSION")
    if version is not None and not SEMVER.match(version):
        errors.append(f"APP_VERSION must be MAJOR.MINOR.PATCH: {version!r}")

    if errors:
        raise BuildError(errors)
    return values


# ------------------------------------------------------------------ templates


def _substitute(node, values: dict[str, str], where: str, errors: list[str]):
    """``node`` with every ``${NAME}`` in its strings replaced; unknown names are errors."""
    if isinstance(node, dict):
        return {
            k: _substitute(v, values, f"{where}.{k}", errors) for k, v in node.items()
        }
    if isinstance(node, list):
        return [
            _substitute(v, values, f"{where}[{i}]", errors) for i, v in enumerate(node)
        ]
    if isinstance(node, str):

        def replace(match: re.Match) -> str:
            name = match.group(1)
            if name not in values:
                errors.append(f"{where}: unknown placeholder ${{{name}}}")
                return match.group(0)
            return values[name]

        return PLACEHOLDER.sub(replace, node)
    return node


def _leftovers(node, where: str) -> list[str]:
    """Paths of strings that still contain ``${``."""
    if isinstance(node, dict):
        return [p for k, v in node.items() for p in _leftovers(v, f"{where}.{k}")]
    if isinstance(node, list):
        return [p for i, v in enumerate(node) for p in _leftovers(v, f"{where}[{i}]")]
    if isinstance(node, str) and "${" in node:
        return [f"{where}: placeholder left: {node!r}"]
    return []


def render(variant: str, values: dict[str, str]) -> dict[str, dict]:
    """The variant's JSON files, substituted, keyed by file name."""
    directory = HERE / variant
    rendered: dict[str, dict] = {}
    errors: list[str] = []
    for path in sorted(directory.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        result = _substitute(document, values, path.name, errors)
        errors.extend(_leftovers(result, path.name))
        rendered[path.name] = result
    if "manifest.json" not in rendered:
        errors.append(f"{variant}/manifest.json is missing")
    if errors:
        raise BuildError(errors)
    return rendered


# ------------------------------------------------------------------ checks


def _referenced_files(files: dict[str, dict]) -> list[str]:
    """Package-relative files the manifests point at."""
    manifest = files["manifest.json"]
    refs = [
        manifest["icons"][key]
        for key in ("color", "outline")
        if key in manifest["icons"]
    ]
    for agent in manifest.get("copilotAgents", {}).get("declarativeAgents", []):
        refs.append(agent["file"])
    for connector in manifest.get("agentConnectors", []):
        tool_file = (
            connector.get("toolSource", {})
            .get("remoteMcpServer", {})
            .get("mcpToolDescription", {})
            .get("file")
        )
        if tool_file:
            refs.append(tool_file)
    for name, document in files.items():
        if name != "manifest.json":
            refs.extend(action["file"] for action in document.get("actions", []))
    return refs


def check_package(files: dict[str, dict]) -> list[str]:
    """Checks the schemas do not make: references, icons, soft limits, auth."""
    errors: list[str] = []
    available = set(files) | set(ICONS)
    for ref in _referenced_files(files):
        if ref not in available:
            errors.append(f"manifest references {ref!r}, which is not in the package")

    manifest = files["manifest.json"]
    if manifest.get("icons", {}).get("color") != "color.png":
        errors.append("icons.color must be color.png")
    if manifest.get("icons", {}).get("outline") != "outline.png":
        errors.append("icons.outline must be outline.png")
    short = manifest.get("description", {}).get("short", "")
    full = manifest.get("description", {}).get("full", "")
    if short and short in full:
        errors.append("description.full must not repeat description.short")

    for name, document in files.items():
        if "runtimes" not in document:
            continue
        for field, limit in PLUGIN_SOFT_LIMITS.items():
            if len(document.get(field, "")) > limit:
                errors.append(f"{name}: {field} is longer than {limit} characters")
        for runtime in document["runtimes"]:
            if runtime.get("auth", {}).get("type") != "OAuthPluginVault":
                errors.append(f"{name}: runtime auth must be OAuthPluginVault")
    for connector in manifest.get("agentConnectors", []):
        auth = connector["toolSource"]["remoteMcpServer"].get("authorization", {})
        if auth.get("type") != "OAuthPluginVault":
            errors.append("agentConnectors authorization must be OAuthPluginVault")

    errors.extend(check_icons())
    return errors


def check_icons() -> list[str]:
    try:
        from PIL import Image
    except ImportError:
        return ["Pillow is needed to check the icons (run with the backend venv)"]
    errors: list[str] = []
    with Image.open(HERE / "color.png") as color:
        if color.size != (192, 192):
            errors.append(f"color.png must be 192x192, is {color.size}")
        alpha = color.convert("RGBA").getchannel("A").getextrema()
        if alpha != (255, 255):
            errors.append("color.png must be full bleed (no transparent pixels)")
    with Image.open(HERE / "outline.png") as outline:
        if outline.size != (32, 32):
            errors.append(f"outline.png must be 32x32, is {outline.size}")
        rgba = outline.convert("RGBA")
        colours = {channel.getextrema() for channel in rgba.split()[:3]}
        if colours != {(255, 255)}:
            errors.append(
                "outline.png must be white only (colour in the alpha channel alone)"
            )
        low, high = rgba.getchannel("A").getextrema()
        if low != 0 or high == 0:
            errors.append("outline.png must be white on a transparent background")
    return errors


# ------------------------------------------------------------------ schemas


def _fetch_schema(url: str) -> dict:
    if not url.startswith(SCHEMA_HOST):
        raise BuildError([f"$schema {url!r} is not an official Microsoft schema URL"])
    # The prefix check above limits this to Microsoft's https schema host.
    request = urllib.request.Request(url, headers={"User-Agent": "m365-package-build"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8-sig"))


def validate_schemas(files: dict[str, dict]) -> list[str]:
    """Each file against its ``$schema``; returns one line per file for the log.

    The schemas declare draft-04 but use later keywords (``const``,
    ``if``/``then``, ``$defs``), which a draft-04 validator ignores, so they are
    checked with the draft-07 validator.
    """
    from jsonschema import Draft7Validator

    report: list[str] = []
    errors: list[str] = []
    for name, document in files.items():
        url = document.get("$schema")
        if not url:
            errors.append(f"{name}: no $schema")
            continue
        try:
            schema = _fetch_schema(url)
        except BuildError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported, the build fails
            errors.append(f"{name}: could not fetch {url}: {exc}")
            continue
        found = sorted(
            Draft7Validator(schema).iter_errors(document),
            key=lambda e: list(e.absolute_path),
        )
        for error in found:
            path = "/".join(str(p) for p in error.absolute_path) or "(root)"
            errors.append(f"{name}: {path}: {error.message}")
        report.append(f"{name}: {'valid' if not found else 'INVALID'} against {url}")
    if errors:
        raise BuildError(report + errors)
    return report


# ------------------------------------------------------------------ zip


def write_zip(files: dict[str, dict], out: Path, variant: str, version: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"kagura-memory-m365-{variant}-{version}.zip"
    entries = {
        name: (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        for name, doc in files.items()
    }
    for icon in ICONS:
        entries[icon] = (HERE / icon).read_bytes()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, entries[name])
    return target


# ------------------------------------------------------------------ main


def build(variant: str, environ: dict[str, str], out: Path, offline: bool) -> Path:
    values = read_inputs(environ)
    files = render(variant, values)
    errors = check_package(files)
    if errors:
        raise BuildError(errors)
    if offline:
        print(
            "schema validation: SKIPPED (--offline); this package is not schema-checked"
        )
    else:
        for line in validate_schemas(files):
            print(f"schema validation: {line}")
    target = write_zip(files, out, variant, values["APP_VERSION"])
    print(f"wrote {target}")
    with zipfile.ZipFile(target) as archive:
        for info in archive.infolist():
            print(f"  {info.file_size:>8}  {info.filename}")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--variant", choices=VARIANTS, default="connector")
    parser.add_argument("--offline", action="store_true", help="skip schema validation")
    parser.add_argument(
        "--out", type=Path, default=HERE / "build", help="output directory"
    )
    args = parser.parse_args(argv)
    try:
        build(args.variant, dict(os.environ), args.out, args.offline)
    except BuildError as exc:
        for message in exc.args[0]:
            print(f"error: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
