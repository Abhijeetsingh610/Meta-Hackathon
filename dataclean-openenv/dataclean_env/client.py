"""
DataClean Environment – Client
================================
Synchronous HTTP client for interacting with the DataClean server.
Works with both local Docker and remote HF Spaces deployments.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests

from .models import DataCleanAction, DataCleanObservation, DataCleanState


@dataclass
class StepResult:
    """Result of a reset() or step() call."""
    observation: DataCleanObservation
    reward: float
    done: bool


class DataCleanEnv:
    """Synchronous HTTP client for the DataClean environment server."""

    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()

    # ── factory methods ────────────────────────────────────────────────────

    @classmethod
    def from_docker_image(
        cls,
        image: str = "dataclean-env:latest",
        port: int = 8000,
        env_vars: Optional[Dict[str, str]] = None,
        timeout: float = 60.0,
    ) -> "DataCleanEnv":
        """Start a Docker container and return a connected client."""
        cmd = ["docker", "run", "-d", "-p", f"{port}:7860", "--rm"]
        for k, v in (env_vars or {}).items():
            cmd.extend(["-e", f"{k}={v}"])
        cmd.append(image)

        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        container_id = result.stdout.strip()

        client = cls(base_url=f"http://localhost:{port}", timeout=timeout)
        client._container_id = container_id

        # wait for server to become healthy
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                resp = requests.get(f"http://localhost:{port}/health", timeout=3)
                if resp.status_code == 200:
                    return client
            except requests.ConnectionError:
                pass
            time.sleep(0.5)

        raise RuntimeError(f"Container {container_id} did not become healthy in 30s")

    # ── core API ───────────────────────────────────────────────────────────

    def reset(self, task_name: str = "easy") -> StepResult:
        """Reset the environment with the specified task."""
        resp = self._session.post(
            f"{self.base_url}/reset",
            json={"task_name": task_name},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return self._parse_step_result(resp.json())

    def step(self, action: DataCleanAction) -> StepResult:
        """Execute an action and return the result."""
        resp = self._session.post(
            f"{self.base_url}/step",
            json=action.model_dump(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return self._parse_step_result(resp.json())

    def state(self) -> DataCleanState:
        """Get current episode state."""
        resp = self._session.get(
            f"{self.base_url}/state",
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return DataCleanState(**resp.json())

    def health(self) -> dict:
        """Check server health."""
        resp = self._session.get(
            f"{self.base_url}/health",
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def close(self) -> None:
        """Clean up resources."""
        self._session.close()
        cid = getattr(self, "_container_id", None)
        if cid:
            subprocess.run(["docker", "stop", cid], capture_output=True)

    # ── context manager ────────────────────────────────────────────────────

    def __enter__(self) -> "DataCleanEnv":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── internal ───────────────────────────────────────────────────────────

    @staticmethod
    def _parse_step_result(payload: Dict[str, Any]) -> StepResult:
        obs_data = payload.get("observation", {})
        return StepResult(
            observation=DataCleanObservation(**obs_data),
            reward=float(payload.get("reward", 0.0)),
            done=bool(payload.get("done", False)),
        )
