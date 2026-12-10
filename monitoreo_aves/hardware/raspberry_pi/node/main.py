import os, sys, time, subprocess
from collections import deque
import numpy as np
from datetime import datetime
from .audio_processing import (
    analizarCalidadAudio,
    calcularMetricasAcusticas,
    configurarGananciaMicrofono,
    generacionEspectograma,
    grabacionAudio,
    guardoWAV,
    listarDispositivosAudio,
    mostrarDiagnosticoAudio,
    obtenerNombreDispositivoEntrada,
    resolverDispositivoEntrada,
)
from .analyzer import BirdAnalyzer
from .node_config import (
    DURATION,
    INTERVALO,
    SAMPLE_RATE,
    UMBRAL_AVES,
    UMBRAL_HUMANOS,
    UMBRAL_MOTORES,
    UMBRAL_RUIDO_ALTO,
)
from .birdweather_client import enviarDatosBirdWeather
from .storage_telemetry import report_storage
from .deployment_context import (
    DeploymentConfigurationError,
    getCurrentDeploymentContext,
    getLegacyEventContext,
)
from .node_location import obtenerUbicacionNodo
from .node_sync import (
    RemoteLocationStateError,
    enviarDatosServidor,
    enviarMetricasAcusticas,
    activarDespliegue,
    inicializarOutboxOffline,
    limpiarArchivosAntiguos,
    migrarCsvBackupLegacy,
    migrarContextoOutboxLegacy,
    procesarCambioUbicacionPendiente,
    sincronizarRespaldo,
)

# Se carga una única vez el modelo
def get_brain(lat=None, lon=None):
    return BirdAnalyzer(lat=lat, lon=lon)

SERVICIO_STREAM = os.getenv("BIRDMONITOR_STREAM_SERVICE", "birdstream.service")
VENTANA_DIRECTO = 3 #segundos que birdnet analiza una vez
CONTEXTO_DIRECTO = 5 #ventanas previas que se guardan con la deteccion (~15 s) para revisar el espectrograma entero

def stream_activo():
    """dara True si la escucha en directo esta activa"""
    try:
        return subprocess.run(
            ["/usr/bin/systemctl", "is-active", "--quiet", SERVICIO_STREAM],
            timeout=10,
        ).returncode==0
    except Exception as e:
        return False

RUIDOS_BIRDNET = {
    "Dog", "Engine", "Environmental", "Fireworks", "Gun", "Human non-vocal",
    "Human vocal", "Human whistle", "Noise", "Power tools", "Siren",
}

def filtrarDetecciones(res, rms_amplitude, marcar_ruido=True):
    """aplica los umbrales y devuelve una detección por fuente (la de mayor confianza)."""
    detecciones_unicas = {}

    for r in res or []:
        especie   = r['species']
        confianza = r['confidence']

        # BirdNET marca los no-aves con nombre científico == común (Dog_Dog, Engine_Engine, Siren_Siren...).
        es_ruido  = especie in RUIDOS_BIRDNET or r.get('scientific_name') == especie
        es_humano = es_ruido and "Human" in especie
        es_motor  = es_ruido and not es_humano

        if es_humano:
            valido = confianza >= UMBRAL_HUMANOS
        elif es_motor:
            valido = confianza >= UMBRAL_MOTORES
        else:
            valido = confianza >= UMBRAL_AVES

        if valido and (especie not in detecciones_unicas
                       or confianza > detecciones_unicas[especie]['confidence']):
            detecciones_unicas[especie] = r

    if detecciones_unicas:
        print(f"Captadas {len(detecciones_unicas)} fuentes sonoras.")
    elif marcar_ruido and rms_amplitude > UMBRAL_RUIDO_ALTO:
        print("Mucho ruido, sin clasificación clara. Marcando como Ruido Ambiente.")
        detecciones_unicas['Noise_Ambiente'] = {
            'species':    'Noise_Ruido Ambiente',
            'confidence': 1.0
        }
    return detecciones_unicas

