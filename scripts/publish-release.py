#!/usr/bin/env python3
"""Publish a portable ZIP, installer and source archive."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tarfile

sys.dont_write_bytecode = True


def gh(*args):
    return subprocess.run(["gh", *args], check=True, text=True, capture_output=True).stdout


def release(tag):
    result = subprocess.run(["gh", "api", f"repos/{os.environ['GH_REPO']}/releases/tags/{tag}"],
                            text=True, capture_output=True)
    if result.returncode:
        if "(HTTP 404)" in result.stderr:
            return None
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def upstream_source(path, version, channel):
    """Read the original GNU source URL and checksum recorded by the build."""
    base = ("https://ftp.gnu.org/gnu/emacs" if channel == "stable" else
            "https://alpha.gnu.org/gnu/emacs/pretest")
    expected_url = f"{base}/emacs-{version}.tar.xz"
    with tarfile.open(path, "r|xz") as archive:
        first = archive.next()
        if first is None or first.name != f"emacs-{version}" or not first.isdir():
            raise ValueError("Source archive does not match the Emacs version")
        for member in archive:
            if member.name != f"emacs-{version}/build-recipe/build-info.txt":
                continue
            if not member.isfile() or member.size > 1024**2:
                raise ValueError("Invalid source build information")
            text = archive.extractfile(member).read().decode("utf-8")
            urls = re.findall(r"^Source: (.+)$", text, re.M)
            checksums = re.findall(r"^SHA-256: ([0-9a-f]{64})$", text, re.M)
            if (not text.startswith(f"Emacs {version}, {channel}, Windows ARM64\n") or
                    urls != [expected_url] or len(checksums) != 1):
                raise ValueError("GNU source metadata does not match the release")
            return urls[0], checksums[0]
    raise ValueError("Missing GNU source URL and checksum in the source archive")


def check_tag(tag, commit):
    repository = os.environ["GH_REPO"]
    refs = json.loads(gh("api", f"repos/{repository}/git/matching-refs/tags/{tag}"))
    for ref in refs:
        if ref["ref"] != f"refs/tags/{tag}":
            continue
        target = ref["object"]
        while target["type"] == "tag":
            target = json.loads(gh("api", f"repos/{repository}/git/tags/{target['sha']}"))["object"]
        if target["type"] != "commit" or target["sha"] != commit:
            raise ValueError(f"Tag {tag} points to a different commit than the selected Build")


def publish(artifacts):
    commit = os.environ["GITHUB_SHA"]
    artifacts = Path(artifacts)
    bundles = sorted(artifacts.glob("emacs-*-windows-arm64"))
    # download-artifact v7 extracts a single match directly into its output path.
    if (artifacts / "SHA256SUMS").is_file():
        bundles.insert(0, artifacts)
    if not bundles:
        raise ValueError("No build artifacts found. Download a complete Build run first.")
    for bundle in bundles:
        sums = bundle / "SHA256SUMS"
        expected = {}
        for line in sums.read_text(encoding="utf-8").splitlines():
            if not re.fullmatch(r"[0-9a-f]{64} [ *].+", line):
                raise ValueError("Invalid release checksum manifest")
            value, filename = line[:64], line[66:].removeprefix("./")
            if filename in expected or any(c in filename for c in "\\/:") or filename in {"", ".", ".."}:
                raise ValueError("Invalid release checksum manifest")
            expected[filename] = value
        portables = [filename for filename in expected if filename.endswith(".zip")]
        if len(portables) != 1:
            raise ValueError("Release checksum inventory must contain one portable ZIP")
        name = Path(portables[0]).stem
        match = re.fullmatch(r"emacs-([0-9]+(?:\.[0-9]+)+(?:-rc[0-9]+)?)-(stable|pretest)-windows-arm64", name)
        if not match:
            raise ValueError(f"Invalid release name: {name}")
        version, channel = match.groups()
        tag = f"v{version}" + ("-pretest" if channel == "pretest" else "")
        files = [bundle / f"{name}.zip", bundle / f"{name}-setup.exe",
                 bundle / f"{name}-source.tar.xz"]
        if set(expected) != {p.name for p in files}:
            raise ValueError("Release checksum inventory is incomplete")
        for path in files:
            if path.stat().st_size >= 2 * 1024**3:
                raise ValueError(f"Release asset must be below GitHub's 2 GiB limit: {path.name}")
            if digest(path) != expected[path.name]:
                raise ValueError(f"Release checksum mismatch: {path}")
        source_url, source_sha256 = upstream_source(files[2], version, channel)
        check_tag(tag, commit)
        old = release(tag)
        if old and old["draft"]:
            raise ValueError(f"Review or remove the existing draft before retrying: {tag}")
        public_names = ("emacs-arm64.zip", "emacs-arm64-setup.exe", "emacs-arm64-source.tar.xz")
        if old:
            assets = {asset["name"]: asset for asset in old["assets"]}
            if (set(assets) != set(public_names) or any(
                    assets[name].get("digest") != "sha256:" + digest(path) or
                    assets[name]["size"] != path.stat().st_size
                    for name, path in zip(public_names, files))):
                raise ValueError(f"{tag} already exists with different or unverifiable assets. "
                                 "Use a new revision tag for a dependency rebuild; existing releases are not overwritten.")
            print(f"{tag} already contains these exact artifacts")
            continue
        # Keep the release in a draft until all three assets have uploaded.
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            public_files = [work / name for name in public_names]
            for original, destination in zip(files, public_files):
                shutil.copyfile(original, destination)
            checksums = "".join(f"{digest(path)}  {path.name}\n" for path in public_files)
            notes = work / "notes.md"
            notes.write_text(
                "Unofficial build for Windows 11 ARM64.\n\n"
                f"GNU Emacs source: [emacs-{version}.tar.xz]({source_url}).\n\n"
                f"GNU source SHA-256: `{source_sha256}`.\n\n"
                "The source archive contains dependency sources, the ARM64 patch and the build recipe. "
                "See build-recipe/README.md inside it to reconstruct the modified Emacs source.\n\n"
                f"SHA-256:\n```text\n{checksums}```\n", encoding="utf-8")
            gh("release", "create", tag, "--target", commit, "--draft", "--latest=false",
               "--title", f"Emacs {version}", "--notes-file", str(notes),
               *(["--prerelease"] if channel == "pretest" else []), *map(str, public_files))
        gh("release", "edit", tag, "--draft=false", "--latest" if channel == "stable" else "--latest=false")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", nargs="?", default="artifacts")
    publish(parser.parse_args().artifacts)
