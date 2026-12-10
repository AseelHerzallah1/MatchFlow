from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import APITimeoutError, AuthenticationError, BadRequestError, RateLimitError

from brain.app import main as main_module
from brain.app.config import settings
from brain.app.models import (
    CandidateSkillEvidence,
    LearningPlanItem,
    LearningResource,
    MarketAnalysisResponse,
    MarketJobInput,
    MiniProject,
    WeeklyTask,
)
from brain.app.services.market_analyzer import (
    MarketAnalyzer,
    _BatchSkillExtraction,
    _EvidenceAssessmentBatch,
    _ExtractedJobSkills,
    _ExtractedSkill,
    _LearningPlanBatch,
    aggregate_skill_frequencies,
    call_with_retry,
    deduplicate_jobs,
    rank_learning_priorities,
)


def _make_job(text: str, url: str | None = None, title: str | None = None, company: str | None = None) -> MarketJobInput:
    padded = text if len(text) >= 40 else text + " " * (40 - len(text)) + "extra job details"
    return MarketJobInput(job_text=padded, job_url=url, title=title, company=company)


def _mock_completion(parsed_obj, prompt_tokens: int = 100, completion_tokens: int = 50):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed_obj))],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def test_deduplicate_jobs_by_url_and_text():
    jobs = [
        _make_job("Backend Python FastAPI Docker role in Tel Aviv", url="https://example.com/jobs/1/"),
        _make_job("Different text but same URL", url="HTTPS://EXAMPLE.COM/jobs/1"),
        _make_job("Junior Fullstack React TypeScript PostgreSQL engineer"),
        _make_job("Junior   Fullstack\nReact TypeScript   PostgreSQL engineer"),
        _make_job("Cloud DevOps Kubernetes Terraform AWS junior engineer", url="https://example.com/jobs/2"),
    ]

    unique, duplicates = deduplicate_jobs(jobs)

    assert len(unique) == 3
    assert duplicates == 2
    assert [j.job_id for j in unique] == ["job_1", "job_2", "job_3"]
    assert unique[0].job_url == "https://example.com/jobs/1/"


def test_aggregate_skill_frequencies_is_deterministic_and_dedupes_within_job():
    unique, _ = deduplicate_jobs(
        [
            _make_job("Job 1 text with Python and Docker and Kubernetes", url="https://ex.com/1", title="Backend", company="Acme"),
            _make_job("Job 2 text with Python and Docker", url="https://ex.com/2", title="Fullstack", company="Beta"),
            _make_job("Job 3 text with Kubernetes", url="https://ex.com/3", title="Platform", company="Gamma"),
        ]
    )

    extracted = [
        _ExtractedJobSkills(
            job_id="job_1",
            skills=[
                _ExtractedSkill(name="Python", requirement="required"),
                _ExtractedSkill(name="docker", requirement="preferred"),
                _ExtractedSkill(name="Docker", requirement="required"),  # upgrades preferred -> required
                _ExtractedSkill(name="Kubernetes", requirement="preferred"),
            ],
        ),
        _ExtractedJobSkills(
            job_id="job_2",
            skills=[
                _ExtractedSkill(name="Python", requirement="required"),
                _ExtractedSkill(name="Docker", requirement="preferred"),
            ],
        ),
        _ExtractedJobSkills(
            job_id="job_3",
            skills=[
                _ExtractedSkill(name="Kubernetes", requirement="required"),
            ],
        ),
    ]

    freqs = aggregate_skill_frequencies(unique, extracted)
    by_name = {f.skill.lower(): f for f in freqs}

    assert [f.skill for f in freqs] == ["Python", "Docker", "Kubernetes"]

    assert by_name["python"].total_jobs == 2
    assert by_name["python"].required_count == 2
    assert by_name["python"].preferred_count == 0
    assert by_name["python"].frequency_pct == 66.7

    assert by_name["docker"].total_jobs == 2
    assert by_name["docker"].required_count == 1
    assert by_name["docker"].preferred_count == 1
    assert len(by_name["docker"].source_jobs) == 2
    assert by_name["docker"].source_jobs[0].job_url == "https://ex.com/1"

    assert by_name["kubernetes"].total_jobs == 2
    assert by_name["kubernetes"].required_count == 1
    assert by_name["kubernetes"].preferred_count == 1


