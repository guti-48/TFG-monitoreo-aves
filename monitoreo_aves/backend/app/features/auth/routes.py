from __future__ import annotations

from collections import defaultdict, deque
from html import escape
import hmac
import threading
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ...core.security import (
    SESSION_COOKIE_NAME,
    create_session_token,
    get_security_settings,
    security_configuration_errors,
    verify_admin_password,
)


router = APIRouter(tags=["authentication"])
_ATTEMPT_WINDOW_SECONDS = 300
_MAX_ATTEMPTS = 8
_attempts: dict[str, deque[float]] = defaultdict(deque)
_attempts_lock = threading.Lock()


def _login_page(message: str = "", status_code: int = 200) -> HTMLResponse:
    settings = get_security_settings()
    errors = security_configuration_errors(settings) if settings.enabled else []
    setup_message = ""

    if errors:
        setup_message = (
            "<div class='notice'>La protección todavía no está configurada. "
            "Ejecuta <code>python scripts/configure_security.py</code> "
            "en el servidor antes de iniciar sesión.</div>"
        )

    error_message = (
        f"<div class='error'>{escape(message)}</div>"
        if message
        else ""
    )
    username = escape(settings.admin_username or "admin")

    return HTMLResponse(
        status_code=status_code,
        content=f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Acceso a BirdMonitor</title>
  <meta name="description" content="Acceso privado al panel de monitorización acústica de aves BirdMonitor.">
  <link rel="icon" type="image/png" href="/assets/birdmonitor-ostrero.png">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;700&display=swap" rel="stylesheet">
  <style>
    /* Hallmark v2.0.0 · redesign: full · theme: brand (BirdMonitor dashboard tokens) · genre: modern-minimal */
    /* critique: flat two-panel, sidebar green beside the dashboard's own paper; no gradient, no decoration */
    :root {{
      --bg-base: #f4f6f1; --bg-surface: #ffffff; --bg-muted: #eef1ea;
      --text-primary: #1f2923; --text-secondary: #5f6f65;
      --border-subtle: #dde3d8; --border-medium: #c6d0c2;
      --green: #2f6f4e; --green-strong: #22543a; --green-soft: #e4eee5;
      --red: #9c3f3f; --red-soft: #f5e3e1; --amber: #7a4f1a; --amber-soft: #f6ecd9;
      --side: #24382e; --side-line: #3a5246; --side-text: #f4f7f0; --side-muted: #b6c5b9;
      --radius: 6px;
      --font: 'DM Sans', system-ui, -apple-system, 'Segoe UI', sans-serif;
    }}
    *, *::before, *::after {{ box-sizing: border-box; }}
    html, body {{ overflow-x: clip; }}
    body {{
      margin: 0; min-height: 100vh; display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      background: var(--bg-base); color: var(--text-primary); font: 15px/1.5 var(--font);
      -webkit-font-smoothing: antialiased;
    }}
    .brand {{
      background: var(--side) url("/assets/login-bg.jpg") 70% 50% / cover no-repeat;
      background-blend-mode: multiply; color: var(--side-text); display: flex; flex-direction: column;
      justify-content: space-between; gap: 48px; padding: 40px clamp(28px, 5vw, 72px);
    }}
    .logo {{ display: flex; align-items: center; gap: 12px; font-size: 1.05rem; font-weight: 700; }}
    .logo img {{ width: 44px; height: 44px; border-radius: 50%; object-fit: cover; }}
    .pitch {{ margin-top: 48px; max-width: 30rem; overflow-wrap: break-word; min-width: 0; }}
    .pitch h2 {{ margin: 0 0 16px; text-wrap: balance; font-size: clamp(1.9rem, 3.2vw, 2.7rem); line-height: 1.12; font-weight: 700; }}
    .pitch p {{ margin: 0; color: var(--side-muted); font-size: 1.05rem; }}
    .facts {{ margin: auto 0 0; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 24px; padding: 24px 0 0; border-top: 1px solid var(--side-line); }}
    .facts dt {{ font-weight: 700; margin-bottom: 4px; }}
    .facts dd {{ margin: 0; color: var(--side-muted); font-size: .9rem; }}
    .access {{ display: grid; place-items: center; padding: 40px 24px; }}
    .box {{ width: min(380px, 100%); }}
    .box h1 {{ margin: 0 0 8px; font-size: 1.6rem; font-weight: 700; }}
    .box > p {{ margin: 0 0 24px; color: var(--text-secondary); }}
    form {{ background: var(--bg-surface); border: 1px solid var(--border-subtle); border-radius: var(--radius); padding: 24px; }}
    label {{ display: block; margin: 0 0 8px; font-size: .9rem; font-weight: 500; }}
    label + input {{ margin-bottom: 20px; }}
    input {{
      width: 100%; padding: 12px; font: inherit; color: var(--text-primary);
      background: var(--bg-base); border: 1px solid var(--border-medium); border-radius: var(--radius);
    }}
    input:focus-visible {{ outline: 2px solid var(--green); outline-offset: 1px; border-color: var(--green); }}
    button {{
      width: 100%; margin-top: 4px; padding: 12px 16px; font: inherit; font-weight: 700; cursor: pointer;
      color: var(--bg-surface); background: var(--green); border: 1px solid var(--green); border-radius: var(--radius);
      transition: background-color .15s;
    }}
    button:hover {{ background: var(--green-strong); border-color: var(--green-strong); }}
    button:active {{ background: var(--green-strong); }}
    button:disabled {{ opacity: .6; cursor: not-allowed; }}
    button:focus-visible {{ outline: 2px solid var(--green-strong); outline-offset: 2px; }}
    .error, .notice {{ margin: 0 0 16px; padding: 12px 16px; border-radius: var(--radius); font-size: .92rem; border: 1px solid; }}
    .error {{ background: var(--red-soft); border-color: var(--red); color: var(--red); }}
    .notice {{ background: var(--amber-soft); border-color: var(--amber); color: var(--amber); }}
    code {{ font-size: .85em; }}
    .foot {{ margin: 16px 0 0; text-align: center; font-size: .85rem; color: var(--text-secondary); }}
    @media (max-width: 860px) {{
      body {{ grid-template-columns: minmax(0, 1fr); }}
      .brand {{ padding: 24px; }}
      .pitch, .facts {{ display: none; }}
      .access {{ padding: 28px 20px 40px; align-items: start; }}
    }}
    @media (prefers-reduced-motion: reduce) {{ button {{ transition: none; }} }}
  </style>
</head>
<body>
  <section class="brand">
    <div class="logo"><img src="/assets/birdmonitor-ostrero.png" alt="" width="44" height="44">BirdMonitor</div>
    <div class="pitch">
      <h2>Monitorización acústica de aves</h2>
      <p>Detecciones de BirdNET, índices de biodiversidad y revisión humana en un único panel.</p>
    </div>
    <dl class="facts">
      <div><dt>Por zona</dt><dd>Cada lugar guarda sus propios datos.</dd></div>
      <div><dt>En directo</dt><dd>Escucha del nodo en el campo.</dd></div>
      <div><dt>Revisable</dt><dd>Corrige cada especie detectada.</dd></div>
    </dl>
  </section>
  <main class="access">
    <div class="box">
      <h1>Iniciar sesión</h1>
      <p>Acceso privado al panel.</p>
      {setup_message}
      {error_message}
      <form method="post" action="/auth/login">
        <label for="username">Usuario</label>
        <input id="username" name="username" value="{username}"
               autocomplete="username" required maxlength="64">
        <label for="password">Contraseña</label>
        <input id="password" name="password" type="password"
               autocomplete="current-password" required maxlength="256">
        <button type="submit">Entrar al panel</button>
      </form>
      <p class="foot">La sesión caduca por seguridad.</p>
    </div>
  </main>
</body>
</html>""",
    )


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _too_many_attempts(client_key: str) -> bool:
    now = time.monotonic()
    with _attempts_lock:
        attempts = _attempts[client_key]
        while attempts and now - attempts[0] > _ATTEMPT_WINDOW_SECONDS:
            attempts.popleft()
        return len(attempts) >= _MAX_ATTEMPTS


def _register_failure(client_key: str) -> None:
    with _attempts_lock:
        _attempts[client_key].append(time.monotonic())


def _clear_failures(client_key: str) -> None:
    with _attempts_lock:
        _attempts.pop(client_key, None)


@router.get("/login", include_in_schema=False)
def login_page():
    return _login_page()


@router.post("/auth/login", include_in_schema=False)
def login(
    request: Request,
    username: str = Form(..., max_length=64),
    password: str = Form(..., max_length=256),
):
    settings = get_security_settings()
    client_key = _client_key(request)

    if not settings.enabled:
        return RedirectResponse(url="/", status_code=303)

    if not settings.configured:
        return _login_page("La seguridad todavía no está configurada.", 503)

    if _too_many_attempts(client_key):
        return _login_page(
            "Demasiados intentos. Espera unos minutos antes de repetir.",
            429,
        )

    valid_username = secrets_compare(username, settings.admin_username)
    valid_password = verify_admin_password(
        password,
        settings.admin_password_hash,
    )
    if not (valid_username and valid_password):
        _register_failure(client_key)
        return _login_page("Usuario o contraseña incorrectos.", 401)

    _clear_failures(client_key)
    # El catálogo de lugares solo se muestra después de autenticar. El
    # dashboard retira este indicador al confirmar o mantener la ubicación.
    response = RedirectResponse(url="/?location_setup=1", status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_token(settings.admin_username, settings),
        max_age=settings.session_hours * 3600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    return response


def secrets_compare(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


@router.post("/auth/logout", include_in_schema=False)
def logout():
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
    )
    return response


@router.get("/auth/session", include_in_schema=False)
def session_status(request: Request):
    return JSONResponse(
        {
            "authenticated": True,
            "username": getattr(request.state, "security_username", "admin"),
        }
    )