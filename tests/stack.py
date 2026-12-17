"""Runs the Docker Compose services used by the integration and end-to-end tests."""

import os
import subprocess
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).parents[1]
HOST = os.environ.get("TEST_HOST", "127.0.0.1")
# Below 32768: above, Linux gives these ports to outgoing connections, and one made to
# Garage by the tests could hold a port just as Docker publishes it.
PORTS = {"GARAGE_PORT": "29100", "GARAGE_ADMIN_PORT": "29103", "ASCALON_PORT": "28000"}

S3_ENDPOINT = f"http://{HOST}:{PORTS['GARAGE_PORT']}"
S3_ACCESS_KEY = "GK0123456789abcdef01234567"
S3_SECRET_KEY = "0123456789abcdef" * 4


class Stack:
    """A Compose project separate from the one used for development."""

    url = f"http://{HOST}:{PORTS['ASCALON_PORT']}"

    def __init__(self, project: str = "ascalon-test") -> None:
        self.project = project

    def compose(self, *args: str) -> str:
        command = ["docker", "compose", "-p", self.project]
        command += ["-f", "compose.yaml", "-f", "tests/compose.test.yaml", *args]
        done = subprocess.run(
            command, cwd=ROOT, env=os.environ | PORTS, capture_output=True, text=True
        )
        if done.returncode:
            raise RuntimeError(f"{' '.join(command)} failed:\n{done.stdout}\n{done.stderr}")
        return done.stdout

    def up(self, *services: str, build: bool = False) -> None:
        self.compose("up", "-d", *(["--build"] if build else []), *services)

    def start(self, service: str) -> None:
        self.compose("start", service)

    def stop(self, service: str) -> None:
        self.compose("stop", service)

    def kill(self, service: str) -> None:
        self.compose("kill", service)

    def down(self) -> None:
        self.compose("down", "-v", "--remove-orphans")

    def wait_garage(self) -> None:
        self._wait(f"http://{HOST}:{PORTS['GARAGE_ADMIN_PORT']}/health")

    def wait_ready(self) -> None:
        self._wait(f"{self.url}/health")

    def _wait(self, url: str, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if httpx.get(url, timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise TimeoutError(f"{url} not ready\n{self.compose('logs', '--tail', '50')}")