def test_rank_learning_priorities_uses_demand_and_gap():
    unique, _ = deduplicate_jobs(
        [
            _make_job("Job 1 Python Docker Kubernetes Terraform", url="https://ex.com/1"),
            _make_job("Job 2 Python Docker Kubernetes", url="https://ex.com/2"),
            _make_job("Job 3 Python Docker", url="https://ex.com/3"),
            _make_job("Job 4 Python", url="https://ex.com/4"),
        ]
    )
    extracted = [
        _ExtractedJobSkills(
            job_id="job_1",
            skills=[
                _ExtractedSkill(name="Python", requirement="required"),
                _ExtractedSkill(name="Docker", requirement="required"),
                _ExtractedSkill(name="Kubernetes", requirement="required"),
                _ExtractedSkill(name="Terraform", requirement="preferred"),
            ],
        ),
        _ExtractedJobSkills(
            job_id="job_2",
            skills=[
                _ExtractedSkill(name="Python", requirement="required"),
                _ExtractedSkill(name="Docker", requirement="required"),
                _ExtractedSkill(name="Kubernetes", requirement="required"),
            ],
        ),
        _ExtractedJobSkills(
            job_id="job_3",
            skills=[
                _ExtractedSkill(name="Python", requirement="required"),
                _ExtractedSkill(name="Docker", requirement="required"),
            ],
        ),
        _ExtractedJobSkills(
            job_id="job_4",
            skills=[_ExtractedSkill(name="Python", requirement="required")],
        ),
    ]
    freqs = aggregate_skill_frequencies(unique, extracted)
    evidence = [
        CandidateSkillEvidence(skill="Python", evidence_level="demonstrated", evidence_summary="Used across CV and GitHub."),
        CandidateSkillEvidence(skill="Docker", evidence_level="partial", evidence_summary="Mentioned once in coursework."),
        CandidateSkillEvidence(skill="Kubernetes", evidence_level="none", evidence_summary="No evidence found."),
        CandidateSkillEvidence(skill="Terraform", evidence_level="none", evidence_summary="No evidence found."),
    ]

    ranked = rank_learning_priorities(freqs, evidence, unique_jobs_count=4, max_priorities=3)

    assert len(ranked) == 3
    # Kubernetes: demand=50.0 * 1.0 = 50.0
    # Docker: demand=75.0 * 0.6 = 45.0
    # Terraform: demand=12.5 * 1.0 = 12.5
    # Python is demonstrated so excluded from top 3 gaps
    assert [p.skill for p in ranked] == ["Kubernetes", "Docker", "Terraform"]
    assert [p.rank for p in ranked] == [1, 2, 3]
    assert ranked[0].priority_score == 50.0
    assert ranked[1].priority_score == 45.0
    assert ranked[2].priority_score == 12.5


def test_call_with_retry_retries_transient_errors_and_succeeds():
    attempts = 0
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    resp = httpx.Response(429, request=req)

    def flaky():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RateLimitError("rate limited", response=resp, body=None)
        return "ok"

    sleeps: list[float] = []
    result = call_with_retry(flaky, max_attempts=3, base_delay=0.1, sleep_fn=sleeps.append)

    assert result == "ok"
    assert attempts == 3
    assert sleeps == [0.1, 0.2]


def test_call_with_retry_does_not_retry_auth_or_bad_request():
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")

    auth_attempts = 0

    def fail_auth():
        nonlocal auth_attempts
        auth_attempts += 1
        raise AuthenticationError("bad key", response=httpx.Response(401, request=req), body=None)

    with pytest.raises(AuthenticationError):
        call_with_retry(fail_auth, max_attempts=3, sleep_fn=lambda _: None)
    assert auth_attempts == 1

    bad_req_attempts = 0

    def fail_bad_request():
        nonlocal bad_req_attempts
        bad_req_attempts += 1
        raise BadRequestError("invalid payload", response=httpx.Response(400, request=req), body=None)

    with pytest.raises(BadRequestError):
        call_with_retry(fail_bad_request, max_attempts=3, sleep_fn=lambda _: None)
    assert bad_req_attempts == 1


def test_call_with_retry_stops_at_max_attempts_for_timeout():
    attempts = 0
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")

    def always_timeout():
        nonlocal attempts
        attempts += 1
        raise APITimeoutError(request=req)

    with pytest.raises(APITimeoutError):
        call_with_retry(always_timeout, max_attempts=3, sleep_fn=lambda _: None)
    assert attempts == 3