def modoDirecto(brain, device_index):
    """mientras haya escucha en directo, analiza ventan ade 3s y guarda lo que detecte"""
    print("Modo directo activado: se analizará audio en tiempo real.")
    previas = deque(maxlen=CONTEXTO_DIRECTO)
    while stream_activo():
        try:
            inicio = datetime.now()
            audio_data = grabacionAudio(VENTANA_DIRECTO, SAMPLE_RATE, device_index)
            rms_amplitude = analizarCalidadAudio(audio_data, SAMPLE_RATE)["rms"]
            filename = f"live_{inicio.strftime('%Y-%m-%d_%H-%M-%S')}"
            audio_path = guardoWAV(audio_data, SAMPLE_RATE, f"{filename}.wav")
            detecciones = filtrarDetecciones(brain.predict(audio_path), rms_amplitude, marcar_ruido=False)

            contexto = np.concatenate(list(previas)) if previas else audio_data[:0]
            previas.append(audio_data)
            if not detecciones:
                os.remove(audio_path)
                continue

            # shortcut: entre ventanas hay el hueco de lo que tarda predict(); si molesta, grabar en un hilo aparte.
            offset = len(contexto) / SAMPLE_RATE
            guardoWAV(np.concatenate([contexto, audio_data]), SAMPLE_RATE, f"{filename}.wav")
            generacionEspectograma(audio_path, filename)
            for datos in detecciones.values():
                print(f" -> [directo] {datos['species']} ({datos['confidence']*100:.1f}%)")
                enviarDatosServidor(
                    species=datos['species'],
                    confidence=datos['confidence'],
                    filename=f"{filename}.wav",
                    timestamp_str=inicio.isoformat(),
                    amplitude=rms_amplitude,
                    audio_start_seconds=offset + (datos.get('time_start') or 0),
                    audio_end_seconds=offset + (datos.get('time_end') or VENTANA_DIRECTO),
                )
        except Exception as e:
            print(f"Error en modo directo (se reintenta): {e}")
            time.sleep(1)

    print("Modo directo terminado: se vueleve al ciclo de analisis normal.")

def esperarSiguienteCiclo(inicio_ciclo):
    """Espera hasta completar el intervalo configurado del ciclo."""
    tiempo_usado = time.time() - inicio_ciclo
    tiempo_espera = INTERVALO - tiempo_usado

    if tiempo_espera > 0:
        print(
            f"Ciclo completado en {tiempo_usado:.1f}s. "
            f"Esperando {tiempo_espera:.1f}s hasta el siguiente ciclo...\n"
        )
        fin = time.time() + tiempo_espera
        while time.time() < fin and not stream_activo():
            time.sleep(2)
    else:
        print(
            f"Aviso: el ciclo tardó {tiempo_usado:.1f}s (>{INTERVALO}s). "
            f"Arrancando siguiente ciclo sin espera.\n"
        )

