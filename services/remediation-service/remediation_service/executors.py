"""Executors: HOW an allowlisted action reaches a host.

  LocalDockerExecutor  local simulation: talks to the Docker Engine API over its unix socket.
  (Phase 5)            AWS: SSM Run Command with fixed shell commands (no SSH, no open ports).

Every executor has `describe()` (the exact operation, logged in DRY_RUN) and `run()`.
Container names and commands are built ONLY from the validated host name and constants.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

APP_USER = "10001"  # the sample app's non-root user (owns /data/logs)
# Delete every file under the log folder except the live log file, report the space freed.
CLEAN_LOGS_SCRIPT = (
    "before=$(du -sk /data/logs | cut -f1); "
    "find /data/logs -mindepth 1 -type f ! -name app.log -delete; "
    "after=$(du -sk /data/logs | cut -f1); "
    'echo "freed_kb=$((before - after))"'
)


@dataclass
class Result:
    ok: bool
    detail: str


class LocalDockerExecutor:
    name = "local-docker"

    def __init__(
        self,
        socket_path: str = "/var/run/docker.sock",
        network: str | None = None,
        image: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.network = network or os.getenv("SCALE_NETWORK", "pmims-local_default")
        self.image = image or os.getenv("APP_IMAGE", "pmims/sample-app:local")
        self.client = httpx.Client(
            transport=transport or httpx.HTTPTransport(uds=socket_path),
            base_url="http://docker",
            timeout=60,
        )

    @staticmethod
    def app(host: str) -> str:
        return f"pmims-{host}-app"

    def describe(self, action: str, host: str) -> str:
        return {
            "clean_old_logs": f"docker exec -u {APP_USER} {self.app(host)} sh -c "
            f"'find /data/logs -type f ! -name app.log -delete'",
            "restart_container": f"docker restart -t 10 {self.app(host)}",
            "scale_out_app": f"docker run -d --name {self.app(host)}-scaled "
            f"--network {self.network} --cpus 0.5 -m 256m {self.image}",
        }.get(action, "nothing")

    def run(self, action: str, host: str) -> Result:
        handlers = {
            "clean_old_logs": self._clean_old_logs,
            "restart_container": self._restart,
            "scale_out_app": self._scale_out,
        }
        try:
            return handlers[action](host)
        except (httpx.HTTPError, KeyError) as exc:
            return Result(False, f"{type(exc).__name__}: {exc}")

    def _restart(self, host: str) -> Result:
        resp = self.client.post(f"/containers/{self.app(host)}/restart", params={"t": 10})
        return Result(resp.status_code == 204, f"restart -> HTTP {resp.status_code}")

    def _clean_old_logs(self, host: str) -> Result:
        exec_body = {
            "Cmd": ["sh", "-c", CLEAN_LOGS_SCRIPT],
            "User": APP_USER,
            "AttachStdout": True,
            "AttachStderr": True,
            "Tty": True,  # plain output stream (no multiplexing headers)
        }
        created = self.client.post(f"/containers/{self.app(host)}/exec", json=exec_body)
        created.raise_for_status()
        exec_id = created.json()["Id"]
        output = self.client.post(f"/exec/{exec_id}/start", json={"Detach": False, "Tty": True})
        output.raise_for_status()
        info = self.client.get(f"/exec/{exec_id}/json").json()
        code = info.get("ExitCode")
        return Result(code == 0, f"exit {code}: {output.text.strip()[:200]}")

    def _scale_out(self, host: str) -> Result:
        name = f"{self.app(host)}-scaled"
        body = {
            "Image": self.image,
            "Env": [f"PMIMS_HOST={host}"],
            # role=app: the replica's CPU/memory count towards the host, exactly like a real
            # scale-out adds capacity. pmims.scaled marks it for removal (make local-scale-in).
            "Labels": {
                "pmims.project": "pmims",
                "pmims.host": host,
                "pmims.role": "app",
                "pmims.scaled": "true",
            },
            "HostConfig": {
                "NanoCpus": 500_000_000,
                "Memory": 256 * 1024 * 1024,
                "NetworkMode": self.network,
            },
        }
        created = self.client.post("/containers/create", params={"name": name}, json=body)
        if created.status_code != 409:  # 409 = the (single) replica exists already
            created.raise_for_status()
        started = self.client.post(f"/containers/{name}/start")
        if started.status_code == 304:
            return Result(True, f"{name} already running (max. 1 replica)")
        return Result(started.status_code == 204, f"start {name} -> HTTP {started.status_code}")


class UnavailableExecutor:
    """Used when no executor is configured: decisions are still logged."""

    name = "none"

    def describe(self, action: str, host: str) -> str:
        return f"{action} on {host} (no executor configured)"

    def run(self, action: str, host: str) -> Result:
        return Result(False, "no executor configured")


class AwsSsmExecutor:
    """AWS: run a FIXED shell command on the target EC2 instance through SSM Run Command.

    * The instance is looked up by its tags (Project=pmims, Role=target, PmimsHost=<host>), so
      a host name can only ever resolve to a PMIMS target.
    * The commands are constants below - nothing from the alert is put into them.
    * The monitoring server's IAM role allows SendCommand only with AWS-RunShellScript and
      only on instances tagged Project=pmims + Role=target (infra/modules/monitoring).
    """

    name = "aws-ssm"
    COMMANDS = {
        "clean_old_logs": [CLEAN_LOGS_SCRIPT],
        "restart_container": ["docker restart -t 10 pmims-app"],
        # One extra replica on port 8001 (max. 1: the fixed name makes a second run a no-op).
        "scale_out_app": [
            "docker start pmims-app-scaled 2>/dev/null || docker run -d --name pmims-app-scaled "
            "--restart unless-stopped -p 8001:8000 -e PMIMS_HOST=$(cat /opt/pmims/host) "
            "--label pmims.project=pmims --label pmims.role=app-replica "
            "$(docker inspect --format '{{.Config.Image}}' pmims-app)"
        ],
    }

    def __init__(self, client=None, region: str | None = None, wait_s: float = 60) -> None:
        if client is None:
            import boto3  # only needed on AWS

            client = boto3.client("ssm", region_name=region or os.getenv("AWS_REGION"))
            self.ec2 = boto3.client("ec2", region_name=region or os.getenv("AWS_REGION"))
        else:
            self.ec2 = None
        self.ssm = client
        self.wait_s = wait_s
        self._instances: dict[str, str] = {}

    def instance_id(self, host: str) -> str:
        if host not in self._instances:
            if self.ec2 is None:
                raise KeyError(host)
            resp = self.ec2.describe_instances(
                Filters=[
                    {"Name": "tag:Project", "Values": ["pmims"]},
                    {"Name": "tag:Role", "Values": ["target"]},
                    {"Name": "tag:PmimsHost", "Values": [host]},
                    {"Name": "instance-state-name", "Values": ["running"]},
                ]
            )
            ids = [i["InstanceId"] for r in resp["Reservations"] for i in r["Instances"]]
            if len(ids) != 1:
                raise KeyError(f"{host}: expected 1 running target, found {len(ids)}")
            self._instances[host] = ids[0]
        return self._instances[host]

    def describe(self, action: str, host: str) -> str:
        commands = self.COMMANDS.get(action)
        return f"ssm AWS-RunShellScript on {host}: {commands[0]}" if commands else "nothing"

    def run(self, action: str, host: str) -> Result:
        import time

        try:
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


def make_executor(kind: str):
    if kind == "local-docker":
        return LocalDockerExecutor()
    if kind == "aws-ssm":
        return AwsSsmExecutor()
    return UnavailableExecutor()
