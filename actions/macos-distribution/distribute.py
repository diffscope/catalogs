# SPDX-FileCopyrightText: Team OpenVPI
# SPDX-License-Identifier: Apache-2.0

import base64
import binascii
import hashlib
import json
import os
import plistlib
import re
import secrets
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


MACH_O_EXECUTE = 2
MACH_O_SIGNABLE = {MACH_O_EXECUTE, 6, 8}
MACH_O_BYTE_ORDER = {
    b"\xfe\xed\xfa\xce": "big",
    b"\xfe\xed\xfa\xcf": "big",
    b"\xce\xfa\xed\xfe": "little",
    b"\xcf\xfa\xed\xfe": "little",
}
FAT_ARCH_FORMAT = {
    b"\xca\xfe\xba\xbe": ("big", 4),
    b"\xca\xfe\xba\xbf": ("big", 8),
    b"\xbe\xba\xfe\xca": ("little", 4),
    b"\xbf\xba\xfe\xca": ("little", 8),
}
DEVELOPER_ID_INTERMEDIATES = ("DeveloperIDCA.cer", "DeveloperIDG2CA.cer")


def required(name):
    value = os.environ.pop(name, "")
    if not value:
        raise ValueError(f"{name} is required for this operation.")
    return value


def run(*arguments, private=False):
    result = subprocess.run(arguments, capture_output=private)
    if result.returncode:
        raise ValueError(f"{Path(arguments[0]).name} {arguments[1]} failed with status {result.returncode}.")
    return result


def thin_file_type(header):
    byte_order = MACH_O_BYTE_ORDER.get(header[:4])
    if byte_order and len(header) == 16:
        return int.from_bytes(header[12:16], byte_order)
    return None


def file_type(path):
    with path.open("rb") as binary:
        magic = binary.read(4)
        if magic in MACH_O_BYTE_ORDER:
            return thin_file_type(magic + binary.read(12))
        if magic not in FAT_ARCH_FORMAT:
            return None
        byte_order, offset_size = FAT_ARCH_FORMAT[magic]
        entry_size = 32 if offset_size == 8 else 20
        count = int.from_bytes(binary.read(4), byte_order)
        if count < 1 or count > 64:
            return None
        table = binary.read(count * entry_size)
        if len(table) != count * entry_size:
            return None
        file_size = os.fstat(binary.fileno()).st_size
        types = set()
        for index in range(8, len(table), entry_size):
            offset = int.from_bytes(table[index:index + offset_size], byte_order)
            if not 8 + len(table) <= offset <= file_size - 16:
                return None
            binary.seek(offset)
            types.add(thin_file_type(binary.read(16)))
        return types.pop() if len(types) == 1 else None


def bundle_info(path):
    return path / "Contents" / "Info.plist"


def bundle_executable(info, directory):
    with info.open("rb") as source:
        name = plistlib.load(source).get("CFBundleExecutable")
    if not name:
        return None
    if not isinstance(name, str) or Path(name).name != name or name in {".", ".."}:
        raise ValueError(f"Invalid CFBundleExecutable in {info}")
    executable = (directory / name).resolve(strict=True)
    if executable.parent != directory.resolve() or file_type(executable) not in MACH_O_SIGNABLE:
        raise ValueError(f"Invalid bundle executable: {executable}")
    return executable


class CodeSigner:
    def __init__(self, identity, keychain, entitlements):
        self.identity = identity
        self.keychain = keychain
        self.entitlements = entitlements

    def sign_item(self, path, kind=None, *, bundle=False, version=None):
        options = []
        if kind == MACH_O_EXECUTE:
            options += ["--options", "runtime"]
        if path in self.entitlements:
            if kind != MACH_O_EXECUTE:
                raise ValueError(f"Entitlements require a process executable: {path}")
            options += ["--entitlements", self.entitlements.pop(path)]
        verify = ["--verify", "--strict", "--all-architectures"]
        if bundle:
            verify += ["--deep"]
        if version:
            options += ["--bundle-version", version]
            verify += ["--bundle-version", version]
        print(f"Signing {path}", flush=True)
        run("/usr/bin/codesign", "--force", "--sign", self.identity, "--keychain", self.keychain,
            "--timestamp", *options, path)
        run("/usr/bin/codesign", *verify, path)
        return 1

    def sign_members(self, directory, main):
        count = 0
        for child in sorted(directory.iterdir()):
            if child.is_symlink() or child == main or child.name == "_CodeSignature":
                continue
            if child.is_dir() and child.suffix.lower() != ".dsym":
                count += self.sign_directory(child, main)
            elif child.is_file():
                kind = file_type(child)
                if kind in MACH_O_SIGNABLE:
                    count += self.sign_item(child, kind)
        return count

    def sign_directory(self, directory, main=None):
        if directory.suffix.lower() == ".framework":
            versions = directory / "Versions"
            if not versions.is_dir():
                main = bundle_executable(directory / "Resources" / "Info.plist", directory)
                return self.sign_members(directory, main) + self.sign_item(directory, bundle=True)
            count = 0
            for version in sorted(versions.iterdir()):
                if version.is_symlink() or not version.is_dir():
                    continue
                main = bundle_executable(version / "Resources" / "Info.plist", version)
                count += self.sign_members(version, main)
                count += self.sign_item(directory, bundle=True, version=version.name)
            if not count:
                raise ValueError(f"The framework contains no signable version: {directory}")
            return count
        info = bundle_info(directory)
        if info.is_file():
            main = bundle_executable(info, directory / "Contents" / "MacOS")
            count = self.sign_members(directory, main)
            return count + self.sign_item(directory, file_type(main) if main else None, bundle=True)
        return self.sign_members(directory, main)


