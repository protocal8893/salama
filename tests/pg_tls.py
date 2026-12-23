"""TLS of salama.Postgres against a throwaway Postgres: python tests/pg_tls.py  (also run by test_app.py)

Makes its own server in a temporary folder: a fresh cluster on 127.0.0.1 and a free port, with a test
CA and certificates made by openssl that nothing else trusts. Neither the system's certificates nor
the Postgres on port 5432 are touched, and everything is stopped and deleted at the end.
Skipped when the Postgres programs (SALAMA_PG_BIN, examples/anime/.pg or PATH) or openssl are missing.
"""
import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
SSL_INFO = "SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()"


def find_tools():
    """(folder with initdb and pg_ctl, openssl) or None."""
    exe = ".exe" if os.name == "nt" else ""
    dirs = [os.environ.get("SALAMA_PG_BIN"), ROOT / "examples" / "anime" / ".pg" / "pgsql" / "bin"]
    if shutil.which("initdb"):
        dirs.append(Path(shutil.which("initdb")).parent)
    dirs += sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True)
    pg = next((Path(d) for d in dirs if d and (Path(d) / f"initdb{exe}").exists() and (Path(d) / f"pg_ctl{exe}").exists()), None)
    ssl = shutil.which("openssl") or next(
        (p for p in (r"C:\Program Files\Git\mingw64\bin\openssl.exe", r"C:\Program Files\Git\usr\bin\openssl.exe") if Path(p).exists()), None)
    return (pg, ssl) if pg and ssl else None


def run(*cmd, **kw) -> None:
    # output to a file, not a pipe: pg_ctl's server would keep a pipe open
    with tempfile.TemporaryFile() as out:
        p = subprocess.run([str(c) for c in cmd], stdin=subprocess.DEVNULL, stdout=out, stderr=out, **kw)
        if p.returncode:
            out.seek(0)
            raise RuntimeError(f"{cmd[0]} failed: {out.read().decode(errors='replace')[-2000:]}")


def make_certs(ssl: str, d: Path) -> None:
    conf = d / "openssl.cnf"
    conf.write_text("[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = salama test\n"
                    "[ca]\nbasicConstraints = critical,CA:TRUE\nkeyUsage = keyCertSign,digitalSignature\n"
                    "[local]\nsubjectAltName = DNS:localhost,IP:127.0.0.1\n"
                    "[other]\nsubjectAltName = DNS:db.example.test\n"
                    "[selfsigned]\nbasicConstraints = critical,CA:TRUE\nsubjectAltName = DNS:localhost\n")
    env = {**os.environ, "OPENSSL_CONF": str(conf), "MSYS_NO_PATHCONV": "1", "MSYS2_ARG_CONV_EXCL": "*"}

    def cert(name, ext, subject, *signer, days="30"):
        run(ssl, "req", "-x509" if not signer else "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", d / f"{name}.key", "-out", d / f"{name}.{'csr' if signer else 'crt'}", "-subj", subject,
            "-config", conf, *(() if signer else ("-extensions", ext, "-days", days)), env=env)
        if signer:
            run(ssl, "x509", "-req", "-in", d / f"{name}.csr", "-CA", d / "ca.crt", "-CAkey", d / "ca.key",
                "-set_serial", str(100 + len(name)), "-days", days, "-extfile", conf, "-extensions", ext,
                "-out", d / f"{name}.crt", env=env)

    cert("ca", "ca", "/CN=salama test CA")
    cert("otherca", "ca", "/CN=some other CA")
    cert("good", "local", "/CN=localhost", "ca")
    cert("wrongname", "other", "/CN=db.example.test", "ca")
    cert("selfsigned", "selfsigned", "/CN=localhost")


class Server:
    def __init__(self, bindir: Path, d: Path):
        self.bin, self.dir, self.data = bindir, d, d / "data"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        pw = d / "pw.txt"
        pw.write_text("test-only")
        run(self.bin / "initdb", "-D", self.data, "-U", "salama", "-E", "UTF8", "--locale=C", "--auth=scram-sha-256",
            f"--pwfile={pw}", "--no-sync")
        self.up = False

    def start(self, cert: str | None) -> None:
        """cert: which certificate to use; None: TLS off."""
        self.stop()
        conf = [f"listen_addresses = '127.0.0.1'", f"port = {self.port}", "fsync = off", "shared_buffers = 16MB",
                "max_connections = 20", "unix_socket_directories = ''"]
        if cert:
            for ext in ("crt", "key"):
                shutil.copy(self.dir / f"{cert}.{ext}", self.data / f"server.{ext}")
            os.chmod(self.data / "server.key", 0o600)
            conf += ["ssl = on"]
        (self.data / "postgresql.auto.conf").write_text("\n".join(conf) + "\n")
        run(self.bin / "pg_ctl", "-D", self.data, "-l", self.dir / "server.log", "-w", "start")
        self.up = True

    def hba(self, text: str) -> None:
        (self.data / "pg_hba.conf").write_text(text)

    def stop(self) -> None:
        if self.up:
            run(self.bin / "pg_ctl", "-D", self.data, "-m", "immediate", "-w", "stop")
            self.up = False


