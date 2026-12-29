#!/usr/bin/env python3
"""Nightly encrypted backup of agent data to Cloudflare R2 (Tai 2026-12-29).

Packs data/, config/centers.json, .secrets/ (minus backup passphrase and R2
creds themselves) and the Zalo session credentials.json, encrypts with gpg
AES-256 using .secrets/backup.pass, uploads to R2 prefix
examino-it-agent/ in the examino-backups bucket, keeps newest 14.
R2 credentials live in .secrets/r2.env (600), copied server-to-server from
the VPS Coolify S3 storage config; values never pass through chat.
"""
import datetime
import hashlib
import hmac
import os
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import xml.etree.ElementTree as ET

HOME = os.environ.get("EXAMINO_AGENT_HOME", "/home/nov/Developer/examino-it-agent")
PREFIX = "examino-it-agent/"
KEEP = 14


def load_env(path):
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def sign(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


class R2:
    def __init__(self, env):
        self.key = env["R2_ACCESS_KEY_ID"]
        self.secret = env["R2_SECRET_ACCESS_KEY"]
        self.bucket = env["R2_BUCKET"]
        self.endpoint = env["R2_ENDPOINT"].rstrip("/")

    def request(self, method, path, body=b"", query=""):
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date = now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(body).hexdigest()
        headers = {
            "host": self.endpoint.split("://", 1)[1],
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted(headers.items()))
        signed_headers = ";".join(sorted(headers))
        canonical = "\n".join([method, path, query, canonical_headers, signed_headers, payload_hash])
        scope = f"{date}/auto/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                             hashlib.sha256(canonical.encode()).hexdigest()])
        k = sign(("AWS4" + self.secret).encode(), date)
        k = sign(k, "auto")
        k = sign(k, "s3")
        k = sign(k, "aws4_request")
        signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        headers["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}")
        url = f"{self.endpoint}{path}" + (f"?{query}" if query else "")
        req = urllib.request.Request(url, data=body if method != "GET" else None,
                                     method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read()

    def put(self, key, body):
        return self.request("PUT", f"/{self.bucket}/{key}", body)

    def get(self, key):
        return self.request("GET", f"/{self.bucket}/{key}")

    def list(self, prefix):
        from urllib.parse import quote
        query = f"list-type=2&prefix={quote(prefix, safe='')}"
        _, body = self.request("GET", f"/{self.bucket}", query=query)
        root = ET.fromstring(body)
        ns = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
        return [e.text for e in root.findall(".//s:Key", ns)]

    def delete(self, key):
        return self.request("DELETE", f"/{self.bucket}/{key}")


def build_archive(tmp):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    plain = os.path.join(tmp, f"examino-it-agent-{stamp}.tar.gz")
    skip = {".secrets/backup.pass", ".secrets/r2.env"}
    with tarfile.open(plain, "w:gz") as tar:
        for rel in ["data", "config/centers.json", ".secrets", "credentials.json"]:
            full = os.path.join(HOME, rel)
            if not os.path.exists(full):
                continue
            if os.path.isdir(full):
                for root, dirs, files in os.walk(full):
                    dirs[:] = [d for d in dirs if d != "__pycache__"]
                    for name in files:
                        p = os.path.join(root, name)
                        arc = os.path.relpath(p, HOME)
                        if arc in skip or name.endswith(".lock"):
                            continue
                        tar.add(p, arcname=arc)
            else:
                tar.add(full, arcname=rel)
    enc = plain + ".gpg"
    subprocess.run(
        ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
         "--passphrase-file", os.path.join(HOME, ".secrets/backup.pass"),
         "--symmetric", "--cipher-algo", "AES256", "-o", enc, plain],
        check=True, capture_output=True)
    return stamp, enc


def main():
    env = load_env(os.path.join(HOME, ".secrets/r2.env"))
    r2 = R2(env)
    if "--verify" in sys.argv:
        keys = sorted(r2.list(PREFIX))
        if not keys:
            print("no backups found")
            return 1
        key = keys[-1]
        _, body = r2.get(key)
        with tempfile.TemporaryDirectory() as tmp:
            enc = os.path.join(tmp, "b.tar.gz.gpg")
            plain = os.path.join(tmp, "b.tar.gz")
            open(enc, "wb").write(body)
            subprocess.run(
                ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
                 "--passphrase-file", os.path.join(HOME, ".secrets/backup.pass"),
                 "-d", "-o", plain, enc], check=True, capture_output=True)
            with tarfile.open(plain) as tar:
                names = tar.getnames()
        print(f"verify OK {key} bytes={len(body)} files={len(names)}")
        for n in names[:5]:
            print(" ", n)
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        stamp, enc = build_archive(tmp)
        body = open(enc, "rb").read()
        key = f"{PREFIX}examino-it-agent-{stamp}.tar.gz.gpg"
        status, _ = r2.put(key, body)
        print(f"uploaded {key} bytes={len(body)} status={status}")
    keys = sorted(r2.list(PREFIX))
    for old in keys[:-KEEP]:
        r2.delete(old)
        print(f"pruned {old}")
    print(f"backups kept: {min(len(keys), KEEP)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
