"""Publish a text-only, secret-scanned projection of a job's reports.

Only bounded text is copied into published/. Every file is scanned for keys
and credentials before truncation. A refused file appears in the refusal
manifest by size and rule (plus its hash when its content was read), never by
content. Serial logs are redacted line by line and rescanned. Files without a
text suffix, special files and oversized files are refused without being read.
"""

import argparse
import bisect
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat

from . import common

PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
OTHER_PRIVATE_KEY = re.compile(
    rb"-----BEGIN PGP (?:PRIVATE|SECRET) KEY BLOCK-----"
    rb"|PuTTY-User-Key-File-\d+:|openssh-key-v1"
)
# PuTTY keys run from this header to their Private-MAC line.
PUTTY_KEY = re.compile(rb"PuTTY-User-Key-File-\d+:")
# Only a footer line ends the key; the same text inside a comment does not.
PUTTY_END = re.compile(rb"(?m)^Private-MAC:")
PEM_BOUNDARY = re.compile(rb"-----(BEGIN|END) ([A-Z0-9][A-Z0-9 -]*)-----")
SECRET = re.compile(
    rb"(?i)\b(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}"
    rb"|(?:AKIA|ASIA)[A-Z0-9]{16}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+)\b"
    rb"|\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic)\s+\S+"
    rb"|\b(?:password(?:[_-]?hash)?|hashed[_-]?password|passwd|token|secret"
    rb"|authorization|client[_-]?secret|access[_-]?token"
    rb"|accountkey|sharedaccesssignature)[\"']?\s*[:=]\s*[\"']?"
    rb"(?!(?:null|none|true|false)(?:[\s\"',;}\]]|$))[^\s\"',;}\]]+"
    rb"|://[^/\s:@]+:[^/\s@]+@"
    rb"|[?&](?:sig|token|access_token|client_secret|password)=[^&\s]+"
)
# An unterminated string ends at the line, so one stray ESC ] cannot erase the rest.
VT_ESCAPE = re.compile(
    r"(?:\x1b\]|\x9d)[^\n]*?(?:\x07|\x1b\\|\x9c|(?=\n)|\Z)"
    r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\n]*?(?:\x1b\\|\x9c|(?=\n)|\Z)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]|[\x80-\x9f]"
)
# Every control byte except LF and TAB, including ESC, BEL and C1 controls.
STRIPPED_CONTROLS = re.compile(rb"[\x00-\x08\x0b-\x1f\x7f\x80-\x9f]")
C0_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f]")
DIAGNOSTIC_LINE = re.compile(
    r"(?i)(?:trident.*\b(?:ERROR|WARN)\b|\b(?:ERROR|WARN)\b.*trident"
    r"|lastError|\bpanic(?:ked)?\b|avc:|\bdenied\b)"
)
DIAGNOSTIC_STREAM = re.compile(r"[a-z0-9-]+\.(?:stdout|stderr)")
DIAGNOSTIC_PREFIX = "E2E_DIAGNOSTIC"
TEXT_SUFFIXES = (".json", ".jsonl", ".log", ".stdout", ".stderr", ".mountinfo", ".xml")
STRUCTURED_SUFFIXES = (".json", ".jsonl", ".xml")
STREAM_SUFFIXES = (".stdout", ".stderr")
UNREAD_RULES = ("payload-type", "special-file", "oversize", "unreadable")
REFUSAL_RULES = (
    "binary",
    "key-signature",
    "secret-signature",
    "name-signature",
    *UNREAD_RULES,
)
MANIFESTS = ("publication-manifest.json", "refusal-manifest.json")
PREFIX = re.compile(r"[a-z0-9]+")
SERIAL_REDACTION_NEIGHBORS = 2
MAX_DIAGNOSTIC_LINES = 400
MAX_DIAGNOSTIC_LINE_CHARS = 4096
MAX_TEXT = 64 * 1024**2
# Structured files are published whole, so they get a tighter bound.
MAX_STRUCTURED = 8 * 1024**2
MAX_PROJECTED_TEXT = 256 * 1024
OMITTED = b"\n[bounded projection; middle omitted]\n"
MAX_PUBLIC_TOTAL = 32 * 1024**2
MAX_PUBLIC_FILES = 1024


class ReportRefused(RuntimeError):
    def __init__(self, data, rules):
        super().__init__("Refusing binary or secret material in report")
        self.record = {
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "rules": rules,
        }


