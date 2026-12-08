"""`claude-cycling-web`: serve Cuisine on this machine, or on the home network."""

from __future__ import annotations

import argparse
import socket
import sys


def _lan_address() -> str:
    """This machine's address on the local network, as a phone would reach it."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # No packet is sent: connecting a UDP socket only picks the route.
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def _print_qr(url: str) -> None:
    try:
        import qrcode
    except ImportError:
        return
    code = qrcode.QRCode(border=1)
    code.add_data(url)
    code.print_ascii(invert=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="claude-cycling-web", description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--lan",
        action="store_true",
        help="listen on the home network too (requires the printed token)",
    )
    parser.add_argument("--cert", help="TLS certificate (PEM), for HTTPS and PWA install")
    parser.add_argument("--key", help="TLS private key (PEM)")
    parser.add_argument(
        "--root-path", default="", help="URL prefix when served behind a reverse proxy"
    )
    parser.add_argument("--no-chat", action="store_true", help="disable the coach chat")
    args = parser.parse_args(argv)

    try:
        import uvicorn
    except ImportError:
        sys.exit('The web app needs its extra: pip install "claude-cycling-mcp[web]"')

    from . import auth
    from .app import Settings, create_app

    chat = None
    if not args.no_chat:
        try:
            import claude_agent_sdk  # noqa: F401 — only checking it is installed

            from .chat import AgentSdkChat

            chat = AgentSdkChat()
        except ImportError:
            print("claude-agent-sdk is not installed: the coach chat is disabled.")

    scheme = "https" if args.cert else "http"
    if args.lan:
        token = auth.load_or_create_token()
        address = _lan_address()
        settings = Settings(token=token, chat=chat, allowed_hosts=("*",))
        host = "0.0.0.0"
        url = f"{scheme}://{address}:{args.port}{args.root_path}/?t={token}"
        print(f"\nCuisine sur le réseau local :\n  {url}\n")
        _print_qr(url)
        print("Le jeton est dans", auth.token_path(), "— ne partagez pas cette adresse.\n")
    else:
        settings = Settings(chat=chat)
        host = "127.0.0.1"
        print(f"\nCuisine : {scheme}://127.0.0.1:{args.port}{args.root_path}/\n")

    uvicorn.run(
        create_app(settings),
        host=host,
        port=args.port,
        root_path=args.root_path,
        ssl_certfile=args.cert,
        ssl_keyfile=args.key,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
