"""Executors: HOW an allowlisted action reaches a CLIENS host.

  CliensSsmExecutor          the live site on AWS: SSM Run Command with fixed shell commands
                             (no SSH, no open port), on the one instance tagged as CLIENS's
  CliensLocalDockerExecutor  the production copy on this PC: restarts of its fixed containers
                             through the Docker Engine API
  RoutingExecutor            sends each host to its executor (HOST_EXECUTORS)

Every executor has `describe()` (the exact operation, logged in DRY_RUN) and `run()`.
Commands and container names are constants; nothing from the alert is ever put into them.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

import httpx


@dataclass
class Result:
    ok: bool
    detail: str


class UnavailableExecutor:
    """Used for hosts without an executor: decisions are still logged."""

    name = "none"

    def describe(self, action: str, host: str) -> str:
        return f"{action} on {host} (no executor configured)"

    def run(self, action: str, host: str) -> Result:
        return Result(False, "no executor configured")


# ---------------------------------------------------------------------------
# The live CLIENS site. Its stack runs from /opt/bqs on one EC2 instance
# (Cliens-main/deploy/deploy.sh). These fixed commands are the WHOLE allowlist for it: the
# database, its volume, the data and the deployed code are never touched.
# ---------------------------------------------------------------------------
CLIENS_COMPOSE = "cd /opt/bqs && docker compose --env-file .env -f docker-compose.yml"
# Free disk space without touching anything in use: images and build cache no container
# uses (older than a day), and container log files over 100 MB emptied in place (Docker
# keeps writing to the same file). Reports the space freed.
CLIENS_CLEAN_DISK_SCRIPT = (
    "before=$(df --output=avail -k / | tail -1); "
    "docker image prune -af --filter until=24h >/dev/null; "
    "docker builder prune -af --filter until=24h >/dev/null; "
    "find /var/lib/docker/containers -name '*-json.log' -size +100M -exec truncate -s 0 {} +; "
    "after=$(df --output=avail -k / | tail -1); "
    'echo "freed_kb=$((after - before))"'
)


class CliensSsmExecutor:
    """The live site: run a FIXED shell command on its EC2 instance through SSM Run Command.

    * The instance is found by the tag CLIENS's Terraform puts on it
      (Project=building-quality-score), so a host name can only ever reach that instance.
    * The commands are the constants below - nothing from the alert is put into them.
    * No scale-out: the CLIENS API runs one worker by design (its caches and the voice-key
      failover state live in process memory - Cliens-main/deploy/docker-compose.prod.yml).
    * AWS access: the 12-hour session credentials of `make up` (scripts/cliens_credentials.sh);
      when they have expired a fix is logged as failed and nothing happens.
    """

    name = "cliens-ssm"
    COMMANDS = {
        "clean_old_logs": [CLIENS_CLEAN_DISK_SCRIPT],
        "restart_container": [f"{CLIENS_COMPOSE} restart api"],
        "restart_web": [f"{CLIENS_COMPOSE} restart web"],
    }

    def __init__(self, client=None, region: str | None = None, wait_s: float = 60) -> None:
        # The AWS clients are created on the first real fix, not here: the service builds its
        # executors when it starts, and that must work without AWS settings (in CI there is
        # no region at all). A missing region or credential is then a fix logged as failed,
        # not a service that cannot start. An injected client (tests) is used as it is.
        self.ssm = client
        self.ec2 = None
        self._create_clients = client is None
        self.region = region
        self.wait_s = wait_s
        self._instances: dict[str, str] = {}

    def _connect(self) -> None:
        """Create the SSM + EC2 clients once, on the first fix that really runs."""
        if not self._create_clients:
            return
        import boto3  # only needed when a fix really runs

        region = self.region or os.getenv("AWS_REGION")
        self.ssm = boto3.client("ssm", region_name=region)
        self.ec2 = boto3.client("ec2", region_name=region)
        self._create_clients = False

    def instance_filters(self, host: str) -> list[dict]:
        """EC2 filters that can only ever match the CLIENS instance."""
        return [
            {"Name": "tag:Project", "Values": ["building-quality-score"]},
            {"Name": "instance-state-name", "Values": ["running"]},
        ]

    def instance_id(self, host: str) -> str:
        if host not in self._instances:
            if self.ec2 is None:
                raise KeyError(host)
            resp = self.ec2.describe_instances(Filters=self.instance_filters(host))
            ids = [i["InstanceId"] for r in resp["Reservations"] for i in r["Instances"]]
            if len(ids) != 1:
                raise KeyError(f"{host}: expected 1 running CLIENS instance, found {len(ids)}")
            self._instances[host] = ids[0]
        return self._instances[host]

    def describe(self, action: str, host: str) -> str:
        commands = self.COMMANDS.get(action)
        return f"ssm AWS-RunShellScript on {host}: {commands[0]}" if commands else "nothing"

    def run(self, action: str, host: str) -> Result:
        if action not in self.COMMANDS:
            return Result(False, f"{action} is not available on {host}")
        try:
            self._connect()
            instance = self.instance_id(host)
            sent = self.ssm.send_command(
                InstanceIds=[instance],
                DocumentName="AWS-RunShellScript",
                Comment=f"pmims remediation {action} on {host}",
                Parameters={"commands": self.COMMANDS[action]},
                TimeoutSeconds=60,
            )
            command_id = sent["Command"]["CommandId"]
            deadline = time.monotonic() + self.wait_s
            while time.monotonic() < deadline:
                time.sleep(2)
                try:
                    inv = self.ssm.get_command_invocation(CommandId=command_id, InstanceId=instance)
                except Exception:  # noqa: BLE001, S112 - InvocationDoesNotExist right after sending
                    continue
                if inv["Status"] in ("Success", "Failed", "Cancelled", "TimedOut"):
                    out = (inv.get("StandardOutputContent") or "").strip()[:200]
                    return Result(inv["Status"] == "Success", f"{inv['Status']}: {out}")
            return Result(False, f"command {command_id} still running after {self.wait_s:.0f} s")
        except Exception as exc:  # noqa: BLE001 - AWS errors are reported in the audit log
            return Result(False, f"{type(exc).__name__}: {exc}")


class CliensLocalDockerExecutor:
    """The CLIENS production copy on this PC (`npm run prod:up`), used for failure tests.

    Only container restarts: cleaning disk space here would prune images on the owner's
    own Docker engine, which is shared with other projects, so it is not offered.
    """

    name = "cliens-local-docker"
    CONTAINERS = {
        "restart_container": "cliens-prod-local-api-1",
        "restart_web": "cliens-prod-local-web-1",
    }

    def __init__(
        self,
        socket_path: str = "/var/run/docker.sock",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.client = httpx.Client(
            transport=transport or httpx.HTTPTransport(uds=socket_path),
            base_url="http://docker",
            timeout=60,
        )

    def describe(self, action: str, host: str) -> str:
        container = self.CONTAINERS.get(action)
        return f"docker restart -t 10 {container}" if container else "nothing"

    def run(self, action: str, host: str) -> Result:
        container = self.CONTAINERS.get(action)
        if container is None:
            return Result(False, f"{action} is not available on {host}")
        try:
            resp = self.client.post(f"/containers/{container}/restart", params={"t": 10})
        except httpx.HTTPError as exc:
            return Result(False, f"{type(exc).__name__}: {exc}")
        return Result(resp.status_code == 204, f"restart -> HTTP {resp.status_code}")


class RoutingExecutor:
    """Sends each host to its own executor: the live site via SSM, the copy via Docker.

    Hosts without a route use the default executor (none: nothing can be executed there).
    """

    def __init__(self, default, routes: dict) -> None:
        self.default = default
        self.routes = routes
        extra = ",".join(f"{host}={ex.name}" for host, ex in sorted(routes.items()))
        self.name = f"{default.name}+{extra}" if extra else default.name

    def for_host(self, host: str):
        return self.routes.get(host, self.default)

    def describe(self, action: str, host: str) -> str:
        return self.for_host(host).describe(action, host)

    def run(self, action: str, host: str) -> Result:
        return self.for_host(host).run(action, host)


def make_executor(kind: str):
    if kind == "cliens-ssm":
        return CliensSsmExecutor()
    if kind == "cliens-local-docker":
        return CliensLocalDockerExecutor()
    return UnavailableExecutor()


def parse_host_executors(spec: str) -> dict[str, str]:
    """'cliens=cliens-ssm,cliens-local=cliens-local-docker' -> {host: executor kind}."""
    routes = {}
    for item in spec.split(","):
        host, sep, kind = item.strip().partition("=")
        if sep and host.strip() and kind.strip():
            routes[host.strip()] = kind.strip()
    return routes


def make_routed_executor(default_kind: str, host_spec: str = ""):
    """The default executor, plus per-host executors from HOST_EXECUTORS (empty = none)."""
    routes = {host: make_executor(kind) for host, kind in parse_host_executors(host_spec).items()}
    default = make_executor(default_kind)
    return RoutingExecutor(default, routes) if routes else default
