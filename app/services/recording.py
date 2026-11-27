import os
import subprocess
import tempfile
from typing import List, Optional
from uuid import UUID
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.core.logging import get_logger
from app.models import Prompt, Recording, Session as SessionModel, Speaker
from app.services.audio_qa import analyze_wav_bytes
from app.services.storage import storage_service

logger = get_logger("recording")


def generate_recording_code(db: Session) -> str:
    last = (
        db.query(Recording.recording_code)
        .filter(Recording.recording_code.like("REC_%"))
        .order_by(Recording.recording_code.desc())
        .first()
    )
    next_num = 1
    if last and last[0]:
        try:
            next_num = int(str(last[0]).split("_", 1)[1]) + 1
        except (ValueError, IndexError):
            next_num = (db.query(func.count(Recording.id)).scalar() or 0) + 1
    return f"REC_{next_num:06d}"


def normalize_audio_ffmpeg(
    audio_bytes: bytes,
    input_ext: str = "webm",
    content_type: str = "",
) -> bytes:
    """
    Normalizes input audio bytes to a standards-compliant 16kHz, mono, 16-bit PCM WAV
    using seekable temp files for BOTH input and output so MP4/M4A (iOS Safari, moov-at-end)
    and mobile WebM/OGG streams decode reliably.
    """
    if not audio_bytes:
        return audio_bytes
    in_path = None
    out_path = None
    clean_ext = "".join(ch for ch in (input_ext or "bin").lower() if ch.isalnum())[:8] or "bin"
    try:
        with tempfile.NamedTemporaryFile(suffix=f".{clean_ext}", delete=False) as tmp_in:
            tmp_in.write(audio_bytes)
            in_path = tmp_in.name

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_out:
            out_path = tmp_out.name

        res = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                in_path,
                "-ar",
                "16000",
                "-ac",
                "1",
                "-acodec",
                "pcm_s16le",
                "-f",
                "wav",
                out_path,
            ],
            capture_output=True,
            timeout=30,
        )
        if res.returncode == 0 and os.path.exists(out_path):
            with open(out_path, "rb") as f:
                out = f.read()
            if len(out) >= 44:
                return out
        stderr_msg = (res.stderr or b"").decode("utf-8", errors="replace").strip()[:400]
        logger.warning(
            "FFmpeg audio normalization failed",
            extra={
                "returncode": res.returncode,
                "input_bytes": len(audio_bytes),
                "input_ext": clean_ext,
                "content_type": content_type,
                "stderr": stderr_msg,
            },
        )
    except Exception as e:
        logger.warning(
            "FFmpeg audio normalization exception: %s",
            str(e),
            extra={
                "input_bytes": len(audio_bytes),
                "input_ext": clean_ext,
                "content_type": content_type,
            },
        )
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
    return audio_bytes


def create_recording(
    db: Session,
    session_id: UUID,
    audio_bytes: bytes,
    prompt_id: Optional[UUID] = None,
    recording_code: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    sample_rate: Optional[int] = 16000,
    channels: Optional[int] = 1,
    file_format: str = "wav",
    content_type: str = "audio/wav",
) -> Recording:
    # 1. Normalize audio with FFmpeg to 16kHz Mono 16-bit PCM WAV
    processed_bytes = normalize_audio_ffmpeg(
        audio_bytes,
        input_ext=file_format,
        content_type=content_type,
    )
    normalized = processed_bytes != audio_bytes
    final_format = "wav" if normalized else file_format
    final_content_type = "audio/wav" if normalized else content_type

    # 2. Fetch session/prompt context for acoustic QA thresholds
    sess = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    prompt = db.query(Prompt).filter(Prompt.id == prompt_id).first() if prompt_id else None
    target_task = sess.target_task if sess else "asr"
    prompt_type = prompt.prompt_type if prompt else None
    min_duration = prompt.min_duration_seconds if prompt else None

    # 3. Compute automatic acoustic QA metrics (duration, SNR, clipping, speech ratio)
    qa = analyze_wav_bytes(
        wav_bytes=processed_bytes,
        target_task=target_task,
        prompt_type=prompt_type,
        min_duration_seconds=min_duration,
        fallback_duration=duration_seconds,
    )

    code = recording_code or generate_recording_code(db)
    object_key = storage_service.generate_object_key(recording_code=code, file_extension=final_format)

    # 4. Upload audio to MinIO
    storage_service.upload_file(
        file_bytes=processed_bytes,
        object_key=object_key,
        content_type=final_content_type,
    )

    # 5. Create PostgreSQL Recording record
    db_recording = Recording(
        recording_code=code,
        session_id=session_id,
        prompt_id=prompt_id,
        audio_object_key=object_key,
        duration_seconds=qa.duration_seconds if qa.duration_seconds is not None else duration_seconds,
        sample_rate=qa.sample_rate or (16000 if normalized else sample_rate),
        channels=qa.channels or (1 if normalized else channels),
        format=final_format,
        file_size_bytes=len(processed_bytes),
        snr_db=qa.snr_db,
        peak_amplitude=qa.peak_amplitude,
        clipping_detected=qa.clipping_detected,
        speech_ratio=qa.speech_ratio,
        auto_quality_flags=qa.flags_csv,
        recording_status="uploaded",
    )

    db.add(db_recording)
    db.commit()
    db.refresh(db_recording)
    return db_recording


def get_recordings(
    db: Session,
    skip: int = 0,
    limit: int = 100,
    status: Optional[str] = None,
    session_id: Optional[UUID] = None,
    prompt_id: Optional[UUID] = None,
    speaker_id: Optional[UUID] = None,
) -> List[Recording]:
    q = db.query(Recording)
    if speaker_id:
        q = q.join(SessionModel, Recording.session_id == SessionModel.id).filter(
            SessionModel.speaker_id == speaker_id
        )
    if status:
        q = q.filter(Recording.recording_status == status)
    if session_id:
        q = q.filter(Recording.session_id == session_id)
    if prompt_id:
        q = q.filter(Recording.prompt_id == prompt_id)

    return q.order_by(Recording.created_at.desc()).offset(skip).limit(limit).all()