def main():

    try:
        deployment_context = getCurrentDeploymentContext()
        legacy_context = getLegacyEventContext()
    except DeploymentConfigurationError as exc:
        raise SystemExit(f"Configuracion de despliegue invalida: {exc}")

    listarDispositivosAudio()
    device_index = resolverDispositivoEntrada()
    configurarGananciaMicrofono()
    ubicacion_nodo = obtenerUbicacionNodo(deployment_context)
    brain = get_brain(
        lat=ubicacion_nodo.get("lat"),
        lon=ubicacion_nodo.get("lon"),
    )
    birdnet_info = brain.get_model_info()
    print("Verificando reloj interno")
    while datetime.now().year < 2024:
        print("Esperando a que el sistema sincronice la hora por WiFi...")
        time.sleep(5)
    print("Hora correcta sincronizada. Arrancando nodo.")
    print(f"Ciclo configurado: {DURATION}s de grabación cada {INTERVALO}s ({INTERVALO//60} min).")
    inicializarOutboxOffline()
    migrarCsvBackupLegacy(legacy_context)
    migrarContextoOutboxLegacy(legacy_context)
    activarDespliegue(deployment_context)
    sincronizarRespaldo()
    report_storage()

    try:
        while True:
            try:
                if procesarCambioUbicacionPendiente():
                    print(
                        "Ubicacion actualizada. Reiniciando el nodo para "
                        "recargar BirdNET con las nuevas coordenadas."
                    )
                    raise SystemExit(75)
            except RemoteLocationStateError as exc:
                print(f"Fallo critico de persistencia: {exc}")
                raise SystemExit(76) from exc

            if stream_activo():
                modoDirecto(brain, device_index)
                continue

            #Marcamos el inicio del ciclo
            inicio_ciclo = time.time()

            try:
                sincronizarRespaldo()

                now         = datetime.now()
                timestampDB = now.isoformat()
                timestamp   = now.strftime("%Y-%m-%d_%H-%M-%S")
                filename    = f"record_{timestamp}"
                filenameWAV = f"{filename}.wav"

                # Grabación (60 segundos)
                if device_index is None and not (sys.platform.startswith("linux") and not os.getenv("BIRDMONITOR_MIC_DEVICE", "").strip()):
                    print("Modo centinela: no hay micrófono disponible, se reintentara en el siguiente ciclo.")
                    device_index = resolverDispositivoEntrada()
                    continue

                audio_data = grabacionAudio(DURATION, SAMPLE_RATE, device_index)
                calidad_audio = analizarCalidadAudio(audio_data, SAMPLE_RATE)
                calidad_audio["mic_device"] = obtenerNombreDispositivoEntrada(device_index)
                rms_amplitude = calidad_audio["rms"]
                mostrarDiagnosticoAudio(calidad_audio)

                #Guardar WAV y espectrograma
                audio_path = guardoWAV(audio_data, SAMPLE_RATE, filenameWAV)
                generacionEspectograma(audio_path, filename)
                print("Proceso completado, revisa las carpetas de salida.")

                # Métricas acústicas del ciclo completo.
                # Se envían siempre que se puedan calcular, aunque no haya aves detectadas.
                metricas_acusticas = calcularMetricasAcusticas(audio_path)
                enviarMetricasAcusticas(
                    metricas_acusticas,
                    filenameWAV,
                    timestampDB,
                    rms_amplitude,
                    calidad_audio=calidad_audio,
                    birdnet_info=birdnet_info,
                )

                #Análisis BirdNET
                print("Analizando especies de aves y ruidos...")
                res = brain.predict(audio_path)

                detecciones_unicas = filtrarDetecciones(res, rms_amplitude)

                # Enviar resultados
                if detecciones_unicas:
                    print("Enviando datos...")
                    for especie, datos in detecciones_unicas.items():
                        print(f" -> {especie} ({datos['confidence']*100:.1f}%) [Vol: {rms_amplitude:.3f}]")

                        enviarDatosServidor(
                            species=datos['species'],
                            confidence=datos['confidence'],
                            filename=filename,          
                            timestamp_str=timestampDB,
                            amplitude=rms_amplitude,
                            audio_start_seconds=datos.get('time_start'),
                            audio_end_seconds=datos.get('time_end'),
                        )

                        nombre_especie = datos['species']
                        if "Human" not in nombre_especie and "Motor" not in nombre_especie and "Noise" not in nombre_especie:
                            enviarDatosBirdWeather(
                                species=nombre_especie,
                                scientific_name=datos.get('scientific_name'),
                                confidence=datos['confidence'],
                                timestamp=timestampDB,
                                audio_start_seconds=datos.get('time_start'),
                                lat=ubicacion_nodo["lat"] if ubicacion_nodo["lat"] is not None else brain.lat,
                                lon=ubicacion_nodo["lon"] if ubicacion_nodo["lon"] is not None else brain.lon,
                            )
                else:
                    print("Silencio o ruido bajo irrelevante. No se guarda nada.")

                limpiarArchivosAntiguos()
            
            except Exception as e:
                print(f"Error controlado en el ciclo principal (el nodo continuara en el siguiente ciclo): {e}")
                if not (sys.platform.startswith("linux") and not os.getenv("BIRDMONITOR_MIC_DEVICE", "").strip()):
                    device_index = resolverDispositivoEntrada()
            finally:
                report_storage()
                esperarSiguienteCiclo(inicio_ciclo)

    except KeyboardInterrupt:
        print("\nPrograma interrumpido.")
    except Exception as e:
        print(f"\nOcurrió un error: {e}")


if __name__ == "__main__":
    main()