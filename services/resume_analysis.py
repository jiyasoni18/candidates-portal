"""
resume_analysis.py
------------------
Pipeline 2 (part A) — scores the parsed resume against a job description.

Input:  ResumeParsedData + JD text (str)
Output: ResumeReportData (alignment score, strengths, weaknesses, JD reference paragraph)

Note: question generation is handled separately in question_generation.py.
Both outputs come from the same LLM call; this module owns the prompt and
the shared call, then hands the raw response to question_generation.py.
"""
import json
import logging

from api.llm_client import call_openrouter
from schemas.questions import QuestionArraySchema
from schemas.resume import ResumeParsedData, ResumeReportData

logger = logging.getLogger(__name__)


def _build_prompt() -> str:  # exported for use by background_pipeline shim
    return (
        "You are an expert technical interviewer and resume analyst.\n"
        'You will receive a JSON object with two keys: "resume" (parsed resume data) '
        'and "jd_text" (job description text).\n\n'
        'Return ONLY a valid JSON object with exactly two top-level keys: '
        '"resume_report" and "questions". No markdown, no extra keys.\n\n'
        '"resume_report" must match this structure:\n'
        "{\n"
        '  "score": <integer 0-100 representing resume-to-JD alignment>,\n'
        '  "reference_to_jd": "<one paragraph summarising alignment with the JD>",\n'
        '  "strengths": ["<strength>", ...],\n'
        '  "weaknesses": ["<weakness>", ...]\n'
        "}\n\n"
        '"questions" must be an array of exactly 8 objects, each with:\n'
        "{\n"
        '  "id": <integer 1-8>,\n'
        '  "question": "<question text>",\n'
        '  "category": <one of: "opening", "experience", "rolefit", "behavioral", "situational", "closing">,\n'
        '  "expected_duration_seconds": <120 or 150>\n'
        "}\n\n"
        "QUESTION SEQUENCE RULES (strictly follow this narrative arc):\n"
        '- Q1: Warm introduction and high-level background sweep. Category: "opening". Duration: 120.\n'
        '- Q2-Q3: Resume-specific deep dives referencing actual projects, stack transitions, or tool '
        'selections from the candidate\'s resume. Category: "experience". Duration: 150.\n'
        '- Q4-Q6: Role alignment, work style, or situational context relative to the JD. '
        'Category: "rolefit" or "situational". Duration: 150.\n'
        '- Q7: Professional growth patterns and transition motivations. Category: "behavioral". Duration: 120.\n'
        '- Q8: Formal closing and personal reflection. Category: "closing". Duration: 120.\n\n'
        "PERSONALISATION RULE:\n"
        "- At least 4 of the 8 questions MUST directly name specific tools, repository names, "
        "or employer names extracted from the candidate's resume.\n\n"
        "TONE RULES:\n"
        '- Use a conversational and informal tone.\n'
        '- Frame questions with openers such as "So," or "I noticed".\n\n'
        "BANNED WORDS (never use these in any question):\n"
        "spearheaded, honed, leveraged, cross-functional, stakeholders, robust, deep dive.\n\n"
        "BANNED QUESTION TYPES (never generate these):\n"
        "- Conceptual definitions (e.g. 'What is X?')\n"
        "- Language or framework trivia\n"
        "- Direct coding queries (e.g. 'Write a function that...' or 'Explain the event loop')\n\n"
        "CONTENT RULE:\n"
        "Every question must prompt the candidate to narrate actual past scenarios, "
        "tools they used, or projects they built. Abstract or theoretical questions are forbidden."
    )


async def analyse_resume_against_jd(
    parsed_resume: ResumeParsedData,
    jd_text: str,
) -> tuple[ResumeReportData, QuestionArraySchema]:
    """Score the resume against the JD and generate 8 interview questions in one LLM call.

    Returns:
        report    — alignment score + strengths/weaknesses
        questions — 8 personalised interview questions
    """
    user_content = json.dumps({
        "resume": parsed_resume.model_dump(),
        "jd_text": jd_text,
    })
    raw_json = await call_openrouter(_build_prompt(), user_content)
    data = json.loads(raw_json)

    report = ResumeReportData.model_validate(data["resume_report"])
    questions = QuestionArraySchema.model_validate({"questions": data["questions"]})
    return report, questions
