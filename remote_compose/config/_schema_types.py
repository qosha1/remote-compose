"""rc.yml v2 — dataclass types + per-instance validate() methods.

The dataclasses live here (not in v2_schema.py) so the cross-instance
parsing logic in _schema_parser.py can import them without pulling in
yaml/load. Keeps the type surface dependency-light.

Per-instance ``validate()`` lives on the dataclasses themselves; cross-
service uniqueness checks (e.g. duplicate hostname detection) live in
_schema_parser.parse since they need the full config in hand.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ._errors import ConfigError
from ._iam_types import IamRoleV2
from ._network_types import NetworkV2, RepositoryV2
from ._task_group_types import TaskGroupV2

VALID_SERVICE_TYPES = {"application", "worker", "infrastructure", "proxy"}
VALID_LAUNCH_TYPES = {"FARGATE", "EC2"}
# ECS container stopTimeout. AWS documents 2-120 s for Fargate and no upper
# bound for EC2 (agent-enforced); rc caps both at the Fargate limit.
STOP_TIMEOUT_MIN = 2
STOP_TIMEOUT_MAX = 120
# Per-service ECS placement strategy (EC2 launch type only). binpack = today's
# binpack by memory; spread = spread by instanceId.
VALID_PLACEMENTS = ("binpack", "spread")


def check_stop_timeout(name: str, value: Any) -> None:
    """Reject anything but an int in 2-120 (a bool is not an int here)."""
    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not STOP_TIMEOUT_MIN <= value <= STOP_TIMEOUT_MAX
    ):
        raise ConfigError(
            f"service {name!r}: stop_timeout must be an integer number of "
            f"seconds in {STOP_TIMEOUT_MIN}-{STOP_TIMEOUT_MAX}, got {value!r}. "
            f"{STOP_TIMEOUT_MAX} is Fargate's limit; EC2 documents no upper "
            f"bound, but rc caps both at {STOP_TIMEOUT_MAX}."
        )


def check_placement(name: str, value: Any) -> None:
    """Reject anything but the strings 'binpack' / 'spread'."""
    if value is None:
        return
    if not isinstance(value, str) or value not in VALID_PLACEMENTS:
        raise ConfigError(
            f"service {name!r}: placement must be one of "
            f"{', '.join(VALID_PLACEMENTS)}, got {value!r}"
        )


# Per-service capacity: ON_DEMAND is today's behaviour; SPOT runs the service
# on FARGATE_SPOT and is valid only with an effective FARGATE launch type.
# (Distinct from ec2_capacity.capacity_type, which shapes the EC2 ASG.)
VALID_SERVICE_CAPACITY_TYPES = {"ON_DEMAND", "SPOT"}
VALID_CAPACITY_TYPES = {"ON_DEMAND", "SPOT", "MIXED"}
VALID_SECRET_SOURCES = {"file", "env_file_auto", "aws_sm", "k8s_secret", "gcp_sm"}
VALID_TLS_MODES = {"acm", "cert-manager", "manual"}


_FQDN_LABEL_RE = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")


def _looks_like_fqdn(name: str) -> bool:
    """Crude FQDN check: at least one dot, RFC1123-ish labels, no
    trailing dot, no leading/trailing hyphen on any label.

    Accepts a leading ``*.`` wildcard — ACM, Route 53, and most ALB
    listener rule conditions support wildcard hostnames at the leftmost
    label only.
    """
    if not name or "." not in name or name.endswith("."):
        return False
    if " " in name:
        return False
    labels = name.split(".")
    if labels[0] == "*":
        labels = labels[1:]
        if not labels:
            return False
    return all(_FQDN_LABEL_RE.match(label) for label in labels)


@dataclass
class LifecycleHookV2:
    """A named one-shot command that runs inside a service container.

    Examples: 'migrate' (django manage.py migrate), 'createsuperuser',
    'seed' (rails db:seed), 'shell' (interactive REPL).
    """

    name: str
    command: list[str]
    auto_on_deploy: bool = False
    run_once: bool = False
    interactive: bool = False
    probe: Optional[list[str]] = None  # used by run_once: nonzero = "not yet run"
    # How the hook runs:
    #   'exec' (default) — execute-command into a running task. Fast, but the
    #     child process does NOT inherit Secrets-Manager secrets.
    #   'task' — a one-off task on the service's task def (gets the task role +
    #     SM secrets). Required for secret-dependent commands (migrate, sync).
    mode: str = "exec"

    def validate(self) -> None:
        if not isinstance(self.command, list) or not self.command:
            raise ConfigError(
                f"lifecycle hook {self.name!r}: command must be a non-empty list"
            )
        if not all(isinstance(c, str) for c in self.command):
            raise ConfigError(
                f"lifecycle hook {self.name!r}: command must be list[str]"
            )
        if self.run_once and not self.probe:
            raise ConfigError(
                f"lifecycle hook {self.name!r}: run_once requires a probe command "
                f"(returns nonzero = 'not yet run')"
            )
        if self.probe is not None and (
            not isinstance(self.probe, list)
            or not self.probe
            or not all(isinstance(c, str) for c in self.probe)
        ):
            raise ConfigError(
                f"lifecycle hook {self.name!r}: probe must be a non-empty list[str]"
            )
        if self.auto_on_deploy and self.interactive:
            raise ConfigError(
                f"lifecycle hook {self.name!r}: auto_on_deploy hooks cannot be "
                f"interactive (no human at deploy time)"
            )
        if self.mode not in ("exec", "task"):
            raise ConfigError(
                f"lifecycle hook {self.name!r}: mode must be 'exec' or 'task', "
                f"got {self.mode!r}"
            )
        if self.mode == "task" and self.interactive:
            raise ConfigError(
                f"lifecycle hook {self.name!r}: mode 'task' cannot be interactive "
                f"(a one-off task has no TTY)"
            )


@dataclass
class HealthCheckV2:
    """Container-level ECS healthCheck for a service (distinct from
    ``health_check_path``, which is the ALB target-group HTTP check for
    public services).

    This is what gives non-ALB services — celery workers especially — a
    real READINESS signal: with deployment_minimum_healthy_percent=100,
    ECS keeps the old tasks running until the NEW ones pass this check,
    so a rolling deploy never drains a ready worker before its
    replacement can actually accept work (zero-downtime worker rolls).

    ``command`` is the raw ECS healthCheck command list, e.g.
    ``["CMD", "celery", "-A", "config", "inspect", "ping"]`` or
    ``["CMD-SHELL", "test -f /tmp/ready"]``.
    """

    command: list[str]
    interval: int = 30
    timeout: int = 10
    retries: int = 3
    start_period: int = 0

    def validate(self) -> None:
        if not isinstance(self.command, list) or not self.command:
            raise ConfigError("health_check.command must be a non-empty list[str]")
        if not all(isinstance(c, str) for c in self.command):
            raise ConfigError("health_check.command must be list[str]")
        if self.command[0] not in ("CMD", "CMD-SHELL"):
            raise ConfigError(
                "health_check.command must start with 'CMD' or 'CMD-SHELL' "
                f"(got {self.command[0]!r})"
            )
        for fld in ("interval", "timeout", "retries", "start_period"):
            if not isinstance(getattr(self, fld), int) or getattr(self, fld) < 0:
                raise ConfigError(f"health_check.{fld} must be a non-negative int")


@dataclass
class ServiceV2:
    name: str
    cpu: int
    memory: int
    replicas: int = 1
    type: str = "application"
    launch_type: Optional[str] = None
    capacity_type: str = "ON_DEMAND"
    # ECS containerDefinitions.stopTimeout, seconds between SIGTERM and SIGKILL.
    # None renders nothing (ECS default 30s).
    stop_timeout: Optional[int] = None
    # ECS placement strategy for EC2 services: None/"binpack" (memory binpack,
    # today's behaviour) or "spread" (spread by instanceId). EC2 only.
    placement: Optional[str] = None
    health_check_path: Optional[str] = None
    # Container-level readiness check (ECS healthCheck). For workers this is
    # what makes a rolling deploy zero-downtime: ECS keeps old tasks until
    # new ones PASS this check (not just reach RUNNING). See HealthCheckV2.
    health_check: Optional["HealthCheckV2"] = None
    # rc-05q: ECS service.health_check_grace_period_seconds (Fargate-only,
    # only meaningful for ALB-fronted services). When None, provider
    # computes 60s default (or 180s with an auto_on_deploy lifecycle
    # hook). Set explicitly to bypass the auto-default.
    health_check_grace_period: Optional[int] = None
    public: bool = False
    port: Optional[int] = None
    ephemeral_storage: Optional[int] = None
    default_target: bool = False
    volumes: list[dict[str, Any]] = field(default_factory=list)
    lifecycle: dict[str, LifecycleHookV2] = field(default_factory=dict)
    # ALB host-based routing. When set + public=true, the provider creates
    # a per-service target group, ALB listener rule keyed on Host header,
    # R53 alias record, and adds the name to the ACM cert SANs.
    domain: Optional[str] = None
    # Extra hostnames the SAME service should answer for. Used when a
    # single fronting service (nginx, traefik) handles internal routing
    # for multiple hostnames. Each alias adds a cert SAN + R53 record but
    # NOT a listener rule — the ALB default action catches them.
    aliases: list[str] = field(default_factory=list)
    # Extra hostnames routed to this service by its listener rule ONLY: added
    # to the rule's host_header condition, with no ACM SAN and no Route53
    # record. For hosts whose DNS and certificate live outside rc (e.g. a
    # Cloudflare wildcard CNAME'd at the ALB), which on a SHARED adopted
    # listener cannot fall through to a default action (startsim-bwdx.3.2).
    extra_hosts: list[str] = field(default_factory=list)
    # Target groups this service registers with IN ADDITION to the one rc
    # creates on its own load balancer. Each entry is
    # ``{arn: <target group arn>, container_port: <int>}``.
    #
    # Why this exists: rc emits exactly ONE ``load_balancer {}`` block per
    # service and does not ignore changes to it, so a target group attached
    # out-of-band — by hand, or by a terraform module alongside rc — is
    # REMOVED again on the next apply, with the deploy reporting success. Any
    # load balancer rc does not own (a second, internal one; another team's;
    # an NLB in front of the same tasks) therefore has to be declared here to
    # survive. ECS allows a service to register with several target groups.
    #
    # rc does not create or validate the target group: the arn names something
    # owned elsewhere, and its port/protocol/VPC are that owner's business.
    # container_port must be a port the task actually publishes, or ECS
    # rejects the service update.
    extra_target_groups: list[dict[str, Any]] = field(default_factory=list)
    # Override the Dockerfile path used during 'rc deploy' for this service.
    # Path is interpreted RELATIVE TO THE BUILD CONTEXT (matching compose's
    # ``build.dockerfile`` semantics — ImageBuilder joins this to
    # ServiceSpec.build_context before invoking docker buildx). When set,
    # rc uses this instead of compose's ``services.<svc>.build.dockerfile``,
    # letting users keep their docker-compose.yml untouched while pointing
    # rc at an ECS-aware variant (e.g., the one emitted by `rc fix
    # nginx-conf`). See .46.1.
    dockerfile: Optional[str] = None
    # rc-2r1r: the image this service runs, when rc is not building it.
    # Required for a service rc.yml declares that compose does not have —
    # compose is the only other place rc reads images from, so without this
    # such a service had no resolvable image at all and the task def fell
    # through to an ECR tag rc never pushes.
    #
    # Set alongside a compose `build:` it OVERRIDES that build (same
    # precedence as `dockerfile` above): rc deploys the declared image and
    # builds nothing for this service.
    image: Optional[str] = None
    # Hot-reload mounts for `rc up --dev` (rc-e5u.45.7+). Each entry maps a
    # local source dir into a mount path inside the container; the provider
    # backs them with EFS in dev mode and mounts the EFS access point at the
    # declared path. PRODUCTION DEPLOYS IGNORE THIS FIELD — see .45.8 for
    # the dev-mode gating. Distinct from `volumes` (which is for persistent
    # state like postgres data, EFS-backed in any mode).
    dev_volumes: list[dict[str, Any]] = field(default_factory=list)
    # rc-e5u.46.4: extra plaintext env vars merged ON TOP of compose's
    # ``environment:`` / ``env_file:`` at deploy time. rc.yml wins on key
    # collision. Values flow into the task-def containerDefinitions
    # environment[] verbatim — these are NOT secrets (use the top-level
    # ``secrets:`` block for those). Primary use: scaffolder-injected
    # DJANGO_ALLOWED_HOSTS=* / CSRF_TRUSTED_ORIGINS=* for ephemeral
    # ``rc-test-*`` projects so plain ``curl http://<ALB>/`` works without
    # nginx Host: rewrites. Hand-editable for any non-secret toggle a user
    # wants applied at the rc.yml layer rather than touching compose.
    env: dict[str, str] = field(default_factory=dict)
    # rc-7yo: per-service env sourced from an EXISTING Secrets Manager secret.
    # Each entry: {arn: <sm-arn>, keys: [KEY, ...]}. Every key is wired as its
    # own task-def secrets[] entry (valueFrom "<arn>:KEY::") on THIS service
    # only — the per-service env model browser-mgr's reconcile script did by
    # hand. Keys are explicit (rc does not call AWS at emit time). Use this for
    # an existing SM secret holding many keys; use the top-level ``secrets:``
    # block when rc should CREATE the secret from a file.
    env_from_secret: list[dict[str, Any]] = field(default_factory=list)
    # Per-service filter on the keys of the top-level ``secrets:`` file bundle
    # wired into THIS service. ``None`` (absent) = every key, as before.
    # ``[]`` = none. Entries are exact key names or fnmatch globs (``DB_*``).
    # ``secret_keys_except`` is applied after, to subtract names. Does not touch
    # ``env_from_secret`` (those keys are already explicit per service).
    secret_keys: Optional[list[str]] = None
    secret_keys_except: list[str] = field(default_factory=list)
    # rc-7ga: when False, exclude this service from the DEFAULT `rc deploy`
    # build+force-roll set (terraform still manages it). For stateful single-
    # task services (postgres) that shouldn't churn on every app deploy —
    # rolling them opens a Cloud Map DNS gap. Deploy deliberately with
    # `rc deploy --services <svc>` (explicit filter overrides). Default True.
    auto_roll: bool = True
    # rc: force single-instance stop-before-start deploy (min=0/max=100, AZ
    # rebalancing off) for a service rc's heuristics miss — e.g. a volume-less
    # redis broker/cache. Default False.
    stateful: bool = False
    # rc-6akx: rollout percentages for THIS service —
    # ``{minimum_healthy_percent: <0-100>, maximum_percent: <>=100>}``.
    # None (the default) keeps rc's 100/200 zero-downtime roll, so no
    # existing stack changes. The raw mapping is carried through to the
    # provider, which owns the validation (the constraints are ECS's).
    deployment: Optional[dict[str, Any]] = None
    # rc-e5u.35.7: explicit framework hint. When set, cli_v2 merges the
    # named preset's lifecycle_hooks into this service's lifecycle dict
    # for hooks the user hasn't declared. ``django`` / ``rails`` /
    # ``phoenix`` are built-in (see remote_compose.frameworks).
    # Auto-detection from the Dockerfile still runs when this is None.
    framework: Optional[str] = None
    # Declared-network placement. Both REPLACE rc's defaults rather than
    # adding to them — the point of naming a security group is to get that
    # group and nothing else.
    #
    # security_groups: names from network.security_groups. When set, the
    #   service's ECS network config uses exactly these, so it is NOT joined
    #   to the shared ${project}-tasks group and therefore inherits neither
    #   its ALB ingress nor its blanket egress -> 0.0.0.0/0. None (the
    #   default) keeps the historical shared-SG behaviour.
    # subnets: a name from network.subnets. Placement follows the group, and
    #   assign_public_ip is derived from it (private group => DISABLED) —
    #   there is no separate switch to get out of sync with the routing.
    security_groups: Optional[list[str]] = None
    subnets: Optional[str] = None
    # rc-m2sn: ECS containerDefinitions.essential. Default True — ECS's own
    # default, and what services.tf.j2 hardcoded before task groups existed,
    # so no already-deployed task definition changes.
    #
    # This is a CONTAINER property, which is why it lives on the service and
    # not on the task group. In a group of one it is a no-op. In a multi-
    # container task, essential=true means this container exiting stops the
    # WHOLE task — and ECS then starts a fresh replacement task, so every
    # container comes back.
    #
    # essential=false is NOT crash isolation, and it is easy to reach for
    # expecting that it is. ECS never restarts an individual container: a
    # non-essential container that exits stays dead, the task keeps running,
    # and nothing alarms. That is silent degradation, strictly worse than the
    # whole-task restart essential=true gives you. Use it only for a container
    # whose absence is genuinely tolerable, and expect the plan-time warning.
    #
    # The knob that actually buys compose-like per-container recovery is ECS's
    # container restart policy (agent 1.86.0+ on EC2), which restarts a
    # container in place for TRANSIENT exits. rc does not emit it yet.
    #
    # At least one container in a task must be essential — AWS rejects a task
    # definition where all of them are false. validate_task_groups enforces it.
    essential: bool = True
    # rc-ib01.4: ECS containerDefinitions.restartPolicy — restart THIS container
    # in place instead of replacing the whole task. None (the default) emits
    # nothing, so no existing task definition changes.
    #
    # This is the knob that actually gives a grouped task compose-like recovery.
    # `essential: false` does NOT: ECS never restarts an individual container,
    # so a non-essential container that exits stays dead and the task runs on
    # without it.
    #
    # Shape: {enabled: bool, ignored_exit_codes: [int], attempt_period: int}.
    # Declaring the block IS the opt-in — `enabled` defaults to true when
    # present. Rendered with AWS's own field names (ignoredExitCodes,
    # restartAttemptPeriod).
    #
    # Verified against AWS 2026-08-26: EC2 needs container agent 1.86.0+, and
    # rc's AMI (/aws/service/ecs/optimized-ami/amazon-linux-2/recommended)
    # ships 1.106.1. Works on essential AND non-essential containers.
    # attempt_period default 300s, min 60, max 1800 — and a container that
    # exits INSIDE that period is NOT restarted, so this fixes transient exits,
    # not crash loops.
    #
    # Opt-in and never auto-defaulted: rc emits offline, so it cannot
    # capability-check the agent version on the operator's behalf.
    restart_policy: Optional[dict[str, Any]] = None
    # startsim-h2x8y.12: EC2-only container-level cpu SHARES (relative weight
    # under contention, docker --cpu-shares). Task-level cpu stays omitted on
    # EC2 (startsim-u88y); `cpu` above keeps meaning the Fargate reservation.
    # None emits nothing, so no existing task definition changes.
    cpu_shares: Optional[int] = None
    # A name from the top-level ``iam_roles:`` block. When set, this service's
    # task definition carries THAT role instead of the shared
    # ${project}-task role — so it inherits none of the grants
    # provider_config.ecs.iam attaches to the shared one. None (the default)
    # keeps the shared role, which is what every already-deployed stack uses.
    iam_role: Optional[str] = None

    def validate(self) -> None:
        if self.type not in VALID_SERVICE_TYPES:
            raise ConfigError(
                f"service {self.name!r}: type must be one of "
                f"{sorted(VALID_SERVICE_TYPES)}, got {self.type!r}"
            )
        if self.launch_type is not None and self.launch_type not in VALID_LAUNCH_TYPES:
            raise ConfigError(
                f"service {self.name!r}: launch_type must be one of "
                f"{sorted(VALID_LAUNCH_TYPES)}, got {self.launch_type!r}"
            )
        if self.capacity_type not in VALID_SERVICE_CAPACITY_TYPES:
            raise ConfigError(
                f"service {self.name!r}: capacity_type must be one of "
                f"{sorted(VALID_SERVICE_CAPACITY_TYPES)}, got {self.capacity_type!r}"
            )
        if self.capacity_type == "SPOT" and self.launch_type == "EC2":
            raise ConfigError(
                f"service {self.name!r}: capacity_type: SPOT needs "
                f"launch_type: FARGATE (it runs on FARGATE_SPOT), got "
                f"launch_type: EC2"
            )
        check_stop_timeout(self.name, self.stop_timeout)
        check_placement(self.name, self.placement)
        if self.public and self.port is None:
            raise ConfigError(f"service {self.name!r}: public=true requires a port")
        if self.security_groups is not None:
            if not isinstance(self.security_groups, list):
                raise ConfigError(
                    f"service {self.name!r}: security_groups must be a list of "
                    f"names from network.security_groups, got "
                    f"{type(self.security_groups).__name__}"
                )
            if not self.security_groups:
                raise ConfigError(
                    f"service {self.name!r}: security_groups is empty — an ECS "
                    f"task needs at least one group. Omit the key to keep the "
                    f"shared ${{project}}-tasks group."
                )
            dupes = {
                n for n in self.security_groups if self.security_groups.count(n) > 1
            }
            if dupes:
                raise ConfigError(
                    f"service {self.name!r}: security_groups lists "
                    f"{sorted(dupes)} more than once"
                )
            if len(self.security_groups) > 5:
                raise ConfigError(
                    f"service {self.name!r}: security_groups has "
                    f"{len(self.security_groups)} entries; AWS allows at most 5 "
                    f"per ENI"
                )
        if self.subnets is not None and (
            not isinstance(self.subnets, str) or not self.subnets
        ):
            raise ConfigError(
                f"service {self.name!r}: subnets must be a single name from "
                f"network.subnets, got {self.subnets!r}"
            )
        if self.iam_role is not None and (
            not isinstance(self.iam_role, str) or not self.iam_role
        ):
            raise ConfigError(
                f"service {self.name!r}: iam_role must be a single name from the "
                f"top-level iam_roles block, got {self.iam_role!r}"
            )
        for fname in ("secret_keys", "secret_keys_except"):
            val = getattr(self, fname)
            if val is None and fname == "secret_keys":
                continue
            if not isinstance(val, list) or not all(
                isinstance(k, str) and k for k in val
            ):
                raise ConfigError(
                    f"service {self.name!r}: {fname} must be a list of "
                    f"non-empty key names or globs, got {val!r}"
                )
        for entry in self.env_from_secret:
            if (
                not isinstance(entry, dict)
                or not entry.get("arn")
                or not entry.get("keys")
            ):
                raise ConfigError(
                    f"service {self.name!r}: each env_from_secret entry requires "
                    "'arn' and a non-empty 'keys' list"
                )
        if self.domain is not None:
            if not self.public:
                raise ConfigError(
                    f"service {self.name!r}: domain={self.domain!r} requires "
                    f"public=true (private services have no ALB target)"
                )
            if not _looks_like_fqdn(self.domain):
                raise ConfigError(
                    f"service {self.name!r}: domain {self.domain!r} is not a "
                    f"valid FQDN"
                )
        if self.aliases:
            if not isinstance(self.aliases, list):
                raise ConfigError(
                    f"service {self.name!r}: aliases must be a list of FQDNs, "
                    f"got {type(self.aliases).__name__}"
                )
            if not self.public:
                raise ConfigError(
                    f"service {self.name!r}: aliases requires public=true "
                    f"(private services have no ALB target)"
                )
            for alias in self.aliases:
                if not isinstance(alias, str) or not _looks_like_fqdn(alias):
                    raise ConfigError(
                        f"service {self.name!r}: alias {alias!r} is not a "
                        f"valid FQDN"
                    )
                if alias == self.domain:
                    raise ConfigError(
                        f"service {self.name!r}: alias {alias!r} duplicates "
                        f"the service's own domain"
                    )
        if self.extra_hosts:
            if not isinstance(self.extra_hosts, list):
                raise ConfigError(
                    f"service {self.name!r}: extra_hosts must be a list of FQDNs, "
                    f"got {type(self.extra_hosts).__name__}"
                )
            if not (self.public and self.domain):
                raise ConfigError(
                    f"service {self.name!r}: extra_hosts requires public=true and "
                    f"a domain (they extend that domain's listener rule)"
                )
            # AWS allows 5 values per host-header condition; the domain is one.
            if len(self.extra_hosts) > 4:
                raise ConfigError(
                    f"service {self.name!r}: extra_hosts allows at most 4 hosts "
                    f"(an ALB rule condition takes 5 values, the domain is one), "
                    f"got {len(self.extra_hosts)}"
                )
            for host in self.extra_hosts:
                if not isinstance(host, str) or not _looks_like_fqdn(host):
                    raise ConfigError(
                        f"service {self.name!r}: extra_hosts entry {host!r} is not "
                        f"a valid FQDN"
                    )
                if host == self.domain or host in (self.aliases or []):
                    raise ConfigError(
                        f"service {self.name!r}: extra_hosts entry {host!r} "
                        f"duplicates the service's domain or an alias"
                    )
        if self.extra_target_groups:
            if not isinstance(self.extra_target_groups, list):
                raise ConfigError(
                    f"service {self.name!r}: extra_target_groups must be a list of "
                    f"{{arn, container_port}} mappings, got "
                    f"{type(self.extra_target_groups).__name__}"
                )
            declared_ports = set()
            for i, entry in enumerate(self.extra_target_groups):
                where = f"service {self.name!r}: extra_target_groups[{i}]"
                if not isinstance(entry, dict):
                    raise ConfigError(
                        f"{where} must be a mapping with arn + container_port, got "
                        f"{type(entry).__name__}"
                    )
                unknown = set(entry) - {"arn", "container_port"}
                if unknown:
                    raise ConfigError(
                        f"{where}: unknown key(s) {sorted(unknown)} "
                        f"(supported: arn, container_port)"
                    )
                arn = entry.get("arn")
                if not isinstance(arn, str) or not arn.startswith("arn:"):
                    raise ConfigError(
                        f"{where}: arn must be a target group ARN, got {arn!r}"
                    )
                if ":targetgroup/" not in arn:
                    raise ConfigError(
                        f"{where}: {arn!r} is not a target group ARN (expected "
                        f"arn:aws:elasticloadbalancing:...:targetgroup/...)"
                    )
                port = entry.get("container_port")
                if not isinstance(port, int) or isinstance(port, bool) or not (
                    0 < port < 65536
                ):
                    raise ConfigError(
                        f"{where}: container_port must be a port number, got {port!r}"
                    )
                if arn in declared_ports:
                    raise ConfigError(
                        f"{where}: target group {arn} is declared more than once"
                    )
                declared_ports.add(arn)
        if self.env:
            if not isinstance(self.env, dict):
                raise ConfigError(
                    f"service {self.name!r}: env must be a mapping of "
                    f"VAR: value, got {type(self.env).__name__}"
                )
            for k, v in self.env.items():
                if not isinstance(k, str) or not k:
                    raise ConfigError(
                        f"service {self.name!r}: env keys must be non-empty "
                        f"strings, got {k!r}"
                    )
                if isinstance(v, (dict, list)):
                    raise ConfigError(
                        f"service {self.name!r}: env[{k!r}] must be scalar "
                        f"(str/int/bool), got {type(v).__name__}"
                    )
        if self.dev_volumes:
            if not isinstance(self.dev_volumes, list):
                raise ConfigError(
                    f"service {self.name!r}: dev_volumes must be a list, got "
                    f"{type(self.dev_volumes).__name__}"
                )
            seen_names: set[str] = set()
            seen_mounts: set[str] = set()
            for i, entry in enumerate(self.dev_volumes):
                if not isinstance(entry, dict):
                    raise ConfigError(
                        f"service {self.name!r}: dev_volumes[{i}] must be a "
                        f"mapping with name/source/mount, got "
                        f"{type(entry).__name__}"
                    )
                for key in ("name", "source", "mount"):
                    if not entry.get(key):
                        raise ConfigError(
                            f"service {self.name!r}: dev_volumes[{i}] missing "
                            f"required field {key!r} (need name + source + mount)"
                        )
                name = str(entry["name"])
                source = str(entry["source"])
                mount = str(entry["mount"])
                if Path(source).is_absolute():
                    raise ConfigError(
                        f"service {self.name!r}: dev_volumes[{i}].source "
                        f"({source!r}) must be a relative path "
                        f"(resolved against the compose file's directory). "
                        f"Absolute paths defeat portability across machines."
                    )
                if not mount.startswith("/"):
                    raise ConfigError(
                        f"service {self.name!r}: dev_volumes[{i}].mount "
                        f"({mount!r}) must be an absolute path inside the "
                        f"container (e.g. '/app')."
                    )
                if name in seen_names:
                    raise ConfigError(
                        f"service {self.name!r}: dev_volumes name {name!r} "
                        f"declared twice"
                    )
                if mount in seen_mounts:
                    raise ConfigError(
                        f"service {self.name!r}: dev_volumes mount {mount!r} "
                        f"declared on two entries — each container path can "
                        f"only mount one source"
                    )
                seen_names.add(name)
                seen_mounts.add(mount)


@dataclass
class SecretRefV2:
    name: str
    source: str
    path: Optional[str] = None
    arn: Optional[str] = None
    ref: Optional[str] = None

    def validate(self) -> None:
        if self.source not in VALID_SECRET_SOURCES:
            raise ConfigError(
                f"secret {self.name!r}: source must be one of "
                f"{sorted(VALID_SECRET_SOURCES)}, got {self.source!r}"
            )
        if self.source == "file" and not self.path:
            raise ConfigError(f"secret {self.name!r}: source=file requires path")
        if self.source == "aws_sm" and not self.arn:
            raise ConfigError(f"secret {self.name!r}: source=aws_sm requires arn")
        if self.source in {"k8s_secret", "gcp_sm"} and not self.ref:
            raise ConfigError(
                f"secret {self.name!r}: source={self.source} requires ref"
            )


@dataclass
class TerraformBackend:
    type: str = "local"
    bucket: Optional[str] = None
    key: Optional[str] = None
    region: Optional[str] = None
    dynamodb_table: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        """Strict schema validation.

        ``type=s3`` requires both ``bucket`` and ``key``. ``dynamodb_table``
        is optional but recommended — without it, terraform's s3 backend
        runs without state-locking and concurrent ``rc deploy`` calls can
        corrupt state. We emit a stderr warning in that case rather than
        raise so back-compat with existing single-developer setups stays
        intact.
        """
        if self.type == "s3":
            if not self.bucket:
                raise ConfigError("terraform.backend type=s3 requires bucket")
            if not self.key:
                raise ConfigError("terraform.backend type=s3 requires key")
            if not self.dynamodb_table:
                import sys

                sys.stderr.write(
                    "warning: terraform.backend type=s3 without "
                    "dynamodb_table — concurrent rc deploys can corrupt "
                    "state. Add a lock table to guard against this.\n"
                )


@dataclass
class TerraformConfig:
    output_dir: str = "./terraform/${provider}"
    backend: TerraformBackend = field(default_factory=TerraformBackend)


@dataclass
class ComposeConfig:
    """How rc.yml v2 relates to the docker-compose file.

    By default the deploy set is the union of compose services + any
    rc.yml services. include narrows to a whitelist; exclude removes a
    blacklist. Mutually exclusive.
    """

    include: Optional[list[str]] = None
    exclude: Optional[list[str]] = None

    def validate(self) -> None:
        if self.include is not None and self.exclude is not None:
            raise ConfigError(
                "compose.include and compose.exclude are mutually exclusive"
            )
        if self.include is not None and not isinstance(self.include, list):
            raise ConfigError(
                f"compose.include must be a list of service names, got "
                f"{type(self.include).__name__}"
            )
        if self.exclude is not None and not isinstance(self.exclude, list):
            raise ConfigError(
                f"compose.exclude must be a list of service names, got "
                f"{type(self.exclude).__name__}"
            )


@dataclass
class BackupConfig:
    bucket: Optional[str] = None
    service: Optional[str] = None
    # When True (default), the provider creates the S3 bucket via terraform
    # alongside the rest of the stack. Set False if the bucket already
    # exists or is owned by another team / pipeline you don't want
    # remote-compose to touch.
    bucket_managed: bool = True
    # Days to keep dump objects before lifecycle expiration. None = never expire.
    retention_days: Optional[int] = 14


@dataclass
class TlsConfig:
    mode: str = "acm"
    certificate_arn: Optional[str] = None

    def validate(self) -> None:
        if self.mode not in VALID_TLS_MODES:
            raise ConfigError(
                f"tls.mode must be one of {sorted(VALID_TLS_MODES)}, got {self.mode!r}"
            )
        if self.mode == "manual" and not self.certificate_arn:
            raise ConfigError("tls.mode=manual requires certificate_arn")


# Permission keys recognized under bootstrap.github_oidc_deploy_role.permissions.
# Each maps to a least-privilege IAM statement derived downstream (rc-kiz.2).
VALID_BOOTSTRAP_PERMISSIONS = {
    "codebuild_project",  # str  -> codebuild:StartBuild/... on the build project
    "ecr_namespace",  # str  -> ecr push/pull under a repo namespace + auth token
    "ecs_clusters",  # list -> ecs service-deploy on cluster/service ARNs (wildcards ok)
    "pass_roles",  # list -> iam:PassRole on the task + task-exec roles
}
_BOOTSTRAP_LIST_PERMISSIONS = {"ecs_clusters", "pass_roles"}
_BOOTSTRAP_STR_PERMISSIONS = {"codebuild_project", "ecr_namespace"}


@dataclass
class GithubOidcDeployRole:
    """A GitHub Actions OIDC deploy role rc owns in a committed bootstrap stack.

    This is the role CI assumes (via sts:AssumeRoleWithWebIdentity) to trigger
    deploys. It is NOT a per-service runtime resource, so it lives in its own
    committed stack with its own state rather than the regenerated workload stack.

    ``${project}`` / ``${cluster}`` placeholders in ``permissions`` (and in
    ``role_name``) are stored verbatim here; interpolation + IAM derivation
    happen downstream (rc-kiz.2/.3).
    """

    github_repo: str
    github_branch: str = "main"
    # Default derived at emit time as "${project}-github-deploy"; override to
    # match a live role so `terraform import` of it yields a no-op.
    role_name: Optional[str] = None
    # The token.actions.githubusercontent.com OIDC provider is account-global
    # (one per account). CI already assumes it, so default to ADOPTING it via a
    # data source; opt in to create it.
    create_oidc_provider: bool = False
    permissions: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.github_repo:
            raise ConfigError(
                "bootstrap.github_oidc_deploy_role.github_repo is required"
            )
        if (
            self.github_repo.count("/") != 1
            or self.github_repo.startswith("/")
            or (self.github_repo.endswith("/"))
        ):
            raise ConfigError(
                "bootstrap.github_oidc_deploy_role.github_repo must be "
                f"'owner/repo', got {self.github_repo!r}"
            )
        if not isinstance(self.permissions, dict):
            raise ConfigError(
                "bootstrap.github_oidc_deploy_role.permissions must be a mapping, "
                f"got {type(self.permissions).__name__}"
            )
        unknown = set(self.permissions) - VALID_BOOTSTRAP_PERMISSIONS
        if unknown:
            raise ConfigError(
                f"unknown bootstrap permission key(s) {sorted(unknown)} "
                f"(supported: {sorted(VALID_BOOTSTRAP_PERMISSIONS)})"
            )
        for key in _BOOTSTRAP_LIST_PERMISSIONS:
            if key in self.permissions and not isinstance(self.permissions[key], list):
                raise ConfigError(
                    f"bootstrap permission {key!r} must be a list, got "
                    f"{type(self.permissions[key]).__name__}"
                )
        for key in _BOOTSTRAP_STR_PERMISSIONS:
            if key in self.permissions and not isinstance(self.permissions[key], str):
                raise ConfigError(
                    f"bootstrap permission {key!r} must be a string, got "
                    f"{type(self.permissions[key]).__name__}"
                )


@dataclass
class BootstrapConfig:
    """Top-level ``bootstrap:`` section — committed, non-gitignored IaC that is
    tracked separately from the regenerated workload stack (own dir + own state).
    """

    github_oidc_deploy_role: Optional[GithubOidcDeployRole] = None
    output_dir: str = "bootstrap/terraform"

    def validate(self) -> None:
        if not self.output_dir:
            raise ConfigError("bootstrap.output_dir must be non-empty")
        if self.github_oidc_deploy_role is not None:
            self.github_oidc_deploy_role.validate()


@dataclass
class RcConfigV2:
    version: int
    project: str
    compose_file: str
    provider: str
    provider_config: dict[str, Any] = field(default_factory=dict)
    terraform: TerraformConfig = field(default_factory=TerraformConfig)
    services: dict[str, ServiceV2] = field(default_factory=dict)
    secrets: list[SecretRefV2] = field(default_factory=list)
    backup: Optional[BackupConfig] = None
    domain: Optional[str] = None
    tls: Optional[TlsConfig] = None
    compose: Optional[ComposeConfig] = None
    bootstrap: Optional[BootstrapConfig] = None
    # Declared, standalone infrastructure primitives (see _network_types).
    # Empty by default — a config without these blocks emits terraform
    # byte-identical to before they existed.
    network: NetworkV2 = field(default_factory=NetworkV2)
    repositories: dict[str, RepositoryV2] = field(default_factory=dict)
    # Declared per-service task roles (see _iam_types). Empty by default —
    # every service keeps the shared ${project}-task role, which is what
    # already-deployed stacks reference.
    iam_roles: dict[str, IamRoleV2] = field(default_factory=dict)
    # Declared multi-container task groups (see _task_group_types). Empty by
    # default, and an empty map means every service is an implicit group of
    # one named after itself — which renders byte-identical to what rc emitted
    # before groups existed. Semantic validation lives in
    # validate_task_groups, which the provider runs against the MERGED
    # (compose union rc.yml) service set; only structure is checked here.
    task_groups: dict[str, "TaskGroupV2"] = field(default_factory=dict)

    def validate(self) -> None:
        if self.version != 2:
            raise ConfigError(f"version must be 2, got {self.version!r}")
        if not self.project:
            raise ConfigError("project is required")
        if not self.compose_file:
            raise ConfigError("compose_file is required")
        if not self.provider:
            raise ConfigError("provider is required")
        if self.compose is not None:
            self.compose.validate()
        for svc in self.services.values():
            svc.validate()
        for sec in self.secrets:
            sec.validate()
        if self.tls is not None:
            self.tls.validate()
        if self.bootstrap is not None:
            self.bootstrap.validate()
        self.network.validate()
        for repo in self.repositories.values():
            repo.validate()
        for role in self.iam_roles.values():
            role.validate()
        for group in self.task_groups.values():
            group.validate()
