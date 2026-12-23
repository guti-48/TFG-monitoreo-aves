import pytest


@pytest.fixture
def secured(client, monkeypatch):
    from backend.app.core.security import hash_admin_password, hash_node_token

    monkeypatch.setenv("BIRDMONITOR_SECURITY_MODE", "required")
    monkeypatch.setenv("BIRDMONITOR_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("BIRDMONITOR_ADMIN_PASSWORD_HASH", hash_admin_password("clave-de-prueba-larga"))
    monkeypatch.setenv("BIRDMONITOR_NODE_TOKEN_HASH", hash_node_token("token-nodo"))
    monkeypatch.setenv("BIRDMONITOR_SESSION_SECRET", "x" * 40)
    client.cookies.clear()
    return client


HOSTS = ["127.0.0.1/health?", "127.0.0.1:8000/login?x=", "127.0.0.1/auth/login#"]


@pytest.mark.parametrize("host", HOSTS)
def test_la_cabecera_host_no_abre_rutas_privadas(secured, host):
    for path in ("/detections/", "/devices/", "/exports/report.xlsx"):
        assert secured.get(path, headers={"Host": host}).status_code in {400, 401}
    write = secured.patch(
        "/detections/1/review", json={"status": "noise"}, headers={"Host": host}
    )
    assert write.status_code in {400, 401}


def test_la_cabecera_host_no_amplia_los_permisos_del_nodo(secured):
    response = secured.get(
        "/detections/",
        headers={"Host": "127.0.0.1/stream/control?", "Authorization": "Bearer token-nodo"},
    )
    assert response.status_code in {400, 403}
