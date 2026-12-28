import pytest

from backend.domain.applications.workspace import append_event, normalize_workspace
from backend.domain.shared.errors import InvalidValueError


def test_normalize_drops_unknown_and_bad_values():
    ws = normalize_workspace(
        {
            "stage_dates": {"Applied": "2026-12-01", "Bogus": "2026-12-02", "Screening": "not a date"},
            "money": {"offer": "5,280", "extra": "x"},
            "links": [{"kind": "LinkedIn", "url": "https://x"}, {"kind": "??", "url": "u"}, "junk"],
            "activity": [{"date": "2026-12-01", "text": "Applied", "src": "robot"}, {"text": ""}],
            "doc": {"blocks": [{"t": "q", "x": "quote"}, {"t": "weird", "x": "p"}], "pages": [{"title": "", "blocks": []}]},
            "other": 1,
        }
    )
    assert ws["stage_dates"] == {"Applied": "2026-12-01"}
    assert ws["money"] == {"offer": "5,280", "want": "", "current": ""}
    assert [l["kind"] for l in ws["links"]] == ["LinkedIn", "Other"]
    assert len(ws["activity"]) == 1 and ws["activity"][0]["src"] == "you"
    assert [b["t"] for b in ws["doc"]["blocks"]] == ["q", "p"]
    assert ws["doc"]["pages"][0]["title"] == "Untitled"
    assert "other" not in ws


def test_normalize_rejects_non_object():
    with pytest.raises(InvalidValueError):
        normalize_workspace([])


def test_append_stage_fills_earlier_stages_and_logs():
    ws = append_event({}, text="Technical interview", stage="Technical", day="2026-12-09", src="you")
    assert ws["stage_dates"] == {"Applied": "2026-12-09", "Screening": "2026-12-09", "Technical": "2026-12-09"}
    assert ws["activity"][-1]["kind"] == "stage"


def test_append_artifact():
    ws = append_event({}, text="Email sent to the CTO", kind="email", src="Codex",
                      artifact={"kind": "Email", "title": "To the CTO", "state": "sent", "body": "Hi"})
    assert ws["artifacts"][0]["src"] == "Codex" and ws["artifacts"][0]["state"] == "sent"


def test_append_rejects_unknown_stage_and_empty_text():
    with pytest.raises(InvalidValueError):
        append_event({}, text="x", stage="Lunch")
    with pytest.raises(InvalidValueError):
        append_event({}, text="  ")