def test_market_analysis_endpoint_end_to_end(monkeypatch):
    mock_client = MagicMock()
    mock_client.beta.chat.completions.parse.side_effect = [
        _mock_completion(
            _BatchSkillExtraction(
                jobs=[
                    _ExtractedJobSkills(
                        job_id="job_1",
                        title="Junior Backend Engineer",
                        company="Acme",
                        skills=[
                            _ExtractedSkill(name="Python", requirement="required"),
                            _ExtractedSkill(name="Docker", requirement="required"),
                            _ExtractedSkill(name="Kubernetes", requirement="preferred"),
                        ],
                    ),
                    _ExtractedJobSkills(
                        job_id="job_2",
                        title="Junior Fullstack Engineer",
                        company="Beta",
                        skills=[
                            _ExtractedSkill(name="Python", requirement="required"),
                            _ExtractedSkill(name="Docker", requirement="required"),
                            _ExtractedSkill(name="TypeScript", requirement="required"),
                        ],
                    ),
                ]
            ),
            prompt_tokens=300,
            completion_tokens=120,
        ),
        _mock_completion(
            _EvidenceAssessmentBatch(
                evidence=[
                    CandidateSkillEvidence(skill="Python", evidence_level="demonstrated", evidence_summary="Used in FastAPI and CS projects."),
                    CandidateSkillEvidence(skill="Docker", evidence_level="none", evidence_summary="No Dockerfiles or container work found."),
                    CandidateSkillEvidence(skill="TypeScript", evidence_level="partial", evidence_summary="JavaScript shown, limited TypeScript."),
                    CandidateSkillEvidence(skill="Kubernetes", evidence_level="none", evidence_summary="No Kubernetes evidence found."),
                ]
            ),
            prompt_tokens=250,
            completion_tokens=100,
        ),
        _mock_completion(
            _LearningPlanBatch(
                learning_plan=[
                    LearningPlanItem(
                        skill="Docker",
                        topics=["Dockerfile best practices", "Multi-stage builds", "Docker Compose"],
                        resources=[
                            LearningResource(
                                title="Docker Official Get Started",
                                url="https://docs.docker.com/get-started/",
                                resource_type="docs",
                            )
                        ],
                        mini_project=MiniProject(
                            title="Containerize a FastAPI Service",
                            description="Package a FastAPI app with a multi-stage Dockerfile and Compose.",
                            deliverables=["Dockerfile", "docker-compose.yml", "README with run steps"],
                        ),
                    ),
                    LearningPlanItem(
                        skill="TypeScript",
                        topics=["Strict mode & types", "Generics", "Typed React components"],
                        resources=[
                            LearningResource(
                                title="TypeScript Handbook",
                                url="https://www.typescriptlang.org/docs/handbook/intro.html",
                                resource_type="docs",
                            )
                        ],
                        mini_project=MiniProject(
                            title="Typed Job Tracker UI",
                            description="Build a small strictly-typed React + TypeScript dashboard.",
                            deliverables=["Strict tsconfig", "Typed API client", "Unit tests"],
                        ),
                    ),
                ],
                weekly_task=WeeklyTask(
                    title="Containerize MatchFlow Brain locally",
                    skill="Docker",
                    description="Write a production-ready Dockerfile for the FastAPI backend and verify /health.",
                    estimated_hours=3.0,
                    success_criteria=["Image builds cleanly", "/health returns 200 inside container"],
                ),
            ),
            prompt_tokens=280,
            completion_tokens=200,
        ),
    ]

    monkeypatch.setattr(settings, "brain_api_key", "test-secret")
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(main_module, "market_analyzer", MarketAnalyzer(client=mock_client, model="gpt-4o-mini"))

    client = TestClient(main_module.app)

    # 1. Auth required
    unauth = client.post("/api/v1/market-analysis", json={"jobs": []})
    assert unauth.status_code == 401

    # 2. Validation rejects empty jobs
    invalid = client.post(
        "/api/v1/market-analysis",
        headers={"X-API-Key": "test-secret"},
        json={"jobs": []},
    )
    assert invalid.status_code == 422

    # 3. Valid batch with one duplicate URL
    payload = {
        "max_priorities": 2,
        "jobs": [
            {
                "job_text": "Junior Backend Engineer needed with Python, FastAPI, Docker, and optional Kubernetes experience.",
                "job_url": "https://jobs.example.com/1",
                "title": "Junior Backend Engineer",
                "company": "Acme",
            },
            {
                "job_text": "Duplicate of job 1 with trailing slash in URL so it should be deduplicated cleanly.",
                "job_url": "https://jobs.example.com/1/",
            },
            {
                "job_text": "Junior Fullstack Engineer needed with Python, TypeScript, and Docker experience in Tel Aviv.",
                "job_url": "https://jobs.example.com/2",
                "title": "Junior Fullstack Engineer",
                "company": "Beta",
            },
        ],
    }

    resp = client.post(
        "/api/v1/market-analysis",
        headers={"X-API-Key": "test-secret"},
        json=payload,
    )
    assert resp.status_code == 200

    parsed = MarketAnalysisResponse.model_validate(resp.json())
    assert parsed.unique_jobs_analyzed == 2
    assert parsed.duplicates_removed == 1
    assert len(parsed.market_skills) == 4
    assert len(parsed.candidate_evidence) == 4
    assert [p.skill for p in parsed.top_priorities] == ["Docker", "TypeScript"]
    assert len(parsed.learning_plan) == 2
    assert parsed.weekly_task.skill == "Docker"
    assert parsed.token_usage.calls == 3
    assert parsed.token_usage.prompt_tokens == 830
    assert parsed.token_usage.completion_tokens == 420
    assert parsed.token_usage.total_tokens == 1250
    assert parsed.token_usage.estimated_cost_usd > 0
