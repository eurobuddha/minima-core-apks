#!/usr/bin/env python3
"""
Pre-publish check for apks.json. Run before pushing; non-zero exit means do not push.

    ./check.py            # only failures, plus a summary
    ./check.py -v         # every entry, pass or fail

Each check exists because it shipped a real bug:

  sha        catalog sha256 disagrees with the file's actual bytes, or a verifiable binary
             carries no sha256 at all. A rebuilt APK with the old hash still in the catalog:
             PandaApps verifies the download against this and refuses to install on mismatch.
             Applies to every binary served from our releases — APKs AND desktop installers
             (.dmg/.exe/.AppImage), which PandaGet Desktop verifies the same way.

  code       catalog versionCode disagrees with the APK's real versionCode.
             Terminal IDE 0.2.4 shipped as 204 while the catalog said 213, so the store
             offered the same update forever — installing it never satisfied the comparison.

  name       catalog version disagrees with the APK's real versionName.
             A "+sha" build suffix is allowed (Openly ships 0.2.6+486effc as 0.2.6).

  convention versionCode is not minor*100 + patch (0.2.9 -> 209, 0.4.3 -> 403).
             Off-convention numbering is not itself fatal — a plain counter is monotonic —
             but it drifts BELOW where the convention puts it, and then the first correctly
             numbered release is a downgrade that cannot install. Terminal IDE had to jump a
             minor version to escape exactly that.

  downgrade  versionCode is <= the one currently committed for that package.
             Android refuses a downgrade and reports only "App not installed".

  missing    the referenced file cannot be fetched. Catalog rows point at GitHub
             Release assets (each app repo hosts its own binaries since 2026-08-26);
             a row whose URL 404s is a store entry nobody can install.
  repo       the entry has no repo URL, so the app's "View source code" button cannot show.
  signer     one of our APKs is not signed with the Minima Family key.
"""

import json
import hashlib
import re
import subprocess
import sys
import glob
import os
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "apks.json")

# Binaries live in each app repo's GitHub Releases, not in this repo, so verifying
# them means downloading. Downloads are cached here keyed by the catalog sha256 —
# a cached file whose name matches the expected hash is trusted without refetching,
# so only rows that actually changed cost bandwidth on a re-run.
CACHE = os.path.expanduser("~/.cache/minima-core-apks-check")

FAMILY_KEY_CN = "CN=eurobuddha, OU=Minima Family"
FAMILY_CERT_SHA256 = "eca1383c9d27683a281fbe6355356267877dc2dd14d963d7cc289ca0700e517f"
# The old family key above is LOST (Dec 2026): its apps can never be updated. Apps rebuilt after it, under NEW package
# names, are signed with the new family key (Pickle Digital, ~/keys/family-release.jks). A package listed here must carry
# the new key and nothing else; every other family row stays pinned to the old one.
NEW_FAMILY_CERT_SHA256 = "b6ca2637dce3ddddc3a315bec7c21d5cf101a70b18fffc098504d27afa4dc69e"
NEW_KEY_PACKAGES = {
    "ltd.pickledigital.pandaminima",   # PandaMinima 2.2.238+
    "ltd.pickledigital.pandaapps",     # PandaApps store 0.5.1+
    "ltd.pickledigital.pandaget",      # PandaGet 0.5.1+ (built, not listed)
    "ltd.pickledigital.parlons",       # Parlons! 0.7.1+
    "ltd.pickledigital.parlons.cloud", # Parlons Cloud Portal 0.3.1+
    "ltd.pickledigital.minimadocs",    # minimaDocs 0.4.1+
}
# Official Core 1.7, verified from upstream commit 70cffca465749329924d0e63f654be91aab097a2.
OFFICIAL_CORE_CERT_SHA256 = "b5d07fce1b381237aa3075941cceab7359c377ca0fe50a7d14dff47b321368b4"

# Upstream builds we do not number. Renumbering them to our convention would break the
# upgrade path from an officially-installed Minima build, so they are exempt from
# `convention` only — every other check still applies.
CONVENTION_EXEMPT = {
    "org.minima.core",          # Official Core 1.7+ uses an upstream version counter
    "com.eurobuddha.minimacore",   # PandaBear uses the core monotonic counter
    "com.eurobuddha.terminal",     # Minima Terminal
    "com.eurobuddha.minimablock",  # BlackBear uses the core monotonic counter
    "com.eurobuddha.pandamonium", # Pandamonium uses the same core counter
    "ltd.pickledigital.pandaminima", # PandaMinima: the same core counter
    "ltd.pickledigital.parlons",     # Parlons! 0.7.1 = 801: counter continued past the old app's 766
    "ltd.pickledigital.parlons.cloud", # Portal 0.3.1 = 401: counter continued past the old app's 310
}

