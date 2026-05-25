from typing import List, Literal

from pydantic import BaseModel, Field


class GeneratedQuestionItem(BaseModel):
    id: int
    question: str
    category: Literal["opening", "experience", "rolefit", "behavioral", "situational", "closing"]
    expected_duration_seconds: int = 120


class QuestionArraySchema(BaseModel):
    questions: List[GeneratedQuestionItem] = Field(..., min_length=8, max_length=8)
