import json
import sqlite3
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
import numpy as np
import pandas as pd
from math import sqrt

try:
    from backend.analisisBiodiversidad import ACOUSTIC_METRICS_VERSION, DB_PATH, DETECCIONES_UNICAS, METRICAS_UNICAS, _limpiar_detecciones, conectar_db, FILTRO_RUIDO
except ModuleNotFoundError:
    from analisisBiodiversidad import ACOUSTIC_METRICS_VERSION, DB_PATH, DETECCIONES_UNICAS, METRICAS_UNICAS, _limpiar_detecciones, conectar_db, FILTRO_RUIDO

INDICES_ACUSTICOS = (
    ("aci", "ACI", "Complejidad acustica: variacion de la intensidad entre tramos de tiempo."),
    ("adi", "ADI", "Diversidad acustica: reparto de la energia entre bandas de frecuencia."),
    ("aei", "AEI", "Uniformidad acustica: cuan parejo es el reparto entre bandas."),
    ("bio", "BIO", "Bioacustica: energia en la banda donde cantan las aves."),
    ("ndsi", "NDSI", "Paisaje sonoro: -1 dominado por ruido humano, +1 por sonidos biologicos."),
    ("h", "H", "Entropia acustica total."),
)
_CLAVES = [clave for clave, _, _ in INDICES_ACUSTICOS]

# Por debajo de este numero de muestras en un dia (unos 12 min a 60 s cada una) la media diaria
# se marca como poco fiable en lugar de ocultarla.
MUESTRAS_MINIMAS_DIA = 12
#Lo mismo con menos detecciones de 10, se marcara como poco fiable
DETECCIONES_MINIMAS_SEMANA = 10
#tramos de confianza de birdnet para medir cuanto acierta
LIMITES_CONFIANZA = [0.0, 0.7, 0.8, 0.9, 1.01]
ETIQUETAS_CONFIANZA = ["<70%", "70%-80%", "80%-90%", ">=90%"]
ESTADOS_DECIDIDOS = ["validated", "noise", "corrected"]
MIN_REVISIONES_ESPECIES = 5

def _vacio(motivo, legacy_excluidas=0):
    return {
        "available": False,
        "reason": motivo,
        "metrics_version": ACOUSTIC_METRICS_VERSION,
        "legacy_excluded": legacy_excluidas,
        "indices": [],
        "daily": [],
        "hourly": [],
    }

def _limpio(valor, decimales):
    return None if valor is None or pd.isna(valor) else round(float(valor), decimales)

