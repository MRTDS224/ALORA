from typing import List, Optional
from uuid import UUID
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.models import Speaker
from app.schemas.speaker import SpeakerCreate

def generate_speaker_code(db: Session) -> str:
    last = (
        db.query(Speaker.speaker_code)
        .filter(Speaker.speaker_code.like("SPK_%"))
        .order_by(Speaker.speaker_code.desc())
        .first()
    )
    next_num = 1
    if last and last[0]:
        try:
            next_num = int(str(last[0]).split("_", 1)[1]) + 1
        except (ValueError, IndexError):
            next_num = (db.query(func.count(Speaker.id)).scalar() or 0) + 1
    return f"SPK_{next_num:06d}"

def create_speaker(db: Session, speaker_in: SpeakerCreate) -> Speaker:
    code = speaker_in.speaker_code or generate_speaker_code(db)
    db_speaker = Speaker(
        speaker_code=code,
        age_group=speaker_in.age_group,
        gender=speaker_in.gender,
        region=speaker_in.region,
        location=speaker_in.location,
        native_language=speaker_in.native_language,
        other_languages=speaker_in.other_languages,
        consent_status=speaker_in.consent_status
    )
    db.add(db_speaker)
    db.commit()
    db.refresh(db_speaker)
    return db_speaker

def get_speakers(db: Session, skip: int = 0, limit: int = 100, query: Optional[str] = None) -> List[Speaker]:
    q = db.query(Speaker)
    if query:
        search = f"%{query}%"
        q = q.filter(
            (Speaker.speaker_code.ilike(search)) |
            (Speaker.region.ilike(search)) |
            (Speaker.location.ilike(search))
        )
    return q.order_by(Speaker.created_at.desc()).offset(skip).limit(limit).all()

def get_speaker_by_id(db: Session, speaker_id: UUID) -> Optional[Speaker]:
    return db.query(Speaker).filter(Speaker.id == speaker_id).first()

def get_speaker_by_code(db: Session, speaker_code: str) -> Optional[Speaker]:
    return db.query(Speaker).filter(Speaker.speaker_code == speaker_code).first()


def attach_consent_audio(
    db: Session,
    speaker_id: UUID,
    audio_bytes: bytes,
    file_extension: str = "wav",
    content_type: str = "audio/wav",
) -> Optional[Speaker]:
    from app.services.recording import normalize_audio_ffmpeg
    from app.services.storage import storage_service

    speaker = get_speaker_by_id(db, speaker_id)
    if not speaker:
        return None

    processed = normalize_audio_ffmpeg(audio_bytes)
    normalized = processed != audio_bytes
    final_ext = "wav" if normalized else file_extension
    final_ct = "audio/wav" if normalized else content_type

    object_key = storage_service.generate_consent_audio_key(
        speaker_code=str(speaker.speaker_code),
        file_extension=final_ext,
    )
    storage_service.upload_file(file_bytes=processed, object_key=object_key, content_type=final_ct)

    speaker.consent_audio_object_key = object_key
    speaker.consent_status = "granted"
    db.commit()
    db.refresh(speaker)
    return speaker


def update_speaker_metadata(
    db: Session,
    speaker_id: UUID,
    gender: Optional[str] = None,
    age_group: Optional[str] = None,
):
    """Update controlled demographic fields on an existing speaker (validated against allowlists)."""
    from app.core.languages import normalize_choice

    speaker = get_speaker_by_id(db, speaker_id)
    if not speaker:
        return None, {}

    changes = {}
    if gender is not None:
        clean_gender = normalize_choice(gender, ("female", "male", "other", "unknown"), speaker.gender or "unknown")
        if clean_gender != speaker.gender:
            changes["gender"] = {"old": speaker.gender, "new": clean_gender}
            speaker.gender = clean_gender
    if age_group is not None:
        clean_age = normalize_choice(age_group, ("unknown", "18-25", "26-35", "36-50", "50+"), speaker.age_group or "unknown")
        if clean_age != speaker.age_group:
            changes["age_group"] = {"old": speaker.age_group, "new": clean_age}
            speaker.age_group = clean_age

    if changes:
        db.commit()
        db.refresh(speaker)
    return speaker, changes
