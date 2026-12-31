import asyncio
import ipaddress
import ssl
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi import FastAPI

from src.api.debug_tls import debug_listener


def issue(directory, name):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    purpose = ExtendedKeyUsageOID.SERVER_AUTH if name == "server" else ExtendedKeyUsageOID.CLIENT_AUTH
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([purpose]), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    (directory / f"{name}.crt").write_bytes(cert.public_bytes(pem))
    (directory / f"{name}.key").write_bytes(key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


async def test_only_paired_client_can_reach_debug(tmp_path):
    for name in ("server", "client", "other"):
        issue(tmp_path, name)
    app = FastAPI()
    calls = []

    @app.get("/debug/status")
    async def status():
        calls.append(True)
        return {"ok": True}

    async with debug_listener(app, tmp_path, host="127.0.0.1", port=0) as port:
        assert port
        url = f"https://127.0.0.1:{port}/debug/status"
        for name in (None, "other", "client"):
            ctx = ssl.create_default_context(cafile=str(tmp_path / "server.crt"))
            if name:
                ctx.load_cert_chain(tmp_path / f"{name}.crt", tmp_path / f"{name}.key")
            async with httpx.AsyncClient(verify=ctx, trust_env=False, timeout=3) as client:
                if name == "client":
                    assert (await client.get(url)).json() == {"ok": True}
                else:
                    with pytest.raises(httpx.TransportError):
                        await client.get(url)
        assert calls == [True]
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_incomplete_credentials_never_start_listener(tmp_path):
    issue(tmp_path, "server")
    async with debug_listener(FastAPI(), tmp_path, host="127.0.0.1", port=0) as port:
        assert port is None
