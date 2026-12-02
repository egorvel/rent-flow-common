"""Development-only CA and server issuance using the workstation's OpenSSL."""

import os
import hashlib
import re
import secrets
import subprocess

from state import IDENTITIES, SetupError, private_dir, private_file, require, run, write

CA_DAYS = 3650
SERVER_DAYS = 90
NAMES = {"kafka": ("rentflow-kafka", "localhost")}
INTERNAL = {"kafka-broker", "kafka-controller"}


def openssl(*args):
    return run(["openssl", *map(str, args)], "Certificate operation")


def validate_pair(directory, ca=None, server=None):
    try:
        _validate_pair(directory, ca, server)
    except (SetupError, OSError) as error:
        detail = str(error) if isinstance(error, SetupError) else "missing or inaccessible certificate/key material"
        raise SetupError("Certificate validation failed: " + detail +
                         "; restore the original pair or explicitly renew the server leaf") from None


def _validate_pair(directory, ca=None, server=None):
    require(directory.exists(), "Missing certificate directory")
    private_dir(directory)
    for name in ("key.pem", "cert.pem"):
        private_file(directory / name)
    public_key = openssl("pkey", "-in", directory / "key.pem", "-pubout")
    require(public_key == openssl("x509", "-in", directory / "cert.pem", "-pubkey", "-noout"),
            "Certificate/key mismatch; restore the existing pair explicitly")
    openssl("pkey", "-in", directory / "key.pem", "-check", "-noout")
    valid = subprocess.run(["openssl", "x509", "-in", str(directory / "cert.pem"),
                            "-checkend", "0", "-noout"], capture_output=True)
    require(valid.returncode == 0, "Certificate is expired or invalid; explicitly renew the leaf or restore the CA")
    trust = ca / "cert.pem" if ca else directory / "cert.pem"
    openssl("verify", "-check_ss_sig", "-CAfile", trust, directory / "cert.pem")
    if server:
        for name in NAMES["kafka"]:
            openssl("verify", "-purpose", "sslserver", "-verify_hostname", name,
                    "-CAfile", trust, directory / "cert.pem")
        openssl("verify", "-purpose", "sslserver", "-verify_ip", "127.0.0.1",
                "-CAfile", trust, directory / "cert.pem")
        if server in INTERNAL:
            openssl("verify", "-purpose", "sslclient", "-CAfile", trust, directory / "cert.pem")
            subject = openssl("x509", "-in", directory / "cert.pem", "-noout", "-subject", "-nameopt", "RFC2253")
            require(subject.decode().strip() == "subject=CN=" + server, "Unexpected Kafka internal certificate principal")


def make_pair(directory, *, ca=None, server=None):
    private_dir(directory)
    key = directory / "key.pem"
    openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", key)
    os.chmod(key, 0o600)
    if ca is None:
        openssl("req", "-new", "-x509", "-sha256", "-key", key, "-out", directory / "cert.pem",
                "-days", str(CA_DAYS), "-subj", "/CN=RentFlow local infrastructure development CA",
                "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-addext", "subjectKeyIdentifier=hash")
    else:
        openssl("req", "-new", "-sha256", "-key", key, "-out", directory / "request.pem",
                "-subj", "/CN=" + (server if server in INTERNAL else NAMES["kafka"][0]))
        usage = "serverAuth,clientAuth" if server in INTERNAL else "serverAuth"
        extension = "\n".join([
            "basicConstraints=critical,CA:FALSE", "keyUsage=critical,digitalSignature",
            "extendedKeyUsage=" + usage, "subjectKeyIdentifier=hash", "authorityKeyIdentifier=keyid,issuer",
            "subjectAltName=" + ",".join("DNS:" + name for name in NAMES["kafka"]) + ",IP:127.0.0.1", "",
        ])
        write(directory / "extensions.cnf", extension)
        openssl("x509", "-req", "-sha256", "-in", directory / "request.pem", "-CA", ca / "cert.pem",
                "-CAkey", ca / "key.pem", "-set_serial", "0x" + secrets.token_hex(16),
                "-days", str(SERVER_DAYS), "-extfile", directory / "extensions.cnf",
                "-out", directory / "cert.pem")
        (directory / "request.pem").unlink()
        (directory / "extensions.cnf").unlink()
    os.chmod(directory / "cert.pem", 0o600)
    validate_pair(directory, ca, server)


class Certificates:
    def __init__(self, state):
        self.state = state
        self.root = state.path / "certificates"
        self.ca = self.root / "ca"
        self.identity = self.root / "ca.sha256"

    def validate_ca(self):
        validate_pair(self.ca)
        private_file(self.identity)
        require(self.identity.read_text().strip() == hashlib.sha256((self.ca / "cert.pem").read_bytes()).hexdigest(),
                "CA identity differs from initialized state; restore the original CA explicitly")

    def init_ca(self):
        private_dir(self.root)
        pending = self.root / ".ca.pending"
        require(not pending.exists() and not pending.is_symlink(),
                "Interrupted CA generation: inspect certificates/.ca.pending and restore/promote the original pair explicitly")
        dependents = any((self.state.path / "credentials" / (identity + ".password")).exists()
                         for identity, dependency in IDENTITIES.items() if dependency == "kafka") or any(
                             (self.root / name).exists() for name in (*NAMES, *INTERNAL))
        if not self.ca.exists() and not self.ca.is_symlink():
            require(not self.identity.exists() and not self.identity.is_symlink() and not dependents,
                    "CA is missing from existing state; restore the original CA explicitly")
            make_pair(pending)
            pending.rename(self.ca)
        validate_pair(self.ca)
        if not self.identity.exists() and not self.identity.is_symlink():
            require(not dependents, "CA identity record is missing from existing state; restore it explicitly")
            write(self.identity, hashlib.sha256((self.ca / "cert.pem").read_bytes()).hexdigest() + "\n")
        self.validate_ca()

    def current(self, server):
        require(server in NAMES or server in INTERNAL, "Unknown server certificate")
        directory = self.root / server
        private_dir(directory)
        pointer = directory / "current"
        private_file(pointer)
        generation = pointer.read_text().strip()
        require(bool(re.fullmatch(r"[a-f0-9]{32}", generation)), "Invalid certificate generation reference")
        result = directory / generation
        self.validate_ca()
        validate_pair(result, self.ca, server)
        return result

    def issue(self, server, *, renew=False):
        require(server in NAMES or server in INTERNAL, "Only Kafka certificates are supported")
        self.validate_ca()
        directory = self.root / server
        private_dir(directory)
        pointer = directory / "current"
        if (pointer.exists() or pointer.is_symlink()) and not renew:
            return self.current(server)
        # An explicit renewal can replace an expired leaf, but never an inconsistent CA.
        if renew:
            private_file(pointer)
            require(bool(re.fullmatch(r"[a-f0-9]{32}\n?", pointer.read_text())),
                    "Invalid certificate generation reference")
        generation = secrets.token_hex(16)
        target = directory / generation
        make_pair(target, ca=self.ca, server=server)
        write(pointer, generation + "\n")
        return target

    def check_expiry(self):
        for label, directory in (("CA", self.ca), ("Kafka server", self.current("kafka"))):
            result = subprocess.run(["openssl", "x509", "-in", str(directory / "cert.pem"),
                "-checkend", str(30 * 86400), "-noout"], capture_output=True)
            if result.returncode:
                print("WARNING: " + label + " certificate expires within 30 days; renew explicitly")