def tls_tests(check) -> None:
    import salama

    tools = find_tools()
    if tools is None:
        print("SKIP pg tls (needs the Postgres programs and openssl)")
        return
    d = Path(tempfile.mkdtemp(prefix="salama-tls-"))
    server = None

    def dsn(params: str = "", host: str = "localhost") -> str:
        return f"postgresql://salama:test-only@{host}:{server.port}/postgres{'?' + params if params else ''}"

    def ask(url: str, sql: str = SSL_INFO):
        """The first row, or the reason why there is no connection."""
        async def go():
            db = salama.Postgres(url, max_size=1)
            try:
                return await db.fetchrow(sql)
            except salama.DatabaseUnavailable as e:
                return str(e)
            finally:
                db.close()
        return asyncio.run(go())

    def refused(url: str, *words: str):
        got = ask(url)
        return True if isinstance(got, str) and all(w.lower() in got.lower() for w in words) else got

    def ca(name: str) -> str:
        return "sslrootcert=" + quote(str(d / f"{name}.crt"))

    tls13, plain = {"ssl": True, "version": "TLSv1.3"}, {"ssl": False, "version": None}
    try:
        make_certs(tools[1], d)
        server = Server(tools[0], d)

        server.start(None)
        check("tls: server without TLS: prefer (the default) and disable connect", (ask(dsn()), ask(dsn("sslmode=disable"))), (plain, plain))
        check("tls: server without TLS: require is refused", refused(dsn("sslmode=require"), "does not support TLS"), True)
        check("tls: server without TLS: verify-full is refused", refused(dsn("sslmode=verify-full&" + ca("ca")), "does not support TLS"), True)

        server.start("good")
        check("tls: disable stays plain", ask(dsn("sslmode=disable")), plain)
        check("tls: prefer (the default) and require encrypt", (ask(dsn()), ask(dsn("sslmode=require"))), (tls13, tls13))
        check("tls: verify-ca / verify-full with the right CA", (ask(dsn("sslmode=verify-ca&" + ca("ca"))), ask(dsn("sslmode=verify-full&" + ca("ca")))), (tls13, tls13))
        check("tls: verify-full by IP address", ask(dsn("sslmode=verify-full&" + ca("ca"), "127.0.0.1")), tls13)
        kv = f"host=localhost port={server.port} user=salama password='test-only' dbname=postgres sslmode = verify-full sslrootcert='{(d / 'ca.crt').as_posix()}'"
        check("tls: key=value DSN", ask(kv), tls13)
        check("tls: hostaddr alone, verify-full checks the address", ask(kv.replace("host=localhost", "hostaddr=127.0.0.1")), tls13)
        check("tls: wrong CA: verify-ca, verify-full and require + sslrootcert are refused",
              [refused(dsn(f"sslmode={m}&" + ca("otherca")), "certificate") for m in ("verify-ca", "verify-full", "require")], [True] * 3)
        check("tls: a private CA is not in the system's list", [refused(dsn("sslmode=verify-full" + x), "UnknownIssuer") for x in ("", "&sslrootcert=system")], [True] * 2)
        check("tls: channel_binding=require (SCRAM-SHA-256-PLUS)", ask(dsn("sslmode=require&channel_binding=require")), tls13)

        async def busy():
            db = salama.Postgres(dsn("sslmode=verify-full&" + ca("ca")), max_size=4)
            try:
                big = await db.fetchval("SELECT repeat('x', 3000000)")
                sums = await asyncio.gather(*(db.fetchval("SELECT $1::int + 1", i) for i in range(500)))
                n = await db.executemany("SELECT $1::text", [("y" * 1000,)] * 2000)
                return len(big), sums == list(range(1, 501)), n
            finally:
                db.close()
        check("tls: 3 MB value, 500 queries at once, pipelined executemany", asyncio.run(busy()), (3_000_000, True, 2000))

        # a server that only takes TLS connections
        server.hba("hostssl all all 127.0.0.1/32 scram-sha-256\n")
        server.start("good")
        check("tls: hostssl-only server: prefer works, disable is refused",
              (ask(dsn()), refused(dsn("sslmode=disable"), "no pg_hba.conf entry")), (tls13, True))

        server.start("wrongname")
        check("tls: certificate for another host: verify-full is refused", refused(dsn("sslmode=verify-full&" + ca("ca")), "not valid for name", "localhost"), True)
        check("tls: certificate for another host: by address too", refused(dsn("sslmode=verify-full&" + ca("ca"), "127.0.0.1"), "not valid for name"), True)
        check("tls: certificate for another host: verify-ca connects", ask(dsn("sslmode=verify-ca&" + ca("ca"))), tls13)

        server.start("selfsigned")
        check("tls: self-signed certificate given as sslrootcert: verify-ca / verify-full", [ask(dsn(f"sslmode={m}&" + ca("selfsigned"))) for m in ("verify-ca", "verify-full")], [tls13] * 2)
        check("tls: ... whose name does not match: verify-full is refused", refused(dsn("sslmode=verify-full&" + ca("selfsigned"), "127.0.0.1"), "not valid for name"), True)
        check("tls: self-signed certificate that is not in sslrootcert is refused", refused(dsn("sslmode=verify-ca&" + ca("ca")), "certificate"), True)

        def bad(params: str) -> str:
            try:
                salama.Postgres(dsn(params)).close()
                return "no error"
            except ValueError as e:
                return str(e)
        (d / "empty.pem").write_text("nothing here\n")
        msgs = [bad("sslmode=verify-everything"), bad("sslmode=verify-full&sslrootcert=no-such-file.pem"),
                bad("sslmode=verify-full&sslrootcert=" + quote(str(d / "empty.pem")))]
        check("tls: bad options raise ValueError at once", ["verify-full" in msgs[0], "no-such-file.pem" in msgs[1], "no PEM certificates" in msgs[2]], [True] * 3)
        check("tls: errors do not show the password", any("test-only" in m for m in msgs), False)
    finally:
        if server is not None:
            server.stop()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    failures = 0

    def check(name, got, expected):
        global failures
        ok = got == expected
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'} {name}" + ("" if ok else f"\n   got:      {got!r}\n   expected: {expected!r}"))

    tls_tests(check)
    print("all passed" if not failures else f"{failures} failed")
    sys.exit(1 if failures else 0)
