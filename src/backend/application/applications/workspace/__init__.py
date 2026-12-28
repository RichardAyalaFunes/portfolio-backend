"""Role workspace use cases: SaveWorkspace (the dashboard) and LogEvents (the agents)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from backend.application.applications.ports.application_repository import IJobApplicationRepository
from backend.application.applications.resolve import RoleResolver, identifier_of
from backend.domain.applications.entities.job_application import JobApplication
from backend.domain.applications.workspace import append_event, normalize_workspace
from backend.domain.shared.errors import InvalidValueError, NotFoundError
from backend.domain.applications.value_objects import ApplicationId


class SaveWorkspaceHandler:
    """Replace a role's workspace with what the dashboard sent (validated)."""

    def __init__(self, repository: IJobApplicationRepository) -> None:
        self._repository = repository

    async def execute(self, application_id: str, workspace: Any) -> JobApplication:
        try:
            app_id = ApplicationId.from_string(application_id)
        except Exception as exc:  # malformed id reads as not found
            raise NotFoundError(f"application {application_id} not found") from exc
        application = await self._repository.get(app_id)
        if application is None:
            raise NotFoundError(f"application {application_id} not found")
        application.set_workspace(normalize_workspace(workspace))
        await self._repository.save_workspace(application)
        return application


@dataclass(frozen=True)
class EventItem:
    text: str
    application_id: Optional[str] = None
    jd_url: Optional[str] = None
    kind: str = "note"
    src: str = "Claude"
    date: Optional[str] = None
    stage: Optional[str] = None
    artifact: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class LogEventsResponse:
    logged: int
    unmatched: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)


class LogEventsHandler:
    """The agents' write: append dated activity (and stage dates / artifacts) to roles.
    Resolves by application_id, then jd_url, like skill-match. One bad item never sinks
    the batch."""

    def __init__(self, repository: IJobApplicationRepository) -> None:
        self._repository = repository

    async def execute(self, items: list[EventItem]) -> LogEventsResponse:
        resolver = RoleResolver(await self._repository.list(include_archived=False))
        logged = 0
        unmatched: list[str] = []
        invalid: list[str] = []
        touched: dict[str, JobApplication] = {}
        for item in items:
            identifier = identifier_of(item.application_id, item.jd_url)
            application = resolver.resolve(application_id=item.application_id, jd_url=item.jd_url)
            if application is None:
                unmatched.append(identifier)
                continue
            application = touched.get(str(application.id), application)
            try:
                application.set_workspace(
                    append_event(
                        application.workspace,
                        text=item.text,
                        kind=item.kind,
                        src=item.src,
                        day=item.date,
                        stage=item.stage,
                        artifact=item.artifact,
                    )
                )
            except InvalidValueError as exc:
                invalid.append(f"{identifier}: {exc}")
                continue
            touched[str(application.id)] = application
            logged += 1
        for application in touched.values():
            await self._repository.save_workspace(application)
        return LogEventsResponse(logged=logged, unmatched=unmatched, invalid=invalid)
