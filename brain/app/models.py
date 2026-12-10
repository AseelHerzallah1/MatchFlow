from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class JobSource(str, Enum):
    rss = "rss"
    telegram = "telegram"
    manual = "manual"
    scraper = "scraper"
    form = "form"


class AnalyzeRequest(BaseModel):
    job_text: str = Field(..., min_length=40, description="Raw job posting text")
    job_url: str | None = None
    source: JobSource = JobSource.manual


class JobEntities(BaseModel):
    company: str
    title: str
    technologies: list[str] = Field(default_factory=list)
    years_experience_required: float | None = Field(
        None, description="Minimum years if stated; null if unclear"
    )
    location: str | None = None
    employment_type: str | None = None


class MatchResult(BaseModel):
    score: int = Field(..., ge=1, le=100)
    summary_en: str = Field(..., description="2-3 sentence fit explanation in English")
    summary_he: str = Field(..., description="Same explanation in Hebrew")
    strengths: list[str] = Field(default_factory=list, max_length=5)
    gaps: list[str] = Field(default_factory=list, max_length=5)


class CoverLetter(BaseModel):
    subject_line: str
    body_en: str
    body_he: str


class TokenUsage(BaseModel):
    """OpenAI token accounting for one analyze/pipeline run."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0
    cover_letter_generated: bool = False
    estimated_cost_usd: float = 0.0


class AnalyzeResponse(BaseModel):
    entities: JobEntities
    match: MatchResult
    cover_letter: CoverLetter | None = None
    should_alert: bool
    alert_threshold: int
    job_url: str | None = None
    source: JobSource
    dedupe_key: str | None = None
    token_usage: TokenUsage | None = None


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    cv_loaded: bool
    github_loaded: bool
    github_username: str
    model: str


# --- Market Analysis (Phase 1) ---


class MarketJobInput(BaseModel):
    job_text: str = Field(..., min_length=40, description="Raw job posting text")
    job_url: str | None = None
    title: str | None = None
    company: str | None = None
    source: JobSource = JobSource.manual


class MarketAnalysisRequest(BaseModel):
    jobs: list[MarketJobInput] = Field(
        ...,
        min_length=1,
        max_length=25,
        description="Batch of job postings to analyze (typically 5-10)",
    )
    max_priorities: int = Field(
        default=3,
        ge=2,
        le=3,
        description="Number of top learning priorities to generate plans for (2-3)",
    )


class SourceJobRef(BaseModel):
    job_id: str
    title: str | None = None
    company: str | None = None
    job_url: str | None = None
    requirement: Literal["required", "preferred"]


class MarketSkillFrequency(BaseModel):
    skill: str
    total_jobs: int = Field(..., ge=1)
    required_count: int = Field(..., ge=0)
    preferred_count: int = Field(..., ge=0)
    frequency_pct: float = Field(..., ge=0.0, le=100.0)
    source_jobs: list[SourceJobRef] = Field(default_factory=list)


EvidenceLevel = Literal["demonstrated", "partial", "none"]


class CandidateSkillEvidence(BaseModel):
    skill: str
    evidence_level: EvidenceLevel
    evidence_summary: str


class LearningPriority(BaseModel):
    skill: str
    rank: int = Field(..., ge=1)
    priority_score: float = Field(..., ge=0.0, le=100.0)
    demand_score: float = Field(..., ge=0.0, le=100.0)
    gap_weight: float = Field(..., ge=0.0, le=1.0)
    evidence_level: EvidenceLevel
    total_jobs: int = Field(..., ge=1)
    required_count: int = Field(..., ge=0)
    preferred_count: int = Field(..., ge=0)
    rationale: str


class LearningResource(BaseModel):
    title: str
    url: str
    resource_type: Literal["docs", "course", "tutorial", "book", "video"]


class MiniProject(BaseModel):
    title: str
    description: str
    deliverables: list[str] = Field(default_factory=list)


class LearningPlanItem(BaseModel):
    skill: str
    topics: list[str] = Field(default_factory=list)
    resources: list[LearningResource] = Field(default_factory=list)
    mini_project: MiniProject


class WeeklyTask(BaseModel):
    title: str
    skill: str
    description: str
    estimated_hours: float = Field(..., gt=0, le=20)
    success_criteria: list[str] = Field(default_factory=list)


class MarketAnalysisResponse(BaseModel):
    unique_jobs_analyzed: int = Field(..., ge=1)
    duplicates_removed: int = Field(..., ge=0)
    market_skills: list[MarketSkillFrequency] = Field(default_factory=list)
    candidate_evidence: list[CandidateSkillEvidence] = Field(default_factory=list)
    top_priorities: list[LearningPriority] = Field(default_factory=list)
    learning_plan: list[LearningPlanItem] = Field(default_factory=list)
    weekly_task: WeeklyTask
    token_usage: TokenUsage