def read_report(source):
    if source.is_symlink() or source.resolve(strict=True) != source:
        raise RuntimeError("Refusing report symlink")
    metadata = source.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_TEXT:
        raise RuntimeError("Report is not bounded regular text")
    return source.read_bytes()


def is_critical(path):
    """JUnit and summaries carry case accounting; refusing one makes it incomplete."""
    return path.suffix == ".xml" or path.name == "summary.json"


def unread_rule(path, metadata):
    """The rule that refuses a file without reading it, or None if it may be read."""
    if not stat.S_ISREG(metadata.st_mode):
        return "special-file"
    if path.suffix not in TEXT_SUFFIXES:
        return "payload-type"
    limit = MAX_STRUCTURED if path.suffix in STRUCTURED_SUFFIXES else MAX_TEXT
    return "oversize" if metadata.st_size > limit else None


def stripped(data):
    """data without control bytes but with escape-string payloads kept.

    Sanitizing removes a whole OSC/DCS string, which can hide a key header
    wrapped in one; this view keeps the text so the header is still seen.
    """
    return STRIPPED_CONTROLS.sub(b"", data)


def secret_rules(data):
    rules = []
    for view in (data, stripped(data)):
        if PRIVATE_KEY.search(view) or OTHER_PRIVATE_KEY.search(view):
            rules.append("key-signature")
        if SECRET.search(view):
            rules.append("secret-signature")
    return list(dict.fromkeys(rules))


def sanitized_text(data):
    transforms = []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")
        transforms.append("invalid-utf8-replaced-with-U+FFFD")
    text, removed = VT_ESCAPE.subn("", text)
    if removed:
        transforms.append("ansi-vt-sequences-removed")
    text, removed = C0_CONTROL.subn("", text)
    if removed:
        transforms.append("c0-controls-except-LF-TAB-removed")
    return text, transforms


def mark_spans(data, count, mark):
    """Call mark(first_line, last_line, rule) for every sensitive span in data."""
    offsets = [0]
    for line in data.split(b"\n")[:-1]:
        offsets.append(offsets[-1] + len(line) + 1)

    def line_of(offset):
        return bisect.bisect_right(offsets, offset) - 1

    for rule, pattern in (
        ("key-signature", PRIVATE_KEY),
        ("key-signature", OTHER_PRIVATE_KEY),
        ("secret-signature", SECRET),
    ):
        for match in pattern.finditer(data):
            mark(line_of(match.start()), line_of(match.end() - 1), rule)
    for match in PUTTY_KEY.finditer(data):
        end = PUTTY_END.search(data, match.end())
        # Without an end marker, everything after the header may be key material.
        last = line_of(end.start()) if end else count - 1
        mark(line_of(match.start()), last, "key-block")
    stack, first = [], None
    for match in PEM_BOUNDARY.finditer(data):
        index = line_of(match.start())
        boundary, label = match.groups()
        if boundary == b"BEGIN":
            if not stack:
                first = index
            stack.append(label)
        elif stack and label == stack[-1]:
            stack.pop()
            if not stack:
                mark(first, index, "pem-block")
    if stack:
        mark(first, count - 1, "pem-block")


def redact_serial_lines(data):
    """Replace every line touching a key, credential or PEM block, plus neighbors.

    Spans are found in both the raw bytes and their sanitized form, which has
    the same lines, so a header hidden by NULs or escapes is still seen before
    any line is replaced.
    """
    lines = data.split(b"\n")
    normalized = sanitized_text(data)[0].encode("utf-8")
    matched, redacted = {}, {}

    def mark(first, last, rule):
        matched.setdefault(rule, set()).update(range(first, last + 1))
        for index in range(
            max(0, first - SERIAL_REDACTION_NEIGHBORS),
            min(len(lines), last + SERIAL_REDACTION_NEIGHBORS + 1),
        ):
            redacted.setdefault(index, set()).add(rule)

    for source in (data, normalized, stripped(data)):
        if source.count(b"\n") != len(lines) - 1:
            # Sanitizing keeps every newline; if not, redact everything.
            mark(0, len(lines) - 1, "line-mismatch")
            continue
        mark_spans(source, len(lines), mark)
    output = b"\n".join(
        (
            f"[REDACTED line {index + 1}: {','.join(sorted(redacted[index]))}]".encode()
            if index in redacted
            else line
        )
        for index, line in enumerate(lines)
    )
    return output, {
        "matchedLineCounts": {rule: len(indices) for rule, indices in matched.items()},
        "redactedLineCounts": dict(
            Counter(rule for rules in redacted.values() for rule in rules)
        ),
        "redactedLines": len(redacted),
    }


