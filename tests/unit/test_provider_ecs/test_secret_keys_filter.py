"""Per-service ``secret_keys`` / ``secret_keys_except`` filter on the file bundle.

The bundle is one Secrets Manager secret wired key-by-key into task-def
``secrets[]``. Without a filter every container gets every key; with it a
container gets only what it names (fnmatch globs), and the values never move
into ``environment[]``.
"""

from __future__ import annotations

import re

import pytest

from remote_compose.config._errors import ConfigError
from remote_compose.provider import DeployContext, ServiceSpec
from remote_compose.provider.base import SecretRef
from remote_compose.provider.ecs import ECSProvider

BUNDLE = {
    "DJANGO_SECRET_KEY": "a",
    "POSTGRES_PASSWORD": "b",
    "POSTGRES_USER": "u",
    "OPENAI_API_KEY": "c",
    "TENANT_SERVICE_TOKEN": "d",
    "NGINX_UPSTREAM": "e",
}


def _emit(tmp_path, specs):
    (tmp_path / "b.env").write_text(
        "".join(f"{k}=value-{v}\n" for k, v in BUNDLE.items())
    )
    ctx = DeployContext(
        project="rc-test-keys",
        compose_path=tmp_path / "docker-compose.yml",
        rc_yml_v2={},
        provider_config={
            "ecs": {"region": "us-west-2", "cluster": "c", "vpc_cidr": "10.0.0.0/16"}
        },
        tf_backend_config={"type": "local"},
        working_dir=tmp_path,
        services={s.name: s for s in specs},
        secrets=[SecretRef(name="runtime", source="file", path=str(tmp_path / "b.env"))],
    )
    out = tmp_path / "tf"
    ECSProvider().emit_terraform(ctx, out)
    return (out / "services.tf").read_text()


def _task_def(tf, svc):
    i = tf.find(f'aws_ecs_task_definition" "{svc}"')
    assert i >= 0, svc
    j = tf.find("aws_ecs_task_definition", i + 50)
    return tf[i : j if j > 0 else None]


def _secret_names(tf, svc):
    block = _task_def(tf, svc)
    i = block.find("secrets = [")
    if i < 0:
        return set()
    return set(re.findall(r'name\s*=\s*"([A-Z_]+)"', block[i : block.find("]", i)]))


def _spec(name, **kw):
    return ServiceSpec(name=name, cpu=256, memory=512, type="application", **kw)


def test_default_is_every_key(tmp_path):
    tf = _emit(tmp_path, [_spec("a")])
    assert _secret_names(tf, "a") == set(BUNDLE)


def test_allowlist_globs_except_and_empty(tmp_path):
    tf = _emit(
        tmp_path,
        [
            _spec(
                "django",
                secret_keys=["DJANGO_*", "POSTGRES_*", "TENANT_*"],
                secret_keys_except=["TENANT_SERVICE_TOKEN"],
            ),
            _spec("nginx", secret_keys=["NGINX_*"]),
            _spec("redis", secret_keys=[]),
            _spec("open"),
        ],
    )
    assert _secret_names(tf, "django") == {
        "DJANGO_SECRET_KEY", "POSTGRES_PASSWORD", "POSTGRES_USER",
    }
    assert _secret_names(tf, "nginx") == {"NGINX_UPSTREAM"}
    assert _secret_names(tf, "redis") == set()
    assert _secret_names(tf, "open") == set(BUNDLE)


def test_values_never_land_in_plaintext(tmp_path):
    tf = _emit(tmp_path, [_spec("a", secret_keys=["NGINX_*"])])
    assert "value-" not in tf


def test_bad_secret_keys_rejected():
    from remote_compose.config.v2_schema import ServiceV2

    with pytest.raises(ConfigError):
        ServiceV2(
            name="x", cpu=256, memory=512, type="application", secret_keys="DJANGO_*"
        ).validate()
