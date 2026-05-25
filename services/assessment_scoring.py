"""
assessment_scoring.py
---------------------
Pipeline 3 (part A) — builds the grading prompt and applies the server-side
scoring math after the LLM returns dimension scores.

Responsibilities:
  - Build the grading system prompt
  - Compute the weighted overall score from dimension scores
  - Map the final score to a human-readable verdict label
"""
import json
import logging

logger = logging.getLogger(__name__)

# Dimension weights must sum to 1.0
DIMENSION_WEIGHTS: dict[str, float] = {
    "technical": 0.50,      # Technical Familiarity
    "role_alignment": 0.20, # Role Alignment
    "communication": 0.20,  # Communication Skills
    "presence": 0.10,       # Presence & Engagement
}


def build_grading_prompt(
    jd_text: str,
    resume_parsed: dict,
    transcript: list[dict],
) -> tuple[str, str]:
    """Return (system_prompt, user_content) ready to pass to call_openrouter."""
    system_prompt = (
        "You are an expert technical interview evaluator.\n"
        "You will receive a JSON object with keys: 'jd_text', 'resume', and 'transcript'.\n\n"
        "Score the candidate across EXACTLY 4 dimensions using these keys and weights:\n"
        "  - 'technical'       (Technical Familiarity)   weight: 0.50\n"
        "  - 'role_alignment'  (Role Alignment)           weight: 0.20\n"
        "  - 'communication'   (Communication Skills)     weight: 0.20\n"
        "  - 'presence'        (Presence & Engagement)    weight: 0.10\n\n"
        "Return ONLY a valid JSON object — no markdown, no extra keys — with this exact structure:\n"
        "{\n"
        '  "summary": "<narrative summary of the interview>",\n'
        '  "dimension_scores": {\n'
        '    "technical":      {"score": <0-100>, "max_score": 100, "label": "Technical Familiarity", '
        '"verdict": "<string>", "evidence": "<string>", "strengths": [...], "gaps": [...]},\n'
        '    "role_alignment": {"score": <0-100>, "max_score": 100, "label": "Role Alignment", '
        '"verdict": "<string>", "evidence": "<string>", "strengths": [...], "gaps": [...]},\n'
        '    "communication":  {"score": <0-100>, "max_score": 100, "label": "Communication Skills", '
        '"verdict": "<string>", "evidence": "<string>", "strengths": [...], "gaps": [...]},\n'
        '    "presence":       {"score": <0-100>, "max_score": 100, "label": "Presence & Engagement", '
        '"verdict": "<string>", "evidence": "<string>", "strengths": [...], "gaps": [...]}\n'
        "  },\n"
        '  "overall_strengths": ["<strength>", ...],\n'
        '  "overall_gaps": ["<gap>", ...],\n'
        '  "technical_round_probes": ["<probe 1>", "<probe 2>", "<probe 3>"],\n'
        '  "turns_analyzed": <total number of transcript turns>,\n'
        '  "overall_score": 0,\n'
        '  "completion_ratio": 0.0,\n'
        '  "practice_verdict": ""\n'
        "}\n\n"
        "RULES:\n"
        "1. For 'technical' dimension: adjust strictness based on the experience level in the resume. "
        "The 'gaps' array MUST only contain skills or tools that were explicitly discussed in the transcript. "
        "Do NOT flag skills from the JD that the candidate never mentioned.\n"
        "2. 'technical_round_probes' MUST contain EXACTLY 3 strings. Each probe must be a deep-dive "
        "engineering topic drawn strictly from subjects the candidate discussed in the transcript. "
        "Do NOT generate generic or off-topic engineering questions.\n"
        "3. Set 'overall_score' to 0, 'completion_ratio' to 0.0, and 'practice_verdict' to '' — "
        "these are computed server-side and will be overwritten.\n"
        "4. All scores must be integers in the range 0–100.\n"
        "5. Output must be valid JSON parseable without any pre-processing."
    )

    user_content = json.dumps({
        "jd_text": jd_text,
        "resume": resume_parsed,
        "transcript": transcript,
    })

    return system_prompt, user_content


def compute_final_score(dimension_scores: dict, completion_ratio: float) -> int:
    """Apply weighted scoring math and clamp the result to 0–100.

    final_score = round( sum(dimension_score * weight) * completion_ratio )
    """
    weighted_raw = sum(
        dimension_scores[k].score * w
        for k, w in DIMENSION_WEIGHTS.items()
        if k in dimension_scores
    )
    return max(0, min(100, round(weighted_raw * completion_ratio)))


def map_verdict(score: int) -> str:
    """Map a 0–100 overall score to a human-readable alignment label."""
    if score >= 80:
        return "High Alignment"
    if score >= 68:
        return "Strong Alignment"
    if score >= 52:
        return "Moderate Alignment"
    return "Emerging Alignment"


def count_candidate_turns(transcript: list[dict]) -> int:
    """Count how many transcript turns belong to the candidate (non-empty text only)."""
    return sum(
        1 for turn in transcript
        if turn.get("speaker") == "candidate" and turn.get("text", "").strip()
    )
