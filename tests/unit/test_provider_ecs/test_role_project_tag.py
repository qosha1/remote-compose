"""Every IAM role a stack creates is tagged ``Project=<project>``.

The tag comes from the provider's ``default_tags``, not from each role. Deployers
rely on it: a permissions boundary can scope secrets and buckets with
``${aws:PrincipalTag/Project}``, and a role without the tag then reads nothing.
"""

from __future__ import annotations

import re

import pytest

from remote_compose.provider import ServiceSpec
from remote_compose.provider.ecs import ECSProvider

from .test_declared_iam_roles import IAM_ROLES, _ctx

pytestmark = pytest.mark.unit


def _emit(tmp_path) -> dict[str, str]:
    """A stack with every kind of role: shared, exec, declared and EC2 host."""
    services = {
        "web": ServiceSpec(
            name="web", cpu=256, memory=512, image="x", iam_role="media-writer"
        ),
        "worker": ServiceSpec(
            name="worker", cpu=512, memory=1024, image="x", launch_type="EC2"
        ),
    }
    out = tmp_path / "tf"
    ECSProvider().emit_terraform(
        _ctx(tmp_path, iam_roles=IAM_ROLES, services=services), out
    )
    return {p.name: p.read_text() for p in out.iterdir() if p.is_file()}


def _role_blocks(files: dict[str, str]) -> dict[str, str]:
    blocks = {}
    for text in files.values():
        for match in re.finditer(
            r'^resource "aws_iam_role" "(\w+)" \{\n(.*?)^\}', text, re.M | re.S
        ):
            blocks[match.group(1)] = match.group(2)
    return blocks


def test_default_tags_carry_the_project(tmp_path):
    providers = _emit(tmp_path)["providers.tf"]
    default_tags = providers[providers.index("default_tags {") :]
    assert re.search(r"Project\s+= var\.project\n", default_tags)


def test_no_role_overrides_the_project_tag(tmp_path):
    blocks = _role_blocks(_emit(tmp_path))
    assert {"task", "task_execution", "ec2_instance"} <= set(blocks)
    assert len(blocks) == 3 + len(IAM_ROLES)
    for name, body in blocks.items():
        assert not re.search(r'^\s*"?Project"?\s*=', body, re.M), name
        assert 'name = "${var.project}-' in re.sub(r"name +=", "name =", body), name
