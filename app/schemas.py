"""The shape the AI must return. Every item carries the transcript line numbers it came from."""
from typing import Literal, Optional

from pydantic import BaseModel, Field


class Decision(BaseModel):
    text: str
    source_lines: list[int]


class ActionItem(BaseModel):
    description: str = Field(description="What needs doing, imperative, specific")
    owner_name: Optional[str] = Field(description="Person who owns it, ONLY if stated or clearly self-assigned; else null")
    due_phrase: Optional[str] = Field(description="Exact words used for the deadline, e.g. 'by Friday', 'end of next week'; null if none said")
    existing_issue_key: Optional[str] = Field(description="Jira key if this is clearly the same work as an existing issue; else null")
    source_lines: list[int]


class RaidEntry(BaseModel):
    type: Literal["risk", "assumption", "issue", "dependency"]
    title: str
    description: str
    severity: Literal["low", "medium", "high"]
    owner_name: Optional[str]
    update_of_existing_id: Optional[int] = Field(description="id of the existing RAID entry this updates; null if new")
    proposed_status: Literal["open", "mitigating", "closed"]
    source_lines: list[int]


class ChangeRequest(BaseModel):
    request: str = Field(description="What was asked for")
    quote: str = Field(description="Verbatim words from the transcript that raised it")
    impact: str = Field(description="Likely impact on timeline/effort/scope; say 'unknown' if not discussed")
    source_lines: list[int]


class StatusUpdate(BaseModel):
    statement: str = Field(description="What was said about progress, paraphrased")
    issue_key: Optional[str] = Field(description="Best matching existing Jira issue key, or null if none fits")
    alternative_keys: list[str] = Field(description="Other plausible Jira keys, best first")
    proposed_status: Literal["To Do", "In Progress", "In Review", "Done", "Blocked"]
    match_confidence: float = Field(description="0.0-1.0: how sure you are the statement is about issue_key")
    reasoning: str
    source_lines: list[int]


class MeetingExtraction(BaseModel):
    summary: str = Field(description="3-6 sentence summary of the meeting")
    summary_lines: list[int]
    decisions: list[Decision]
    action_items: list[ActionItem]
    raid: list[RaidEntry]
    change_requests: list[ChangeRequest]
    status_updates: list[StatusUpdate]
