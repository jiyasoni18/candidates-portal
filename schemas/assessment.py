from typing import Dict, List
from pydantic import BaseModel, Field


class DimensionScoreCard(BaseModel):
    score: int = Field(..., ge=0, le=100)
    max_score: int = 100
    label: str
    verdict: str
    evidence: str
    strengths: List[str] = Field(default_factory=list)
    gaps: List[str] = Field(default_factory=list)


class InterviewAssessmentSchema(BaseModel):
    overall_score: int = Field(..., ge=0, le=100)
    practice_verdict: str
    summary: str
    dimension_scores: Dict[str, DimensionScoreCard]
    overall_strengths: List[str]
    overall_gaps: List[str]
    technical_round_probes: List[str] = Field(default_factory=list)
    turns_analyzed: int
    completion_ratio: float = Field(..., ge=0.0, le=1.0)