def read_entitlements(path):
    inputs = json.loads(os.environ["MACOS_ENTITLEMENTS_MAP"])
    if not isinstance(inputs, dict):
        raise ValueError("entitlements-map must be a JSON object.")
    entries = {}
    for target, plist in inputs.items():
        if Path(target).is_absolute() or ".." in Path(target).parts or not isinstance(plist, str) or not plist:
            raise ValueError("Each entitlement entry requires a relative code path and a plist path.")
        resolved_target = (path / target).resolve(strict=True)
        if not resolved_target.is_relative_to(path):
            raise ValueError(f"The entitlement target is outside the artifact: {target}")
        source = Path(plist).resolve(strict=True)
        with source.open("rb") as plist_file:
            properties = plistlib.load(plist_file)
        if not isinstance(properties, dict) or properties.get("com.apple.security.get-task-allow"):
            raise ValueError(f"Invalid distribution entitlements: {source}")
        entries[resolved_target] = source
    return entries


def write_private_file(path, data):
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
        output.write(data)


def signing_identities(keychain, identity_type, identity, policy, *, valid_only):
    options = ["-v"] if valid_only else []
    result = run("/usr/bin/security", "find-identity", "-p", policy, *options, keychain, private=True)
    entries = re.findall(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^\r\n]+)"', result.stdout.decode(), re.M)
    return [
        (fingerprint, name) for fingerprint, name in entries
        if name == identity or (identity == identity_type and name.startswith(identity_type + ": "))
    ]


def resolve_signing_identity(keychain, identity_type, identity, temporary):
    installer = identity_type == "Developer ID Installer"
    policy = "basic" if installer else "codesigning"
    matches = signing_identities(keychain, identity_type, identity, policy, valid_only=True)
    if not matches:
        if not signing_identities(keychain, identity_type, identity, policy, valid_only=False):
            raise ValueError(f"No {identity_type} identity matched in the imported PKCS#12. "
                             "Export the matching certificate and private key together.")
        installed = run("/usr/bin/security", "find-certificate", "-a", "-Z", keychain, private=True)
        print("Checking the Apple Developer ID intermediate certificate chain.", flush=True)
        for filename in DEVELOPER_ID_INTERMEDIATES:
            certificate = temporary / filename
            run("/usr/bin/curl", "--fail", "--silent", "--show-error", "--max-time", "30",
                "--output", certificate, f"https://www.apple.com/certificateauthority/{filename}")
            fingerprint = hashlib.sha256(certificate.read_bytes()).hexdigest().upper().encode()
            if fingerprint not in installed.stdout:
                run("/usr/bin/security", "add-certificates", "-k", keychain, certificate)
        matches = signing_identities(keychain, identity_type, identity, policy, valid_only=True)
        if not matches:
            raise ValueError(f"No valid {identity_type} identity was available after installing the Apple "
                             "intermediate certificates. Check the certificate validity and trust chain.")
    if len(matches) > 1:
        raise ValueError(f"Multiple {identity_type} identities matched. Export the intended identity alone.")
    fingerprint, name = matches[0]
    return name if installer else fingerprint


