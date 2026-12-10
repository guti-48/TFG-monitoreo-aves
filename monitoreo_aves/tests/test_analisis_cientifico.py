from datetime import datetime, timedelta, timezone

import pytest


def _metric(node, timestamp, filename, version, **valores):
    payload = {
        "timestamp": timestamp.isoformat(),
        "filename": filename,
        "device_name": node,
        "sample_rate": 48000,
        "duration": 60.0,
        "rms": 0.01,
        "acoustic_metrics_version": version,
        "aci": 100.0,
        "adi": 0.7,
        "aei": 0.3,
        "bio": 10.0,
        "ndsi": -0.2,
        "ht": 0.8,
        "hf": 0.6,
        "h": 0.48,
    }
    payload.update(valores)
    return payload


def _crear_nodo(client, node):
    response = client.post(
        "/devices/",
        json={"name": node, "location": "Parque", "lat": 37.38, "lon": -5.98, "location_source": "manual"},
    )
    assert response.status_code == 200


def test_serie_acustica_agrupa_por_dia_y_hora_y_excluye_el_metodo_antiguo(client):
    node = "raspberry-serie"
    _crear_nodo(client, node)

    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)
    muestras = [
        # dia 1: dos muestras a las 06 h y una a las 18 h
        (base, "a.wav", "maad-v2", {"ndsi": 0.1}),
        (base + timedelta(minutes=5), "b.wav", "maad-v2", {"ndsi": 0.3}),
        (base + timedelta(hours=12), "c.wav", "maad-v2", {"ndsi": -0.5}),
        # dia 2
        (base + timedelta(days=1), "d.wav", "maad-v2", {"ndsi": 0.5}),
        # metodo antiguo: no debe entrar en ninguna media
        (base + timedelta(minutes=10), "viejo.wav", "legacy-v1", {"ndsi": 0.99}),
    ]
    for timestamp, filename, version, valores in muestras:
        response = client.post("/audio-metrics/", json=_metric(node, timestamp, filename, version, **valores))
        assert response.status_code == 200
    device_id = response.json()["device_id"]

    response = client.get("/analytics/acoustic-series", params={"device_id": device_id})
    assert response.status_code == 200
    serie = response.json()

    assert serie["available"] is True
    assert serie["metrics_version"] == "maad-v2"
    assert serie["samples"] == 4
    assert serie["legacy_excluded"] == 1
    assert serie["days"] == 2
    assert {item["key"] for item in serie["indices"]} == {"aci", "adi", "aei", "bio", "ndsi", "h"}

    dias = {fila["date"]: fila for fila in serie["daily"]}
    primero = dias["2026-10-01"]
    assert primero["n"] == 3
    assert primero["ndsi"] == pytest.approx((0.1 + 0.3 - 0.5) / 3, abs=0.001)
    assert primero["low_sample"] is True  # muy por debajo de las muestras minimas por dia

    horas = {fila["hour"]: fila for fila in serie["hourly"]}
    # a las 06 h entran tres muestras: dos del dia 1 y la del dia 2
    assert horas[6]["n"] == 3 and horas[6]["ndsi"] == pytest.approx((0.1 + 0.3 + 0.5) / 3, abs=0.001)
    assert horas[18]["n"] == 1


def test_serie_acustica_sin_datos_del_metodo_actual_devuelve_no_disponible(client):
    node = "raspberry-solo-antiguo"
    _crear_nodo(client, node)
    response = client.post(
        "/audio-metrics/",
        json=_metric(node, datetime(2026, 7, 1, 6, 0, tzinfo=timezone.utc), "solo-viejo.wav", "legacy-v1"),
    )
    assert response.status_code == 200
    device_id = response.json()["device_id"]

    serie = client.get("/analytics/acoustic-series", params={"device_id": device_id}).json()

    assert serie["available"] is False
    assert serie["legacy_excluded"] == 1
    assert serie["daily"] == [] and serie["hourly"] == []


