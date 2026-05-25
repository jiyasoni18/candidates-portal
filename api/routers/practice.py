import json
import logging
import os
from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

import aiofiles
import asyncpg
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, field_serializer

from api.dependencies import get_db
from api.livekit_helper import LiveKitProvisionError, LiveKitTokenError, generate_token, provision_room
from config import settings
from schemas.livekit import RoomMetadataPayload, StartSessionResponse
from schemas.session_complete import SessionCompletePayload, SessionCompleteResponse
from services.background_pipeline import grade_session_background, process_session_background

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/practice", tags=["practice"])

# ---------------------------------------------------------------------------
# 3.1 Response model
# ---------------------------------------------------------------------------

class InitializeSessionResponse(BaseModel):
    model_config = ConfigDict()

    session_id: UUID
    job_id: UUID
    status: str
    message: str

    @field_serializer("session_id", "job_id")
    def serialize_uuid(self, v: UUID) -> str:
        return str(v)


# ---------------------------------------------------------------------------
# 5.1 Phase 5 response models
# ---------------------------------------------------------------------------

class JobSummary(BaseModel):
    id: UUID
    title: str

    @field_serializer("id")
    def serialize_uuid(self, v: UUID) -> str:
        return str(v)


class SessionSummary(BaseModel):
    session_id: UUID
    status: str
    created_at: datetime
    job: JobSummary
    resume_score: Optional[int] = None

    @field_serializer("session_id")
    def serialize_uuid(self, v: UUID) -> str:
        return str(v)


class SessionDetailResponse(BaseModel):
    session_id: UUID
    status: str
    created_at: datetime
    job: JobSummary
    resume_report: Optional[dict] = None
    generated_questions: Optional[list] = None
    interview_assessment: Optional[dict] = None

    @field_serializer("session_id")
    def serialize_uuid(self, v: UUID) -> str:
        return str(v)


# ---------------------------------------------------------------------------
# 5.0 Shared dependency
# ---------------------------------------------------------------------------

_DEFAULT_USER_ID = UUID("a1b2c3d4-e5f6-7a8b-9c0d-1e2f3a4b5c6d")


async def get_current_user_id() -> UUID:
    return _DEFAULT_USER_ID


# ---------------------------------------------------------------------------
# 5.2 GET /practice/sessions list endpoint
# ---------------------------------------------------------------------------

