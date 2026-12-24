"""Chapter 4: the lab's cluster manifests follow the blueprint and the restricted pod standard."""

from pathlib import Path

import yaml

from harrowquay_tools.blueprint import DEFAULT_BLUEPRINT, load
from harrowquay_tools.lab import namespaces

ROOT = Path(__file__).resolve().parents[1]


def test_namespaces_file_is_generated_from_the_blueprint():
    committed = [d for d in yaml.safe_load_all((ROOT / "platform/namespaces.yaml").read_text()) if d]
    assert committed == namespaces(load(DEFAULT_BLUEPRINT))


def test_every_plane_and_the_estate_get_a_namespace():
    names = {d["metadata"]["name"] for d in namespaces(load(DEFAULT_BLUEPRINT))}
    assert names == {"hq-foundation", "hq-enterprise", "hq-capability", "hq-execution",
                     "hq-intelligence", "hq-trust", "hq-estate"}


def test_namespaces_enforce_the_restricted_pod_standard():
    for ns in namespaces(load(DEFAULT_BLUEPRINT)):
        assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"


def test_estate_deployment_meets_the_restricted_standard():
    deployment = yaml.safe_load((ROOT / "estate/deploy/deployment.yaml").read_text())
    assert deployment["metadata"]["namespace"] == "hq-estate"
    pod = deployment["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert pod["automountServiceAccountToken"] is False
    for c in pod["initContainers"] + pod["containers"]:
        sc = c["securityContext"]
        assert sc["allowPrivilegeEscalation"] is False
        assert sc["capabilities"]["drop"] == ["ALL"]
        assert sc["readOnlyRootFilesystem"] is True


def test_image_tag_matches_the_estate_version():
    from harrowquay_estate import __version__
    deployment = (ROOT / "estate/deploy/deployment.yaml").read_text()
    assert deployment.count(f"harrowquay/retail-estate:{__version__}") == 2
    assert f"retail-estate:{__version__}" in (ROOT / "estate/Dockerfile").read_text()