def _detection(client, node, timestamp, species, filename, confidence=0.9):
    response = client.post(
        "/detections/",
        json={
            "species": species,
            "confidence": confidence,
            "timestamp": timestamp.isoformat(),
            "filename": filename,
            "device_name": node,
            "amplitude": 0.02,
        },
    )
    assert response.status_code == 200
    return response.json()


def test_actividad_por_hora_devuelve_24_horas_y_no_cuenta_el_ruido(client):
    node = "raspberry-actividad"
    _crear_nodo(client, node)
    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)

    _detection(client, node, base, "Species one", "a.wav")                              # 06 h
    _detection(client, node, base + timedelta(minutes=5), "Species two", "b.wav")       # 06 h
    _detection(client, node, base + timedelta(hours=12), "Species one", "c.wav")        # 18 h
    _detection(client, node, base + timedelta(hours=6), "Noise_Ruido Ambiente", "d.wav")  # 12 h, ruido
    device_id = _detection(client, node, base + timedelta(days=1), "Species one", "e.wav")["device_id"]  # 06 h

    actividad = client.get("/analytics/activity", params={"device_id": device_id}).json()

    assert actividad["available"] is True
    assert actividad["total"] == 4  # el ruido no es una deteccion de ave
    assert actividad["days"] == 2
    assert len(actividad["hourly"]) == 24  # siempre las 24 horas, tambien las vacias
    assert [fila["hour"] for fila in actividad["hourly"]] == list(range(24))

    horas = {fila["hour"]: fila for fila in actividad["hourly"]}
    # a las 06 h: dos detecciones del dia 1 y una del dia 2, de dos especies distintas
    # (sin metricas en este nodo no hay ciclos: la tasa es None, no 0)
    assert horas[6] == {"hour": 6, "detections": 3, "species": 2, "cycles": 0, "rate": None}
    assert horas[18] == {"hour": 18, "detections": 1, "species": 1, "cycles": 0, "rate": None}
    assert horas[12] == {"hour": 12, "detections": 0, "species": 0, "cycles": 0, "rate": None}  # solo habia ruido


def test_actividad_normaliza_por_ciclos_validos_de_cualquier_version(client):
    node = "raspberry-rh"
    _crear_nodo(client, node)
    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)

    # 06 h: 4 ciclos (uno del metodo antiguo, que tambien es un ciclo grabado) y 2 detecciones
    for minuto, version in ((0, "maad-v2"), (5, "maad-v2"), (10, "maad-v2"), (15, "legacy-v1")):
        assert client.post("/audio-metrics/", json=_metric(
            node, base + timedelta(minutes=minuto), f"c{minuto}.wav", version)).status_code == 200
    # 07 h: 1 ciclo y ninguna deteccion -> tasa 0 (hubo escucha y no se oyo nada)
    assert client.post("/audio-metrics/", json=_metric(
        node, base + timedelta(hours=1), "c60.wav", "maad-v2")).status_code == 200
    _detection(client, node, base, "Species one", "a.wav")
    device_id = _detection(client, node, base + timedelta(minutes=5), "Species two", "b.wav")["device_id"]

    actividad = client.get("/analytics/activity", params={"device_id": device_id}).json()
    horas = {fila["hour"]: fila for fila in actividad["hourly"]}

    assert actividad["cycles"] == 5
    assert (horas[6]["cycles"], horas[6]["rate"]) == (4, 0.5)
    assert (horas[7]["cycles"], horas[7]["rate"]) == (1, 0.0)
    assert (horas[8]["cycles"], horas[8]["rate"]) == (0, None)  # sin ciclos: sin informacion


def test_actividad_por_hora_sin_detecciones_devuelve_no_disponible(client):
    node = "raspberry-actividad-vacia"
    _crear_nodo(client, node)
    metrica = client.post(
        "/audio-metrics/",
        json=_metric(node, datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc), "solo-metrica.wav", "maad-v2"),
    )
    assert metrica.status_code == 200

    actividad = client.get("/analytics/activity", params={"device_id": metrica.json()["device_id"]}).json()

    assert actividad["available"] is False
    assert actividad["hourly"] == []
    assert "reason" in actividad


