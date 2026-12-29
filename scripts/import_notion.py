"""One-time import of Richard's Notion "Job Applications" tracker into the dashboard.

    python scripts/import_notion.py <export_dir> <path/to/.env> [--apply]

<export_dir> holds notion_rows.json (the database rows), bodies.json (page id -> page
body) and matches.json (notion url -> dashboard id or null). Without --apply it only
prints the plan. Re-runnable: a role that already carries `notion_import` in its
workspace is skipped, so nothing is imported twice.

Mapping
  Status Active / Stand-by -> Approved, applied (Stand-by also sets workspace.standby)
  Status Missed / Not even close / Role Closed -> stage Closed + workspace.outcome
  Stage (Applied .. Founder call) -> workspace.stage_dates; legacy stage Applied/Interviewing
  Last updates "dd/mm: text" lines -> dated activity entries
  Salary text -> workspace.money; Published -> links; Recruiter, asks and page body -> notes doc
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from postgrest import AsyncPostgrestClient  # noqa: E402

from backend.domain.applications import identity  # noqa: E402
from backend.domain.applications.entities.job_application import JobApplication  # noqa: E402
from backend.domain.applications.value_objects import ApplicationId, Stage, Status  # noqa: E402
from backend.domain.applications.workspace import STAGES, normalize_workspace  # noqa: E402
from backend.infrastructure.adapters.driven.supabase.application_repository import (  # noqa: E402
    SupabaseJobApplicationRepository,
)

NOTION_STAGE = {
    "Applied": "Applied",
    "Screening Call": "Screening",
    "Technical Interview": "Technical",
    "3rd Call": "3rd call",
    "+4th Call": "4th+ call",
    "Founder Call": "Founder call",
}
CLOSED = {"Missed": "Missed", "Not even close": "Not even close", "Role Closed": "Role closed"}


def load_env(path: Path) -> dict[str, str]:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"')
    return env


def clean(text: str | None) -> str:
    text = text or ""
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"\[([^\]]*)\]\(([^)]*)\)", r"\1 (\2)", text)
    text = re.sub(r"</?[a-z][^>]*>", "", text)
    return text.replace("\\|", "|").strip()


def day_of(iso: str) -> str:
    return iso[:10]


def parse_log(text: str | None, created: str) -> list[dict]:
    """'dd/mm: text' lines become dated entries; the year comes from when the page was made."""
    out = []
    base = date.fromisoformat(day_of(created))
    for raw in clean(text).splitlines():
        line = raw.strip().lstrip("-• ").strip()
        if not line:
            continue
        m = re.match(r"^(\d{1,2})/(\d{1,2})\s*[:\-–]?\s*(.*)$", line)
        when = created[:10]
        if m:
            d, mo = int(m.group(1)), int(m.group(2))
            year = base.year + (1 if mo < base.month - 1 else 0)
            try:
                when = date(year, mo, d).isoformat()
                line = m.group(3).strip() or line
            except ValueError:
                pass
        out.append({"date": when, "text": line, "src": "you", "kind": "note"})
    return out


def parse_money(text: str | None) -> dict:
    t = clean(text)
    money = {"offer": "", "want": "", "current": ""}
    if not t:
        return money
    found = False
    for label, key in (("offer|offerted|they offer|range", "offer"), ("desired", "want"), ("current", "current")):
        m = re.search(rf"(?im)^[ \t]*(?:{label})[ \t]*:[ \t]*(.*)$", t)
        if m and m.group(1).strip():
            money[key] = m.group(1).strip()
            found = True
    if not found and not re.search(r"(?i)desired|current", t):
        money["want"] = " ".join(t.split())
    return money


def body_blocks(body: str) -> list[dict]:
    blocks = []
    in_code = False
    for raw in (body or "").splitlines():
        if raw.strip().startswith("```"):
            in_code = not in_code
            continue
        line = clean(raw)
        if not line or line in ("<p />",):
            continue
        if in_code:
            blocks.append({"t": "code", "x": line})
        elif re.match(r"^#{1,3}\s", line):
            blocks.append({"t": "h", "x": line.lstrip("# ").strip()})
        elif re.match(r"^[-*]\s+\[[ xX]\]\s", line):
            blocks.append({"t": "todo", "x": line[5:].strip(), **({"done": True} if line[3] in "xX" else {})})
        elif re.match(r"^[-*]\s", line):
            blocks.append({"t": "li", "x": line[2:].strip()})
        elif re.match(r"^\d+\.\s", line):
            blocks.append({"t": "li", "x": re.sub(r"^\d+\.\s", "", line)})
        elif line.startswith(">"):
            blocks.append({"t": "q", "x": line.lstrip("> ").strip()})
        else:
            blocks.append({"t": "p", "x": line})
    return blocks


def split_name(row: dict) -> tuple[str, str]:
    name = clean(row.get("Name"))
    title, sep, after = name.partition("|")
    empresa = re.sub(r"^Acerca de\s+", "", clean(row.get("Empresa")).split("\n")[0].strip()).split(" | ")[0]
    if re.match(r"^\d{2}/\d{2}", empresa) or empresa in ("???", "-"):  # a log line typed into Empresa
        empresa = ""
    company = empresa or after.strip().strip("<>")
    m = re.search(r"\s+-?\s*at\s+(.+)$", title)
    if not company and m:
        company, title = m.group(1).strip(), title[: m.start()]
    return title.strip() or name, company or "Unknown"


def build(row: dict, body: str, existing_ws: dict) -> tuple[dict, Status, Stage]:
    created = row["ct"].replace(" ", "T")
    edited = row["et"].replace(" ", "T")
    notion_status = row.get("Status") or "Active"
    reached = NOTION_STAGE.get(row.get("Stage") or "", "Applied")

    ws = dict(existing_ws or {})
    # Drop the one TEST entry logged while checking the agent path.
    ws["activity"] = [e for e in ws.get("activity", []) if not str(e.get("text", "")).startswith("TEST auto-log")]
    ws["artifacts"] = [a for a in ws.get("artifacts", []) if not str(a.get("title", "")).startswith("TEST ")]
    log = parse_log(row.get("lu"), created)
    dates = dict(ws.get("stage_dates", {}))
    first_day = log[0]["date"] if log else created[:10]
    last_day = log[-1]["date"] if log else edited[:10]
    upto = STAGES.index(reached)
    for i, s in enumerate(STAGES[: upto + 1]):
        dates.setdefault(s, first_day if i == 0 else last_day)
    ws["stage_dates"] = dates

    ws["activity"] = [
        *log,
        *ws["activity"],
    ]
    money = parse_money(row.get("sal"))
    if any(money.values()):
        ws["money"] = {**(ws.get("money") or {}), **{k: v for k, v in money.items() if v}}
    if row.get("Published"):
        url = row["Published"]
        kind = "LinkedIn" if "linkedin.com" in url else "Portal"
        links = [l for l in ws.get("links", []) if l.get("url") != url]
        ws["links"] = [{"kind": kind, "url": url}, *links]

    blocks = list((ws.get("doc") or {}).get("blocks", []))
    recruiter = clean(row.get("Reclutador"))
    if recruiter and recruiter != "-":
        blocks += [{"t": "h", "x": "Recruiter"}, *({"t": "p", "x": l} for l in recruiter.splitlines() if l.strip())]
    asks = clean(row.get("Solicitan"))
    if asks:
        blocks += [{"t": "h", "x": "What they ask"}, *body_blocks(asks)]
    if body.strip():
        blocks += [{"t": "h", "x": "Notes from Notion"}, *body_blocks(body)]
    if row.get("Tag"):
        blocks.append({"t": "p", "x": f"Notion tag: {row['Tag']}"})
    blocks.append({"t": "p", "x": f"Notion page: {row['url']}"})
    ws["doc"] = {"blocks": blocks, "pages": (ws.get("doc") or {}).get("pages", [])}

    if notion_status in CLOSED:
        ws["outcome"] = CLOSED[notion_status]
        stage = Stage.CLOSED
    else:
        ws.pop("outcome", None)
        stage = Stage.INTERVIEWING if upto >= 1 else Stage.APPLIED
    if notion_status == "Stand-by":
        ws["standby"] = True
    ws["notion_import"] = row["url"]
    normalized = normalize_workspace(ws)
    normalized["notion_import"] = row["url"]
    return normalized, Status.APPROVED, stage


async def main() -> None:
    export = Path(sys.argv[1])
    env = load_env(Path(sys.argv[2]))
    apply = "--apply" in sys.argv
    rebuild = "--rebuild" in sys.argv  # redo imported roles from the pre-import backup
    backup_file = export / "dash_backup_before_notion.json"
    backup = {}
    if backup_file.exists():
        for r in json.loads(backup_file.read_text(encoding="utf-8")):
            w = r.get("workspace")
            backup[r["id"]] = json.loads(w) if isinstance(w, str) else (w or {})
    rows = json.loads((export / "notion_rows.json").read_text(encoding="utf-8"))
    bodies = json.loads((export / "bodies.json").read_text(encoding="utf-8"))
    matches = {m["notion"]: m["match"] for m in json.loads((export / "matches.json").read_text(encoding="utf-8"))}

    client = AsyncPostgrestClient(
        base_url=f"{env['SUPABASE_URL']}/rest/v1",
        headers={"apikey": env["SUPABASE_SECRET_KEY"], "Authorization": f"Bearer {env['SUPABASE_SECRET_KEY']}"},
    )
    repo = SupabaseJobApplicationRepository(client=client)
    used: set[str] = set()
    created = updated = skipped = 0
    for row in rows:
        page_id = row["url"].rsplit("/", 1)[1]
        body = bodies.get(page_id, "")
        target_id = matches.get(row["url"])
        if target_id in used:
            target_id = None  # two Notion pages matched one role: the second gets its own row
        prior = await client.from_("job_applications").select("id").eq("workspace->>notion_import", row["url"]).execute()
        if prior.data:
            target_id = prior.data[0]["id"]  # this page was imported before: same row
        app = await repo.get(ApplicationId.from_string(target_id)) if target_id else None
        if not app:
            title_, company_ = split_name(row)
            app = await repo.get_by_identity_key(identity.identity_key({"company": company_, "title": title_}))
            if app and str(app.id.value) in used:
                app = None
            target_id = str(app.id.value) if app else None
        base = app.workspace if app else {}
        if app and (app.workspace or {}).get("notion_import"):
            if not rebuild:
                skipped += 1
                used.add(target_id)
                continue
            base = backup.get(str(app.id.value), {})  # the workspace before the first import
        ws, status, stage = build(row, body, base)
        title, company = split_name(row)
        if app:
            used.add(target_id)
            print(f"UPDATE {app.company} | {app.title}: {app.status.value}/{app.application_stage.value} -> {status.value}/{stage.value}")
            if apply:
                app.set_status(status)
                app.set_stage(stage)
                if app.archived_at:
                    app.restore()
                await repo.update(app)
                app.set_workspace(ws)
                await repo.save_workspace(app)
            updated += 1
        else:
            print(f"CREATE {company} | {title}: {status.value}/{stage.value}")
            if apply:
                now = datetime.now(tz=timezone.utc)
                new = JobApplication(
                    id=ApplicationId.generate(),
                    identity_key=key if not await repo.get_by_identity_key(key := identity.identity_key({"company": company, "title": title})) else f"{key}::notion-{page_id[:8]}",
                    title=title,
                    company=company,
                    status=status,
                    application_stage=stage,
                    jd_url=row.get("Published"),
                    source="notion",
                    run_date=date.fromisoformat(row["ct"][:10]),
                    first_seen=date.fromisoformat(row["ct"][:10]),
                    last_seen=date.fromisoformat(row["et"][:10]),
                    tags=["yc"] if row.get("Tag") == "YC" else [],
                    reviewed_at=now,
                )
                saved = await repo.create(new)
                saved.set_workspace(ws)
                await repo.save_workspace(saved)
            created += 1
    print(f"\n{'APPLIED' if apply else 'DRY RUN'}: {updated} updated, {created} created, {skipped} already imported")


if __name__ == "__main__":
    asyncio.run(main())