def write_projection(data, destination, structured=False):
    """Write UTF-8 text, keeping the head and tail of long unstructured text.

    The result stays within MAX_PROJECTED_TEXT and cuts on character
    boundaries, so projecting it again leaves it byte-identical.
    """
    projected = data
    if not structured and len(data) > MAX_PROJECTED_TEXT:
        half = (MAX_PROJECTED_TEXT - len(OMITTED)) // 2
        head = data[:half].decode("utf-8", errors="ignore").encode("utf-8")
        tail = data[-half:].decode("utf-8", errors="ignore").encode("utf-8")
        projected = head + OMITTED + tail
    destination.write_bytes(projected.decode("utf-8", errors="replace").encode("utf-8"))
    return {
        "publishedBytes": destination.stat().st_size,
        "publishedSha256": common.digest(destination),
    }


def project_serial(source, destination, required_arguments=()):
    """Redact a guest serial log, rescan it, and write it with a receipt.

    The receipt goes next to destination as *.redaction.json. With
    required_arguments, the receipt records whether a kernel command line in
    the log carried all of them.
    """
    data = read_report(source)
    raw_redacted, raw_counts = redact_serial_lines(data)
    text, transforms = sanitized_text(raw_redacted)
    redacted, sanitized_counts = redact_serial_lines(text.encode("utf-8"))
    receipt = {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "redactedBytes": len(redacted),
        "redactedSha256": hashlib.sha256(redacted).hexdigest(),
        "lineCounts": {"raw": raw_counts, "sanitized": sanitized_counts},
        "transforms": transforms + ["serial-whole-line-neighbors-and-pem-redaction"],
    }
    rules = secret_rules(redacted)
    if rules:
        destination.with_suffix(".redaction.json").write_text(json.dumps(receipt))
        raise ReportRefused(data, rules)
    if required_arguments:
        lines = re.findall(
            r"\b(?:Kernel )?[Cc]ommand line:\s*([^\r\n]+)", redacted.decode("utf-8")
        )
        receipt.update(
            kernelArgumentsStatus=(
                "PASS"
                if any(set(required_arguments) <= set(line.split()) for line in lines)
                else "FAIL"
            ),
            requiredKernelArguments=list(required_arguments),
            commandLinesFound=len(lines),
        )
    receipt.update(write_projection(redacted, destination))
    destination.with_suffix(".redaction.json").write_text(json.dumps(receipt))
    return receipt


def decoded_json(data):
    """JSON text with string escapes decoded, as a consumer would read it.

    A \\u0077-style escape hides a credential from the raw scan, so JSON
    reports are also scanned in this form.
    """
    text = data.decode("utf-8")
    try:
        values = [json.loads(text)]
    except ValueError:
        try:
            values = [json.loads(line) for line in text.splitlines() if line.strip()]
        except ValueError:
            return b""
    return "\n".join(json.dumps(value, ensure_ascii=False) for value in values).encode(
        "utf-8", "surrogateescape"
    )


def project_file(source, destination):
    """Copy a text report, refusing binary content and any secret signature."""
    data = read_report(source)
    rules = []
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        rules.append("binary")
    if b"\0" in data and "binary" not in rules:
        rules.append("binary")
    # Scan raw and sanitized forms: escapes can split a key header.
    rules += secret_rules(data) + secret_rules(sanitized_text(data)[0].encode("utf-8"))
    if source.suffix in (".json", ".jsonl") and "binary" not in rules:
        rules += secret_rules(decoded_json(data))
    rules = list(dict.fromkeys(rules))
    if rules:
        raise ReportRefused(data, rules)
    return {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        **write_projection(
            data, destination, structured=source.suffix in STRUCTURED_SUFFIXES
        ),
    }


def project_sanitized_stream(source, destination, refusal):
    """Publish a refused stdout/stderr as plain text when only binary bytes refused it."""
    if source.suffix not in STREAM_SUFFIXES:
        raise RuntimeError("Sanitization is restricted to refused stdout/stderr")
    data = read_report(source)
    if (
        len(data) != refusal["bytes"]
        or hashlib.sha256(data).hexdigest() != refusal["sha256"]
    ):
        raise RuntimeError("Refused stream changed before sanitization")
    text, transforms = sanitized_text(data)
    sanitized = text.encode("utf-8")
    rules = secret_rules(sanitized)
    if rules:
        raise ReportRefused(data, list(dict.fromkeys(refusal["rules"] + rules)))
    if len(sanitized) > MAX_PROJECTED_TEXT:
        transforms.append("bounded-middle-projection")
    return {
        **refusal,
        "transforms": transforms,
        "sanitizedBytes": len(sanitized),
        "sanitizedSha256": hashlib.sha256(sanitized).hexdigest(),
        **write_projection(sanitized, destination),
    }


