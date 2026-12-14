"""The Microsoft 365 Copilot app package (#3167).

``integrations/microsoft-365/`` holds the app manifest templates, the icons,
the listing drafts and the build script. These tests pin, without the network:

- the LISTING.md tool table equals what ``tools/list`` serves on
  ``?profile=microsoft`` (identifier, ``title``, ``readOnlyHint``);
- the listing's name and descriptions equal the manifest's, within the limits;
- the build substitutes every input, refuses a missing or wrong one, and
  writes a zip with the manifest, the icons (and the agent files) at its root;
- the icons have the sizes and colours Microsoft asks for;
- the templates name no server host: the MCP URL is a build input.

Schema validation needs the network and is run by the build itself (see the
package README); ``--offline`` skips only that step.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from mcp_server.tools._profiles import select_tool_definitions

# backend/tests/test_m365_package.py -> tests -> backend -> repo root
PACKAGE = Path(__file__).resolve().parents[2] / "integrations" / "microsoft-365"

# The package lives outside backend/ and is not copied into the api image:
# inside the container the tests sit at /app/tests and integrations/ does not
# exist, so these checks run from a repository checkout only.
pytestmark = pytest.mark.skipif(
    not (PACKAGE / "build.py").is_file(),
    reason="not a repository checkout (e.g. tests mounted into the api container)",
)

INPUTS = {
    "MCP_SERVER_URL": "https://memory.example.test/mcp?profile=microsoft",
    "OAUTH_REGISTRATION_ID": "registration-id-for-tests",
    "APP_ID": "6f1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
    "APP_VERSION": "1.2.3",
}


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"m365_{name}", PACKAGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build():
    return _load("build")


@pytest.fixture(scope="module")
def listing_tools():
    return _load("listing_tools")


def _manifest(variant: str = "connector") -> dict:
    return json.loads((PACKAGE / variant / "manifest.json").read_text(encoding="utf-8"))


def _listing() -> str:
    return (PACKAGE / "LISTING.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------ listing


def test_the_listing_tool_table_matches_the_microsoft_profile(listing_tools):
    expected = listing_tools.render_table(select_tool_definitions(b"profile=microsoft"))
    assert listing_tools.listed_table() == expected, (
        "LISTING.md is out of date: run integrations/microsoft-365/listing_tools.py --write"
    )


def test_the_table_has_every_tool_with_its_title_and_read_only_hint(listing_tools):
    table = listing_tools.listed_table()
    for tool in select_tool_definitions(b"profile=microsoft"):
        read_only = str(tool["annotations"]["readOnlyHint"]).lower()
        assert f"| `{tool['name']}` | {tool['title']} | `{read_only}` |" in table


def test_the_listing_names_and_descriptions_are_the_manifests():
    listing = _listing()
    for variant in ("connector", "agent"):
        manifest = _manifest(variant)
        short = manifest["description"]["short"]
        assert len(short) <= 80
        assert f"| Short description | {short} | {len(short)} (80) |" in listing
        assert f"| Full app name | {manifest['name']['full']} |" in listing
        assert manifest["name"]["short"] == "Kagura Memory"
    connector = _manifest()
    assert connector["agentConnectors"][0]["displayName"] == "Kagura Memory"
    quoted = "\n".join(
        line[2:] if line.startswith("> ") else ""
        for line in listing.splitlines()
        if line.startswith(">")
    )
    assert connector["description"]["full"] in quoted
    for feature in connector["description"]["features"]:
        assert f"| {feature['title']} | {feature['description']} |" in listing


def test_the_listing_has_up_to_ten_synonyms_and_three_sample_prompts():
    listing = _listing()
    synonyms = listing.split("## Synonyms (up to 10)\n\n", 1)[1].split("\n", 1)[0]
    assert 1 <= len(synonyms.split(", ")) <= 10
    prompts = listing.split("## Sample prompts and expected responses", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in prompts.splitlines() if re.match(r"^\| \d+ \|", line)]
    assert len(rows) >= 3
    for row in rows:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        assert len(cells) == 3 and all(cells)


def test_the_listing_prose_names_no_tool_identifier():
    """Identifiers belong in the tool table only, as in the Google listing."""
    listing = _listing()
    before, _, after = listing.partition("<!-- tools:begin")
    prose = before + after.split("<!-- tools:end -->", 1)[1]
    names = {tool["name"] for tool in select_tool_definitions(b"profile=microsoft")}
    for name in names:
        # Several names are also English words ("reference", "list", "forget"):
        # those count only in code formatting; the snake_case ones count anywhere.
        assert f"`{name}`" not in prose, name
        if "_" in name:
            assert not re.search(rf"\b{re.escape(name)}\b", prose), name


# ------------------------------------------------------------------ build


def _zip_documents(path: Path) -> tuple[list[str], dict[str, dict]]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        documents = {
            name: json.loads(archive.read(name)) for name in names if name.endswith(".json")
        }
    return names, documents


def test_the_connector_package_builds_with_every_input_substituted(build, tmp_path, capsys):
    target = build.build("connector", dict(INPUTS), tmp_path, offline=True)

    assert target == tmp_path / "kagura-memory-m365-connector-1.2.3.zip"
    names, documents = _zip_documents(target)
    assert sorted(names) == ["color.png", "manifest.json", "outline.png"]
    manifest = documents["manifest.json"]
    assert manifest["id"] == INPUTS["APP_ID"]
    assert manifest["version"] == INPUTS["APP_VERSION"]
    assert manifest["manifestVersion"] == "1.30"
    server = manifest["agentConnectors"][0]["toolSource"]["remoteMcpServer"]
    assert server["mcpServerUrl"] == INPUTS["MCP_SERVER_URL"]
    assert server["authorization"] == {
        "type": "OAuthPluginVault",
        "referenceId": INPUTS["OAUTH_REGISTRATION_ID"],
    }
    # Dynamic discovery: no static tool file to drift from tools/list.
    assert "mcpToolDescription" not in server
    assert "${" not in json.dumps(documents)
    assert "SKIPPED (--offline)" in capsys.readouterr().out


def test_the_agent_package_builds_with_the_plugin_files(build, tmp_path):
    target = build.build("agent", dict(INPUTS), tmp_path, offline=True)

    names, documents = _zip_documents(target)
    assert sorted(names) == [
        "ai-plugin.json",
        "color.png",
        "declarativeAgent.json",
        "manifest.json",
        "outline.png",
    ]
    assert documents["manifest.json"]["copilotAgents"]["declarativeAgents"] == [
        {"id": "declarativeAgent", "file": "declarativeAgent.json"}
    ]
    assert documents["declarativeAgent.json"]["actions"][0]["file"] == "ai-plugin.json"
    runtime = documents["ai-plugin.json"]["runtimes"][0]
    assert runtime["type"] == "RemoteMCPServer"
    assert runtime["spec"] == {"url": INPUTS["MCP_SERVER_URL"]}
    assert runtime["run_for_functions"] == ["*"]
    assert runtime["auth"] == {
        "type": "OAuthPluginVault",
        "reference_id": INPUTS["OAUTH_REGISTRATION_ID"],
    }
    assert "${" not in json.dumps(documents)


def test_the_zip_is_the_same_for_the_same_inputs(build, tmp_path):
    first = build.build("connector", dict(INPUTS), tmp_path / "a", offline=True).read_bytes()
    second = build.build("connector", dict(INPUTS), tmp_path / "b", offline=True).read_bytes()
    assert first == second


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"MCP_SERVER_URL": None}, "MCP_SERVER_URL is not set"),
        ({"OAUTH_REGISTRATION_ID": ""}, "OAUTH_REGISTRATION_ID is not set"),
        ({"APP_ID": "${APP_ID}"}, "APP_ID is still a placeholder"),
        ({"OAUTH_REGISTRATION_ID": "<registration id>"}, "still a placeholder"),
        ({"MCP_SERVER_URL": "https://memory.example.test/mcp"}, "?profile=microsoft"),
        ({"MCP_SERVER_URL": "http://memory.example.test/mcp?profile=microsoft"}, "https URL"),
        (
            {"MCP_SERVER_URL": "https://memory.example.test/mcp?profile=microsoft&tools=recall"},
            "must not carry tools=",
        ),
        (
            {"MCP_SERVER_URL": "https://memory.example.test/mcp?profile=microsoft&tools="},
            "must not carry tools=",
        ),
        (
            {"MCP_SERVER_URL": "https://memory.example.test/mcp?profile=&profile=microsoft"},
            "exactly one profile=",
        ),
        (
            {
                "MCP_SERVER_URL": "https://memory.example.test/mcp?profile=microsoft&profile=microsoft"
            },
            "exactly one profile=",
        ),
        ({"MCP_SERVER_URL": "https://memory.example.test/mcp?profile="}, "?profile=microsoft"),
        ({"APP_ID": "not-a-guid"}, "APP_ID must be a GUID"),
        ({"APP_VERSION": "1.2"}, "APP_VERSION must be MAJOR.MINOR.PATCH"),
        ({"OAUTH_REGISTRATION_ID": "a b"}, "without spaces"),
    ],
)
def test_a_missing_or_wrong_input_fails_the_build(
    build, tmp_path, monkeypatch, capsys, changes, message
):
    for name in build.VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in {**INPUTS, **changes}.items():
        if value is not None:
            monkeypatch.setenv(name, value)

    assert build.main(["--offline", "--out", str(tmp_path)]) == 1

    assert message in capsys.readouterr().err
    assert not list(tmp_path.glob("*.zip"))


def test_every_missing_input_is_reported_at_once(build, tmp_path, monkeypatch, capsys):
    for name in build.VARIABLES:
        monkeypatch.delenv(name, raising=False)

    assert build.main(["--offline", "--out", str(tmp_path)]) == 1

    err = capsys.readouterr().err
    for name in build.VARIABLES:
        assert f"{name} is not set" in err


def test_an_unknown_placeholder_in_a_template_fails_the_build(build, tmp_path, monkeypatch):
    errors: list[str] = []
    result = build._substitute({"a": "${NOT_AN_INPUT}"}, INPUTS, "manifest.json", errors)
    assert errors == ["manifest.json.a: unknown placeholder ${NOT_AN_INPUT}"]
    assert build._leftovers(result, "manifest.json") == [
        "manifest.json.a: placeholder left: '${NOT_AN_INPUT}'"
    ]


def test_a_reference_to_a_file_outside_the_package_fails(build):
    files = build.render("agent", dict(INPUTS))
    files["declarativeAgent.json"]["actions"][0]["file"] = "missing-plugin.json"
    assert "manifest references 'missing-plugin.json', which is not in the package" in (
        build.check_package(files)
    )


# ------------------------------------------------------------------ icons and hosts


def test_the_icons_have_the_sizes_and_colours_microsoft_asks_for(build):
    pytest.importorskip("PIL")
    assert build.check_icons() == []


def test_the_templates_name_no_server_host():
    """The MCP URL is a build input; the templates carry only the public site's
    pages and Microsoft's schema URLs."""
    allowed = {"www.kagura-ai.com", "developer.microsoft.com"}
    for path in sorted(PACKAGE.glob("*/*.json")):
        text = path.read_text(encoding="utf-8")
        hosts = {urlsplit(url).hostname for url in re.findall(r"https?://[^\s\"]+", text)}
        assert hosts <= allowed, (path.name, hosts - allowed)
