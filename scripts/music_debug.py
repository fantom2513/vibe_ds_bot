"""Local mTLS client for the bot's isolated diagnostics listener."""
import argparse
import json
import ssl
from pathlib import Path

import httpx
from cryptography import x509


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--certs", type=Path, default=Path.home() / ".ssh" / "vibe-debug")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("status", "voice", "playback", "logs", "stop"):
        commands.add_parser(action)
    search = commands.add_parser("search")
    search.add_argument("source", choices=("soundcloud", "youtube"))
    search.add_argument("query")
    play = commands.add_parser("play")
    play.add_argument("channel_id", type=int)
    play.add_argument("query")
    args = vars(parser.parse_args())
    certs = args.pop("certs")
    action = args.pop("action")

    try:
        server = certs / "server.crt"
        cert = x509.load_pem_x509_certificate(server.read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        (ip,) = san.get_values_for_type(x509.IPAddress)
        context = ssl.create_default_context(cafile=str(server))
        context.load_cert_chain(certs / "client.crt", certs / "client.key")
        with httpx.Client(verify=context, trust_env=False, timeout=45) as client:
            url = f"https://{ip}:37461/debug/{action}"
            if action in ("search", "play", "stop"):
                response = client.post(url, json=args)
            else:
                response = client.get(url)
            print(json.dumps(response.json(), ensure_ascii=False, indent=2))
            response.raise_for_status()
    except (OSError, ValueError, x509.ExtensionNotFound, httpx.HTTPError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