def echo_diagnostics(reports):
    """Print capped error lines from scanned stdout/stderr so they survive in the job log."""
    records, emitted = [], 0
    for path in sorted(reports.iterdir()):
        if not DIAGNOSTIC_STREAM.fullmatch(path.name):
            continue
        try:
            rule = unread_rule(path, path.lstat())
            data = None if rule else read_report(path)
        except OSError:
            rule = "unreadable"
        if rule:
            records.append({"path": path.name, "rules": [rule], "status": "SKIPPED"})
            continue
        text, transforms = sanitized_text(data)
        rules = secret_rules(data) + secret_rules(text.encode("utf-8"))
        record = {
            "path": path.name,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "transforms": transforms,
            "rules": list(dict.fromkeys(rules)),
            "status": "REFUSED" if rules else "SCANNED",
            "matchedLines": None if rules else 0,
            "emittedLines": 0,
        }
        records.append(record)
        if rules:
            continue
        for line in text.split("\n"):
            if not DIAGNOSTIC_LINE.search(line):
                continue
            record["matchedLines"] += 1
            if emitted >= MAX_DIAGNOSTIC_LINES:
                continue
            clipped = line[:MAX_DIAGNOSTIC_LINE_CHARS]
            if len(line) > len(clipped):
                clipped += " [line truncated]"
            print(f"{DIAGNOSTIC_PREFIX} source={path.name} {clipped}", flush=True)
            emitted += 1
            record["emittedLines"] += 1
    return records


def valid_refusal_receipt(records):
    """A *-refusals.json written by a lane for files it scanned outside reports."""
    return isinstance(records, list) and all(
        isinstance(record, dict)
        and set(record) == {"path", "bytes", "sha256", "rules"}
        and isinstance(record["path"], str)
        and not Path(record["path"]).is_absolute()
        and ".." not in Path(record["path"]).parts
        and isinstance(record["bytes"], int)
        and 0 <= record["bytes"] <= MAX_TEXT
        and isinstance(record["sha256"], str)
        and re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
        and record["rules"]
        and all(rule in REFUSAL_RULES for rule in record["rules"])
        for record in records
    )