def serie_indices_acusticos(
    site_id=None, deployment_id=None, device_id=None, db_path=None
):
    """
    Media diaria y perfil por hora de cada indice acustico (solo ``maad-v2``).
    Las horas son las del nodo tal como las guarda (hora local de la Raspberry).
    """
    filtros, params = [METRICAS_UNICAS], []
    if site_id is not None:
        filtros.append("p.site_id = ?")
        params.append(int(site_id))
    if deployment_id is not None:
        filtros.append("am.deployment_id = ?")
        params.append(int(deployment_id))
    if device_id is not None:
        filtros.append("am.device_id = ?")
        params.append(int(device_id))
    donde = (" AND " + " AND ".join(filtros)) if filtros else ""

    try:
        with sqlite3.connect(db_path or DB_PATH) as conexion:
            legacy = conexion.execute(
                f"""SELECT COUNT(*) FROM audio_metrics am
                    JOIN deployments p ON am.deployment_id = p.id
                    WHERE COALESCE(am.acoustic_metrics_version, 'legacy-v1') != ?{donde}""",
                (ACOUSTIC_METRICS_VERSION, *params),
            ).fetchone()[0]
            df = pd.read_sql_query(
                f"""SELECT am.timestamp, am.rms, {", ".join("am." + c for c in _CLAVES)}
                    FROM audio_metrics am
                    JOIN deployments p ON am.deployment_id = p.id
                    WHERE am.acoustic_metrics_version = ?{donde}
                    ORDER BY am.timestamp""",
                conexion,
                params=(ACOUSTIC_METRICS_VERSION, *params),
            )
    except sqlite3.Error as error:
        return _vacio(f"No se pudo leer la base de datos: {error}")

    df["ts"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df = df.dropna(subset=["ts"])
    if df.empty:
        return _vacio("Sin metricas del metodo actual en este alcance", legacy)

    df["fecha"] = df["ts"].dt.strftime("%Y-%m-%d")
    df["hora"] = df["ts"].dt.hour

    diario = []
    for fecha, grupo in df.groupby("fecha"):
        fila = {"date": fecha, "n": int(len(grupo)), "low_sample": bool(len(grupo) < MUESTRAS_MINIMAS_DIA)}
        for clave in _CLAVES:
            fila[clave] = _limpio(grupo[clave].mean(), 3)
        diario.append(fila)

    por_hora = []
    for hora, grupo in df.groupby("hora"):
        fila = {"hour": int(hora), "n": int(len(grupo))}
        for clave in _CLAVES:
            fila[clave] = _limpio(grupo[clave].mean(), 3)
        por_hora.append(fila)

    return {
        "available": True,
        "metrics_version": ACOUSTIC_METRICS_VERSION,
        "legacy_excluded": int(legacy),
        "samples": int(len(df)),
        "days": int(df["fecha"].nunique()),
        "period_start": df["ts"].min().isoformat(),
        "period_end": df["ts"].max().isoformat(),
        "min_samples_per_day": MUESTRAS_MINIMAS_DIA,
        "indices": [{"key": k, "label": l, "description": d} for k, l, d in INDICES_ACUSTICOS],
        "daily": diario,
        "hourly": por_hora,
    }


def _ciclos_por_hora(site_id=None, deployment_id=None, device_id=None):
    # Ch de la ecuacion 6.1: audio_metrics guarda una fila por ciclo aunque no haya detecciones,
    # asi que cuenta todas las versiones (legacy-v1 tambien fue un ciclo grabado).
    filtros, params = [METRICAS_UNICAS], []
    if site_id is not None:
        filtros.append("p.site_id = ?")
        params.append(int(site_id))
    if deployment_id is not None:
        filtros.append("am.deployment_id = ?")
        params.append(int(deployment_id))
    if device_id is not None:
        filtros.append("am.device_id = ?")
        params.append(int(device_id))
    donde = (" WHERE " + " AND ".join(filtros)) if filtros else ""
    with sqlite3.connect(DB_PATH) as conexion:
        df = pd.read_sql_query(
            f"SELECT am.timestamp FROM audio_metrics am JOIN deployments p ON am.deployment_id = p.id{donde}",
            conexion,
            params=params,
        )
    horas = pd.to_datetime(df["timestamp"], errors="coerce").dropna().dt.hour
    return horas.value_counts().to_dict()


def actividad_por_hora(site_id=None, deployment_id=None, device_id=None):
    #deteccion de aves y especies distintas por hora del dia
    df = _limpiar_detecciones(conectar_db(site_id, deployment_id, device_id))
    df["ts"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df = df.dropna(subset=["ts"])
    if df.empty:
        return {"available":False, "reason": "Sin detecciones de aves en este alcance", "hourly":[]}

    df["hora"] = df["ts"].dt.hour
    porHora = df.groupby("hora").agg(detections=("species", "size"), species=("species", "nunique"))
    ciclos = _ciclos_por_hora(site_id, deployment_id, device_id)
    horas = []
    for hora in range(24):
        detecciones = int(porHora.loc[hora, "detections"]) if hora in porHora.index else 0
        ch = int(ciclos.get(hora, 0))
        horas.append({
            "hour": hora,
            "detections": detecciones,
            "species": int(porHora.loc[hora, "species"]) if hora in porHora.index else 0,
            "cycles": ch,
            # Rh = Nh / Ch (detecciones por minuto grabado). Sin ciclos no hay informacion: None, no 0.
            "rate": round(detecciones / ch, 3) if ch else None,
        })
    return {
        "available": True,
        "total": int(len(df)),
        "days": int(df["ts"].dt.date.nunique()),
        "period_start": df["ts"].min().isoformat(),
        "period_end": df["ts"].max().isoformat(),
        "cycles": int(sum(ciclos.values())),
        "hourly": horas,
    }

def _shannon(conteos):
    #conteos: serie de detecciones por especie
    p = conteos / conteos.sum()
    return max(0.0, float(-(p * np.log(p)).sum())) 

def _chao1(conteos):
    f1 = int((conteos==1).sum())
    f2 = int((conteos==2).sum())
    return len(conteos) + f1 * (f1-1) / (2 * (f2+1)), f1, f2

def _acumulacion(df):
    vistas = set()
    curva = []
    for n, (fecha, grupo) in enumerate(df.groupby(df["ts"].dt.date), start=1):
        vistas |= set(grupo["species"])
        curva.append({"day": n, "date": fecha.isoformat(), "species": len(vistas)})
    return curva


def diversidad_semanal(site_id = None, deployment_id = None, device_id = None):
    #riqueza por semana (shannon)
    df = _limpiar_detecciones(conectar_db(site_id, deployment_id, device_id))
    df["ts"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df = df.dropna(subset=["ts"])
    if df.empty:
        return {"available":False, "reason": "Sin detecciones de ave en este alacance", "weekly":[]}
    df["semana"] = df["ts"].dt.to_period("W-SUN").dt.start_time
    semanal = []
    for semana, grupo in df.groupby("semana"):
        conteos = grupo["species"].value_counts()
        semanal.append({
            "week": semana.date().isoformat(),
            "detections": int(len(grupo)),
            "richness": int(len(conteos)),
            "shannon": round(_shannon(conteos), 3),
            "low_sample": bool(len(grupo) < DETECCIONES_MINIMAS_SEMANA),
        })

    estimado, f1, f2 = _chao1(df["species"].value_counts())

    return {
        "available": True,
        "total": int(len(df)),
        "species": int(df["species"].nunique()),
        "weeks": len(semanal),
        "period_start": df["ts"].min().isoformat(),
        "period_end": df["ts"].max().isoformat(),
        "min_detections_per_week": DETECCIONES_MINIMAS_SEMANA,
        "weekly": semanal,
        "chao1": round(estimado, 1),
        "singletons": f1,
        "doubletons": f2,
        "accumulation": _acumulacion(df),
    }

def _wilson(aciertos, n, z=1.96):
    if n == 0:
        return None, None
    p = aciertos / n
    centro = (p + z * z / (2 * n)) / (1 + z * z / n)
    margen = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centro - margen), min(1.0, centro + margen)

def _precision(decididas):
    n = len(decididas)
    aciertos = int((decididas["status"] == "validated").sum())
    bajo, alto = _wilson(aciertos, n)
    return {
        "decided": n,
        "validated": aciertos,
        "precision": round(aciertos / n, 3) if n else None,
        "ci_low": None if bajo is None else round(bajo, 3),
        "ci_high": None if alto is None else round(alto, 3),
    }

def _revisiones(site_id = None, deployment_id = None, device_id = None):
    # detecciones con el estado de su revision humana
    consulta = """
    SELECT d.species, d.confidence, r.status
    FROM detections d
    JOIN deployments p ON d.deployment_id = p.id
    LEFT JOIN detection_reviews r ON r.detection_id = d.id
    WHERE """ + DETECCIONES_UNICAS + """
    """
    params = []
    if site_id is not None:
        consulta += " AND p.site_id = ?"
        params.append(int(site_id))
    if deployment_id is not None:
        consulta += " AND p.id = ?"
        params.append(int(deployment_id))
    if device_id is not None:
        consulta += " AND d.device_id = ?"
        params.append(int(device_id))
    conexion = sqlite3.connect(DB_PATH)
    try:
        return pd.read_sql_query(consulta, conexion, params=params)
    finally:
        conexion.close()

def fiabilidad_birdnet(site_id = None, deployment_id = None, device_id = None):
    # Cuanto acierta BirdNET segun tus revisiones: por tramo de confianza y por especie.
    df = _revisiones(site_id, deployment_id, device_id)
    df = df[~df["species"].str.contains(FILTRO_RUIDO, case=False, na=False)].copy()
    if df.empty:
        return {"available": False, "reason": "Sin detecciones de aves en este alcance", "bins": [], "species": []}

    df["tramo"] = pd.cut(df["confidence"], bins=LIMITES_CONFIANZA, labels=ETIQUETAS_CONFIANZA, right=False)
    decididas = df[df["status"].isin(ESTADOS_DECIDIDOS)]

    tramos = []
    for etiqueta in ETIQUETAS_CONFIANZA:
        del_tramo = df[df["tramo"] == etiqueta]
        tramos.append({
            "label": etiqueta,
            "detections": int(len(del_tramo)),
            "reviewed": int(del_tramo["status"].isin(ESTADOS_DECIDIDOS + ["doubtful"]).sum()),
            **_precision(decididas[decididas["tramo"] == etiqueta]),
        })

    especies = []
    for especie, grupo in decididas.groupby("species"):
        if len(grupo) >= MIN_REVISIONES_ESPECIES:
            especies.append({"species": especie, **_precision(grupo)})
    especies.sort(key=lambda fila: (fila["precision"], -fila["decided"]))

    return {
        "available": True,
        "detections": int(len(df)),
        "reviewed": int(df["status"].isin(ESTADOS_DECIDIDOS + ["doubtful"]).sum()),
        "min_reviews_per_species": MIN_REVISIONES_ESPECIES,
        **_precision(decididas),
        "bins": tramos,
        "species": especies,
    }


# ---------------------------------------------------------------------------
# Resumen del día (tarjeta del dashboard). Reglas fijas: reproducible y sin servicios externos.
# ---------------------------------------------------------------------------

_RUTA_NOMBRES = Path(__file__).resolve().parent.parent / "frontend" / "assets" / "species-names.json"
# Etiquetas no-ave de BirdNET V2.4, con su nombre en el texto del resumen.
RUIDOS_BIRDNET = {
    "Dog": "perros", "Engine": "motores", "Environmental": "sonido ambiental", "Fireworks": "pirotecnia",
    "Gun": "disparos", "Human non-vocal": "actividad humana", "Human vocal": "voces humanas",
    "Human whistle": "silbidos", "Noise": "ruido", "Power tools": "herramientas", "Siren": "sirenas",
}
# shortcut: gremios por género (no por especie); ampliar si aparecen especies fuera de estas listas.
GENEROS_ACUATICOS = {
    "Actitis", "Alcedo", "Anas", "Anser", "Ardea", "Ardeola", "Aythya", "Bubulcus", "Calidris", "Charadrius",
    "Chroicocephalus", "Ciconia", "Egretta", "Fulica", "Gallinago", "Gallinula", "Grus", "Himantopus",
    "Hydroprogne", "Ichthyaetus", "Ixobrychus", "Larus", "Limosa", "Mareca", "Netta", "Numenius",
    "Nycticorax", "Phalacrocorax", "Phoenicopterus", "Platalea", "Plegadis", "Pluvialis", "Podiceps",
    "Porphyrio", "Porzana", "Rallus", "Recurvirostra", "Spatula", "Sterna", "Tachybaptus", "Tringa",
    "Vanellus", "Zapornia",
}
GENEROS_RAPACES = {
    "Accipiter", "Aquila", "Asio", "Athene", "Bubo", "Buteo", "Circaetus", "Circus", "Elanus", "Falco",
    "Hieraaetus", "Milvus", "Otus", "Pernis", "Strix", "Tyto",
}
GENEROS_URBANOS = {
    "Apus", "Columba", "Corvus", "Delichon", "Hirundo", "Myiopsitta", "Passer", "Pica", "Psittacula",
    "Streptopelia", "Sturnus",
}


@lru_cache(maxsize=1)
def nombres_especies():
    """{"nombre inglés": ["científico", "español"]}, el mismo fichero que usa el dashboard."""
    try:
        return json.loads(_RUTA_NOMBRES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def nombre_cientifico(comun):
    return nombres_especies().get(comun, [""])[0]


def _nombre(comun, lang):
    return nombres_especies().get(comun, [None, comun])[1].lower() if lang == "es" else comun


def _pct(fraccion):
    return f"{fraccion * 100:.0f} %"


def _lista(nombres):
    nombres = list(nombres)
    return nombres[0] if len(nombres) == 1 else ", ".join(nombres[:-1]) + " y " + nombres[-1]


def _gremio(comun):
    genero = nombre_cientifico(comun).split(" ")[0]
    if genero in GENEROS_ACUATICOS:
        return "acuaticas"
    if genero in GENEROS_RAPACES:
        return "rapaces"
    if genero in GENEROS_URBANOS:
        return "urbanas"
    return "otras"


def resumen_del_dia(site_id=None, deployment_id=None, device_id=None, lang="es", ahora=None):
    """Resumen interpretativo del día en curso (o del último día con datos si hoy aún no hay)."""
    ahora = ahora or datetime.now()
    df = conectar_db(site_id, deployment_id, device_id)
    df["ts"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df = df.dropna(subset=["ts"])
    if df.empty:
        return {"available": False, "reason": "Sin detecciones en este alcance"}

    df["comun"] = df["species"].fillna("").astype(str).map(lambda v: v.split("_", 1)[1] if "_" in v else v)
    df["ruido"] = df["species"].str.contains(FILTRO_RUIDO, case=False, na=False)
    df["fecha"] = df["ts"].dt.date
    # Sin aves hoy (p. ej. de madrugada) se resume el último día con aves.
    con_aves = df[~df["ruido"] & (df["fecha"] <= ahora.date())]["fecha"]
    es_hoy = bool((con_aves == ahora.date()).any()) or con_aves.empty
    dia = ahora.date() if es_hoy else con_aves.max()
    hoy, previos = df[df["fecha"] == dia], df[df["fecha"] < dia]
    aves = hoy[~hoy["ruido"]]
    conteo = aves["comun"].value_counts()
    n_aves, riqueza, n_ruido = int(len(aves)), int(len(conteo)), int(hoy["ruido"].sum())
    puntos = []

    if n_aves == 0:
        puntos.append({"icon": "bi-moon-stars", "text": "Aún no se han registrado aves en esta jornada."})
    else:
        texto = f"{n_aves} detecciones de aves de {riqueza} especie{'s' if riqueza != 1 else ''}."
        diarios_previos = previos[~previos["ruido"]].groupby("fecha").size()
        if len(diarios_previos) >= 3:
            media = float(diarios_previos.mean())
            cambio = (n_aves - media) / media * 100 if media else 0
            if abs(cambio) >= 15:
                texto += (f" Es un {_pct(abs(cambio) / 100)} {'más' if cambio > 0 else 'menos'} que la media de los "
                          f"días anteriores ({media:.0f}/día)")
                texto += "." if es_hoy and cambio > 0 or not es_hoy else ", aunque el día aún no ha terminado."
            else:
                texto += f" Actividad en línea con la media de los días anteriores ({media:.0f}/día)."
        puntos.append({"icon": "bi-activity", "text": texto})

        top, cuota = conteo.index[0], conteo.iloc[0] / n_aves
        empate = riqueza > 1 and conteo.iloc[0] == conteo.iloc[1]
        texto = ("Ninguna especie destaca sobre las demás." if empate
                 else f"Especie dominante: {_nombre(top, lang)} ({_pct(cuota)} de las aves).")
        if riqueza > 1 and n_aves >= 10:
            pielou = _shannon(conteo.values) / np.log(riqueza)
            texto += (" La comunidad está muy concentrada en pocas especies." if pielou < 0.5
                      else " El reparto entre especies es equilibrado." if pielou >= 0.75
                      else " Hay algunas especies dominantes, pero con cierta variedad.")
        puntos.append({"icon": "bi-trophy", "text": texto})

        por_hora = aves.groupby(aves["ts"].dt.hour).size()
        pico = int(por_hora.idxmax())
        texto = f"El pico de actividad fue de {pico:02d}:00 a {pico:02d}:59"
        if 5 <= pico <= 9:
            texto += ", coherente con el coro del amanecer."
        elif 17 <= pico <= 21:
            texto += ", típico de la actividad del atardecer."
        else:
            texto += "."
        puntos.append({"icon": "bi-clock", "text": texto})

        gremios = pd.Series({c: _gremio(c) for c in conteo.index})
        acuaticas = list(gremios[gremios == "acuaticas"].index)
        rapaces = list(gremios[gremios == "rapaces"].index)
        urbanas = conteo[gremios[gremios == "urbanas"].index].sum() / n_aves
        if acuaticas:
            puntos.append({"icon": "bi-water", "text": (
                f"{len(acuaticas)} especie{'s' if len(acuaticas) != 1 else ''} ligada{'s' if len(acuaticas) != 1 else ''} "
                f"al agua ({_lista(_nombre(c, lang) for c in acuaticas[:3])}): la masa de agua cercana "
                "condiciona la comunidad que se escucha.")})
        if urbanas >= 0.5:
            puntos.append({"icon": "bi-buildings", "text": (
                f"El {_pct(urbanas)} de las aves son especies asociadas a núcleos urbanos: "
                "el entorno edificado pesa en el paisaje sonoro.")})
        if rapaces:
            puntos.append({"icon": "bi-binoculars", "text": (
                f"Se oyeron rapaces ({_lista(_nombre(c, lang) for c in rapaces[:3])}), "
                "indicador de que hay presas disponibles en la zona.")})

        nuevas = [c for c in conteo.index if c not in set(previos["comun"])]
        if nuevas and len(previos):
            puntos.append({"icon": "bi-stars", "text": (
                f"Primer registro en esta ubicación: {_lista(_nombre(c, lang) for c in nuevas[:3])}"
                f"{' y otras' if len(nuevas) > 3 else ''}.")})

    if len(hoy) >= 10:
        cuota_ruido = n_ruido / len(hoy)
        tipos = hoy[hoy["comun"].isin(RUIDOS_BIRDNET)]["comun"].value_counts()
        texto = f"El ruido supuso el {_pct(cuota_ruido)} de los registros"
        if len(tipos):
            texto += f" (sobre todo {_lista(RUIDOS_BIRDNET[t] for t in tipos.index[:2])})"
        texto += (": puede enmascarar cantos y reducir detecciones." if cuota_ruido >= 0.3
                  else ": entorno acústico tranquilo para la escucha.")
        puntos.append({"icon": "bi-volume-up", "text": texto})

    indices = serie_indices_acusticos(site_id, deployment_id, device_id)
    del_dia = next((d for d in indices.get("daily", []) if d["date"] == dia.isoformat()), None)
    if del_dia and del_dia.get("ndsi") is not None:
        ndsi = del_dia["ndsi"]
        puntos.append({"icon": "bi-soundwave", "text": (
            f"NDSI medio {ndsi:+.2f}: " + (
                "predominan los sonidos biológicos sobre los de origen humano." if ndsi > 0.2
                else "domina el ruido de origen humano (tráfico, maquinaria)." if ndsi < -0.2
                else "equilibrio entre sonidos biológicos y ruido humano.")
            + (" Muestra corta, interpretar con cautela." if del_dia.get("low_sample") else ""))})

    return {
        "available": True,
        "date": dia.isoformat(),
        "is_today": es_hoy,
        "generated_at": ahora.isoformat(timespec="minutes"),
        "stats": {"birds": n_aves, "species": riqueza, "noise": n_ruido},
        "points": puntos,
    }