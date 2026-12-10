import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Callable, Literal, TypeVar

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    OpenAI,
    PermissionDeniedError,
    RateLimitError,
)
from pydantic import BaseModel, Field

from brain.app.config import settings
from brain.app.models import (
    CandidateSkillEvidence,
    EvidenceLevel,
    JobSource,
    LearningPlanItem,
    LearningPriority,
    MarketAnalysisResponse,
    MarketJobInput,
    MarketSkillFrequency,
    SourceJobRef,
    TokenUsage,
    WeeklyTask,
)
from brain.app.prompts import (
    SYSTEM_EVIDENCE_ASSESSMENT,
    SYSTEM_EXTRACT_MARKET_SKILLS,
    SYSTEM_LEARNING_PLAN,
    USER_EVIDENCE_ASSESSMENT,
    USER_EXTRACT_MARKET_SKILLS,
    USER_LEARNING_PLAN,
)
from brain.app.services.analyzer import _estimate_cost_usd, _usage_from_completion

logger = logging.getLogger(__name__)

T = TypeVar("T")

GAP_WEIGHTS: dict[EvidenceLevel, float] = {
    "none": 1.0,
    "partial": 0.6,
    "demonstrated": 0.15,
}

_NON_RETRYABLE_ERRORS = (
    AuthenticationError,
    BadRequestError,
    PermissionDeniedError,
)

_TRANSIENT_ERRORS = (
    APIConnectionError,
    APITimeoutError,
    RateLimitError,
    InternalServerError,
)


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, _NON_RETRYABLE_ERRORS):
        return False
    if isinstance(exc, _TRANSIENT_ERRORS):
        return True
    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", 0) or 0
        return status in (408, 429) or status >= 500
    return False


