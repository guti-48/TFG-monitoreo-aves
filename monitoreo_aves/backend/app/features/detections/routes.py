from dataclasses import asdict
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session, joinedload

from ...core import database
from ...domain import models, schemas
from ..locations import service as locations
from . import media as review_media
from .serializers import serializar_deteccion
from ..replication import reviews as review_sync


router = APIRouter()


def _get_detection_or_404(detection_id: int, db: Session) -> models.Detection:
    detection = (
        db.query(models.Detection)
        .filter(models.Detection.id == detection_id)
        .first()
    )
    if detection is None:
        raise HTTPException(status_code=404, detail="Detection not found")
    return detection


def _validate_audio_timing(detection: schemas.DetectionCreate) -> None:
    start = detection.audio_start_seconds
    end = detection.audio_end_seconds

    if (start is None) != (end is None):
        raise HTTPException(
            status_code=422,
            detail="audio_start_seconds and audio_end_seconds must be provided together",
        )

    if start is not None and end is not None and end <= start:
        raise HTTPException(
            status_code=422,
            detail="audio_end_seconds must be greater than audio_start_seconds",
        )


@router.post("/detections/", response_model=schemas.DetectionResponse)
def create_detection(
    detection: schemas.DetectionCreate,
    db: Session = Depends(database.get_db),
):
    _validate_audio_timing(detection)

    db_device = locations.get_or_create_device(db, detection.device_name)
    deployment = locations.resolve_event_deployment(
        db,
        device=db_device,
        observed_at=detection.timestamp,
        site_code=detection.site_code,
        deployment_public_id=detection.deployment_public_id,
    )

    existing_detection = (
        db.query(models.Detection)
        .filter(
            models.Detection.deployment_id == deployment.id,
            models.Detection.timestamp == detection.timestamp,
            models.Detection.species == detection.species,
            models.Detection.filename == detection.filename,
        )
        .first()
    )

    if existing_detection:
        timing_updated = False
        if (
            existing_detection.audio_start_seconds is None
            and detection.audio_start_seconds is not None
        ):
            existing_detection.audio_start_seconds = detection.audio_start_seconds
            timing_updated = True
        if (
            existing_detection.audio_end_seconds is None
            and detection.audio_end_seconds is not None
        ):
            existing_detection.audio_end_seconds = detection.audio_end_seconds
            timing_updated = True

        if timing_updated:
            db.commit()
            db.refresh(existing_detection)

        return serializar_deteccion(existing_detection, db)

    new_detection = models.Detection(
        species=detection.species,
        confidence=detection.confidence,
        timestamp=detection.timestamp,
        filename=detection.filename,
        device_id=db_device.id,
        deployment_id=deployment.id,
        amplitude=detection.amplitude,
        audio_start_seconds=detection.audio_start_seconds,
        audio_end_seconds=detection.audio_end_seconds,
    )

    db.add(new_detection)
    db.commit()
    db.refresh(new_detection)
    return serializar_deteccion(new_detection, db)


@router.get("/detections/", response_model=list[schemas.DetectionResponse])
def read_detections(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=2000),
    site_id: int | None = Query(default=None, ge=1),
    deployment_id: int | None = Query(default=None, ge=1),
    device_id: int | None = Query(default=None, ge=1),
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    db: Session = Depends(database.get_db),
):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=422,
            detail="date_from no puede ser posterior a date_to",
        )

    query = (
        db.query(models.Detection)
        .options(
            joinedload(models.Detection.review),
            joinedload(models.Detection.review_sync),
            joinedload(models.Detection.deployment).joinedload(
                models.Deployment.site
            ),
        )
    )
    if site_id is not None:
        query = query.filter(
            models.Detection.deployment.has(
                models.Deployment.site_id == site_id
            )
        )
    if deployment_id is not None:
        query = query.filter(models.Detection.deployment_id == deployment_id)
    if device_id is not None:
        query = query.filter(models.Detection.device_id == device_id)
    if date_from is not None:
        query = query.filter(models.Detection.timestamp >= date_from)
    if date_to is not None:
        query = query.filter(models.Detection.timestamp <= date_to)

    detections = query.order_by(models.Detection.timestamp.desc()).offset(
        skip
    ).limit(limit).all()
    return [serializar_deteccion(detection, db) for detection in detections]


