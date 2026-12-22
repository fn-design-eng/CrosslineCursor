#!/usr/bin/env python3
"""Fail-closed privacy check for Git history and publication files.

Rules JSON: {"forbidden_literals": ["..."], "permitted_emails": ["..."]}.
Keep the rules file outside the repository. Exit 0 means clean, 1 means a
finding or incomplete inspection, and 2 means invalid command-line arguments.
"""

import argparse
import collections
import gzip
import io
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tarfile
import zipfile
import zlib


APPROVED_NAMES = {"fn-design-eng", "fndesign"}
GITHUB_EMAIL = re.compile(r"(?:\d+\+)?fn-design-eng@users\.noreply\.github\.com", re.I)
EXCLUDED = {".git", "bin", "obj", "dist", "temp", "snapshots", ".tools", "__pycache__"}
MAX_BYTES = 512 * 1024 * 1024
MAX_DEPTH = 12
UPSTREAM_NOTICE_PATHS = {
    "licenses/dotnet-apphost-license.txt",
    "licenses/dotnet-apphost-third-party-notices.txt",
}
PATTERNS = {
    "windows-user-path": re.compile(r"\b[a-z]:/users/[^/\s\x00\"'<>]+", re.I),
    "credential": re.compile(
        r"(?:\bgh[pousr]_[a-z0-9]{20,}|\bgithub_pat_[a-z0-9_]{20,}|"
        r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bxox[baprs]-[a-z0-9-]{12,}|"
        r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----)", re.I),
    "password-assignment": re.compile(
        r"\b(?:password|passwd|pwd|api[_-]?key|client[_-]?secret|access[_-]?token)"
        r"[\"']?\s*[:=]\s*([\"'])[^\"'\r\n]{3,}\1", re.I),
    "email": re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I),
}


def normalize(value):
    return re.sub(r"[\\/]+", "/", value).casefold()