def call_with_retry(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Execute an OpenAI call with bounded retries for transient errors only."""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if not _is_transient_error(exc) or attempt == max_attempts:
                raise
            last_exc = exc
            delay = base_delay * (2 ** (attempt - 1))
            logger.warning(
                "Transient OpenAI error on attempt %s/%s (%s); retrying in %.2fs",
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            sleep_fn(delay)
    assert last_exc is not None
    raise last_exc


@dataclass(frozen=True)
class UniqueJob:
    job_id: str
    job_text: str
    job_url: str | None
    title: str | None
    company: str | None
    source: JobSource


def _job_dedupe_key(job: MarketJobInput) -> str:
    url = (job.job_url or "").strip().lower().rstrip("/")
    if url:
        return f"url:{url}"
    normalized_text = " ".join(job.job_text.split()).lower()[:2000]
    digest = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()[:16]
    return f"txt:{digest}"


def deduplicate_jobs(jobs: list[MarketJobInput]) -> tuple[list[UniqueJob], int]:
    """Deduplicate jobs by normalized URL (if present) or normalized text hash."""
    seen: set[str] = set()
    unique: list[UniqueJob] = []
    duplicates = 0

    for job in jobs:
        key = _job_dedupe_key(job)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        unique.append(
            UniqueJob(
                job_id=f"job_{len(unique) + 1}",
                job_text=job.job_text.strip(),
                job_url=(job.job_url or "").strip() or None,
                title=(job.title or "").strip() or None,
                company=(job.company or "").strip() or None,
                source=job.source,
            )
        )

    return unique, duplicates


class _ExtractedSkill(BaseModel):
    name: str
    requirement: Literal["required", "preferred"] = "required"


class _ExtractedJobSkills(BaseModel):
    job_id: str
    title: str | None = None
    company: str | None = None
    skills: list[_ExtractedSkill] = Field(default_factory=list)


class _BatchSkillExtraction(BaseModel):
    jobs: list[_ExtractedJobSkills] = Field(default_factory=list)


class _EvidenceAssessmentBatch(BaseModel):
    evidence: list[CandidateSkillEvidence] = Field(default_factory=list)


class _LearningPlanBatch(BaseModel):
    learning_plan: list[LearningPlanItem] = Field(default_factory=list)
    weekly_task: WeeklyTask


def aggregate_skill_frequencies(
    unique_jobs: list[UniqueJob],
    extracted_jobs: list[_ExtractedJobSkills],
) -> list[MarketSkillFrequency]:
    """Deterministically count skill frequencies across unique jobs."""
    total_unique = len(unique_jobs)
    if total_unique == 0:
        return []

    jobs_by_id = {job.job_id: job for job in unique_jobs}
    display_name: dict[str, str] = {}
    per_skill_jobs: dict[str, dict[str, SourceJobRef]] = {}

    for extracted in extracted_jobs:
        job = jobs_by_id.get(extracted.job_id)
        if job is None:
            continue

        title = job.title or extracted.title
        company = job.company or extracted.company

        # Deduplicate skills within the same job; "required" takes precedence over "preferred"
        job_skill_reqs: dict[str, Literal["required", "preferred"]] = {}
        for sk in extracted.skills:
            cleaned = " ".join(sk.name.split()).strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in display_name or (display_name[key].islower() and not cleaned.islower()):
                display_name[key] = cleaned
            existing = job_skill_reqs.get(key)
            if existing is None or (existing == "preferred" and sk.requirement == "required"):
                job_skill_reqs[key] = sk.requirement

        for key, req in job_skill_reqs.items():
            per_skill_jobs.setdefault(key, {})[job.job_id] = SourceJobRef(
                job_id=job.job_id,
                title=title,
                company=company,
                job_url=job.job_url,
                requirement=req,
            )

    frequencies: list[MarketSkillFrequency] = []
    for key, refs_by_job in per_skill_jobs.items():
        refs = list(refs_by_job.values())
        total_jobs = len(refs)
        required_count = sum(1 for r in refs if r.requirement == "required")
        preferred_count = total_jobs - required_count
        frequency_pct = round((total_jobs / total_unique) * 100.0, 1)

        frequencies.append(
            MarketSkillFrequency(
                skill=display_name[key],
                total_jobs=total_jobs,
                required_count=required_count,
                preferred_count=preferred_count,
                frequency_pct=frequency_pct,
                source_jobs=refs,
            )
        )

    frequencies.sort(
        key=lambda item: (-item.total_jobs, -item.required_count, item.skill.lower())
    )
    return frequencies


def rank_learning_priorities(
    frequencies: list[MarketSkillFrequency],
    evidence: list[CandidateSkillEvidence],
    unique_jobs_count: int,
    max_priorities: int = 3,
) -> list[LearningPriority]:
    """Rank skills using an explainable demand-and-gap scoring formula.

    Formula:
      demand_score = ((required_count * 1.0 + preferred_count * 0.5) / unique_jobs_count) * 100
      priority_score = demand_score * gap_weight
    where gap_weight is 1.0 (none), 0.6 (partial), or 0.15 (demonstrated).
    """
    if not frequencies or unique_jobs_count <= 0:
        return []

    evidence_by_key = {e.skill.strip().lower(): e for e in evidence}
    scored: list[tuple[bool, LearningPriority]] = []

    for freq in frequencies:
        ev = evidence_by_key.get(freq.skill.strip().lower())
        level: EvidenceLevel = ev.evidence_level if ev else "none"
        gap_weight = GAP_WEIGHTS[level]
        demand_score = round(
            ((freq.required_count * 1.0 + freq.preferred_count * 0.5) / unique_jobs_count)
            * 100.0,
            1,
        )
        priority_score = round(demand_score * gap_weight, 1)

        gap_label = {
            "none": "no evidence found in CV or GitHub",
            "partial": "only partial evidence in CV or GitHub",
            "demonstrated": "already demonstrated in CV or GitHub",
        }[level]
        rationale = (
            f"Mentioned in {freq.total_jobs}/{unique_jobs_count} jobs "
            f"({freq.required_count} required, {freq.preferred_count} preferred); "
            f"{gap_label}."
        )

        is_gap = level in ("none", "partial")
        scored.append(
            (
                is_gap,
                LearningPriority(
                    skill=freq.skill,
                    rank=1,
                    priority_score=priority_score,
                    demand_score=demand_score,
                    gap_weight=gap_weight,
                    evidence_level=level,
                    total_jobs=freq.total_jobs,
                    required_count=freq.required_count,
                    preferred_count=freq.preferred_count,
                    rationale=rationale,
                ),
            )
        )

    # Prefer actual skill gaps (none/partial), then sort by priority_score descending
    scored.sort(
        key=lambda pair: (
            0 if pair[0] else 1,
            -pair[1].priority_score,
            -pair[1].required_count,
            -pair[1].total_jobs,
            pair[1].skill.lower(),
        )
    )

    top: list[LearningPriority] = []
    for idx, (_, item) in enumerate(scored[:max_priorities], start=1):
        top.append(item.model_copy(update={"rank": idx}))
    return top


class MarketAnalyzer:
    def __init__(self, client: OpenAI | None = None, model: str | None = None) -> None:
        self._client: OpenAI | None = client
        self.model = model or settings.openai_model

    @property
    def client(self) -> OpenAI:
        if self._client is None:
            if not settings.openai_api_key:
                raise RuntimeError("OPENAI_API_KEY not configured")
            self._client = OpenAI(api_key=settings.openai_api_key)
        return self._client

    def analyze_market(
        self,
        jobs: list[MarketJobInput],
        max_priorities: int = 3,
    ) -> MarketAnalysisResponse:
        unique_jobs, duplicates_removed = deduplicate_jobs(jobs)
        usage = TokenUsage()
        cv = settings.candidate_context

        extracted_jobs = self._extract_skills(unique_jobs, usage)
        frequencies = aggregate_skill_frequencies(unique_jobs, extracted_jobs)
        evidence = self._assess_evidence(cv, frequencies, usage)
        top_priorities = rank_learning_priorities(
            frequencies=frequencies,
            evidence=evidence,
            unique_jobs_count=len(unique_jobs),
            max_priorities=max_priorities,
        )
        learning_plan, weekly_task = self._generate_learning_plan(
            cv=cv,
            priorities=top_priorities,
            usage=usage,
        )

        usage.estimated_cost_usd = _estimate_cost_usd(
            usage.prompt_tokens, usage.completion_tokens
        )
        logger.info(
            "market_analysis unique_jobs=%s duplicates=%s skills=%s top=%s "
            "total_tokens=%s calls=%s est_usd=%s",
            len(unique_jobs),
            duplicates_removed,
            len(frequencies),
            [p.skill for p in top_priorities],
            usage.total_tokens,
            usage.calls,
            usage.estimated_cost_usd,
        )

        return MarketAnalysisResponse(
            unique_jobs_analyzed=len(unique_jobs),
            duplicates_removed=duplicates_removed,
            market_skills=frequencies,
            candidate_evidence=evidence,
            top_priorities=top_priorities,
            learning_plan=learning_plan,
            weekly_task=weekly_task,
            token_usage=usage,
        )

    def _parse(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_format: type[T],
        usage: TokenUsage,
    ) -> T:
        completion = call_with_retry(
            lambda: self.client.beta.chat.completions.parse(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format=response_format,
            )
        )
        p, c, t = _usage_from_completion(completion)
        usage.prompt_tokens += p
        usage.completion_tokens += c
        usage.total_tokens += t
        usage.calls += 1

        parsed = completion.choices[0].message.parsed
        if parsed is None:
            raise RuntimeError("Model returned empty structured output")
        return parsed

    def _extract_skills(
        self,
        unique_jobs: list[UniqueJob],
        usage: TokenUsage,
    ) -> list[_ExtractedJobSkills]:
        blocks: list[str] = []
        for job in unique_jobs:
            header = f"### {job.job_id}"
            meta = []
            if job.title:
                meta.append(f"Title: {job.title}")
            if job.company:
                meta.append(f"Company: {job.company}")
            if job.job_url:
                meta.append(f"URL: {job.job_url}")
            meta_line = (" | ".join(meta) + "\n") if meta else ""
            blocks.append(f"{header}\n{meta_line}{job.job_text[:3500]}")

        parsed = self._parse(
            system_prompt=SYSTEM_EXTRACT_MARKET_SKILLS,
            user_prompt=USER_EXTRACT_MARKET_SKILLS.format(
                jobs_block="\n\n---\n\n".join(blocks)
            ),
            response_format=_BatchSkillExtraction,
            usage=usage,
        )
        return parsed.jobs

    def _assess_evidence(
        self,
        cv: str,
        frequencies: list[MarketSkillFrequency],
        usage: TokenUsage,
    ) -> list[CandidateSkillEvidence]:
        if not frequencies:
            return []

        skills_list = "\n".join(f"- {f.skill}" for f in frequencies)
        parsed = self._parse(
            system_prompt=SYSTEM_EVIDENCE_ASSESSMENT,
            user_prompt=USER_EVIDENCE_ASSESSMENT.format(
                cv=cv,
                skills_list=skills_list,
            ),
            response_format=_EvidenceAssessmentBatch,
            usage=usage,
        )

        by_key = {e.skill.strip().lower(): e for e in parsed.evidence}
        ordered: list[CandidateSkillEvidence] = []
        for freq in frequencies:
            ev = by_key.get(freq.skill.strip().lower())
            if ev is not None:
                ordered.append(
                    CandidateSkillEvidence(
                        skill=freq.skill,
                        evidence_level=ev.evidence_level,
                        evidence_summary=ev.evidence_summary,
                    )
                )
            else:
                ordered.append(
                    CandidateSkillEvidence(
                        skill=freq.skill,
                        evidence_level="none",
                        evidence_summary="No evidence found in CV or GitHub.",
                    )
                )
        return ordered

    def _generate_learning_plan(
        self,
        cv: str,
        priorities: list[LearningPriority],
        usage: TokenUsage,
    ) -> tuple[list[LearningPlanItem], WeeklyTask]:
        priorities_block = "\n".join(
            f"{p.rank}. {p.skill} — priority_score={p.priority_score}, "
            f"evidence={p.evidence_level}, {p.rationale}"
            for p in priorities
        )
        parsed = self._parse(
            system_prompt=SYSTEM_LEARNING_PLAN,
            user_prompt=USER_LEARNING_PLAN.format(
                cv=cv[:3000],
                priorities_block=priorities_block or "No specific gaps identified.",
            ),
            response_format=_LearningPlanBatch,
            usage=usage,
        )
        return parsed.learning_plan, parsed.weekly_task