@router.get("/sessions", response_model=list[SessionSummary])
async def list_sessions(
    user_id: UUID = Depends(get_current_user_id),
    conn: asyncpg.Connection = Depends(get_db),
) -> list[SessionSummary]:
    """Return all practice sessions for the current user, newest first."""
    try:
        rows = await conn.fetch(
            """
            SELECT
                ps.id          AS session_id,
                ps.status,
                ps.created_at,
                ps.resume_report,
                pj.id          AS job_id,
                pj.title       AS job_title
            FROM practice_sessions ps
            INNER JOIN practice_jobs pj ON ps.job_id = pj.id
            WHERE ps.user_id = $1
            ORDER BY ps.created_at DESC
            """,
            user_id,
        )
    except asyncpg.PostgresError as exc:
        logger.error("Database error fetching sessions for user_id=%s: %s", user_id, exc)
        raise HTTPException(status_code=500, detail="Database error fetching sessions.") from exc

    return [
        SessionSummary(
            session_id=row["session_id"],
            status=row["status"],
            created_at=row["created_at"],
            job=JobSummary(id=row["job_id"], title=row["job_title"]),
            resume_score=(
                (json.loads(row["resume_report"]) if isinstance(row["resume_report"], str) else row["resume_report"])["score"]
                if row["resume_report"] is not None
                else None
            ),
        )
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 5.3 GET /practice/session/{session_id} detail endpoint
# ---------------------------------------------------------------------------

_ACTIVE_STATUSES = {"ready_to_start", "interviewing", "completed", "interview_processing"}


@router.get("/session/{session_id}", response_model=SessionDetailResponse)
async def get_session(
    session_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    conn: asyncpg.Connection = Depends(get_db),
) -> SessionDetailResponse:
    """Return the current state of a single practice session.

    Returns 404 when the session does not exist or belongs to a different user.
    Conditionally exposes resume_report and generated_questions based on status.
    """
    try:
        row = await conn.fetchrow(
            """
            SELECT
                ps.id                AS session_id,
                ps.status,
                ps.created_at,
                ps.resume_report,
                ps.generated_questions,
                ps.interview_assessment,
                pj.id                AS job_id,
                pj.title             AS job_title
            FROM practice_sessions ps
            INNER JOIN practice_jobs pj ON ps.job_id = pj.id
            WHERE ps.id = $1 AND ps.user_id = $2
            """,
            session_id,
            user_id,
        )
    except asyncpg.PostgresError as exc:
        logger.error(
            "Database error fetching session session_id=%s: %s", session_id, exc
        )
        raise HTTPException(
            status_code=500, detail="Database error fetching session."
        ) from exc

    if row is None:
        raise HTTPException(status_code=404, detail="Session not found.")

    expose_results = row["status"] in _ACTIVE_STATUSES

    def _parse_json(val):
        if val is None:
            return None
        return json.loads(val) if isinstance(val, str) else val

    raw_questions = _parse_json(row["generated_questions"])
    # generated_questions is stored as {"questions": [...]} — unwrap to list
    if isinstance(raw_questions, dict) and "questions" in raw_questions:
        raw_questions = raw_questions["questions"]

    return SessionDetailResponse(
        session_id=row["session_id"],
        status=row["status"],
        created_at=row["created_at"],
        job=JobSummary(id=row["job_id"], title=row["job_title"]),
        resume_report=_parse_json(row["resume_report"]) if expose_results else None,
        generated_questions=raw_questions if expose_results else None,
        interview_assessment=_parse_json(row["interview_assessment"]) if row["status"] == "completed" else None,
    )


# ---------------------------------------------------------------------------
# 3.2 POST /practice/initialize endpoint
# ---------------------------------------------------------------------------

@router.post("/initialize", status_code=201, response_model=InitializeSessionResponse)
async def initialize_session(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    jd_text: str = Form(...),
    user_id: UUID = Form(default=_DEFAULT_USER_ID),
    conn: asyncpg.Connection = Depends(get_db),
) -> InitializeSessionResponse:
    """Initialize a new practice session.

    1. Persist the uploaded PDF to local storage.
    2. Insert coordinated rows into practice_jobs and practice_sessions.
    3. Schedule the Phase 4 processing pipeline as a background task.
    4. Return 201 with session metadata.
    """
    session_id = uuid4()
    job_id = uuid4()
    file_path = f"{settings.STORAGE_ROOT}/{session_id}/resume.pdf"

    # --- File I/O (must succeed before any DB writes) ---
    try:
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        contents = await file.read()
        async with aiofiles.open(file_path, "wb") as f:
            await f.write(contents)
    except OSError as exc:
        logger.error("Filesystem error writing resume: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to save uploaded file.") from exc

    # --- Database writes (single transaction) ---
    try:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO practice_jobs (id, user_id, title, description)
                VALUES ($1, $2, $3, $4)
                """,
                job_id,
                user_id,
                "Target Job Role",
                jd_text,
            )
            await conn.execute(
                """
                INSERT INTO practice_sessions (id, user_id, job_id, resume_url, status)
                VALUES ($1, $2, $3, $4, $5)
                """,
                session_id,
                user_id,
                job_id,
                file_path,
                "parsing",
            )
    except asyncpg.PostgresError as exc:
        logger.error("Database error during session initialization: %s", exc)
        raise HTTPException(status_code=500, detail="Database error during session initialization.") from exc

    # --- Schedule background pipeline (after commit) ---
    background_tasks.add_task(process_session_background, session_id, job_id, file_path, request.app.state.db_pool)

    return InitializeSessionResponse(
        session_id=session_id,
        job_id=job_id,
        status="parsing",
        message="Practice session initialized. Async processing pipelines triggered successfully.",
    )


# ---------------------------------------------------------------------------
# 6.1 POST /practice/session/{session_id}/start endpoint
# ---------------------------------------------------------------------------

_STATUS_ERROR_MESSAGES = {
    "parsing": "Session is still processing. Please wait.",
    "scoring": "Session is still processing. Please wait.",
    "interviewing": "Session has already been started.",
    "completed": "Session has already been completed.",
}


@router.post("/session/{session_id}/start", status_code=201, response_model=StartSessionResponse)
async def start_session(
    session_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    conn: asyncpg.Connection = Depends(get_db),
) -> StartSessionResponse:
    """Provision a LiveKit room and return connection details for the interview.

    1. Fetch session + job + user data, return 404 if not found.
    2. Validate session status is ready_to_start, return 400 otherwise.
    3. Assemble RoomMetadataPayload and serialize to JSON.
    4. Provision LiveKit room, return 503 on failure.
    5. Generate access token, return 503 on failure.
    6. Update session status to 'interviewing' and store room name.
    7. Return StartSessionResponse with HTTP 201.
    """
    # --- 4.1: Fetch session row joined with practice_jobs and users ---
    try:
        row = await conn.fetchrow(
            """
            SELECT
                ps.id                   AS session_id,
                ps.user_id,
                ps.status,
                ps.generated_questions,
                ps.resume_report,
                pj.title                AS job_title,
                pj.description          AS job_description,
                u.full_name             AS candidate_name
            FROM practice_sessions ps
            INNER JOIN practice_jobs pj ON ps.job_id = pj.id
            INNER JOIN users u ON ps.user_id = u.id
            WHERE ps.id = $1 AND ps.user_id = $2
            """,
            session_id,
            user_id,
        )
    except asyncpg.PostgresError as exc:
        logger.error("Database error fetching session session_id=%s: %s", session_id, exc)
        raise HTTPException(status_code=500, detail="Database error fetching session.") from exc

    if row is None:
        raise HTTPException(status_code=404, detail="Session not found.")

    # --- 4.2: Validate session status ---
    status = row["status"]
    if status != "ready_to_start":
        detail = _STATUS_ERROR_MESSAGES.get(status, f"Session cannot be started (status: {status}).")
        raise HTTPException(status_code=400, detail=detail)

    # --- 4.3: Assemble RoomMetadataPayload and serialize ---
    room_name = f"practice-room-{session_id}"

    def _parse_json(val):
        if val is None:
            return None
        return json.loads(val) if isinstance(val, str) else val

    generated_questions = _parse_json(row["generated_questions"]) or []
    # generated_questions is stored as {"questions": [...]} — unwrap to list
    if isinstance(generated_questions, dict) and "questions" in generated_questions:
        generated_questions = generated_questions["questions"]
    resume_report = _parse_json(row["resume_report"]) or {}

    metadata_payload = RoomMetadataPayload(
        interview_id=str(session_id),
        user_id=str(row["user_id"]),
        candidate_name=row["candidate_name"],
        job_title=row["job_title"],
        questions=generated_questions,
        resume_summary=resume_report,
        jd_summary=row["job_description"],
    )
    metadata_str = metadata_payload.model_dump_json()

    # --- 4.4: Provision room, generate token, update DB, return response ---
    try:
        await provision_room(room_name, metadata_str)
    except LiveKitProvisionError as exc:
        logger.error("LiveKit room provisioning failed for session %s: %s", session_id, exc)
        raise HTTPException(status_code=503, detail="LiveKit room provisioning failed.") from exc

    try:
        livekit_token = await generate_token(room_name, str(row["user_id"]))
    except LiveKitTokenError as exc:
        logger.error("LiveKit token generation failed for session %s: %s", session_id, exc)
        raise HTTPException(status_code=503, detail="LiveKit token generation failed.") from exc

    try:
        await conn.execute(
            """
            UPDATE practice_sessions
            SET livekit_room_name = $1, status = 'interviewing'
            WHERE id = $2
            """,
            room_name,
            session_id,
        )
    except asyncpg.PostgresError as exc:
        logger.error("Database error updating session %s: %s", session_id, exc)
        raise HTTPException(status_code=500, detail="Database error updating session.") from exc

    return StartSessionResponse(
        livekit_token=livekit_token,
        livekit_url=settings.LIVEKIT_API_URL,
        room_name=room_name,
        status="interviewing",
    )


# ---------------------------------------------------------------------------
# 9.1 POST /practice/session/complete — agent handoff webhook
# ---------------------------------------------------------------------------

@router.post("/session/complete", response_model=SessionCompleteResponse)
async def session_complete(
    payload: SessionCompletePayload,
    background_tasks: BackgroundTasks,
    conn: asyncpg.Connection = Depends(get_db),
    request: Request = None,
) -> SessionCompleteResponse:
    """Receive the session handoff from the agent worker.

    1. Look up the session by session_id; return 404 if not found.
    2. Assert status == 'interviewing'; return 409 otherwise.
    3. Atomically write transcript, end_reason, duration_seconds, status='interview_processing'.
    4. Enqueue the Phase 10 grading pipeline as a background task.
    5. Return 200 with status='received'.
    """
    session_id = payload.session_id

    # --- 1. Fetch session row ---
    try:
        row = await conn.fetchrow(
            "SELECT status FROM practice_sessions WHERE id = $1",
            session_id,
        )
    except asyncpg.PostgresError as exc:
        logger.error("DB error fetching session session_id=%s: %s", session_id, exc)
        raise HTTPException(status_code=500, detail="Database error fetching session.") from exc

    if row is None:
        raise HTTPException(status_code=404, detail="Session not found.")

    # --- 2. Validate status ---
    if row["status"] != "interviewing":
        raise HTTPException(
            status_code=409,
            detail=f"Session is not in 'interviewing' state (current: {row['status']}).",
        )

    # --- 3. Persist transcript + metadata atomically ---
    transcript_json = json.dumps([t.model_dump() for t in payload.transcript])

    try:
        await conn.execute(
            """
            UPDATE practice_sessions
            SET transcript = $1::jsonb,
                end_reason = $2,
                duration_seconds = $3,
                status = 'interview_processing'
            WHERE id = $4
            """,
            transcript_json,
            payload.end_reason,
            payload.duration_seconds,
            session_id,
        )
    except asyncpg.PostgresError as exc:
        logger.error("DB error updating session session_id=%s: %s", session_id, exc)
        raise HTTPException(status_code=500, detail="Database error persisting session data.") from exc

    # --- 4. Enqueue Phase 10 grading pipeline ---
    db_pool = request.app.state.db_pool if request is not None else None
    background_tasks.add_task(grade_session_background, str(session_id), db_pool)

    # --- 5. Return acknowledgement ---
    return SessionCompleteResponse(status="received", session_id=session_id)
