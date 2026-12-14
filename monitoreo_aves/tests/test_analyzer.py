from hardware.raspberry_pi.node import analyzer
from hardware.raspberry_pi.node import node_config


def test_birdnet_usa_ubicacion_del_nodo_y_umbral_mas_bajo(monkeypatch):
    captured = {}

    class FakeAnalyzer:
        model_name = "BirdNET-Analyzer"
        version = "2.4"
        model_path = "/models/BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite"

        def __init__(self, version):
            captured["requested_version"] = version

    class FakeRecording:
        def __init__(self, engine, audio_path, **kwargs):
            captured.update(engine=engine, audio_path=audio_path, kwargs=kwargs)
            self.detections = []

        def analyze(self):
            captured["analyzed"] = True

    monkeypatch.setattr(analyzer, "Analyzer", FakeAnalyzer)
    monkeypatch.setattr(analyzer, "Recording", FakeRecording)

    brain = analyzer.BirdAnalyzer(lat=37.3891, lon=-5.9845)
    assert brain.predict("sample.wav") == []

    assert captured["requested_version"] == node_config.BIRDNET_MODEL_VERSION
    assert captured["kwargs"]["lat"] == 37.3891
    assert captured["kwargs"]["lon"] == -5.9845
    assert captured["kwargs"]["min_conf"] == min(
        node_config.UMBRAL_AVES,
        node_config.UMBRAL_HUMANOS,
        node_config.UMBRAL_MOTORES,
    )
    assert captured["analyzed"] is True

def test_ruidos_birdnet_usan_su_umbral_y_no_el_de_aves(monkeypatch):
    from hardware.raspberry_pi.node import main
    monkeypatch.setattr(main, "UMBRAL_AVES", 0.65)
    monkeypatch.setattr(main, "UMBRAL_HUMANOS", 0.35)
    monkeypatch.setattr(main, "UMBRAL_MOTORES", 0.40)
    res = [
        {"species": "Siren", "scientific_name": "Siren", "confidence": 0.45},
        {"species": "Human vocal", "scientific_name": "Human vocal", "confidence": 0.36},
        {"species": "Dog", "confidence": 0.30},
        {"species": "House Sparrow", "scientific_name": "Passer domesticus", "confidence": 0.50},
    ]
    assert set(main.filtrarDetecciones(res, 0.0)) == {"Siren", "Human vocal"}

def test_ruidos_birdnet_no_se_tratan_como_aves():
    from hardware.raspberry_pi.node import main
    for r in [{"species": "Engine", "scientific_name": "Engine"}, {"species": "Siren"},
              {"species": "Noise_Ruido Ambiente"}, {"species": "Human vocal"}]:
        assert main.esRuido(r)
    assert not main.esRuido({"species": "House Sparrow", "scientific_name": "Passer domesticus"})
