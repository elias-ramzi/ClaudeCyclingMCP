"""The HTTP surface: static files, one RPC route per operation, and the chat stream.

As thin as `server.py`. Every operation is a call into `nutrition.py` or
`coach.py` through `responses.call`, so a refusal reads the same here as it does
to an MCP client.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import coach, nutrition
from ..responses import call
from . import auth

STATIC = Path(__file__).parent / "static"

#: The operations the page may call, by name. Each is a function that opens the
#: database itself and takes plain JSON-able arguments. `athlete_id` is never
#: accepted from the page: the app serves one athlete.
OPERATIONS: dict[str, Callable[..., dict]] = {
    "day_summary": nutrition.day_summary,
    "week_summary": nutrition.week_summary,
    "estimate_items": nutrition.estimate_items,
    "log_food": nutrition.log_food,
    "log_meal": nutrition.log_meal,
    "edit_log_entry": nutrition.edit_log_entry,
    "delete_log_entry": nutrition.delete_log_entry,
    "search_ingredients": nutrition.search_ingredients,
    "recent_foods": nutrition.recent_foods,
    "add_ingredients": nutrition.add_ingredients,
    "update_ingredient": nutrition.update_ingredient,
    "delete_ingredient": nutrition.delete_ingredient,
    "list_meals": nutrition.list_meals,
    "save_meal": nutrition.save_meal,
    "delete_meal": nutrition.delete_meal,
    "get_goal": nutrition.get_goal,
    "suggest_targets": nutrition.suggest_targets,
    "confirm_targets": nutrition.confirm_targets,
    "log_weight": coach.log_weight,
    "get_profile": coach.get_profile,
}

FORBIDDEN_ARGUMENTS = frozenset({"athlete_id"})

# No inline script or style anywhere in the page, so the policy can forbid both:
# chat text is model output, and it reaches the DOM only as text nodes.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)


@dataclass
class Settings:
    #: None when bound to localhost; the LAN token otherwise.
    token: str | None = None
    #: Where the coach chat comes from. Tests pass a stub.
    chat: Any = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    #: Host headers accepted. Without a token this is what stops a DNS-rebinding
    #: page from reaching 127.0.0.1 under its own name.
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "[::1]")


def _accepted(function: Callable[..., dict], body: dict) -> dict:
    """The body's keys that the function takes, or a refusal naming the rest.

    `update_ingredient` takes `**changes`, so its keyword set is open; everything
    else is checked against its signature, so a typo comes back as a refusal
    instead of a TypeError.
    """
    unknown = sorted(key for key in body if key in FORBIDDEN_ARGUMENTS)
    parameters = inspect.signature(function).parameters
    open_ended = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    if not open_ended:
        unknown += sorted(key for key in body if key not in parameters)
    if unknown:
        raise ValueError(f"unknown argument(s): {', '.join(unknown)}")
    return body


async def operation(request: Request) -> Response:
    name = request.path_params["name"]
    function = OPERATIONS.get(name)
    if function is None:
        return JSONResponse({"ok": False, "error": f"no operation {name!r}"}, status_code=404)
    try:
        raw = await request.body()
        body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return JSONResponse({"ok": False, "error": "the body is not JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "the body must be an object"}, status_code=400)
    try:
        kwargs = _accepted(function, body)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    result = await run_in_threadpool(call, function, **kwargs)
    return JSONResponse(result)


async def chat(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"ok": False, "error": "the body is not JSON"}, status_code=400)
    message = str(body.get("message") or "").strip()
    today = str(body.get("today") or "")
    session_id = body.get("session_id") or None
    if not message or not today:
        return JSONResponse({"ok": False, "error": "message and today are required"}, 400)
    backend = settings.chat
    if backend is None:
        return JSONResponse(
            {"ok": False, "error": "le chat n'est pas disponible (installez l'extra [web])"}, 503
        )

    async def events():
        try:
            async for event in backend.stream(message, session_id, today):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except Exception as exc:  # reported to the page as an event, not swallowed
            error = {"type": "error", "message": chat_failure(exc)}
            yield f"data: {json.dumps(error, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
    )


def chat_failure(exc: Exception) -> str:
    """The chat's failure, in words the athlete can act on.

    The common one is the Claude Code login on this machine having expired: the
    chat runs on it, and only the user can sign in again.
    """
    text = str(exc)
    if "auth login" in text or "Failed to authenticate" in text:
        return (
            "Claude Code n'est pas connecté sur cette machine. Lancez `claude auth login` "
            "dans un terminal, puis réessayez."
        )
    if "CLINotFound" in type(exc).__name__:
        return "Claude Code est introuvable : installez-le pour utiliser le coach."
    return f"{type(exc).__name__}: {text}"


async def index(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    if auth.presented_token_ok(request, settings.token):
        # Trade the token in the URL for a cookie, and drop it from the address
        # bar so it does not end up in history or a shared screenshot.
        response = RedirectResponse(request.url.remove_query_params("t"), status_code=303)
        response.set_cookie(
            auth.COOKIE,
            auth.session_value(settings.token),
            max_age=400 * 86400,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response
    if not auth.authorised(request, settings.token):
        return _unauthorised()
    return Response(
        (STATIC / "index.html").read_bytes(),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


def _unauthorised() -> Response:
    return Response(
        "Accès refusé : ouvrez l'adresse avec le jeton affiché dans le terminal.",
        status_code=401,
        media_type="text/plain; charset=utf-8",
    )


class Guard:
    """Auth on every path except the page itself (which trades the token), plus
    the security headers on every response."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        host = request.headers.get("host", "").rsplit(":", 1)[0]
        if "*" not in self.settings.allowed_hosts and host not in self.settings.allowed_hosts:
            await Response("Hôte non autorisé.", status_code=400)(scope, receive, send)
            return
        if request.url.path != "/" and not auth.authorised(request, self.settings.token):
            await _unauthorised()(scope, receive, send)
            return
        if request.method == "POST" and request.headers.get("x-cuisine") != "1":
            # A custom header makes every write a non-simple request, which a
            # page on another origin cannot send without a preflight this app
            # never answers. Without it, any site open in the browser could
            # POST a text/plain body to localhost and log food.
            await Response("En-tête manquant.", status_code=403)(scope, receive, send)
            return

        async def with_headers(message):
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(key.lower() == b"cache-control" for key, _ in headers):
                    # StaticFiles sends Last-Modified and no Cache-Control, so a
                    # browser guesses a freshness lifetime and keeps running the
                    # old JS after an update, even across reloads. `no-cache`
                    # revalidates every time: an unchanged file costs a 304.
                    headers.append((b"cache-control", b"no-cache"))
                for key, value in {
                    "content-security-policy": CSP,
                    "x-content-type-options": "nosniff",
                    "referrer-policy": "no-referrer",
                    **self.settings.extra_headers,
                }.items():
                    headers.append((key.encode(), value.encode()))
            await send(message)

        await self.app(scope, receive, with_headers)


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or Settings()
    app = Starlette(
        routes=[
            Route("/", index),
            Route("/api/{name}", operation, methods=["POST"]),
            Route("/chat", chat, methods=["POST"]),
            Mount("/", StaticFiles(directory=STATIC), name="static"),
        ],
        middleware=[Middleware(Guard, settings=settings)],
    )
    app.state.settings = settings
    return app
