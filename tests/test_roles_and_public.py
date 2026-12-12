import array
import io
import math
import uuid
import wave

from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.security import hash_password, verify_password, sign_token, verify_token
from app.main import app
from app.services import auth as auth_service


def _make_clean_wav(duration_sec: float = 3.0) -> bytes:
    sr = 16000
    samples = array.array(
        "h",
        [int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(int(sr * duration_sec))],
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def test_password_hashing_and_signed_tokens():
    sample_input = uuid.uuid4().hex
    other_input = uuid.uuid4().hex
    h = hash_password(sample_input)
    assert h.startswith("scrypt$")
    assert verify_password(sample_input, h) is True
    assert verify_password(other_input, h) is False

    token = sign_token({"uid": "abc", "role": "collector"})
    decoded = verify_token(token)
    assert decoded is not None
    assert decoded["uid"] == "abc"
    assert verify_token(token + "tamper") is None


def test_rbac_access_matrix():
    ephemeral_cred = uuid.uuid4().hex
    db = SessionLocal()
    try:
        col_email = f"collector_{uuid.uuid4().hex[:6]}@alora.local"
        rev_email = f"reviewer_{uuid.uuid4().hex[:6]}@alora.local"
        adm_email = f"admin_{uuid.uuid4().hex[:6]}@alora.local"
        auth_service.create_user(db, col_email, "Enquêteur Test", ephemeral_cred, role="collector")
        auth_service.create_user(db, rev_email, "Réviseur Test", ephemeral_cred, role="reviewer")
        auth_service.create_user(db, adm_email, "Admin Test", ephemeral_cred, role="admin")
    finally:
        db.close()

    # 1. Anonymous user: public routes allowed, staff routes redirect or 401
    anon = TestClient(app)
    home_res = anon.get("/")
    assert home_res.status_code == 200
    assert 'href="/login"' in home_res.text
    assert home_res.headers.get("x-content-type-options") == "nosniff"
    assert home_res.headers.get("x-frame-options") == "DENY"
    assert anon.get("/contribuer").status_code == 200
    assert anon.get("/confidentialite").status_code == 200
    robots = anon.get("/robots.txt")
    assert robots.status_code == 200
    assert "Disallow: /admin/" in robots.text
    assert "Sitemap:" in robots.text
    sitemap = anon.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert "xml" in sitemap.headers.get("content-type", "")
    assert "/contribuer" in sitemap.text
    assert 'property="og:image" content="http' in home_res.text
    assert anon.get("/login").status_code == 200
    assert anon.get("/dashboard", follow_redirects=False).status_code == 303
    assert anon.get("/record", follow_redirects=False).status_code == 303
    assert anon.get("/prompts", follow_redirects=False).status_code == 303
    assert anon.get("/admin/users", follow_redirects=False).status_code == 303
    assert anon.get("/api/speakers").status_code == 401
    assert anon.get("/api/export/corpus").status_code == 401

    # 2. Collector: can access /record, /speakers, /sessions, /prompts, NOT /dashboard or /admin/users or export
    col = TestClient(app)
    assert col.post("/login", data={"email": col_email, "password": ephemeral_cred}, follow_redirects=False).status_code == 303
    assert col.get("/record").status_code == 200
    col_home = col.get("/")
    assert col_home.status_code == 200
    assert 'href="/record"' in col_home.text
    assert col.get("/prompts").status_code == 200
    assert col.get("/speakers").status_code == 200
    assert col.get("/sessions").status_code == 200
    col_dash = col.get("/dashboard")
    assert col_dash.status_code == 403
    assert "text/html" in col_dash.headers.get("content-type", "")
    assert "Retourner à mon espace" in col_dash.text
    assert 'href="/record"' in col_dash.text
    assert col.get("/admin/users").status_code == 403
    assert col.get("/api/export/corpus").status_code == 403

    # 3. Reviewer: can access /dashboard, /recordings, /transcriptions, NOT /admin/users or export
    rev = TestClient(app)
    assert rev.post("/login", data={"email": rev_email, "password": ephemeral_cred}, follow_redirects=False).status_code == 303
    assert 'href="/dashboard"' in rev.get("/").text
    assert rev.get("/dashboard").status_code == 200
    assert rev.get("/recordings").status_code == 200
    assert rev.get("/transcriptions").status_code == 200
    assert rev.get("/admin/users").status_code == 403
    assert rev.get("/api/export/corpus").status_code == 403

    # 4. Admin: full access
    adm = TestClient(app)
    assert adm.post(
        "/login",
        data={"email": adm_email, "password": ephemeral_cred},
        follow_redirects=False,
    ).status_code == 303
    assert adm.get("/dashboard").status_code == 200
    assert adm.get("/admin/users").status_code == 200
    assert adm.get("/api/export/corpus").status_code == 200


def test_public_voluntary_contributor_flow():
    """Zero-friction flow: anonymous user on /contribuer creates profile, gets prompt, uploads audio."""
    pub = TestClient(app)

    # Before onboarding -> has_profile = False, next-prompt = 401
    assert pub.get("/api/public/me").json()["has_profile"] is False
    assert pub.get("/api/public/next-prompt").status_code == 401

    # Step 1: Anonymous onboarding (30s form)
    ob = pub.post(
        "/api/public/onboarding",
        json={
            "gender": "male",
            "age_group": "26-35",
            "region": "Conakry",
            "native_language": "Susu",
            "consent_accepted": True,
        },
    )
    assert ob.status_code == 201
    ob_data = ob.json()
    assert ob_data["has_profile"] is True
    assert ob_data["speaker_code"].startswith("SPK_")

    # Step 2: Fetch next rotated prompt
    nxt = pub.get("/api/public/next-prompt")
    assert nxt.status_code == 200
    nxt_data = nxt.json()
    prompt_id = nxt_data["prompt"]["id"] if nxt_data["prompt"] else ""

    # If image prompt has media, anonymous user MUST be able to load the image!
    if nxt_data["prompt"] and nxt_data["prompt"].get("media_object_key"):
        img_res = pub.get(f"/api/prompts/{prompt_id}/media")
        assert img_res.status_code == 200
        assert len(img_res.content) > 0

    # Step 3: Upload recording without staff login
    wav_bytes = _make_clean_wav(3.0)
    up = pub.post(
        "/api/public/recordings",
        data={"prompt_id": prompt_id, "duration_seconds": "3.0"},
        files={"file": ("voix.wav", wav_bytes, "audio/wav")},
    )
    assert up.status_code == 201
    up_data = up.json()
    assert up_data["recording_code"].startswith("REC_")
    assert up_data["completed_count"] == 1

    # Step 4: Public user still CANNOT access staff APIs
    assert pub.get("/api/speakers").status_code == 401
    assert pub.get("/api/export/corpus").status_code == 401

    # Step 5: Reset profile ("Autre personne")
    assert pub.post("/api/public/reset-profile").status_code == 200
    assert pub.get("/api/public/me").json()["has_profile"] is False


def test_public_contact_form_and_admin_inbox():
    pub = TestClient(app)
    res = pub.post(
        "/api/public/contact",
        json={
            "sender_name": "Prof. Linguiste",
            "sender_contact": "linguiste@universite.gn",
            "profile_type": "chercheur",
            "message": "Bonjour, intéressé par le corpus soussou.",
        },
    )
    assert res.status_code == 201
    assert res.json()["status"] == "ok"

    # Admin can view messages on /admin/messages
    ephemeral_cred = uuid.uuid4().hex
    adm_email = f"admin_inbox_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        auth_service.create_user(db, adm_email, "Admin Inbox Test", ephemeral_cred, role="admin")
    finally:
        db.close()

    adm = TestClient(app)
    adm.post(
        "/login",
        data={"email": adm_email, "password": ephemeral_cred},
        follow_redirects=False,
    )
    inbox = adm.get("/admin/messages")
    assert inbox.status_code == 200
    assert "Prof. Linguiste" in inbox.text
    assert "linguiste@universite.gn" in inbox.text


def test_prompt_view_edit_and_safe_delete():
    cred = uuid.uuid4().hex
    adm_email = f"admin_prm_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        auth_service.create_user(db, adm_email, "Admin Prompt Edit", cred, role="admin")
    finally:
        db.close()

    adm = TestClient(app)
    assert adm.post("/login", data={"email": adm_email, "password": cred}, follow_redirects=False).status_code == 303

    # Create a prompt via API
    create_res = adm.post(
        "/api/prompts",
        json={
            "prompt_type": "image",
            "title": "Marché initial",
            "content": "Décrivez ce marché.",
            "topic": "Marché",
            "min_duration_seconds": 15.0,
        },
    )
    assert create_res.status_code == 201
    p_id = create_res.json()["id"]

    # 1. View detail page
    detail = adm.get(f"/prompts/{p_id}")
    assert detail.status_code == 200
    assert "Marché initial" in detail.text

    # 2. Edit via Web form
    edit_res = adm.post(
        f"/prompts/{p_id}/edit",
        data={
            "title": "Marché de Madina",
            "content": "Racontez cette scène de marché en soussou.",
            "prompt_type": "image",
            "description": "Note terrain Conakry",
            "topic": "Commerce",
            "difficulty": "medium",
            "min_duration_seconds": "20",
            "media_license": "CC-BY-4.0",
            "media_attribution": "Équipe ALORA",
            "active": "on",
        },
        follow_redirects=False,
    )
    assert edit_res.status_code == 303
    assert f"/prompts/{p_id}?saved=1" in edit_res.headers["location"]

    # 3. Verify updated fields via API & PATCH
    fetched = adm.get(f"/api/prompts/{p_id}").json()
    assert fetched["title"] == "Marché de Madina"
    assert fetched["topic"] == "Commerce"
    assert fetched["min_duration_seconds"] == 20.0

    patch_res = adm.patch(f"/api/prompts/{p_id}", json={"difficulty": "hard"})
    assert patch_res.status_code == 200
    assert patch_res.json()["difficulty"] == "hard"

    # 4. Safe delete succeeds when 0 recordings are attached
    del_res = adm.delete(f"/api/prompts/{p_id}")
    assert del_res.status_code == 204
    assert adm.get(f"/api/prompts/{p_id}").status_code == 404


def test_audit_logs_and_admin_page():
    cred = uuid.uuid4().hex
    adm_email = f"admin_aud_{uuid.uuid4().hex[:6]}@alora.local"
    rev_email = f"rev_aud_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        auth_service.create_user(db, adm_email, "Admin Audit", cred, role="admin")
        auth_service.create_user(db, rev_email, "Reviewer Audit", cred, role="reviewer")
    finally:
        db.close()

    adm = TestClient(app)
    assert adm.post("/login", data={"email": adm_email, "password": cred}, follow_redirects=False).status_code == 303
    audit_page = adm.get("/admin/audit")
    assert audit_page.status_code == 200
    assert "auth.login_success" in audit_page.text
    assert adm_email in audit_page.text
    assert audit_page.headers.get("x-request-id")

    rev = TestClient(app)
    assert rev.post("/login", data={"email": rev_email, "password": cred}, follow_redirects=False).status_code == 303
    assert rev.get("/admin/audit").status_code == 403


def test_transcription_multi_reviewer_peer_validation():
    cred = uuid.uuid4().hex
    e_a = f"rev_a_{uuid.uuid4().hex[:6]}@alora.local"
    e_b = f"rev_b_{uuid.uuid4().hex[:6]}@alora.local"
    e_c = f"rev_c_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        auth_service.create_user(db, e_a, "Linguiste A", cred, role="reviewer")
        auth_service.create_user(db, e_b, "Linguiste B", cred, role="reviewer")
        auth_service.create_user(db, e_c, "Linguiste C", cred, role="reviewer")
    finally:
        db.close()

    c_a, c_b, c_c = TestClient(app), TestClient(app), TestClient(app)
    for client, email in ((c_a, e_a), (c_b, e_b), (c_c, e_c)):
        assert client.post("/login", data={"email": email, "password": cred}, follow_redirects=False).status_code == 303

    # Setup speaker + session + recording via Linguiste A
    spk = c_a.post("/api/speakers", json={"age_group": "26-35", "gender": "female", "region": "Kindia"}).json()
    ses = c_a.post("/api/sessions", json={"speaker_id": spk["id"], "target_task": "asr"}).json()
    rec = c_a.post(
        "/api/recordings",
        data={"session_id": ses["id"], "duration_seconds": "3.0"},
        files={"file": ("peer.wav", _make_clean_wav(3.0), "audio/wav")},
    ).json()

    # 1. A creates v1 (always starts as draft)
    v1 = c_a.post(
        "/api/transcriptions",
        json={"recording_id": rec["id"], "transcription_text": "N na sigafe makiti.", "status": "accepted"},
    )
    assert v1.status_code == 201
    v1_data = v1.json()
    assert v1_data["version"] == 1
    assert v1_data["transcription_status"] == "draft"

    # 2. A CANNOT self-approve v1 -> 403
    self_app = c_a.post(f"/api/transcriptions/{v1_data['id']}/review", json={"decision": "approved"})
    assert self_app.status_code == 403

    # 3. B proposes a corrected version -> creates v2 authored by B
    corr = c_b.post(
        f"/api/transcriptions/{v1_data['id']}/review",
        json={
            "decision": "changes_requested",
            "comment": "Orthographe ajustée",
            "corrected_text": "N na sigafe makiti to.",
        },
    )
    assert corr.status_code == 200
    v2_info = corr.json()["created_version"]
    assert v2_info is not None
    assert v2_info["version"] == 2
    assert v2_info["status"] == "draft"

    # 4. B CANNOT self-approve v2 (their own correction) -> 403
    assert c_b.post(f"/api/transcriptions/{v2_info['id']}/review", json={"decision": "approved"}).status_code == 403

    # 5. A approves v2 -> 1/2 -> reviewed
    r1 = c_a.post(f"/api/transcriptions/{v2_info['id']}/review", json={"decision": "approved"})
    assert r1.status_code == 200
    assert r1.json()["approvals_count"] == 1
    assert r1.json()["status"] == "reviewed"

    # 6. A CANNOT vote twice on v2 -> 400
    assert c_a.post(f"/api/transcriptions/{v2_info['id']}/review", json={"decision": "approved"}).status_code == 400

    # 7. C approves v2 -> 2/2 -> accepted automatically!
    r2 = c_c.post(f"/api/transcriptions/{v2_info['id']}/review", json={"decision": "approved"})
    assert r2.status_code == 200
    assert r2.json()["approvals_count"] == 2
    assert r2.json()["status"] == "accepted"


def test_multilang_prompt_rotation_and_language_export():
    cred = uuid.uuid4().hex
    adm_email = f"admin_ml_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        auth_service.create_user(db, adm_email, "Admin MultiLang", cred, role="admin")
    finally:
        db.close()

    adm = TestClient(app)
    assert adm.post("/login", data={"email": adm_email, "password": cred}, follow_redirects=False).status_code == 303

    # Create a Susu sentence ('sus') and a shared multilingual image ('mul')
    p_sus = adm.post(
        "/api/prompts",
        json={"prompt_type": "sentence", "title": "Phrase Susu Only", "content": "I kɛna", "language": "sus"},
    ).json()
    p_mul = adm.post(
        "/api/prompts",
        json={"prompt_type": "image", "title": "Image Partagée", "content": "Décrivez", "language": "mul"},
    ).json()

    # Create a Pular ('fuf') session -> should see 'mul' image, NEVER 'sus' sentence
    spk = adm.post("/api/speakers", json={"age_group": "18-25", "gender": "male", "region": "Labé", "native_language": "Pular"}).json()
    ses_fuf = adm.post("/api/sessions", json={"speaker_id": spk["id"], "target_task": "tts", "language": "fuf"}).json()
    nxt = adm.get(f"/api/prompts/next?session_id={ses_fuf['id']}")
    assert nxt.status_code == 200
    chosen = nxt.json()["prompt"]
    assert chosen is not None
    assert chosen["id"] != p_sus["id"]
    assert chosen["language"] in {"mul", "fuf"}

    # Language-filtered export endpoint responds 200 with language in filename
    exp = adm.get("/api/export/corpus?language=sus")
    assert exp.status_code == 200
    assert "alora_corpus_sus.zip" in exp.headers.get("content-disposition", "")


def test_bug_report_public_and_staff_and_client_error():
    cred = uuid.uuid4().hex
    adm_email = f"admin_bug_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        auth_service.create_user(db, adm_email, "Admin Bug", cred, role="admin")
    finally:
        db.close()

    # 1. Anonymous bug report from /contribuer
    pub = TestClient(app)
    r_pub = pub.post(
        "/api/public/bug-report",
        json={"message": "Le micro ne s'ouvre pas sur Android", "page_url": "/contribuer"},
    )
    assert r_pub.status_code == 201

    # 2. Client JS error beacon
    r_err = pub.post(
        "/api/public/client-error",
        json={"context": "contribute_mic", "error_name": "NotAllowedError", "error_message": "Permission denied", "page_url": "/contribuer"},
    )
    assert r_err.status_code == 202

    # 3. Logged-in staff bug report + verify both appear in /admin/messages
    adm = TestClient(app)
    assert adm.post("/login", data={"email": adm_email, "password": cred}, follow_redirects=False).status_code == 303
    r_staff = adm.post(
        "/api/public/bug-report",
        json={"message": "Bouton de filtre lent sur /prompts", "page_url": "/prompts"},
    )
    assert r_staff.status_code == 201

    inbox = adm.get("/admin/messages")
    assert inbox.status_code == 200
    assert "Bug / Problème" in inbox.text
    assert "Bouton de filtre lent sur /prompts" in inbox.text
    assert "micro ne s&#39;ouvre pas sur Android" in inbox.text
    assert adm_email in inbox.text


def test_field_ux_one_click_collect_security_and_consistency():
    """Verify 1-click speaker+session creation, allowlist sanitization, anti-spoofing, and 'mul' image prompts."""
    from app.models import AuditLog, Prompt, QualityAnnotation, Recording, Session as SessionModel, Speaker, Transcription

    cred = uuid.uuid4().hex
    col_email = f"col_ux_{uuid.uuid4().hex[:6]}@alora.local"
    rev_email = f"rev_ux_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        col_user = auth_service.create_user(db, col_email, "Enquêteur Réel", cred, role="collector")
        rev_user = auth_service.create_user(db, rev_email, "Réviseur Réel", cred, role="reviewer")
        col_id, rev_id = col_user.id, rev_user.id
    finally:
        db.close()

    col = TestClient(app)
    assert col.post("/login", data={"email": col_email, "password": cred}, follow_redirects=False).status_code == 303

    # 0. Verify full alphabetical prefectures (33 + Conakry + Autre) and languages registries
    from app.core.languages import GUINEA_REGIONS, NATIVE_LANGUAGES
    assert len(GUINEA_REGIONS) == 35  # 33 prefectures + Conakry + Autre
    assert GUINEA_REGIONS[-1] == "Autre"
    assert NATIVE_LANGUAGES[-1] == "Autre"
    assert "Nzérékoré" in GUINEA_REGIONS and "Conakry" in GUINEA_REGIONS
    assert "Soussou" in NATIVE_LANGUAGES and "Pular" in NATIVE_LANGUAGES

    # 1. One-click "save_and_collect" on /speakers + allowlist validation on forged inputs & multi-select other_languages
    resp = col.post(
        "/speakers",
        data={
            "age_group": "26-35",
            "gender": "male",
            "region": "Injected<script>",
            "native_language": "InvalidLang",
            "other_languages": ["Pular", "Français", "InjectedXSS"],
            "consent_status": "granted",
            "action": "save_and_collect",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    loc = resp.headers.get("location", "")
    assert loc.startswith("/record?session_id=")
    created_session_id = uuid.UUID(loc.split("session_id=", 1)[1])

    # 2. Forged collector name on POST /sessions is ignored (anti-spoofing)
    db = SessionLocal()
    try:
        sess1 = db.query(SessionModel).filter(SessionModel.id == created_session_id).first()
        assert sess1 is not None
        assert sess1.collector == "Enquêteur Réel"
        assert sess1.collector_user_id == col_id
        assert sess1.location == "Conakry"  # sanitized fallback

        spk = db.query(Speaker).filter(Speaker.id == sess1.speaker_id).first()
        assert spk is not None
        assert spk.region == "Conakry"
        assert spk.native_language == "Soussou"
        assert spk.other_languages == "Français, Pular"
        spk_id = spk.id

        # Audit logs recorded
        audits = db.query(AuditLog).filter(AuditLog.actor_user_id == col_id).all()
        actions = {a.action for a in audits}
        assert "speaker.create" in actions
        assert "session.create" in actions
    finally:
        db.close()

    r_sess2 = col.post(
        "/sessions",
        data={
            "speaker_id": str(spk_id),
            "location": "Kindia",
            "environment": "outdoor",
            "target_task": "asr",
            "device": "smartphone_mic",
            "collector": "Fake Spoofed Name",
        },
        follow_redirects=False,
    )
    assert r_sess2.status_code == 303

    # 3. Creating an image prompt via web form tags language='mul'
    title_img = f"Image Mul Test {uuid.uuid4().hex[:5]}"
    r_p = col.post(
        "/prompts",
        data={
            "prompt_type": "image",
            "title": title_img,
            "content": "Décrivez la scène",
            "difficulty": "easy",
        },
        follow_redirects=False,
    )
    assert r_p.status_code == 303

    # 4. Anti-spoofing on recording evaluation & transcription (reviewer/transcriber forced to current_user)
    rev = TestClient(app)
    assert rev.post("/login", data={"email": rev_email, "password": cred}, follow_redirects=False).status_code == 303

    db = SessionLocal()
    try:
        prompt_img = db.query(Prompt).filter(Prompt.title == title_img).first()
        assert prompt_img is not None
        assert prompt_img.language == "mul"

        sess2 = (
            db.query(SessionModel)
            .filter(SessionModel.speaker_id == spk_id, SessionModel.location == "Kindia")
            .first()
        )
        assert sess2 is not None
        assert sess2.collector == "Enquêteur Réel"
        assert sess2.collector_user_id == col_id

        rec = Recording(
            recording_code=f"REC_UX_{uuid.uuid4().hex[:6]}",
            session_id=sess2.id,
            audio_object_key="raw/test/ux.wav",
            recording_status="uploaded",
        )
        db.add(rec)
        db.commit()
        db.refresh(rec)
        rec_id = rec.id
    finally:
        db.close()

    r_eval = rev.post(
        f"/recordings/{rec_id}/evaluate",
        data={
            "action": "validate",
            "audio_quality": "good",
            "noise_level": "low",
            "speech_present": "true",
            "reviewer": "Spoofed Reviewer",
        },
        follow_redirects=False,
    )
    assert r_eval.status_code == 303

    r_tr = rev.post(
        f"/transcriptions/{rec_id}",
        data={
            "transcription_text": "Mɔxɔe na makiti kui",
            "transcriber": "Spoofed Transcriber",
        },
        follow_redirects=False,
    )
    assert r_tr.status_code == 303

    db = SessionLocal()
    try:
        qa = db.query(QualityAnnotation).filter(QualityAnnotation.recording_id == rec_id).first()
        assert qa is not None
        assert qa.reviewer == "Réviseur Réel"
        assert qa.reviewer_user_id == rev_id

        tr = db.query(Transcription).filter(Transcription.recording_id == rec_id).first()
        assert tr is not None
        assert tr.transcriber == "Réviseur Réel"
        assert tr.author_user_id == rev_id
        assert tr.language == "sus"
    finally:
        db.close()


def test_recording_speaker_filter_and_reassign_anti_leakage():
    """Verify /recordings speaker filter + group-by-speaker + anti-leakage speaker reassignment & audit."""
    from app.models import AuditLog, Recording, Session as SessionModel, Speaker
    from app.schemas.session import SessionCreate
    from app.schemas.speaker import SpeakerCreate
    from app.services import session as session_service
    from app.services import speaker as speaker_service

    cred = uuid.uuid4().hex
    col_email = f"col_re_{uuid.uuid4().hex[:6]}@alora.local"
    rev_email = f"rev_re_{uuid.uuid4().hex[:6]}@alora.local"
    db = SessionLocal()
    try:
        auth_service.create_user(db, col_email, "Col Reassign", cred, role="collector")
        rev_user = auth_service.create_user(db, rev_email, "Rev Reassign", cred, role="reviewer")
        rev_id = rev_user.id

        spk_orig = speaker_service.create_speaker(
            db, SpeakerCreate(age_group="26-35", gender="male", region="Kindia", native_language="Soussou")
        )
        sess_orig = session_service.create_session(
            db, SessionCreate(speaker_id=spk_orig.id, location="Kindia", target_task="asr", language="sus", source="public_web")
        )
        rec_a = Recording(recording_code=f"REC_RA_{uuid.uuid4().hex[:6]}", session_id=sess_orig.id, audio_object_key="raw/t/a.wav", duration_seconds=12.0)
        rec_b = Recording(recording_code=f"REC_RB_{uuid.uuid4().hex[:6]}", session_id=sess_orig.id, audio_object_key="raw/t/b.wav", duration_seconds=15.0)
        rec_c = Recording(recording_code=f"REC_RC_{uuid.uuid4().hex[:6]}", session_id=sess_orig.id, audio_object_key="raw/t/c.wav", duration_seconds=18.0)
        db.add_all([rec_a, rec_b, rec_c])
        db.commit()
        spk_orig_id, sess_orig_id = spk_orig.id, sess_orig.id
        rec_a_id, rec_b_id, rec_c_id = rec_a.id, rec_b.id, rec_c.id
    finally:
        db.close()

    # 1. RBAC: collector cannot reassign speakers or edit speaker metadata (403)
    col = TestClient(app)
    assert col.post("/login", data={"email": col_email, "password": cred}, follow_redirects=False).status_code == 303
    assert col.post(f"/recordings/{rec_b_id}/reassign-speaker", data={"mode": "new"}, follow_redirects=False).status_code == 403
    assert col.post(f"/recordings/{rec_a_id}/update-speaker-metadata", data={"gender": "female", "age_group": "26-35"}, follow_redirects=False).status_code == 403

    # 2. Reviewer filters and groups /recordings by speaker + fixes wrong gender metadata
    rev = TestClient(app)
    assert rev.post("/login", data={"email": rev_email, "password": cred}, follow_redirects=False).status_code == 303
    r_fix = rev.post(
        f"/recordings/{rec_a_id}/update-speaker-metadata",
        data={"gender": "female", "age_group": "36-50"},
        follow_redirects=False,
    )
    assert r_fix.status_code == 303
    db = SessionLocal()
    try:
        fixed = db.query(Speaker).filter(Speaker.id == spk_orig_id).first()
        assert fixed.gender == "female" and fixed.age_group == "36-50"
        assert db.query(AuditLog).filter(AuditLog.actor_user_id == rev_id, AuditLog.action == "speaker.update_metadata").count() == 1
    finally:
        db.close()
    r_filt = rev.get(f"/recordings?speaker_id={spk_orig_id}&group_by=speaker")
    assert r_filt.status_code == 200
    assert str(rec_a_id) in r_filt.text and str(rec_b_id) in r_filt.text

    # 3. Reassign rec_b to a NEW anonymous speaker (rec_a must stay on original speaker!)
    r_new = rev.post(
        f"/recordings/{rec_b_id}/reassign-speaker",
        data={"mode": "new", "new_gender": "female", "new_age_group": "unknown", "reason": "2e voix féminine"},
        follow_redirects=False,
    )
    assert r_new.status_code == 303
    assert "msg=" in r_new.headers.get("location", "")

    db = SessionLocal()
    try:
        db_a = db.query(Recording).filter(Recording.id == rec_a_id).first()
        db_b = db.query(Recording).filter(Recording.id == rec_b_id).first()
        assert db_a.session_id == sess_orig_id
        assert db_b.session_id != sess_orig_id
        new_sess_id = db_b.session_id
        new_spk = db.query(Speaker).filter(Speaker.id == db_b.session.speaker_id).first()
        assert new_spk is not None and new_spk.id != spk_orig_id
        assert new_spk.gender == "female"
        assert new_spk.age_group == "unknown"
        assert new_spk.region == "Kindia"
        new_spk_id = new_spk.id
    finally:
        db.close()

    # 4. Reassign rec_c to the EXISTING newly created speaker (must reuse compatible session!)
    r_ex = rev.post(
        f"/recordings/{rec_c_id}/reassign-speaker",
        data={"mode": "existing", "target_speaker_id": str(new_spk_id), "reason": "Même voix que rec_b"},
        follow_redirects=False,
    )
    assert r_ex.status_code == 303

    db = SessionLocal()
    try:
        db_c = db.query(Recording).filter(Recording.id == rec_c_id).first()
        assert db_c.session_id == new_sess_id
        audits = db.query(AuditLog).filter(AuditLog.actor_user_id == rev_id, AuditLog.action == "recording.reassign_speaker").all()
        assert len(audits) == 2
    finally:
        db.close()


def test_admin_password_reset_self_change_and_session_revocation():
    from app.models import AuditLog

    def _login_client(email: str, password: str, ip: str = "198.51.100.10") -> TestClient:
        c = TestClient(app)
        resp = c.post(
            "/login",
            data={"email": email, "password": password},
            headers={"X-Forwarded-For": ip},
            follow_redirects=False,
        )
        assert resp.status_code == 303, f"Login failed for {email}: {resp.status_code}"
        return c

    db = SessionLocal()
    try:
        auth_service.create_user(db, "pw.admin@alora.local", "PW Admin", "AdminPass2026!", "admin")
        auth_service.create_user(db, "pw.rev@alora.local", "PW Reviewer", "RevPass2026!", "reviewer")
        col_u = auth_service.create_user(db, "pw.col@alora.local", "PW Collector", "ColPass2026!", "collector")
        col_id = col_u.id
    finally:
        db.close()

    adm = _login_client("pw.admin@alora.local", "AdminPass2026!")
    rev = _login_client("pw.rev@alora.local", "RevPass2026!")
    col_sess1 = _login_client("pw.col@alora.local", "ColPass2026!")

    # Collector is currently logged in
    assert col_sess1.get("/record", follow_redirects=False).status_code == 200

    # 1. RBAC: reviewer cannot reset someone else's password
    r_forb = rev.post(
        f"/admin/users/{col_id}/reset-password",
        data={"new_password": "HackedPass123!"},
        follow_redirects=False,
    )
    assert r_forb.status_code == 403

    # 2. Validation: password too short (< 8 chars) is rejected and does NOT revoke session
    r_short = adm.post(
        f"/admin/users/{col_id}/reset-password",
        data={"new_password": "short"},
        follow_redirects=False,
    )
    assert r_short.status_code == 303
    assert "err=" in r_short.headers["location"]
    assert col_sess1.get("/record", follow_redirects=False).status_code == 200

    # 3. Admin resets collector's password -> immediately revokes collector's active session!
    r_reset = adm.post(
        f"/admin/users/{col_id}/reset-password",
        data={"new_password": "TempReset2026!"},
        follow_redirects=False,
    )
    assert r_reset.status_code == 303
    assert "msg=" in r_reset.headers["location"]

    # Old session cookie MUST now be rejected (redirected to /login)
    r_revoked = col_sess1.get("/record", follow_redirects=False)
    assert r_revoked.status_code == 303
    assert "/login" in r_revoked.headers["location"]

    # Old password fails, new temporary password succeeds
    c_fail = TestClient(app)
    assert (
        c_fail.post(
            "/login",
            data={"email": "pw.col@alora.local", "password": "ColPass2026!"},
            headers={"X-Forwarded-For": "198.51.100.11"},
        ).status_code
        == 401
    )
    col_sess2 = _login_client("pw.col@alora.local", "TempReset2026!", ip="198.51.100.12")
    col_sess_other = _login_client("pw.col@alora.local", "TempReset2026!", ip="198.51.100.13")
    assert col_sess2.get("/record", follow_redirects=False).status_code == 200
    assert col_sess_other.get("/record", follow_redirects=False).status_code == 200

    # 4. Self-service password change: wrong current password -> 400
    r_bad = col_sess2.post(
        "/account/password",
        data={
            "current_password": "WrongPassword!",
            "new_password": "PersonalStrong2026!",
            "confirm_password": "PersonalStrong2026!",
        },
    )
    assert r_bad.status_code == 400

    # Valid self-service change -> keeps col_sess2 logged in, revokes col_sess_other!
    r_ok = col_sess2.post(
        "/account/password",
        data={
            "current_password": "TempReset2026!",
            "new_password": "PersonalStrong2026!",
            "confirm_password": "PersonalStrong2026!",
        },
    )
    assert r_ok.status_code == 200
    assert "Mot de passe mis à jour" in r_ok.text
    assert col_sess2.get("/record", follow_redirects=False).status_code == 200

    # Other browser session MUST be revoked
    r_other = col_sess_other.get("/record", follow_redirects=False)
    assert r_other.status_code == 303
    assert "/login" in r_other.headers["location"]

    # 5. Audit logs exist and NEVER contain plaintext passwords
    db = SessionLocal()
    try:
        reset_logs = db.query(AuditLog).filter(AuditLog.action == "user.reset_password", AuditLog.target_id == str(col_id)).all()
        change_logs = db.query(AuditLog).filter(AuditLog.action == "user.change_password", AuditLog.target_id == str(col_id)).all()
        assert len(reset_logs) == 1
        assert len(change_logs) == 1
        for log in reset_logs + change_logs:
            assert "TempReset2026!" not in str(log.details or "")
            assert "PersonalStrong2026!" not in str(log.details or "")
    finally:
        db.close()
