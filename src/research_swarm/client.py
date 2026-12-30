"""Authenticated HTTP and local clients for campaign state."""

from __future__ import annotations

import asyncio
import hashlib
import os
import ssl
from collections.abc import Mapping
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import quote

import httpx

from research_swarm.api.campaign import submit_candidate as submit_local_candidate
from research_swarm.swarm.canonical import strict_json_loads
from research_swarm.swarm.endpoints import controller_url
from research_swarm.swarm.private_files import (
    campaign_database,
    default_state_directory,
    replace_private,
)
from research_swarm.swarm.records import new_id
from research_swarm.swarm.report import CampaignReader


class ResearchClient:
    def __init__(self, reader: CampaignReader | httpx.Client) -> None:
        self.reader = reader

    @classmethod
    def local(
        cls, state_dir: Path | None = None, *, token_path: Path | None = None
    ) -> ResearchClient:
        if token_path is not None:
            raise ValueError("Local campaign reads use filesystem access")
        return cls(CampaignReader(campaign_database(state_dir or default_state_directory())))

    @classmethod
    def connect(
        cls, url: str, token: str, *, timeout: float = 30, tls: ssl.SSLContext | None = None
    ) -> ResearchClient:
        if tls is not None and (tls.verify_mode != ssl.CERT_REQUIRED or not tls.check_hostname):
            raise ValueError("TLS context must verify certificates and hostnames")
        return cls(
            httpx.Client(
                base_url=controller_url(url),
                headers={"Authorization": "Bearer " + token},
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                verify=tls or True,
            )
        )

    @staticmethod
    def _request(
        http: httpx.Client,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int | float] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if params is not None:
            kwargs["params"] = params
        if json_body is not None:
            kwargs["json"] = dict(json_body)
        with http.stream(method, path, **kwargs) as response:
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_bytes(64 * 1024):
                if len(content) + len(chunk) > 32 * 1024 * 1024:
                    raise ValueError("Campaign response exceeds its size limit")
                content.extend(chunk)
        payload = strict_json_loads(bytes(content))
        if not isinstance(payload, dict):
            raise ValueError("Expected a campaign response object")
        return payload

    @classmethod
    def _get(
        cls, http: httpx.Client, path: str, **params: str | int | float | None
    ) -> dict[str, Any]:
        query = {key: value for key, value in params.items() if value is not None}
        return cls._request(http, "GET", path, params=query)

    @classmethod
    def _post(
        cls,
        http: httpx.Client,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if json_body is not None:
            kwargs["json"] = dict(json_body)
        if headers is not None:
            kwargs["headers"] = dict(headers)
        with http.stream("POST", path, **kwargs) as response:
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_bytes(64 * 1024):
                if len(content) + len(chunk) > 32 * 1024 * 1024:
                    raise ValueError("Campaign response exceeds its size limit")
                content.extend(chunk)
        payload = strict_json_loads(bytes(content))
        if not isinstance(payload, dict):
            raise ValueError("Expected a campaign response object")
        return payload

    def _http(self) -> httpx.Client:
        if not isinstance(self.reader, httpx.Client):
            raise ValueError("Shared service operations require an HTTP controller client")
        return self.reader

    @staticmethod
    def _project_campaign_path(project_id: str, campaign_id: str, suffix: str = "") -> str:
        base = f"v1/projects/{quote(project_id, safe='')}/campaigns/{quote(campaign_id, safe='')}"
        return f"{base}/{suffix}" if suffix else base

    def campaigns(self, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        if isinstance(self.reader, CampaignReader):
            return self.reader.campaigns(cursor, limit)
        return self._get(self.reader, "v1/campaigns", cursor=cursor, limit=limit)

    def snapshot(self, campaign_id: str) -> dict[str, Any]:
        if isinstance(self.reader, CampaignReader):
            return self.reader.snapshot(campaign_id)
        return self._get(self.reader, f"v1/campaigns/{quote(campaign_id, safe='')}/snapshot")

    def budget(self, campaign_id: str) -> dict[str, Any]:
        if isinstance(self.reader, CampaignReader):
            return self.reader.budget(campaign_id)
        return self._get(self.reader, f"v1/campaigns/{quote(campaign_id, safe='')}/budget")

    def trials(self, campaign_id: str) -> dict[str, Any]:
        if isinstance(self.reader, CampaignReader):
            return self.reader.trials(campaign_id)
        return self._get(self.reader, f"v1/campaigns/{quote(campaign_id, safe='')}/trials")

    def submit_candidate(self, campaign_id: str, candidate: Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(self.reader, CampaignReader):
            return submit_local_candidate(self.reader.database, campaign_id, candidate)
        return self._post(
            self.reader,
            f"v1/campaigns/{quote(campaign_id, safe='')}/candidates",
            json_body=candidate,
        )

    def events(
        self, *, after: int = 0, limit: int = 100, campaign_id: str | None = None
    ) -> dict[str, Any]:
        if isinstance(self.reader, CampaignReader):
            return self.reader.events(after, limit, campaign_id)
        return self._get(
            self.reader, "v1/events", after=after, limit=limit, campaign_id=campaign_id
        )

    def project_info(self, project_id: str) -> dict[str, Any]:
        return self._get(self._http(), f"v1/projects/{quote(project_id, safe='')}")

    def create_campaign(
        self,
        project_id: str,
        request: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._post(
            self._http(),
            f"v1/projects/{quote(project_id, safe='')}/campaigns",
            json_body=request,
            headers=headers,
        )

    def project_campaigns(
        self, project_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        return self._get(
            self._http(),
            f"v1/projects/{quote(project_id, safe='')}/campaigns",
            cursor=cursor,
            limit=limit,
        )

    def campaign_status(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._get(self._http(), self._project_campaign_path(project_id, campaign_id))

    def start_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._post(
            self._http(), self._project_campaign_path(project_id, campaign_id, "start")
        )

    def pause_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._post(
            self._http(), self._project_campaign_path(project_id, campaign_id, "pause")
        )

    def extend_campaign(
        self, project_id: str, campaign_id: str, request: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self._post(
            self._http(),
            self._project_campaign_path(project_id, campaign_id, "extend"),
            json_body=request,
        )

    def resume_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._post(
            self._http(), self._project_campaign_path(project_id, campaign_id, "resume")
        )

    def cancel_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._post(
            self._http(), self._project_campaign_path(project_id, campaign_id, "cancel")
        )

    def project_snapshot(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._get(
            self._http(), self._project_campaign_path(project_id, campaign_id, "snapshot")
        )

    def project_budget(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._get(
            self._http(), self._project_campaign_path(project_id, campaign_id, "budget")
        )

    def project_trials(
        self,
        project_id: str,
        campaign_id: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        q: str | None = None,
        status: str | None = None,
        fidelity: float | None = None,
    ) -> dict[str, Any]:
        return self._get(
            self._http(),
            self._project_campaign_path(project_id, campaign_id, "trials"),
            cursor=cursor,
            limit=limit,
            q=q,
            status=status,
            fidelity=fidelity,
        )

    def project_events(
        self,
        project_id: str,
        campaign_id: str,
        *,
        after: int = 0,
        campaign_after: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self._get(
            self._http(),
            self._project_campaign_path(project_id, campaign_id, "events"),
            after=after,
            campaign_after=campaign_after,
            limit=limit,
        )

    def submit_project_candidate(
        self, project_id: str, campaign_id: str, candidate: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self._post(
            self._http(),
            self._project_campaign_path(project_id, campaign_id, "candidates"),
            json_body=candidate,
        )

    def campaign_result(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._get(
            self._http(), self._project_campaign_path(project_id, campaign_id, "result")
        )

    def campaign_artifacts(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return self._get(
            self._http(), self._project_campaign_path(project_id, campaign_id, "artifacts")
        )

    def download_campaign_artifact(
        self,
        project_id: str,
        campaign_id: str,
        artifact_id: str,
        destination: Path,
        *,
        max_bytes: int = 32 * 1024 * 1024,
    ) -> dict[str, Any]:
        target = destination.expanduser().absolute()
        if target.exists():
            raise FileExistsError(target)
        path = self._project_campaign_path(
            project_id, campaign_id, f"artifacts/{quote(artifact_id, safe='')}"
        )
        staged = target.with_name(f"{target.name}.{new_id()}.pending")
        digest = hashlib.sha256()
        size = 0
        expected_sha: str | None = None
        media_type: str | None = None
        try:
            with self._http().stream("GET", path) as response:
                response.raise_for_status()
                expected_sha = response.headers.get("X-Artifact-SHA256")
                media_type = response.headers.get("content-type")
                fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    for chunk in response.iter_bytes(64 * 1024):
                        size += len(chunk)
                        if size > max_bytes:
                            raise ValueError("Downloaded artifact exceeds its size limit")
                        digest.update(chunk)
                        stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
            raw_sha = digest.hexdigest()
            canonical_sha = f"sha256:{raw_sha}"
            if expected_sha is None or expected_sha != canonical_sha:
                raise ValueError("Downloaded artifact SHA-256 does not match response header")
            replace_private(staged, target)
            return {
                "artifact_id": artifact_id,
                "sha256": raw_sha,
                "digest": canonical_sha,
                "size_bytes": size,
                "media_type": media_type,
                "destination": str(target),
            }
        finally:
            staged.unlink(missing_ok=True)

    def close(self) -> None:
        if isinstance(self.reader, httpx.Client):
            self.reader.close()

    def __enter__(self) -> ResearchClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class AsyncResearchClient:
    def __init__(self, client: ResearchClient) -> None:
        self.client = client

    @classmethod
    def local(
        cls, state_dir: Path | None = None, *, token_path: Path | None = None
    ) -> AsyncResearchClient:
        return cls(ResearchClient.local(state_dir, token_path=token_path))

    @classmethod
    def connect(cls, url: str, token: str) -> AsyncResearchClient:
        return cls(ResearchClient.connect(url, token))

    async def campaigns(self, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.campaigns, cursor, limit)

    async def snapshot(self, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.snapshot, campaign_id)

    async def budget(self, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.budget, campaign_id)

    async def trials(self, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.trials, campaign_id)

    async def submit_candidate(
        self, campaign_id: str, candidate: Mapping[str, Any]
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.submit_candidate, campaign_id, candidate)

    async def events(
        self, *, after: int = 0, limit: int = 100, campaign_id: str | None = None
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.events, after=after, limit=limit, campaign_id=campaign_id
        )

    async def project_info(self, project_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.project_info, project_id)

    async def create_campaign(
        self,
        project_id: str,
        request: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.create_campaign, project_id, request, idempotency_key=idempotency_key
        )

    async def project_campaigns(
        self, project_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.project_campaigns, project_id, cursor=cursor, limit=limit
        )

    async def campaign_status(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.campaign_status, project_id, campaign_id)

    async def start_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.start_campaign, project_id, campaign_id)

    async def pause_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.pause_campaign, project_id, campaign_id)

    async def extend_campaign(
        self, project_id: str, campaign_id: str, request: Mapping[str, Any]
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.extend_campaign, project_id, campaign_id, request
        )

    async def resume_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.resume_campaign, project_id, campaign_id)

    async def cancel_campaign(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.cancel_campaign, project_id, campaign_id)

    async def project_snapshot(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.project_snapshot, project_id, campaign_id)

    async def project_budget(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.project_budget, project_id, campaign_id)

    async def project_trials(
        self,
        project_id: str,
        campaign_id: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        q: str | None = None,
        status: str | None = None,
        fidelity: float | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.project_trials,
            project_id,
            campaign_id,
            cursor=cursor,
            limit=limit,
            q=q,
            status=status,
            fidelity=fidelity,
        )

    async def project_events(
        self,
        project_id: str,
        campaign_id: str,
        *,
        after: int = 0,
        campaign_after: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.project_events,
            project_id,
            campaign_id,
            after=after,
            campaign_after=campaign_after,
            limit=limit,
        )

    async def submit_project_candidate(
        self, project_id: str, campaign_id: str, candidate: Mapping[str, Any]
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.submit_project_candidate, project_id, campaign_id, candidate
        )

    async def campaign_result(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.campaign_result, project_id, campaign_id)

    async def campaign_artifacts(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.client.campaign_artifacts, project_id, campaign_id)

    async def download_campaign_artifact(
        self, project_id: str, campaign_id: str, artifact_id: str, destination: Path
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.client.download_campaign_artifact,
            project_id,
            campaign_id,
            artifact_id,
            destination,
        )

    async def __aenter__(self) -> AsyncResearchClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await asyncio.to_thread(self.client.close)