def read_rules(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    literals = data.get("forbidden_literals")
    emails = data.get("permitted_emails", [])
    if (not isinstance(literals, list) or not literals or
            any(not isinstance(x, str) or len(x.strip()) < 2 for x in literals) or
            not isinstance(emails, list) or any(not isinstance(x, str) for x in emails)):
        raise ValueError("invalid rules")
    for email in emails:
        if not (GITHUB_EMAIL.fullmatch(email) or re.fullmatch(
                r"[a-z0-9._+-]+@(?:example\.(?:com|org|net|invalid)|[a-z0-9.-]+\.invalid)", email, re.I)):
            raise ValueError("invalid dummy email")
    return literals, emails


class Scanner:
    def __init__(self, literals, emails):
        private = list(literals)
        for key in ("USERNAME", "USERPROFILE", "COMPUTERNAME"):
            value = os.environ.get(key, "").strip()
            if value and value.casefold() not in APPROVED_NAMES:
                private.append(value)
        self.literals = set(normalize(x) for x in private if x)
        self.emails = {x.casefold() for x in emails}
        self.findings = collections.Counter()

    def allowed_email(self, email):
        return email.casefold() in self.emails or bool(GITHUB_EMAIL.fullmatch(email))

    def categories(self, value, upstream_notice=False):
        normalized = normalize(value)
        found = set()
        if any(x in normalized for x in self.literals):
            found.add("private-literal")
        for category, pattern in PATTERNS.items():
            if category == "email":
                if not upstream_notice and any(not self.allowed_email(m.group()) for m in pattern.finditer(value)):
                    found.add(category)
            elif pattern.search(normalized):
                found.add(category)
        return found

    def report(self, label, category):
        # Never echo a sensitive filename, control characters, or exception text.
        safe = label if (len(label) <= 240 and not self.categories(label) and
                         re.fullmatch(r"[\w .()/:@+\-]+", label, re.UNICODE)) else "[redacted]"
        self.findings[(safe, category)] += 1

    def scan_text(self, value, label, upstream_notice=False):
        for category in self.categories(value, upstream_notice):
            self.report(label, category)

    def scan_bytes(self, data, label, depth=0, upstream_notice=False):
        if depth > MAX_DEPTH or len(data) > MAX_BYTES:
            self.report(label, "inspection-limit")
            return
        # Decode both UTF-16 byte alignments to cover strings in binary files.
        for encoding in ("utf-8", "cp932", "utf-16-le", "utf-16-be"):
            for offset in ((0, 1) if encoding.startswith("utf-16") else (0,)):
                self.scan_text(data[offset:].decode(encoding, errors="replace"), label, upstream_notice)
        try:
            suffix = label.casefold()
            if suffix.endswith((".7z", ".rar", ".cab")):
                self.report(label, "unsupported-archive")
                return
            if suffix.endswith(".zip") and not zipfile.is_zipfile(io.BytesIO(data)):
                raise ValueError("invalid ZIP")
            if suffix.endswith((".gz", ".tgz")) and not data.startswith(b"\x1f\x8b"):
                raise ValueError("invalid gzip")
            if suffix.endswith(".tar") and not (len(data) >= 512 and data[257:262] == b"ustar"):
                raise ValueError("invalid tar")
            if data.startswith(b"PK") or zipfile.is_zipfile(io.BytesIO(data)):
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    total = 0
                    for entry in archive.infolist():
                        child = label + "/" + entry.filename
                        self.scan_text(entry.filename, child)
                        if entry.is_dir():
                            continue
                        total += entry.file_size
                        if entry.flag_bits & 1 or total > MAX_BYTES:
                            raise ValueError("encrypted or oversized archive")
                        self.scan_bytes(archive.read(entry), child, depth + 1,
                                        normalize(entry.filename) in UPSTREAM_NOTICE_PATHS)
            elif data.startswith(b"\x1f\x8b"):
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    unpacked = stream.read(MAX_BYTES + 1)
                if len(unpacked) > MAX_BYTES:
                    raise ValueError("oversized archive")
                self.scan_tar_or_bytes(unpacked, label + "/gzip", depth + 1)
            elif data.startswith((b"7z\xbc\xaf\x27\x1c", b"Rar!", b"MSCF")):
                self.report(label, "unsupported-archive")
            elif data.startswith(b"MZ"):
                self.scan_pe_pdb(data, label, depth)
            elif len(data) >= 512 and data[257:262] == b"ustar":
                self.scan_tar_or_bytes(data, label, depth + 1)
        except (OSError, ValueError, EOFError, RuntimeError, zipfile.BadZipFile,
                tarfile.TarError, zlib.error, struct.error, NotImplementedError):
            self.report(label, "unreadable-archive-or-binary")

    def scan_tar_or_bytes(self, data, label, depth):
        if depth > MAX_DEPTH:
            self.report(label, "inspection-limit")
            return
        if len(data) >= 512 and data[257:262] == b"ustar":
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
                total = 0
                for entry in archive:
                    child = label + "/" + entry.name
                    self.scan_text(entry.name, child)
                    if entry.isdir():
                        continue
                    if not entry.isfile():
                        self.report(child, "unsupported-archive-entry")
                        continue
                    total += entry.size
                    if total > MAX_BYTES:
                        raise ValueError("oversized archive")
                    stream = archive.extractfile(entry)
                    if stream is None:
                        raise ValueError("unreadable archive entry")
                    self.scan_bytes(stream.read(), child, depth + 1,
                                    normalize(entry.name) in UPSTREAM_NOTICE_PATHS)
        else:
            self.scan_bytes(data, label, depth)

    def scan_pe_pdb(self, data, label, depth):
        # Locate IMAGE_DEBUG_TYPE_EMBEDDED_PORTABLE_PDB through the PE directory.
        if len(data) < 64:
            return
        pe = struct.unpack_from("<I", data, 60)[0]
        if pe + 24 > len(data) or data[pe:pe + 4] != b"PE\0\0":
            return
        sections = struct.unpack_from("<H", data, pe + 6)[0]
        optional_size = struct.unpack_from("<H", data, pe + 20)[0]
        opt = pe + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        if magic not in (0x10b, 0x20b):
            raise ValueError("invalid PE")
        directory = opt + (96 if magic == 0x10b else 112)
        if directory + 7 * 8 > opt + optional_size:
            return
        rva, size = struct.unpack_from("<II", data, directory + 6 * 8)
        if not rva or not size:
            return
        section_table = opt + optional_size
        debug = None
        for i in range(sections):
            pos = section_table + i * 40
            virtual_size, virtual_addr, raw_size, raw = struct.unpack_from("<IIII", data, pos + 8)
            if virtual_addr <= rva < virtual_addr + max(virtual_size, raw_size):
                debug = raw + rva - virtual_addr
                break
        if debug is None or debug + size > len(data) or size % 28:
            raise ValueError("invalid PE debug directory")
        for pos in range(debug, debug + size, 28):
            kind, length, _, pointer = struct.unpack_from("<IIII", data, pos + 12)
            if kind != 17:
                continue
            if pointer + length > len(data) or length < 8 or data[pointer:pointer + 4] != b"MPDB":
                raise ValueError("invalid embedded PDB")
            expected = struct.unpack_from("<I", data, pointer + 4)[0]
            if expected > MAX_BYTES:
                raise ValueError("oversized PDB")
            inflater = zlib.decompressobj(-15)
            pdb = inflater.decompress(data[pointer + 8:pointer + length], expected + 1)
            if len(pdb) != expected or not inflater.eof:
                raise ValueError("invalid embedded PDB length")
            self.scan_bytes(pdb, label + "/embedded-pdb", depth + 1)

    def scan_path(self, path):
        path = path.absolute()
        if not path.exists() or path.is_symlink():
            self.report("path", "missing-or-linked-path")
            return
        worktree = path.is_dir() and (path / ".git").exists()
        def visit(item, relative):
            try:
                if item.is_symlink() or (hasattr(item, "is_junction") and item.is_junction()):
                    self.report(relative, "linked-path")
                elif item.is_dir():
                    for child in item.iterdir():
                        if worktree and child.name.casefold() in EXCLUDED:
                            continue
                        visit(child, relative + "/" + child.name if relative else child.name)
                elif item.is_file():
                    self.scan_text(relative, relative)
                    if item.stat().st_size > MAX_BYTES:
                        self.report(relative, "inspection-limit")
                    else:
                        self.scan_bytes(item.read_bytes(), relative,
                                        upstream_notice=normalize(relative) in UPSTREAM_NOTICE_PATHS)
                else:
                    self.report(relative, "unreadable-path")
            except (OSError, ValueError):
                self.report(relative, "unreadable-path")
        visit(path, path.name if path.is_file() else "")

    def identity(self, header, label):
        match = re.fullmatch(rb"(.*) <([^<>]*)> \d+ [+-]\d{4}", header)
        if not match:
            self.report(label, "invalid-identity")
            return
        name = match[1].decode("utf-8", "replace").casefold()
        email = match[2].decode("utf-8", "replace")
        if name not in APPROVED_NAMES:
            self.report(label, "unapproved-identity-name")
        if not self.allowed_email(email):
            self.report(label, "unapproved-identity-email")

    def scan_git(self, repo):
        env = os.environ.copy()
        env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
        def git(*args):
            result = subprocess.run(["git", "-C", str(repo), *args], env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            if result.returncode:
                raise ValueError("git inspection failed")
            return result.stdout
        try:
            if git("rev-parse", "--is-shallow-repository").strip() != b"false":
                raise ValueError("shallow repository")
            for name in git("ls-files", "-z").split(b"\0"):
                if name:
                    filename = name.decode("utf-8", "replace")
                    self.scan_text(filename, filename)
            objects = git("rev-list", "--objects", "--all", "--no-object-names", "HEAD").splitlines()
            blob_paths = collections.defaultdict(set)
            for commit in git("rev-list", "--all", "HEAD").splitlines():
                for entry in git("ls-tree", "-rz", "--full-tree", commit.decode("ascii")).split(b"\0"):
                    if entry:
                        metadata, filename = entry.split(b"\t", 1)
                        _, kind, oid = metadata.split()
                        if kind == b"blob":
                            blob_paths[oid].add(normalize(filename.decode("utf-8", "replace")))
            process = subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"], env=env,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
            try:
                for oid in dict.fromkeys(objects):
                    if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid):
                        raise ValueError("invalid object id")
                    process.stdin.write(oid + b"\n")
                    process.stdin.flush()
                    header = process.stdout.readline().split()
                    if len(header) != 3 or header[0] != oid:
                        raise ValueError("missing object")
                    size = int(header[2])
                    if size > MAX_BYTES:
                        raise ValueError("oversized object")
                    data = process.stdout.read(size)
                    if len(data) != size or process.stdout.read(1) != b"\n":
                        raise ValueError("incomplete object")
                    label = "git-" + header[1].decode("ascii") + "-" + oid.decode("ascii")[:12]
                    if header[1] in (b"commit", b"tag"):
                        headers = data.split(b"\n\n", 1)[0].splitlines()
                        required = (b"author ", b"committer ") if header[1] == b"commit" else (b"tagger ",)
                        for prefix in required:
                            values = [line[len(prefix):] for line in headers if line.startswith(prefix)]
                            if len(values) != 1:
                                self.report(label, "invalid-identity")
                            else:
                                self.identity(values[0], label)
                    paths = blob_paths.get(oid, set())
                    self.scan_bytes(data, label, upstream_notice=bool(paths) and paths <= UPSTREAM_NOTICE_PATHS)
                process.stdin.close()
                if process.wait() != 0:
                    raise ValueError("git inspection failed")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
                if not process.stdin.closed:
                    process.stdin.close()
        except (OSError, ValueError, subprocess.SubprocessError):
            self.report("git-history", "unreadable-history")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rules", type=Path, required=True)
    parser.add_argument("--git-repo", type=Path)
    parser.add_argument("--path", type=Path, action="append", default=[])
    args = parser.parse_args()
    if not args.git_repo and not args.path:
        parser.error("at least one --git-repo or --path is required")
    try:
        scanner = Scanner(*read_rules(args.rules))
    except (OSError, ValueError, TypeError, AttributeError):
        print("rules: invalid-or-unreadable", file=sys.stderr)
        return 1
    try:
        if args.git_repo:
            scanner.scan_git(args.git_repo)
        for path in args.path:
            scanner.scan_path(path)
    except (OSError, ValueError, RecursionError, MemoryError):
        scanner.report("inspection", "incomplete")
    for (label, category), count in sorted(scanner.findings.items()):
        print(f"{label}: {category} ({count})")
    if scanner.findings:
        print("Privacy check failed.")
        return 1
    print("Privacy check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
