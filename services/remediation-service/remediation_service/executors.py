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


def make_executor(kind: str):
    if kind == "local-docker":
        return LocalDockerExecutor()
    return UnavailableExecutor()