def test_diversidad_semanal_agrupa_por_semana_y_calcula_shannon(client):
    node = "raspberry-diversidad"
    _crear_nodo(client, node)
    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)  # jueves; su semana empieza el lunes 2026-09-28

    # semana 1: dos especies repartidas a partes iguales (+ ruido, que no cuenta) -> Shannon = ln(2)
    _detection(client, node, base, "Species one", "a.wav")
    _detection(client, node, base + timedelta(minutes=1), "Species one", "b.wav")
    _detection(client, node, base + timedelta(minutes=2), "Species two", "c.wav")
    _detection(client, node, base + timedelta(minutes=3), "Species two", "d.wav")
    _detection(client, node, base + timedelta(minutes=4), "Noise_Ruido Ambiente", "ruido.wav")
    # semana 2 (lunes 2026-10-05): una sola especie -> Shannon = 0
    _detection(client, node, base + timedelta(days=7), "Species one", "e.wav")
    # semana 4 (lunes 2026-10-19): 10 detecciones de una especie; la semana 3 queda vacia
    for i in range(10):
        device_id = _detection(client, node, base + timedelta(days=21, minutes=i), "Species one", f"s4-{i}.wav")["device_id"]

    diversidad = client.get("/analytics/diversity", params={"device_id": device_id}).json()

    assert diversidad["available"] is True
    assert diversidad["total"] == 15  # el ruido no es una deteccion de ave
    assert diversidad["species"] == 2
    assert diversidad["weeks"] == 3  # la semana sin detecciones no aparece

    semanas = {fila["week"]: fila for fila in diversidad["weekly"]}
    assert list(semanas) == ["2026-09-28", "2026-10-05", "2026-10-19"]
    assert semanas["2026-09-28"]["detections"] == 4
    assert semanas["2026-09-28"]["richness"] == 2
    assert semanas["2026-09-28"]["shannon"] == pytest.approx(0.693, abs=0.001)
    assert semanas["2026-09-28"]["low_sample"] is True
    assert semanas["2026-10-05"]["richness"] == 1
    assert semanas["2026-10-05"]["shannon"] == 0
    assert semanas["2026-10-19"]["low_sample"] is False  # justo en el minimo de 10 detecciones


def test_diversidad_semanal_sin_detecciones_devuelve_no_disponible(client):
    node = "raspberry-diversidad-vacia"
    _crear_nodo(client, node)
    metrica = client.post(
        "/audio-metrics/",
        json=_metric(node, datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc), "solo-metrica.wav", "maad-v2"),
    )
    assert metrica.status_code == 200

    diversidad = client.get("/analytics/diversity", params={"device_id": metrica.json()["device_id"]}).json()

    assert diversidad["available"] is False
    assert diversidad["weekly"] == []
    assert "reason" in diversidad


def test_diversidad_acumulacion_y_chao1(client):
    node = "raspberry-chao1"
    _crear_nodo(client, node)
    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)

    # dia 1: A x3 y B x1; dia 2 (cinco dias despues): C x1 y D x2
    # abundancias A=3, B=1, C=1, D=2 -> S=4, f1=2 (B y C), f2=1 (D) -> Chao1 = 4 + 2*1 / (2*2) = 4.5
    detecciones = [(0, "Species A"), (1, "Species A"), (2, "Species A"), (3, "Species B"),
                   (5 * 24 * 60, "Species C"), (5 * 24 * 60 + 1, "Species D"), (5 * 24 * 60 + 2, "Species D")]
    for i, (minutos, especie) in enumerate(detecciones):
        device_id = _detection(client, node, base + timedelta(minutes=minutos), especie, f"c-{i}.wav")["device_id"]

    d = client.get("/analytics/diversity", params={"device_id": device_id}).json()

    assert d["species"] == 4
    assert (d["singletons"], d["doubletons"]) == (2, 1)
    assert d["chao1"] == 4.5
    # la curva cuenta dias con detecciones (no dias de calendario) y nunca baja
    assert [(p["day"], p["species"]) for p in d["accumulation"]] == [(1, 2), (2, 4)]


