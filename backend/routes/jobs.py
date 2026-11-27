from uuid import UUID

from fastapi import APIRouter, HTTPException
from psycopg.errors import UniqueViolation

from backend.db import cancel_job, create_job, find_job, get_job_by_idempotency_key, list_all
from backend.models import JobCreate

router = APIRouter()


@router.post("/jobs")
def create_jobs(job: JobCreate):
    try:
        return create_job(job.job_type, job.payload, job.idempotency_key)
    except UniqueViolation:
        existing = get_job_by_idempotency_key(job.idempotency_key)
        if existing is None:
            raise
        if existing["job_type"] != job.job_type or existing["payload"] != job.payload:
            raise HTTPException(409, "Idempotency key already used for a different request")
        return existing


@router.get("/jobs/{job_id}")
def get_job(job_id: UUID):
    job = find_job(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


@router.get("/jobs")
def list_jobs():
    return list_all()


@router.post("/jobs/{job_id}/cancel")
def cancel_jobs(job_id: UUID):
    if cancel_job(job_id) is not None:
        return {"status": "cancelled"}
    if find_job(job_id) is None:
        raise HTTPException(404, "Job not found")
    raise HTTPException(409, "Only queued jobs can be cancelled")
