import logging
from datetime import datetime

from fastapi import APIRouter, Query

try:
    from backend.analisisBiodiversidad import (
        obetenerActividadDiaria,
        obetenerDatosMapa,
        obtener_reporte_biodiversidad,
    )
except ModuleNotFoundError:
    from analisisBiodiversidad import (
        obetenerActividadDiaria,
        obetenerDatosMapa,
        obtener_reporte_biodiversidad,
    )

try:
    from backend.analisisCientifico import serie_indices_acusticos, actividad_por_hora, diversidad_semanal, fiabilidad_birdnet, resumen_del_dia
except ModuleNotFoundError:
    from analisisCientifico import serie_indices_acusticos, actividad_por_hora, diversidad_semanal, fiabilidad_birdnet, resumen_del_dia

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/analytics/biodiversity")
def get_biodiversity_report(
    site_id: int | None = Query(default=None, ge=1),
    deployment_id: int | None = Query(default=None, ge=1),
    device_id: int | None = Query(default=None, ge=1),
):
    try:
        return obtener_reporte_biodiversidad(
            site_id=site_id,
            deployment_id=deployment_id,
            device_id=device_id,
        )
    except Exception:
        logger.exception("No se pudo generar el reporte de biodiversidad")
        return []


@router.get("/analytics/map")
def get_map_data(
    device_id: int | None = Query(default=None, ge=1),
    site_id: int | None = Query(default=None, ge=1),
    deployment_id: int | None = Query(default=None, ge=1),
):
    try:
        return obetenerDatosMapa(
            device_id=device_id,
            site_id=site_id,
            deployment_id=deployment_id,
        )
    except Exception:
        logger.exception("No se pudieron obtener los datos del mapa")
        return {"error": "No se pudo generar el mapa"}


@router.get("/analytics/daily-activity")
def get_daily_activity(
    date: str,
    site_id: int | None = Query(default=None, ge=1),
    deployment_id: int | None = Query(default=None, ge=1),
    device_id: int | None = Query(default=None, ge=1),
):
    try:
        return obetenerActividadDiaria(
            date,
            site_id=site_id,
            deployment_id=deployment_id,
            device_id=device_id,
        )
    except Exception:
        logger.exception("No se pudo generar el informe diario")
        return []


@router.get("/analytics/acoustic-series")
def get_acoustic_series(
    site_id: int | None = Query(default=None, ge=1),
    deployment_id: int | None = Query(default=None, ge=1),
    device_id: int | None = Query(default=None, ge=1),
):
    try:
        return serie_indices_acusticos(
            site_id=site_id,
            deployment_id=deployment_id,
            device_id=device_id,
        )
    except Exception:
        logger.exception("No se pudo generar la serie de indices acusticos")
        return {"available": False, "reason": "No se pudo generar la serie", "indices": [], "daily": [], "hourly": []}


@router.get("/analytics/activity")
def get_activity(site_id: int | None = Query(default=None, ge=1),
                 deployment_id: int | None = Query(default=None, ge=1),
                 device_id: int | None = Query(default=None, ge=1)):

    try:
        return actividad_por_hora(site_id=site_id, deployment_id=deployment_id, device_id=device_id)
    except Exception:
        logger.exception("No se pudo generar el informe de actividad por hora")
        return{"available":False, "reason": "No se pudo generar el informe de actividad por hora", "hourly":[]}


@router.get("/analytics/diversity")
def get_diversity(site_id: int | None = Query(default=None, ge=1,),
                  deployment_id : int | None = Query(default=None, ge=1), 
                  device_id : int | None = Query(default = None, ge=1)):

    try:
        return diversidad_semanal(
            site_id=site_id,
            deployment_id=deployment_id,
            device_id=device_id
        )
    except Exception:
        logger.exception("No se pudo generar el informe de diversidad semanal")
        return {"available": False, "reason": "No se pudo generar el informe de diversidad semanal", "weekly": []}


@router.get("/analytics/reliability")
def get_reliability(site_id: int | None = Query(default=None, ge=1),
                    deployment_id: int | None = Query(default=None, ge=1),
                    device_id: int | None = Query(default=None, ge=1)):

    try:
        return fiabilidad_birdnet(site_id=site_id, deployment_id=deployment_id, device_id=device_id)
    except Exception:
        logger.exception("No se pudo generar el informe de fiabilidad de BirdNET")
        return {"available": False, "reason": "No se pudo generar el informe de fiabilidad de BirdNET", "reliability": []}

    

# El resumen se recalcula como mucho una vez por tramo de 6 h (00, 06, 12, 18) y alcance.
_resumenes: dict[tuple, dict] = {}


@router.get("/analytics/today-summary")
def get_today_summary(site_id: int | None = Query(default=None, ge=1),
                      deployment_id: int | None = Query(default=None, ge=1),
                      device_id: int | None = Query(default=None, ge=1),
                      lang: str = Query(default="es", pattern="^(es|en)$")):
    ahora = datetime.now()
    clave = (site_id, deployment_id, device_id, lang, ahora.date(), ahora.hour // 6)
    if clave not in _resumenes:
        try:
            resumen = resumen_del_dia(site_id=site_id, deployment_id=deployment_id, device_id=device_id, lang=lang, ahora=ahora)
        except Exception:
            logger.exception("No se pudo generar el resumen del dia")
            return {"available": False, "reason": "No se pudo generar el resumen del día"}
        if len(_resumenes) > 64:
            _resumenes.clear()
        _resumenes[clave] = resumen
    return _resumenes[clave]