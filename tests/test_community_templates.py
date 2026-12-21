"""Independent verification of GitHub community issue templates and doc hygiene."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ISSUE_TEMPLATE_DIR = REPO_ROOT / ".github" / "ISSUE_TEMPLATE"
VALID_FORM_TYPES = {"markdown", "textarea", "input", "dropdown", "checkboxes"}
EXPECTED_DISCUSSIONS_URL = "https://github.com/RaveAgainstTheMachine/splitch/discussions"


def _load_template(filename: str) -> dict:
    path = ISSUE_TEMPLATE_DIR / filename
    assert path.is_file(), f"Missing issue template file: {path}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{filename} must parse to a YAML mapping"
    return data


def _assert_issue_form_schema(data: dict, filename: str) -> dict[str, dict]:
    for key in ("name", "description", "title"):
        val = data.get(key)
        assert isinstance(val, str) and val.strip(), f"{filename} missing non-empty '{key}'"
    labels = data.get("labels")
    assert isinstance(labels, list) and labels and all(isinstance(x, str) and x for x in labels), (
        f"{filename} must define non-empty string 'labels'"
    )
    body = data.get("body")
    assert isinstance(body, list) and len(body) > 0, f"{filename} must define non-empty 'body'"

    by_id: dict[str, dict] = {}
    for idx, item in enumerate(body):
        assert isinstance(item, dict), f"{filename} body[{idx}] must be a mapping"
        ftype = item.get("type")
        assert ftype in VALID_FORM_TYPES, f"{filename} body[{idx}] invalid type: {ftype!r}"
        attrs = item.get("attributes")
        assert isinstance(attrs, dict), f"{filename} body[{idx}] missing 'attributes' mapping"
        if ftype != "markdown":
            fid = item.get("id")
            assert isinstance(fid, str) and fid.strip(), f"{filename} body[{idx}] missing 'id'"
            assert fid not in by_id, f"{filename} duplicate field id: {fid}"
            assert isinstance(attrs.get("label"), str) and attrs["label"].strip(), (
                f"{filename} field '{fid}' missing non-empty label"
            )
            by_id[fid] = item
    return by_id


def test_bug_report_issue_form_schema_and_dropdowns():
    data = _load_template("bug_report.yml")
    fields = _assert_issue_form_schema(data, "bug_report.yml")

    for req_id in ("version", "os", "engine", "summary"):
        assert req_id in fields, f"bug_report.yml missing '{req_id}' field"
        assert fields[req_id].get("validations", {}).get("required") is True, (
            f"bug_report.yml field '{req_id}' must be required"
        )

    assert fields["version"]["type"] == "input"
    assert fields["summary"]["type"] == "textarea"

    os_field = fields["os"]
    assert os_field["type"] == "dropdown"
    os_options = os_field["attributes"].get("options")
    assert isinstance(os_options, list)
    for expected_os in ("Linux", "macOS (Apple Silicon)", "Windows 11", "Other"):
        assert expected_os in os_options, f"OS dropdown missing {expected_os!r}"

    engine_field = fields["engine"]
    assert engine_field["type"] == "dropdown"
    engine_options = engine_field["attributes"].get("options")
    assert isinstance(engine_options, list)
    for expected_engine in ("llama.cpp", "mlx-lm", "Strata", "Ollama", "sd.cpp", "ComfyUI", "Other"):
        assert expected_engine in engine_options, f"Engine dropdown missing {expected_engine!r}"


def test_feature_request_issue_form_schema():
    data = _load_template("feature_request.yml")
    fields = _assert_issue_form_schema(data, "feature_request.yml")

    assert "area" in fields
    assert fields["area"]["type"] == "dropdown"
    assert fields["area"].get("validations", {}).get("required") is True
    area_options = fields["area"]["attributes"].get("options")
    assert isinstance(area_options, list) and "Other" in area_options

    assert "problem" in fields
    assert fields["problem"]["type"] == "textarea"
    assert fields["problem"].get("validations", {}).get("required") is True


def test_issue_template_config_disables_blank_and_links_discussions():
    cfg = _load_template("config.yml")
    assert cfg.get("blank_issues_enabled") is False

    links = cfg.get("contact_links")
    assert isinstance(links, list) and len(links) >= 1
    for link in links:
        assert isinstance(link, dict)
        assert isinstance(link.get("name"), str) and link["name"].strip()
        assert isinstance(link.get("url"), str) and link["url"].startswith("https://")
        assert isinstance(link.get("about"), str) and link["about"].strip()

    urls = {link["url"] for link in links}
    assert EXPECTED_DISCUSSIONS_URL in urls


def test_readme_and_benchmarks_have_no_private_data_or_broken_links():
    ip_re = re.compile(
        r"\b(?:10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b"
    )
    home_path_re = re.compile(
        r"(?:/home/[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|C:\\Users\\[A-Za-z0-9_.-]+)"
    )
    md_link_re = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")
    html_attr_re = re.compile(r'(?:href|src)="([^"#]+)(?:#[^"]*)?"')

    for doc in (REPO_ROOT / "README.md", REPO_ROOT / "docs" / "wiki" / "Benchmarks.md"):
        assert doc.is_file(), f"Missing doc file: {doc}"
        text = doc.read_text(encoding="utf-8")
        assert not ip_re.search(text), f"Private LAN IP found in {doc}"
        assert not home_path_re.search(text), f"Private user path found in {doc}"

        for target in (*md_link_re.findall(text), *html_attr_re.findall(text)):
            t = target.strip()
            if not t or "://" in t or t.startswith("mailto:"):
                continue
            resolved = (doc.parent / t).resolve()
            assert resolved.exists(), f"Broken relative link in {doc.name}: {t}"