def sign(path, temporary):
    suffix = path.suffix.lower() if path.is_file() else ""
    installer = suffix == ".pkg"
    image = suffix == ".dmg"
    identity_type = "Developer ID Installer" if installer else "Developer ID Application"
    identity = os.environ.get("MACOS_IDENTITY") or identity_type
    if identity != identity_type and not identity.startswith(identity_type + ": "):
        raise ValueError(f"This artifact requires a {identity_type} identity.")
    entitlements = read_entitlements(path)
    if (installer or image) and entitlements:
        raise ValueError("Distribution containers cannot specify entitlements.")

    certificate = temporary / "certificate.p12"
    try:
        data = base64.b64decode("".join(required("MACOS_CERTIFICATE_BASE64").split()), validate=True)
    except (binascii.Error, UnicodeError):
        raise ValueError("The signing certificate is not valid base64.") from None
    write_private_file(certificate, data)
    password = os.environ.pop("MACOS_CERTIFICATE_PASSWORD", "")
    keychain = temporary / "signing.keychain-db"
    keychain_password = secrets.token_hex(32)
    run("/usr/bin/security", "create-keychain", "-p", keychain_password, keychain, private=True)
    try:
        run("/usr/bin/security", "set-keychain-settings", "-lut", "21600", keychain, private=True)
        run("/usr/bin/security", "unlock-keychain", "-p", keychain_password, keychain, private=True)
        tool = "/usr/bin/productsign" if installer else "/usr/bin/codesign"
        run("/usr/bin/security", "import", certificate, "-f", "pkcs12", "-k", keychain,
            "-P", password, "-T", tool, private=True)
        certificate.unlink()
        run("/usr/bin/security", "set-key-partition-list", "-S", "apple-tool:,apple:", "-s",
            "-k", keychain_password, keychain, private=True)
        search_list = run("/usr/bin/security", "list-keychains", "-d", "user", private=True)
        keychains = shlex.split(search_list.stdout.decode())
        if all(Path(chain).resolve() != keychain.resolve() for chain in keychains):
            run("/usr/bin/security", "list-keychains", "-d", "user", "-s", keychain, *keychains, private=True)
        identity = resolve_signing_identity(keychain, identity_type, identity, temporary)
        if installer:
            with TemporaryDirectory(prefix=".signed-pkg-", dir=path.parent) as output_directory:
                signed = Path(output_directory) / path.name
                run("/usr/bin/productsign", "--sign", identity, "--keychain", keychain, path, signed)
                run("/usr/sbin/pkgutil", "--check-signature", signed)
                signed.replace(path)
        else:
            signer = CodeSigner(identity, keychain, entitlements)
            if path.is_dir():
                count = signer.sign_directory(path)
                if not count:
                    raise ValueError(f"No signable code was found in {path}")
            else:
                kind = file_type(path) if not image else None
                if not image and kind not in MACH_O_SIGNABLE:
                    raise ValueError(f"Unsupported signing artifact: {path}")
                signer.sign_item(path, kind)
            if entitlements:
                targets = ", ".join(str(target) for target in entitlements)
                raise ValueError(f"Entitlements were supplied for unrecognized code: {targets}")
    finally:
        run("/usr/bin/security", "delete-keychain", keychain, private=True)


def notarize(path, temporary):
    key = temporary / "notary.p8"
    write_private_file(key, required("MACOS_NOTARY_KEY").encode("utf-8"))
    authentication = [
        "--key", key,
        "--key-id", required("MACOS_NOTARY_KEY_ID"),
        "--issuer", required("MACOS_NOTARY_ISSUER_ID"),
    ]
    suffix = path.suffix.lower() if path.is_file() else ""
    submission = path
    if suffix not in {".dmg", ".pkg", ".zip"}:
        if not path.is_dir() and file_type(path) not in MACH_O_SIGNABLE:
            raise ValueError(f"Unsupported notarization artifact: {path}")
        submission = temporary / "submission.zip"
        run("/usr/bin/ditto", "-c", "-k", "--keepParent", path, submission)

    command = ["/usr/bin/xcrun", "notarytool"]
    result = subprocess.run([*command, "submit", submission, *authentication, "--wait",
                             "--output-format", "json"], stdout=subprocess.PIPE, text=True)
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise ValueError("Notarization did not return a JSON result.") from None
    submission_id = response.get("id") if isinstance(response, dict) else None
    if not isinstance(submission_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", submission_id):
        raise ValueError("Notarization did not return a submission ID.")
    print(f"Apple notarization submission: {submission_id}", flush=True)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"submission-id={submission_id}", file=output)
    log = subprocess.run([*command, "log", submission_id, *authentication])
    if log.returncode:
        print("Apple notarization log retrieval failed.", file=sys.stderr)
    if result.returncode or response.get("status") != "Accepted":
        raise ValueError("Apple did not accept the notarization submission.")

    if os.environ.get("MACOS_STAPLE") == "true" and (
        suffix in {".dmg", ".pkg"} or (path.is_dir() and bundle_info(path).is_file())
    ):
        run("/usr/bin/xcrun", "stapler", "staple", path)
        run("/usr/bin/xcrun", "stapler", "validate", path)


def main():
    if sys.platform != "darwin":
        raise ValueError("This action requires a macOS runner.")
    operation = required("MACOS_OPERATION")
    if operation not in {"sign", "notarize"}:
        raise ValueError("The operation must be sign or notarize.")
    path = Path(required("MACOS_ARTIFACT"))
    if path.is_symlink():
        raise ValueError("The artifact path must not be a symbolic link.")
    path = path.resolve(strict=True)
    if not path.is_file() and not path.is_dir():
        raise ValueError("The artifact path must be a file or a directory.")
    if operation == "sign":
        os.environ.pop("MACOS_NOTARY_KEY", None)
    else:
        os.environ.pop("MACOS_CERTIFICATE_BASE64", None)
        os.environ.pop("MACOS_CERTIFICATE_PASSWORD", None)
    with TemporaryDirectory(prefix="macos-distribution-", dir=os.environ["RUNNER_TEMP"]) as temporary:
        if operation == "sign":
            sign(path, Path(temporary))
        else:
            notarize(path, Path(temporary))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, plistlib.InvalidFileException) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