def publish(reports, extra=None, root_files=()):
    """Project reports (and each extra prefix -> directory) into reports/published.

    Files are published as <prefix>-<name>; names in root_files (from reports)
    keep their own name so consumers find them at the artifact root. A refused
    JUnit or summary.json is critical: only the refusal manifest is published,
    because case accounting could otherwise be incomplete.
    """
    extra = dict(extra or {})
    if any(not PREFIX.fullmatch(prefix) or prefix == "job" for prefix in extra):
        raise RuntimeError("Extra report prefixes must be [a-z0-9]+ and not 'job'")
    if set(root_files) & set(MANIFESTS) or any("/" in name for name in root_files):
        raise RuntimeError("Invalid root file name")
    if reports.is_symlink() or reports.resolve() != reports:
        raise RuntimeError("Reports root is not canonical")
    reports.mkdir(mode=0o700, exist_ok=True)
    if (reports / "published").exists():
        raise RuntimeError("Reports were already published")
    output = reports / "publishing"
    if output.is_dir() and not output.is_symlink():
        # Left by an interrupted earlier attempt; it only ever holds projections.
        shutil.rmtree(output)
    diagnostics = echo_diagnostics(reports)
    output.mkdir(mode=0o700)
    manifest, refused, generated = {}, [], []
    critical = False
    for prefix, root in [("job", reports), *extra.items()]:
        if root.is_symlink():
            raise RuntimeError("Reports root is not canonical")
        if not root.exists():
            manifest[prefix + "-missing"] = {"status": "MISSING", "publishedBytes": 0}
            continue
        if root.resolve(strict=True) != root:
            raise RuntimeError("Reports root is not canonical")
        for path in sorted(root.iterdir()):
            if len(manifest) + len(refused) >= MAX_PUBLIC_FILES:
                raise RuntimeError("Public report projection exceeded its total bound")
            metadata = path.lstat()
            if stat.S_ISDIR(metadata.st_mode):
                continue
            raw_name = path.name.encode("utf-8", "surrogateescape")
            if secret_rules(raw_name) or secret_rules(
                sanitized_text(raw_name)[0].encode("utf-8")
            ):
                # The name itself is sensitive: never echo it, list only its hash.
                digest = hashlib.sha256(raw_name).hexdigest()
                refused.append(
                    {
                        "path": f"{prefix}/[name sha256 {digest}]",
                        "bytes": metadata.st_size,
                        "rules": ["name-signature"],
                    }
                )
                critical = is_critical(path)
                if critical:
                    break
                continue
            label = f"{prefix}/{path.name}"
            rule = unread_rule(path, metadata)
            if rule:
                # Never read or hashed: images, archives, keys, devices, huge files.
                refused.append(
                    {"path": label, "bytes": metadata.st_size, "rules": [rule]}
                )
                critical = is_critical(path)
                if critical:
                    break
                continue
            if prefix == "job" and path.name in root_files:
                name = path.name
            else:
                name = prefix + "-" + path.name
            if name in manifest or name in MANIFESTS:
                raise RuntimeError(f"Published name collision: {name}")
            try:
                manifest[name] = project_file(path, output / name)
            except OSError:
                refused.append(
                    {"path": label, "bytes": metadata.st_size, "rules": ["unreadable"]}
                )
                critical = is_critical(path)
                if critical:
                    break
                continue
            except ReportRefused as refusal:
                record = {"path": label, **refusal.record}
                refused.append(record)
                critical = is_critical(path)
                if critical:
                    break
                # Only binary bytes may be sanitized away; a key or credential
                # match could hide its boundaries inside escape sequences.
                if path.suffix not in STREAM_SUFFIXES or record["rules"] != ["binary"]:
                    continue
                name += ".sanitized.txt"
                try:
                    manifest[name] = project_sanitized_stream(
                        path, output / name, refusal.record
                    )
                except ReportRefused as sanitized_refusal:
                    record.update(sanitized_refusal.record)
                    continue
            generated.append(output / name)
            if prefix == "job" and path.name.endswith("-refusals.json"):
                records = json.loads((output / name).read_text())
                if not valid_refusal_receipt(records):
                    raise RuntimeError(f"Invalid refusal receipt: {path.name}")
                refused.extend(records)
                # A lane's refused JUnit or summary is just as incomplete.
                critical = any(is_critical(Path(r["path"])) for r in records)
                if critical:
                    break
            if (
                len(manifest) + len(refused) > MAX_PUBLIC_FILES
                or sum(item["publishedBytes"] for item in manifest.values())
                > MAX_PUBLIC_TOTAL
            ):
                raise RuntimeError("Public report projection exceeded its total bound")
        if critical:
            break
    result = {
        "status": "FAIL" if refused else "PASS",
        "refused": len(refused),
        "files": refused,
        "critical": critical,
        "diagnostics": diagnostics,
    }
    if critical:
        for path in generated:
            path.unlink()
    else:
        for name in list(manifest):
            if not (
                name.startswith("job-") and name.endswith("-serial.redaction.json")
            ):
                continue
            serial = name.removesuffix(".redaction.json") + ".log"
            if serial not in manifest:
                continue
            receipt = json.loads((output / name).read_text())
            if any(
                receipt[key] != manifest[serial][key]
                for key in ("publishedBytes", "publishedSha256")
            ):
                raise RuntimeError("Serial redaction receipt differs from publication")
            manifest[serial]["serialProjection"] = receipt
        (output / "publication-manifest.json").write_text(
            json.dumps(manifest, indent=2)
        )
    (output / "refusal-manifest.json").write_text(json.dumps(result, indent=2))
    # Manifests are built from decoded data; rescan them before they are exposed.
    for path in output.glob("*-manifest.json"):
        if secret_rules(path.read_bytes()):
            raise RuntimeError(f"Generated {path.name} failed the secret scan")
    if sum(path.stat().st_size for path in output.iterdir()) > MAX_PUBLIC_TOTAL:
        raise RuntimeError("Public report projection exceeded its total bound")
    output.rename(reports / "published")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        metavar="PREFIX=DIR",
        help="Another reports directory to publish under PREFIX",
    )
    parser.add_argument(
        "--root-file",
        action="append",
        default=[],
        help="A reports file to publish under its own name",
    )
    args = parser.parse_args()
    extra = {}
    for item in args.extra:
        prefix, separator, directory = item.partition("=")
        if not separator or not PREFIX.fullmatch(prefix) or prefix == "job":
            parser.error(f"Invalid --extra {item!r}")
        extra[prefix] = Path(directory)
    result = publish(args.reports, extra, args.root_file)
    return 1 if result["status"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