def get_speakers_with_recording_counts(
    db: Session,
    status: Optional[str] = None,
):
    """Return active speakers with their recording counts and total duration (for /recordings filter)."""
    q = (
        db.query(
            Speaker.id,
            Speaker.speaker_code,
            Speaker.region,
            Speaker.gender,
            Speaker.age_group,
            func.count(Recording.id).label("rec_count"),
            func.coalesce(func.sum(Recording.duration_seconds), 0.0).label("total_sec"),
        )
        .join(SessionModel, SessionModel.speaker_id == Speaker.id)
        .join(Recording, Recording.session_id == SessionModel.id)
    )
    if status:
        q = q.filter(Recording.recording_status == status)
    return (
        q.group_by(Speaker.id, Speaker.speaker_code, Speaker.region, Speaker.gender, Speaker.age_group)
        .order_by(func.count(Recording.id).desc(), Speaker.speaker_code.asc())
        .all()
    )


def get_recording_by_id(db: Session, recording_id: UUID) -> Optional[Recording]:
    return db.query(Recording).filter(Recording.id == recording_id).first()


def update_recording_status(db: Session, recording_id: UUID, new_status: str) -> Optional[Recording]:
    recording = get_recording_by_id(db, recording_id)
    if recording:
        recording.recording_status = new_status
        db.commit()
        db.refresh(recording)
    return recording


def reassign_recording_speaker(
    db: Session,
    recording_id: UUID,
    mode: str,
    target_speaker_id: Optional[UUID] = None,
    new_gender: str = "unknown",
    new_age_group: str = "unknown",
    reason: Optional[str] = None,
    actor_user_id: Optional[UUID] = None,
    actor_name: Optional[str] = None,
) -> dict:
    """
    Reassign a single recording to another (existing or newly created anonymous) speaker
    without modifying the original session or affecting other recordings of the original speaker.
    """
    from app.core.languages import normalize_choice
    from app.schemas.session import SessionCreate
    from app.schemas.speaker import SpeakerCreate
    from app.services import session as session_service
    from app.services import speaker as speaker_service

    rec = get_recording_by_id(db, recording_id)
    if not rec:
        raise LookupError("Enregistrement non trouvé.")

    old_session = rec.session
    old_speaker = old_session.speaker if old_session else None
    old_speaker_code = old_speaker.speaker_code if old_speaker else "-"
    old_session_code = old_session.session_code if old_session else "-"

    created_new_speaker = False
    if mode == "existing":
        if not target_speaker_id:
            raise ValueError("Veuillez sélectionner un locuteur cible.")
        target_speaker = speaker_service.get_speaker_by_id(db, target_speaker_id)
        if not target_speaker:
            raise LookupError("Locuteur cible introuvable.")
        if old_speaker and target_speaker.id == old_speaker.id:
            raise ValueError("Cet enregistrement appartient déjà à ce locuteur.")
    elif mode == "new":
        clean_gender = normalize_choice(new_gender, ("female", "male", "other", "unknown"), "unknown")
        clean_age = normalize_choice(new_age_group, ("unknown", "18-25", "26-35", "36-50", "50+"), "unknown")
        inherited_region = (
            (old_speaker.region if old_speaker and old_speaker.region else None)
            or (old_session.location if old_session and old_session.location else None)
            or "Autre"
        )
        inherited_native = (
            old_speaker.native_language if old_speaker and old_speaker.native_language else "Soussou"
        )
        target_speaker = speaker_service.create_speaker(
            db,
            SpeakerCreate(
                age_group=clean_age,
                gender=clean_gender,
                region=inherited_region,
                native_language=inherited_native,
                consent_status="granted",
            ),
        )
        created_new_speaker = True
    else:
        raise ValueError("Mode de réaffectation invalide.")

    # Reuse an existing compatible session for target_speaker, or create one inheriting context
    lang = old_session.language if old_session and old_session.language else "sus"
    task = old_session.target_task if old_session and old_session.target_task else "asr"
    src = old_session.source if old_session and old_session.source else "public_web"

    target_session = (
        db.query(SessionModel)
        .filter(
            SessionModel.speaker_id == target_speaker.id,
            SessionModel.language == lang,
            SessionModel.target_task == task,
            SessionModel.source == src,
        )
        .order_by(SessionModel.created_at.desc())
        .first()
    )

    clean_reason = (reason.strip()[:300] or None) if reason else None
    if not target_session:
        note_text = f"Session créée par réaffectation depuis {old_session_code}"
        if clean_reason:
            note_text = f"{note_text} — {clean_reason}"
        target_session = session_service.create_session(
            db,
            SessionCreate(
                speaker_id=target_speaker.id,
                location=old_session.location if old_session else target_speaker.region,
                environment=old_session.environment if old_session else "indoor",
                target_task=task,
                language=lang,
                source=src,
                device=old_session.device if old_session else "smartphone_mic",
                collector=actor_name or (old_session.collector if old_session else "reassigned"),
                notes=note_text,
            ),
            collector_user_id=actor_user_id,
        )

    rec.session_id = target_session.id
    db.commit()
    db.refresh(rec)

    return {
        "recording": rec,
        "old_speaker_code": old_speaker_code,
        "new_speaker_code": target_speaker.speaker_code,
        "old_session_code": old_session_code,
        "new_session_code": target_session.session_code,
        "created_new_speaker": created_new_speaker,
        "reason": clean_reason,
    }