# Preserve the counters of these exact previously published artifacts until their
# coordinated replacement. This grants no namespace-wide exception to a new APK.
HISTORICAL_COUNTER_SHA256 = {
    "6d2708a0f87adc25484818feccb6e8eba1b50c3ffcbf387b3b9baee6ac211bae",  # PandaBear 1.7.4
    "55b6b1d4a7685e3ee5cde586794107a3264d8eee15cee1d71df6cf3051bc1d27",  # BlackBear 1.7.4
    "eb411f965c50f27a55c194ca90e608215a62e14286059af999b0f6ad2e60f851",  # Terminal 1.3.3
}


# Family signing is required for every locally maintained application.
SIGNER_EXEMPT = set()  # All family APKs must use the family release certificate.


def find_tool(name):
    """Newest build-tools copy of an Android SDK tool, or None."""
    roots = [
        os.environ.get("ANDROID_HOME"),
        os.environ.get("ANDROID_SDK_ROOT"),
        os.path.expanduser("~/Library/Android/sdk"),
        os.path.expanduser("~/Android/Sdk"),
    ]
    for r in roots:
        if not r:
            continue
        hits = sorted(glob.glob(os.path.join(r, "build-tools", "*", name)))
        if hits:
            return hits[-1]
    return None


AAPT = find_tool("aapt2")
APKSIGNER = find_tool("apksigner")


def apk_identity(path):
    """(versionCode, versionName) straight from the binary, or (None, None)."""
    if not AAPT:
        return None, None
    try:
        out = subprocess.run([AAPT, "dump", "badging", path],
                             capture_output=True, text=True, timeout=120).stdout
    except Exception:
        return None, None
    line = next((l for l in out.splitlines() if l.startswith("package:")), "")
    code = re.search(r"versionCode='(\d+)'", line)
    name = re.search(r"versionName='([^']*)'", line)
    return (int(code.group(1)) if code else None,
            name.group(1) if name else None)


def apk_package(path):
    """Read the real Android identity; catalogue edits cannot rename a signed APK."""
    if not AAPT:
        return None
    try:
        result = subprocess.run([AAPT, "dump", "badging", path], capture_output=True, text=True, timeout=120)
        if result.returncode:
            return None
        match = re.search(r"^package: name='([^']+)'", result.stdout, re.MULTILINE)
        return match.group(1) if match else None
    except Exception:
        return None


