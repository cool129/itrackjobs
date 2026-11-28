import hashlib
import os
import secrets
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import (
    Date,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    select,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

# ---------- Security ----------
load_dotenv()
API_KEY = os.getenv("ITJ_API_KEY")
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
OWNER_EMAIL = "owner@itrackjobs.local"

def hash_key(key: str) -> str:
    """We only ever store this hash, never the key itself."""
    return hashlib.sha256(key.encode()).hexdigest()

def today() -> date:
    """Totday's date in UTC, so the server and the cloud always agree."""
    return datetime.now(UTC).date()

DATABASE_URL = os.getenv("ITJ_DATABASE_URL", "sqlite:///itrackjobs.db")
engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)

class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)

class Job(Base):
   __tablename__ = "jobs"

   id: Mapped[int] = mapped_column(Integer, primary_key=True)
   user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
   title: Mapped[str] = mapped_column(String(300))
   company: Mapped[str] = mapped_column(String(200))
   url: Mapped[str] = mapped_column(String(1000), default="")
   status: Mapped[str] = mapped_column(String(30), default="Applied")
   applied_date: Mapped[date] = mapped_column(Date, default=today)
   notes: Mapped[str] = mapped_column(Text, default="")


Base.metadata.create_all(engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]


def current_user(key: Annotated[str | None, Depends(api_key_header)], db: DB) -> User:
    if not key:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    if API_KEY and secrets.compare_digest(key, API_KEY):
        owner = db.scalars(select(User).where(User.email == OWNER_EMAIL)).first()
        if owner is None:
            owner = User(email=OWNER_EMAIL, key_hash=hash_key(API_KEY))
            db.add(owner)
            db.commit()
            db.refresh(owner)
        return owner

    user = db.scalars(select(User).where(User.key_hash == hash_key(key))).first()
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def get_own_job(db: Session, job_id: int, user: User) -> Job:
    """Return the job only if it belongs to this user, Someone else's job = 404."""
    job = db.get(Job, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=404, detail="Job not found")
    return job



GHOST_AFTER_DAYS = int(os.getenv("ITJ_GHOST_DAYS", "21"))


def mark_ghosted(db: Session) -> None:
    """Mark jobs still 'Applied' after GHOST_AFTER_DAYS days as 'Ghosted'."""
    cutoff = today() - timedelta(days=GHOST_AFTER_DAYS)
    db.execute(
        update(Job)
        .where(Job.status == "Applied", Job.applied_date <= cutoff)
        .values(status="Ghosted")
    )
    db.commit()


# ---------- API ----------
app = FastAPI(title="iTrackJobs API")

STATUSES = ["Saved", "Applied", "Interview", "Offer", "Rejected", "Ghosted"]
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class SignupIn(BaseModel):
    model_config = {"str_strip_whitespace": True}

    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320)


class SignupOut(BaseModel):
    email: str
    api_key: str


class JobIn(BaseModel):
    model_config = {"str_strip_whitespace": True}

    title: str = Field(min_length=1)
    company: str = Field(min_length=1)
    url: str = ""
    status: str = "Applied"
    notes: str = ""


class JobOut(BaseModel):
    id: int
    title: str
    company: str
    url: str
    status: str
    applied_date: date
    notes: str

    model_config = {"from_attributes": True}


class JobUpdate(BaseModel):
    title: str | None = None
    company: str | None = None
    status: str | None = None
    applied_date: date | None = None
    notes: str | None = None


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/signup", response_model=SignupOut, status_code=201)
def signup(body: SignupIn, db: DB):
    email = body.email.lower()
    if db.scalars(select(User).where(User.email == email)).first():
        raise HTTPException(status_code=409, detail="That email already has an account")

    key = secrets.token_urlsafe(32)  # random, about 43 characters
    db.add(User(email=email, key_hash=hash_key(key)))
    db.commit()
    return {"email": email, "api_key": key}  # the only time the key is ever shown


@app.get("/jobs", response_model=list[JobOut])
def list_jobs(db: DB, user: CurrentUser):
    mark_ghosted(db)
    return db.scalars(
        select(Job).where(Job.user_id == user.id).order_by(Job.id.desc())
    ).all()


@app.post("/jobs", response_model=JobOut, status_code=201)
def create_job(job: JobIn, response: Response, db: DB, user: CurrentUser):
    if job.url:
        existing = db.scalars(
            select(Job).where(Job.user_id == user.id, Job.url == job.url)
        ).first()
        if existing:
            response.status_code = 200
            return existing

    new_job = Job(**job.model_dump(), user_id=user.id)
    db.add(new_job)
    db.commit()
    db.refresh(new_job)
    return new_job


@app.patch("/jobs/{job_id}", response_model=JobOut)
def update_job(job_id: int, changes: JobUpdate, db: DB, user: CurrentUser):
    job = get_own_job(db, job_id, user)

    data = changes.model_dump(exclude_unset=True)
    if "status" in data and data["status"] not in STATUSES:
        raise HTTPException(status_code=422, detail=f"Status must be one of {STATUSES}")

    for field, value in data.items():
        setattr(job, field, value)

    db.commit()
    db.refresh(job)
    return job


@app.delete("/jobs/{job_id}", status_code=204)
def delete_job(job_id: int, db: DB, user: CurrentUser):
    job = get_own_job(db, job_id, user)
    db.delete(job)
    db.commit()
