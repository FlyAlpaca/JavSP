"""版本来源和三段/四段稳定镜像标签契约。"""

import importlib
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

version = importlib.import_module("javsp.__version__")


def test_installed_metadata_is_authoritative(monkeypatch):
    monkeypatch.setattr(version.meta, "version", lambda name: "2.0.0")
    assert version.get_version() == "2.0.0"


@pytest.mark.parametrize("tag", ["v2.0.0", "2.0.0"])
def test_git_tag_fallback(monkeypatch, tag):
    monkeypatch.setattr(version.meta, "version", lambda name: "0.0.0")
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=tag + "\n"))
    assert version.get_version() == "2.0.0"


def test_release_workflow_matches_both_version_formats():
    root = Path(__file__).resolve().parents[2]
    workflow = yaml.load((root / ".github/workflows/docker-build.yml").read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"]["push"]["tags"] == ["v*"]
    steps = workflow["jobs"]["build-and-push"]["steps"]
    metadata_steps = [step for step in steps if step.get("uses", "").startswith("docker/metadata-action@")]
    assert len(metadata_steps) == 1
    metadata = metadata_steps[0]
    assert metadata["with"]["images"].splitlines() == [
        "${{ env.GHCR_REGISTRY }}/${{ env.GHCR_IMAGE }}",
        "${{ env.DH_REGISTRY }}/${{ env.DH_IMAGE }}",
    ]
    tags = metadata["with"]["tags"]
    match = next(line for line in tags.splitlines() if line.startswith("type=match,"))
    pattern = match.split("pattern=", 1)[1].split(",group=", 1)[0]
    for tag, expected in (("v2.0.0", "2.0.0"), ("v3.4.5", "3.4.5"), ("v1.10.2.1", "1.10.2.1")):
        assert re.fullmatch(pattern, tag).group(1) == expected
    assert not re.fullmatch(pattern, "v2.0.0-beta")
    assert "workflow_dispatch" in workflow["on"]
    assert match.endswith("enable=${{ github.ref_type == 'tag' }}")
    assert workflow["jobs"]["release"]["if"] == "github.ref_type == 'tag'"
    assert "type=raw,value=latest,enable=${{ github.ref_type == 'tag' }}" in tags
    assert "type=raw,value=dev,enable=${{ github.ref_type == 'branch' }}" in tags
    assert metadata["with"]["flavor"] == "latest=false"

    build_steps = [step for step in steps if step.get("uses", "").startswith("docker/build-push-action@")]
    assert len(build_steps) == 1
    assert build_steps[0]["with"]["tags"] == "${{ steps.meta.outputs.tags }}"


@pytest.mark.parametrize(
    "tag, accepted",
    [("v2.0.0", True), ("v3.4.5", True), ("v1.10.2.1", True), ("v2.0.0-beta", False), ("v2.0", False), ("2.0.0", False)],
)
def test_release_shell_validates_stable_tag(tmp_path, tag, accepted):
    import os
    import subprocess

    root = Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load((root / ".github/workflows/docker-build.yml").read_text())
    step = next(step for step in workflow["jobs"]["build-and-push"]["steps"] if step.get("id") == "version")
    script = step["run"]
    result = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True,
                            env={**os.environ, "GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": tag,
                                 "GITHUB_OUTPUT": str(tmp_path / "output")})
    assert (result.returncode == 0) == accepted
    if accepted:
        assert (tmp_path / "output").read_text().strip() == f"version={tag[1:]}"


@pytest.mark.parametrize("existing, status, create", [("v2.0.0", 0, False), ("v2.0.01", 0, True), ("", 1, False)])
def test_release_skips_existing_tag_and_stops_on_lookup_failure(existing, status, create):
    import os
    import subprocess

    root = Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load((root / ".github/workflows/docker-build.yml").read_text())
    script = workflow["jobs"]["release"]["steps"][0]["run"]
    fake_gh = """
    gh() {
        if [[ $1 == api ]]; then
            echo "$EXISTING"
            return "$STATUS"
        fi
        echo "$*"
    }
    """
    result = subprocess.run(
        ["bash", "-e", "-c", fake_gh + script],
        env={
            **os.environ,
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_REF_NAME": "v2.0.0",
            "EXISTING": existing,
            "STATUS": str(status),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == status
    assert ("release create v2.0.0 --repo owner/repo --verify-tag --generate-notes" in result.stdout) == create