def apk_signer(path, certificate_digest=False):
    if not APKSIGNER:
        return None
    try:
        result = subprocess.run([APKSIGNER, "verify", "--print-certs", path],
                                capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            return None
        out = result.stdout
    except Exception:
        return None
    pattern = r"certificate SHA-256 digest: ([0-9a-fA-F]{64})" if certificate_digest else r"certificate DN: (.+)"
    m = re.search(pattern, out)
    if not m:
        return None
    value = m.group(1).strip()
    return value.lower() if certificate_digest else value


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_release_file(url, want_sha):
    """Local path to the binary at `url`, downloading into the cache on a miss.

    The cache file is named <sha256-prefix>-<basename>, so a changed catalog hash
    forces a fresh download. The caller re-hashes the returned file every run —
    the cache only saves bandwidth, it is never trusted for integrity. Returns
    None when the URL cannot be fetched; the caller reports that as `missing`.
    """
    os.makedirs(CACHE, exist_ok=True)
    base = url.split("/")[-1]
    key = (want_sha or "nosha")[:16]
    path = os.path.join(CACHE, f"{key}-{base}")
    if os.path.exists(path):
        return path
    try:
        tmp = path + ".part"
        with urllib.request.urlopen(url, timeout=300) as r, open(tmp, "wb") as f:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                f.write(chunk)
        os.rename(tmp, path)
        return path
    except Exception:
        return None


def expected_code(version):
    """The family convention: minor*100 + patch (major*10000 too, once major > 0)."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", version)
    if not m:
        return None
    major, minor, patch = map(int, m.groups())
    return minor * 100 + patch + (major * 10000 if major else 0)


def published_codes():
    """
    versionCode per ENTRY as currently COMMITTED, to catch a downgrade before it ships.

    Keyed by entry name: historical listings or editions can share a package ID
    while carrying different release counters. Never compare unrelated catalogue rows.
    """
    try:
        blob = subprocess.run(["git", "-C", HERE, "show", "HEAD:apks.json"],
                              capture_output=True, text=True, timeout=60).stdout
        return {a["name"]: a["versionCode"] for a in json.loads(blob)["apps"]}
    except Exception:
        return {}


def main():
    verbose = "-v" in sys.argv or "--verbose" in sys.argv
    with open(CATALOG) as catalog_file:
        catalog = json.load(catalog_file)
    apps = catalog["apps"]
    live = published_codes()

    failures = []          # (app name, check, detail)
    checked_binaries = 0

    for a in apps:
        name = a.get("name", "?")
        pkg = a.get("packageId", "")
        version = a.get("version", "")
        code = a.get("versionCode")
        url = a.get("file", "")
        filename = url.split("/")[-1]
        is_apk = filename.lower().endswith(".apk")
        # Rows we can verify end-to-end: anything served from OUR GitHub Releases
        # (per-app repos, or this repo's own `mirrors` release for upstream copies).
        # Upstream rows hosted elsewhere are not ours to hash.
        verifiable = ("github.com/eurobuddha/" in url and "/releases/download/" in url)

        def fail(check, detail):
            failures.append((name, check, detail))

        if not a.get("repo"):
            fail("repo", "no repo URL — the source-code link cannot render")

        # Any binary served from OUR releases is downloaded and integrity-checked — APKs and
        # desktop installers (.dmg/.exe/.AppImage) alike. sha256+size are the universal gate;
        # aapt2 identity and the signer check are APK-only (nothing reads a .dmg's version).
        local = fetch_release_file(url, a.get("sha256", "")) if verifiable else None
        if verifiable and local is None:
            fail("missing", f"cannot fetch {url}")

        if verifiable and local:
            checked_binaries += 1

            actual = sha256(local)
            want = a.get("sha256", "").lower()
            if not want:
                fail("sha", f"no sha256 in the catalog for {filename} — a verifiable binary must carry one")
            elif want != actual:
                fail("sha", f"catalog {want[:16]}… != file {actual[:16]}…")
            # The in-app updaters refuse a download whose length differs from the row's size,
            # so a stale size blocks every update (Pandamonium 2.2.143-2.2.149 kept 2.2.143's).
            if "size" in a and a["size"] != os.path.getsize(local):
                fail("size", f"catalog {a['size']} != file {os.path.getsize(local)}")

            if is_apk:
                real_package = apk_package(local)
                if real_package != pkg:
                    fail("package", f"catalog {pkg!r} != APK {real_package!r}")
                real_code, real_name = apk_identity(local)
                if real_code is None:
                    fail("code", "could not read the APK (aapt2 missing?)")
                else:
                    if real_code != code:
                        fail("code", f"catalog {code} != APK {real_code}")
                    if real_name is not None:
                        # a build suffix such as 0.2.6+486effc is fine
                        if real_name.split("+")[0] != version:
                            fail("name", f"catalog {version!r} != APK {real_name!r}")

                if pkg == "org.minima.core":
                    # Pinned to the signature of the APK fetched from upstream commit
                    # 70cffca465749329924d0e63f654be91aab097a2. Fail closed if unverifiable.
                    signer = apk_signer(local, certificate_digest=True)
                    if signer != OFFICIAL_CORE_CERT_SHA256:
                        fail("signer", "official Core signature is invalid or not the trusted Minima Global certificate")
                elif pkg not in SIGNER_EXEMPT:
                    signer = apk_signer(local, certificate_digest=True)
                    if signer != (NEW_FAMILY_CERT_SHA256 if pkg in NEW_KEY_PACKAGES else FAMILY_CERT_SHA256):
                        fail("signer", "APK signature is invalid or not the trusted Minima Family certificate")

        if is_apk and pkg not in CONVENTION_EXEMPT and a.get("sha256", "").lower() not in HISTORICAL_COUNTER_SHA256:
            exp = expected_code(version)
            if exp is None:
                fail("convention", f"version {version!r} is not X.Y.Z, cannot derive a code")
            elif exp != code:
                fail("convention", f"{version} should be code {exp}, catalog says {code}")

        was = live.get(name)
        if was is not None and code is not None and code < was:
            fail("downgrade", f"{code} is below the published {was} — Android will refuse it")
        elif verbose and was is not None and code == was:
            pass  # unchanged entry, nothing to say

        if verbose and not any(f[0] == name for f in failures):
            print(f"  ok   {name[:34]:35} {version:14} code={code}")

    print()
    if failures:
        print(f"FAILED — {len(failures)} problem(s) across {len(apps)} entries:\n")
        width = max(len(f[1]) for f in failures)
        for app, check, detail in failures:
            print(f"  {check:<{width}}  {app[:32]:33} {detail}")
        print("\nDo not push. Fix these first.")
        return 1

    print(f"OK — {len(apps)} entries, {checked_binaries} binaries verified against their catalog rows.")
    if not AAPT:
        print("NOTE: aapt2 not found, so versionCode/versionName were not read from the binaries.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