def test_chao1_sin_especies_raras_es_igual_a_las_observadas(client):
    node = "raspberry-chao1-sin-raras"
    _crear_nodo(client, node)
    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)

    # cada especie se ve 3 veces: f1 = 0, no hay nada que "descubrir" -> Chao1 = observadas
    for i in range(6):
        device_id = _detection(client, node, base + timedelta(minutes=i), f"Species {'AB'[i % 2]}", f"r-{i}.wav")["device_id"]

    d = client.get("/analytics/diversity", params={"device_id": device_id}).json()

    assert d["species"] == 2
    assert d["singletons"] == 0
    assert d["chao1"] == 2.0


def _revisar(client, detection_id, status, corrected_species=None):
    response = client.patch(
        f"/detections/{detection_id}/review",
        json={"status": status, "corrected_species": corrected_species, "reviewer": "pytest"},
    )
    assert response.status_code == 200


def test_fiabilidad_cuenta_solo_revisiones_decididas_por_tramo_y_especie(client):
    node = "raspberry-fiabilidad"
    _crear_nodo(client, node)
    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)

    # Species A, confianza 0.9: 5 validadas y 1 marcada como ruido -> 5/6
    for i in range(6):
        d = _detection(client, node, base + timedelta(minutes=i), "Species A", f"f-a{i}.wav", confidence=0.9)
        _revisar(client, d["id"], "validated" if i < 5 else "noise")
    # Species B, confianza 0.75: una corregida (fallo), una dudosa y una sin revisar (no cuentan)
    b1 = _detection(client, node, base + timedelta(minutes=10), "Species B", "f-b1.wav", confidence=0.75)
    _revisar(client, b1["id"], "corrected", corrected_species="Species C")
    b2 = _detection(client, node, base + timedelta(minutes=11), "Species B", "f-b2.wav", confidence=0.75)
    _revisar(client, b2["id"], "doubtful")
    _detection(client, node, base + timedelta(minutes=12), "Species B", "f-b3.wav", confidence=0.75)
    # el ruido de BirdNET no es una deteccion de ave
    device_id = _detection(client, node, base + timedelta(minutes=13), "Noise_Ruido Ambiente", "f-r.wav")["device_id"]

    f = client.get("/analytics/reliability", params={"device_id": device_id}).json()

    assert f["available"] is True
    assert f["detections"] == 9
    assert f["reviewed"] == 8  # la dudosa cuenta como revisada...
    assert (f["decided"], f["validated"]) == (7, 5)  # ...pero no entra en la precision
    assert f["precision"] == pytest.approx(5 / 7, abs=0.001)
    assert f["ci_low"] < f["precision"] < f["ci_high"]

    # tramos en orden: <0.70, 0.70-0.80, 0.80-0.90, >=0.90 (las etiquetas de texto pueden cambiar)
    bajo, medio, _, alto = f["bins"]
    assert len(f["bins"]) == 4
    assert (alto["decided"], alto["validated"]) == (6, 5)
    assert (medio["detections"], medio["reviewed"], medio["decided"]) == (3, 2, 1)
    assert medio["precision"] == 0
    assert bajo["precision"] is None  # sin revisiones no se inventa un valor

    # solo Species A llega al minimo de revisiones decididas por especie
    assert [e["species"] for e in f["species"]] == ["Species A"]
    assert f["species"][0]["precision"] == pytest.approx(5 / 6, abs=0.001)


def test_fiabilidad_sin_detecciones_devuelve_no_disponible(client):
    node = "raspberry-fiabilidad-vacia"
    _crear_nodo(client, node)
    metrica = client.post(
        "/audio-metrics/",
        json=_metric(node, datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc), "fiab-metrica.wav", "maad-v2"),
    )
    assert metrica.status_code == 200

    f = client.get("/analytics/reliability", params={"device_id": metrica.json()["device_id"]}).json()

    assert f["available"] is False
    assert "reason" in f


