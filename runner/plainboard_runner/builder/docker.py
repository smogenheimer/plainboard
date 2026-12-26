"""The few calls of Docker's API a builder needs, over its socket."""

from __future__ import annotations

import json
from typing import Any

import httpx

from . import config

NEWEST_API = (1, 47)  # what this was written for; an older Docker is spoken to in its own version


class DockerError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class DockerAway(DockerError):
    """Docker itself does not answer: nothing is known about any container."""

    def __init__(self, message: str) -> None:
        super().__init__(0, message)


class Docker:
    def __init__(self, socket: str = config.DOCKER_SOCKET) -> None:
        self._client = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket), base_url="http://docker", timeout=httpx.Timeout(120, connect=5))
        self._prefix = ""

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _version(self) -> str:
        if not self._prefix:
            answer = (await self._send("GET", "/version")).json()
            own = tuple(int(n) for n in str(answer.get("ApiVersion", "1.44")).split("."))
            self._prefix = "/v" + ".".join(map(str, min(own, NEWEST_API)))
        return self._prefix

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise DockerAway(f"Docker does not answer: {exc or type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise DockerError(response.status_code, _message(response.text))
        return response

    async def _call(self, method: str, path: str, params: dict | None = None, body: dict | None = None, timeout: float = 120) -> Any:
        params = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in (params or {}).items()}
        response = await self._send(method, await self._version() + path, params=params, json=body, timeout=timeout)
        return response.json() if response.content and response.headers.get("content-type", "").startswith("application/json") else None

    async def info(self) -> dict:
        return await self._call("GET", "/info")

    # Containers

    async def create(self, name: str, spec: dict) -> str:
        return (await self._call("POST", "/containers/create", {"name": name}, spec))["Id"]

    async def start(self, container: str) -> None:
        await self._call("POST", f"/containers/{container}/start")

    async def inspect(self, container: str, size: bool = False) -> dict | None:
        """``size``: with ``SizeRw``, what it wrote outside its mounts (Docker walks through it)."""
        try:
            return await self._call("GET", f"/containers/{container}/json", {"size": "true"} if size else None, timeout=600 if size else 120)
        except DockerError as exc:
            if exc.status == 404:
                return None
            raise

    async def stop(self, container: str, grace: int) -> None:
        await self._ignoring({304, 404}, "POST", f"/containers/{container}/stop", {"t": grace}, timeout=grace + 60)

    async def kill(self, container: str) -> None:
        await self._ignoring({404, 409}, "POST", f"/containers/{container}/kill")

    async def pause(self, container: str) -> None:
        await self._ignoring({404, 409}, "POST", f"/containers/{container}/pause", timeout=10)

    async def unpause(self, container: str) -> None:
        """A stop does it as well."""
        await self._ignoring({404, 409, 500}, "POST", f"/containers/{container}/unpause", timeout=10)  # 500: it is not paused

    async def remove(self, container: str) -> None:
        await self._ignoring({404, 409}, "DELETE", f"/containers/{container}", {"force": "true", "v": "true"}, timeout=600)

    async def containers(self, label: str) -> list[dict]:
        return await self._call("GET", "/containers/json", {"all": "true", "filters": {"label": [label]}})

    async def stats(self, container: str) -> dict:
        return await self._call("GET", f"/containers/{container}/stats", {"stream": "false", "one-shot": "true"}) or {}

    # Networks

    async def ensure_network(self, name: str, labels: dict[str, str]) -> None:
        try:
            await self._call("GET", f"/networks/{name}")
        except DockerError as exc:
            if exc.status != 404:
                raise
            # Containers of one network can't reach each other either (icc).
            await self._call("POST", "/networks/create", body={"Name": name, "Driver": "bridge", "Labels": labels, "Options": {"com.docker.network.bridge.enable_icc": "false"}})

    async def remove_network(self, name: str) -> None:
        await self._ignoring({403, 404, 409}, "DELETE", f"/networks/{name}")  # 403: another build is in it

    # Images

    async def image(self, name: str) -> dict | None:
        try:
            return await self._call("GET", f"/images/{name}/json")
        except DockerError as exc:
            if exc.status == 404:
                return None
            raise

    async def images(self) -> list[dict]:
        return await self._call("GET", "/images/json")

    async def pull(self, name: str) -> None:
        params = {"fromImage": name}
        if ":" not in name.rpartition("/")[2] and "@" not in name:
            params["tag"] = "latest"
        try:
            async with self._client.stream("POST", await self._version() + "/images/create", params=params, timeout=1800) as response:
                if response.status_code >= 400:
                    raise DockerError(response.status_code, _message((await response.aread()).decode(errors="replace")))
                async for line in response.aiter_lines():
                    if line.strip() and (error := json.loads(line).get("error")):
                        raise DockerError(500, str(error))
        except httpx.HTTPError as exc:
            raise DockerAway(f"Docker broke off: {exc or type(exc).__name__}") from exc

    async def commit(self, container: str, repo: str, tag: str) -> None:
        await self._call("POST", "/commit", {"container": container, "repo": repo, "tag": tag}, {}, timeout=1800)

    async def remove_image(self, name: str) -> None:
        await self._ignoring({404, 409}, "DELETE", f"/images/{name}", timeout=600)  # 409: a container still uses it

    async def _ignoring(self, statuses: set[int], method: str, path: str, params: dict | None = None, timeout: float = 120) -> None:
        try:
            await self._call(method, path, params, timeout=timeout)
        except DockerError as exc:
            if exc.status not in statuses:
                raise


def _message(text: str) -> str:
    try:
        return str(json.loads(text)["message"])[:1000]
    except (ValueError, KeyError, TypeError):
        return text[:1000]