@router.get(
    "/detections/{detection_id}/review-media",
    response_model=schemas.DetectionReviewMediaResponse,
)
def get_detection_review_media(
    detection_id: int,
    db: Session = Depends(database.get_db),
):
    detection = _get_detection_or_404(detection_id, db)

    try:
        audio_path = review_media.resolve_audio_path(
            detection.filename,
            detection.deployment,
        )
        duration = review_media.get_audio_duration(audio_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    window = review_media.build_review_window(
        duration,
        detection.audio_start_seconds,
        detection.audio_end_seconds,
    )
    diagnostics = review_media.analyze_review_audio(audio_path, window)

    return {
        "audio_url": f"/detections/{detection_id}/audio",
        "spectrogram_url": (
            f"/detections/{detection_id}/review-spectrogram"
            f"?v={review_media.REVIEW_RENDER_VERSION}"
        ),
        "spectrogram_description": (
            "Vista realzada entre 250 Hz y 10 kHz, normalizada contra el fondo "
            "estacionario para destacar eventos."
        ),
        "audio_duration_seconds": window.audio_duration_seconds,
        "review_start_seconds": window.review_start_seconds,
        "review_end_seconds": window.review_end_seconds,
        "review_duration_seconds": window.review_duration_seconds,
        "audio_start_seconds": window.audio_start_seconds,
        "audio_end_seconds": window.audio_end_seconds,
        "timing_available": window.timing_available,
        "diagnostics": asdict(diagnostics),
    }


@router.get("/detections/{detection_id}/review-spectrogram")
def get_detection_review_spectrogram(
    detection_id: int,
    db: Session = Depends(database.get_db),
):
    detection = _get_detection_or_404(detection_id, db)

    try:
        audio_path = review_media.resolve_audio_path(
            detection.filename,
            detection.deployment,
        )
        duration = review_media.get_audio_duration(audio_path)
        window = review_media.build_review_window(
            duration,
            detection.audio_start_seconds,
            detection.audio_end_seconds,
        )
        image_path = review_media.get_review_spectrogram_path(
            detection.id,
            audio_path,
            window,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return FileResponse(
        image_path,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.patch(
    "/detections/{detection_id}/review",
    response_model=schemas.DetectionReviewResponse,
)
def update_detection_review(
    detection_id: int,
    review_data: schemas.DetectionReviewUpdate,
    db: Session = Depends(database.get_db),
):
    detection = _get_detection_or_404(detection_id, db)

    if review_data.status == "corrected" and not review_data.corrected_species:
        raise HTTPException(
            status_code=400,
            detail="corrected_species is required when status is corrected",
        )

    try:
        return review_sync.write_review(db, detection, review_data)
    except review_sync.ReplicaConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc



@router.get(
    "/detections/{detection_id}/review",
    response_model=schemas.DetectionReviewResponse,
)
def get_detection_review(
    detection_id: int,
    db: Session = Depends(database.get_db),
):
    _get_detection_or_404(detection_id, db)

    review = (
        db.query(models.DetectionReview)
        .filter(models.DetectionReview.detection_id == detection_id)
        .first()
    )

    if review is None:
        raise HTTPException(status_code=404, detail="Detection review not found")

    return review


NOISE_OPTION = "Ruido ambiente"
_birdnet_analyzer = None


def _regional_species(lat: float, lon: float, when: datetime) -> list[str]:
    """Lista de BirdNET (meta-modelo) para la zona y la semana del año."""
    global _birdnet_analyzer
    try:
        if _birdnet_analyzer is None:
            from birdnetlib.analyzer import Analyzer

            _birdnet_analyzer = Analyzer()
        week_48 = min(48, max(1, int(when.timetuple().tm_yday / 365 * 48) + 1))
        # shortcut: sin cache entre peticiones; el meta-modelo es rapido, cachear si molesta
        names = _birdnet_analyzer.return_predicted_species_list(
            lat=lat, lon=lon, week_48=week_48
        )
        return [name.split("_", 1)[-1] for name in names]
    except Exception:
        return []


@router.get("/species/options")
def get_species_options(
    site_id: int | None = Query(default=None, ge=1),
    deployment_id: int | None = Query(default=None, ge=1),
    db: Session = Depends(database.get_db),
):
    query = (
        db.query(models.Detection.species)
        .filter(models.Detection.species.isnot(None))
    )
    if site_id is not None:
        query = query.filter(
            models.Detection.deployment.has(
                models.Deployment.site_id == site_id
            )
        )
    if deployment_id is not None:
        query = query.filter(models.Detection.deployment_id == deployment_id)
    options = {row[0] for row in query.distinct().all() if row[0]}

    site = None
    if deployment_id is not None:
        deployment = db.get(models.Deployment, deployment_id)
        site = deployment.site if deployment else None
    elif site_id is not None:
        site = db.get(models.Site, site_id)
    if site is not None and site.lat is not None and site.lon is not None:
        options.update(_regional_species(site.lat, site.lon, datetime.now()))

    options.add(NOISE_OPTION)
    return sorted(options, key=str.casefold)


@router.get("/detections/{detection_id}/audio")
def get_detection_audio(
    detection_id: int,
    db: Session = Depends(database.get_db),
):
    detection = _get_detection_or_404(detection_id, db)
    try:
        audio_path = review_media.resolve_audio_path(
            detection.filename,
            detection.deployment,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return FileResponse(
        audio_path,
        media_type="audio/wav",
        filename=audio_path.name,
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/detections/{detection_id}/spectrogram")
def get_detection_spectrogram(
    detection_id: int,
    db: Session = Depends(database.get_db),
):
    detection = _get_detection_or_404(detection_id, db)
    try:
        image_path = review_media.resolve_spectrogram_path(
            detection.filename,
            detection.deployment,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return FileResponse(
        image_path,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/detections/{detection_id}/review-sync")
def get_review_sync(detection_id: int, db: Session = Depends(database.get_db)):
    detection = _get_detection_or_404(detection_id, db)
    review_sync.bootstrap_reviews(db)
    return review_sync.review_state(db, detection)


@router.post("/detections/{detection_id}/review-resolve", response_model=schemas.DetectionReviewResponse)
def resolve_review(detection_id: int, resolution: review_sync.ReviewResolution,
                   db: Session = Depends(database.get_db)):
    detection = _get_detection_or_404(detection_id, db)
    try:
        return review_sync.write_review(db, detection, None, chosen_id=str(resolution.chosen_id),
                                        expected_heads=[str(v) for v in resolution.expected_heads])
    except review_sync.ReplicaConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc