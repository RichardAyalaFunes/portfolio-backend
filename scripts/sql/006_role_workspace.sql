-- Role workspace: stage reached with dates, salary (offer/want/current), typed links, a dated
-- activity log, artifacts made for the role (CV, form answers, emails, messages) and the
-- Notion-style notes doc with sub-pages. Applied the same way as 001. Idempotent, additive only.
-- Written only by PUT /api/dashboard/applications/{id}/workspace (dashboard) and
-- POST /api/dashboard/events (agents, X-Ingest-Key); shape in domain/applications/workspace.py.

alter table public.job_applications
    add column if not exists workspace jsonb not null default '{}'::jsonb;

comment on column public.job_applications.workspace is
    'Role workspace: {stage_dates, money, links, activity, artifacts, doc}. See domain/applications/workspace.py.';