def test_duplicados_heredados_cuentan_una_vez_en_el_analisis(client):
    # Datos heredados: el mismo evento guardado dos veces, con y sin ".wav" en el nombre.
    node = "raspberry-duplicados"
    _crear_nodo(client, node)
    base = datetime(2026, 10, 1, 6, 0, tzinfo=timezone.utc)
    primera = _detection(client, node, base, "Species one", "rec.wav")
    segunda = _detection(client, node, base, "Species one", "rec")
    assert primera["id"] != segunda["id"]  # las dos filas siguen en la base de datos
    for nombre in ("rec.wav", "rec"):
        assert client.post("/audio-metrics/", json=_metric(node, base, nombre, "maad-v2")).status_code == 200
    _revisar(client, primera["id"], "validated")
    _revisar(client, segunda["id"], "validated")
    device_id = primera["device_id"]

    actividad = client.get("/analytics/activity", params={"device_id": device_id}).json()
    assert actividad["total"] == 1
    assert actividad["cycles"] == 1
    assert client.get("/analytics/acoustic-series", params={"device_id": device_id}).json()["samples"] == 1
    fiabilidad = client.get("/analytics/reliability", params={"device_id": device_id}).json()
    assert (fiabilidad["detections"], fiabilidad["decided"]) == (1, 1)


def test_wilson_es_honesto_con_cero_aciertos():
    from backend.analisisCientifico import _wilson

    bajo, alto = _wilson(0, 15)
    assert bajo == 0.0
    assert alto == pytest.approx(0.204, abs=0.001)  # la aproximacion normal daria [0, 0]
    assert _wilson(0, 0) == (None, None)


def test_resumen_del_dia_interpreta_especies_gremios_y_ruido(client):
    from backend.analisisCientifico import resumen_del_dia

    node = "raspberry-resumen"
    _crear_nodo(client, node)
    dia = datetime(2026, 11, 3, 7, 0, tzinfo=timezone.utc)
    device_id = _detection(client, node, dia - timedelta(days=1), "House Sparrow", "ayer.wav")["device_id"]
    for i in range(8):
        _detection(client, node, dia + timedelta(minutes=i), "House Sparrow", f"s{i}.wav")
    _detection(client, node, dia + timedelta(minutes=20), "Eurasian Coot", "coot.wav")
    _detection(client, node, dia + timedelta(minutes=21), "Eurasian Kestrel", "kes.wav")
    _detection(client, node, dia + timedelta(minutes=30), "Siren", "siren.wav")

    r = resumen_del_dia(device_id=device_id, ahora=datetime(2026, 11, 3, 13))
    textos = " ".join(p["text"] for p in r["points"])

    assert r["available"] and r["is_today"] and r["date"] == "2026-11-03"
    assert r["stats"] == {"birds": 10, "species": 3, "noise": 1}
    assert "gorrión común (80 %" in textos
    assert "coro del amanecer" in textos
    assert "focha común" in textos            # gremio acuático
    assert "cernícalo vulgar" in textos       # rapaz
    assert "Primer registro" in textos
    assert "sirenas" in textos                # tipo de ruido BirdNET
    assert "House Sparrow" in " ".join(p["text"] for p in resumen_del_dia(device_id=device_id, lang="en",
                                                                         ahora=datetime(2026, 11, 3, 13))["points"])

    # Sin aves hoy: resume el último día con aves, sin mirar al futuro.
    r = resumen_del_dia(device_id=device_id, ahora=datetime(2026, 11, 5, 3))
    assert r["date"] == "2026-11-03" and r["is_today"] is False

    assert client.get("/analytics/today-summary", params={"device_id": device_id, "lang": "xx"}).status_code == 422
    assert client.get("/analytics/today-summary", params={"device_id": device_id}).json()["available"] is True


def test_ruidos_de_birdnet_no_cuentan_como_aves_en_el_analisis(client):
    node = "raspberry-ruidos-birdnet"
    _crear_nodo(client, node)
    base = datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
    device_id = _detection(client, node, base, "House Sparrow", "a.wav")["device_id"]
    for i, ruido in enumerate(["Dog", "Siren", "Engine", "Power tools", "Gun"]):
        _detection(client, node, base + timedelta(minutes=i + 1), ruido, f"r{i}.wav")

    assert client.get("/analytics/activity", params={"device_id": device_id}).json()["total"] == 1
