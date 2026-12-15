"""File scope and project rule loading shared by all Atlas hosts."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import ntpath
import os
from pathlib import Path
import stat


CONFIG_NAME = "atlas.boundaries.json"
_TOP_KEYS = frozenset({"modules", "allow", "deny", "sensitive"})
_IGNORED = frozenset({
    ".git", ".hg", ".svn", "node_modules", "dist", "__pycache__", "vendor",
    "credentials", "secrets", "api-token", "api_token", "id_rsa", "id_dsa",
    "id_ecdsa", "id_ed25519", "credentials.json", "secrets.json", "token.json",
    "private-key.json", ".netrc", "_netrc", ".git-credentials", ".npmrc",
    ".pypirc", ".dockercfg", ".dockerconfigjson",
})
_MINIFIED_BUNDLE_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs", ".bundle.js", ".bundle.mjs", ".bundle.cjs")
_PRIVATE_SUFFIXES = frozenset({".pem", ".key", ".pfx", ".p12", ".ppk", ".jks", ".kdbx"})
_CREDENTIAL_DATA = frozenset({".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".txt", ".xml", ".properties"})
_CREDENTIAL_STEMS = frozenset({"credential", "credentials", "secret", "secrets", "private-key", "private_key"})


class BoundaryError(ValueError):
    """The configured path or a source input failed the scope check."""


def project_path_parts(relative):
    """Accept only portable project-relative paths with no alias components."""
    if relative == ".":
        return ()
    if not isinstance(relative, str) or not relative or "\\" in relative or ntpath.splitdrive(relative)[0]:
        raise BoundaryError("Use a project-relative path separated by '/'.")
    parts = tuple(relative.split("/"))
    if any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
        or getattr(ntpath, "isreserved", lambda name: False)(part)
        for part in parts
    ):
        raise BoundaryError(f"Invalid project-relative path: {relative}")
    return parts


def is_excluded(relative):
    for part in project_path_parts(relative):
        name = part.casefold()
        suffix = Path(name).suffix
        stem = name.removesuffix(suffix)
        if name in _IGNORED or name.startswith(".env") or suffix in _PRIVATE_SUFFIXES or name.endswith(_MINIFIED_BUNDLE_SUFFIXES):
            return True
        if suffix in _CREDENTIAL_DATA and (
            stem.split(".", 1)[0] in _CREDENTIAL_STEMS
            or stem.startswith(("service-account", "service_account"))
        ):
            return True
    return False


def is_link(info):
    """Reject Windows junctions and other reparse points as well as symlinks."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def io_path(path, *, tree=False):
    """Windows 扩展路径仅用于读写，短根目录下同样可能存在很深的子目录。"""
    if not isinstance(path, Path):
        path = Path(path)
    if os.name != "nt" or str(path).startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if not tree and path.is_absolute() and len(str(path).encode("utf-16-le", "surrogatepass")) < 248 * 2:
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def resolved_path(path, *, strict=False):
    """解析实际目标后还原检出路径，避免项目和仓库白话因临时前缀换了编号。"""
    resolved = io_path(path).resolve(strict=strict)
    if os.name == "nt":
        value = str(resolved)
        if value.startswith("\\\\?\\UNC\\"):
            return Path("\\\\" + value[8:])
        if value.startswith("\\\\?\\") and Path(value[4:]).is_absolute():
            return Path(value[4:])
    return resolved


def project_root(value):
    try:
        root = resolved_path(value, strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise BoundaryError("Project root is unavailable.") from error
    if not io_path(root).is_dir():
        raise BoundaryError("Project root must be a directory.")
    return root


def checked_path(root, relative, *, missing_ok=False):
    """Check each path component before reaching a file or directory."""
    return _checked_path(root, relative, missing_ok)[0]


def _checked_path(root, relative, missing_ok=False):
    parts = project_path_parts(relative)
    current = root
    info = None
    for part in parts:
        current = io_path(current / part)
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing_ok:
                return root.joinpath(*parts), None
            raise
        if is_link(info):
            raise BoundaryError(f"Linked paths are outside the Atlas scan policy: {relative}")
    if not resolved_path(current, strict=True).is_relative_to(root):
        raise BoundaryError(f"Path escapes the project root: {relative}")
    return root.joinpath(*parts), info


def _stamp(info):
    # Windows lstat and fstat expose different ctime meanings on some runtimes.
    stamp = getattr(info, "st_birthtime_ns", 0) if os.name == "nt" else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp


@dataclass(frozen=True)
class _CheckedSource:
    root: Path
    relative: str
    path: Path
    info: os.stat_result

    @contextmanager
    def open(self):
        expected = _stamp(self.info)
        with io_path(self.path).open("rb") as handle:
            try:
                if _stamp(os.fstat(handle.fileno())) != expected:
                    raise BoundaryError(f"File identity changed: {self.relative}")
                yield handle
            finally:
                if (_stamp(os.fstat(handle.fileno())) != expected
                        or _stamp(_checked_path(self.root, self.relative)[1]) != expected):
                    raise BoundaryError(f"File identity changed: {self.relative}")


def checked_source(root, relative):
    """Inspect a regular source and retain the identity required when reading it."""
    if is_excluded(relative):
        raise BoundaryError(f"Excluded from Atlas scan: {relative}")
    path, info = _checked_path(root, relative)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise BoundaryError(f"Expected a regular file: {relative}")
    return _CheckedSource(root, relative, path, info)


@contextmanager
def open_source(root, relative):
    """Open one regular allowed file and bind the contents to its file identity."""
    with checked_source(root, relative).open() as handle:
        yield handle


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BoundaryError(f"Duplicate key in {CONFIG_NAME}: {key}")
        result[key] = value
    return result


def _invalid_json_number(value):
    raise BoundaryError(f"Non-JSON number in {CONFIG_NAME}: {value}")


def _nonempty_str(value, label):
    if not isinstance(value, str) or not value.strip():
        raise BoundaryError(f"{CONFIG_NAME}: {label} must be a non-empty string.")
    return value.strip()


def _unique_paths(values, label):
    if not isinstance(values, list) or not values:
        raise BoundaryError(f"{CONFIG_NAME}: {label} must be a non-empty list of paths.")
    cleaned = []
    seen = set()
    for item in values:
        if not isinstance(item, str) or not item:
            raise BoundaryError(f"{CONFIG_NAME}: {label} entries must be non-empty strings.")
        if item in seen:
            raise BoundaryError(f"{CONFIG_NAME}: duplicate path in {label}: {item}")
        seen.add(item)
        cleaned.append(item)
    return cleaned


def load_boundaries(root, *, byte_limit=None):
    """Load explicit configuration. Only an absent file selects the defaults."""
    root = project_root(root)
    try:
        io_path(root / CONFIG_NAME).lstat()
    except FileNotFoundError:
        return parse_boundaries(None)
    except OSError as error:
        raise BoundaryError(f"Cannot inspect {CONFIG_NAME}: {error}") from error
    try:
        with open_source(root, CONFIG_NAME) as handle:
            raw = handle.read() if byte_limit is None else handle.read(byte_limit + 1)
            if byte_limit is not None and len(raw) > byte_limit:
                raise BoundaryError(f"{CONFIG_NAME} exceeds max_file_bytes.")
    except OSError as error:
        raise BoundaryError(f"Cannot read {CONFIG_NAME}: {error}") from error
    return parse_boundaries(raw, root=root)


def parse_boundaries(raw, *, root=None, links=()):
    """Validate explicit configuration from disk, a Git tree, or snapshot bytes."""
    if raw is None:
        return {"modules": {}, "descriptions": {}, "allow": None, "deny": [], "sensitive": []}
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_json_number,
        )
    except (UnicodeError, json.JSONDecodeError) as error:
        raise BoundaryError(f"{CONFIG_NAME}: {error}") from error

    if not isinstance(value, dict):
        raise BoundaryError(f"{CONFIG_NAME}: root must be a JSON object.")
    unknown = set(value) - _TOP_KEYS
    if unknown:
        raise BoundaryError(f"{CONFIG_NAME}: unrecognized keys: {', '.join(sorted(unknown))}")
    if "modules" not in value or not isinstance(value["modules"], dict):
        raise BoundaryError(f"{CONFIG_NAME}: 'modules' object is required.")

    def verify(path):
        project_path_parts(path)
        if root is not None:
            checked_path(root, path, missing_ok=True)
        if any(path_matches(path, link) for link in links):
            raise BoundaryError(f"{CONFIG_NAME}: linked path is excluded: {path}")

    modules = {}
    descriptions = {}
    owners = {}
    for name, entry in value["modules"].items():
        if not isinstance(name, str) or not name:
            raise BoundaryError(f"{CONFIG_NAME}: module names must be non-empty strings.")
        if isinstance(entry, list):
            prefixes = _unique_paths(entry, f"modules.{name}")
        elif isinstance(entry, dict):
            extra = set(entry) - {"paths", "description"}
            if extra or "paths" not in entry:
                raise BoundaryError(f"{CONFIG_NAME}: modules.{name} allows only 'paths' and optional 'description'.")
            prefixes = _unique_paths(entry["paths"], f"modules.{name}.paths")
            if "description" in entry:
                descriptions[name] = _nonempty_str(entry["description"], f"modules.{name}.description")[:160]
        else:
            raise BoundaryError(f"{CONFIG_NAME}: modules.{name} must be a path list or module object.")
        for path in prefixes:
            verify(path)
            key = os.path.normcase(path)
            if key in owners and owners[key] != name:
                raise BoundaryError(f"{CONFIG_NAME}: ambiguous module prefix: {path}")
            owners[key] = name
        modules[name] = prefixes

    allow = None
    if "allow" in value:
        if not isinstance(value["allow"], list):
            raise BoundaryError(f"{CONFIG_NAME}: 'allow' must be a list.")
        allow = []
        for idx, rule in enumerate(value["allow"]):
            if not isinstance(rule, dict) or set(rule) != {"from", "to"}:
                raise BoundaryError(f"{CONFIG_NAME}: allow[{idx}] must have only 'from' and 'to'.")
            src = _nonempty_str(rule["from"], f"allow[{idx}].from")
            dst = _nonempty_str(rule["to"], f"allow[{idx}].to")
            if src not in modules or dst not in modules:
                raise BoundaryError(f"{CONFIG_NAME}: unknown module in dependency rule.")
            allow.append({"from": src, "to": dst})

    deny = []
    if "deny" in value:
        if not isinstance(value["deny"], list):
            raise BoundaryError(f"{CONFIG_NAME}: 'deny' must be a list.")
        for idx, rule in enumerate(value["deny"]):
            if not isinstance(rule, dict) or set(rule) not in ({"from", "to"}, {"from", "toPath"}):
                raise BoundaryError(f"{CONFIG_NAME}: deny[{idx}] must specify 'from' and either 'to' or 'toPath'.")
            src = _nonempty_str(rule["from"], f"deny[{idx}].from")
            if src not in modules:
                raise BoundaryError(f"{CONFIG_NAME}: unknown module in dependency rule.")
            if "to" in rule:
                dst = _nonempty_str(rule["to"], f"deny[{idx}].to")
                if dst not in modules:
                    raise BoundaryError(f"{CONFIG_NAME}: unknown module in dependency rule.")
                deny.append({"from": src, "to": dst})
            else:
                to_path = _nonempty_str(rule["toPath"], f"deny[{idx}].toPath")
                verify(to_path)
                deny.append({"from": src, "toPath": to_path})

    sensitive = []
    if "sensitive" in value:
        if not isinstance(value["sensitive"], list):
            raise BoundaryError(f"{CONFIG_NAME}: 'sensitive' must be a list.")
        for idx, rule in enumerate(value["sensitive"]):
            if not isinstance(rule, dict) or set(rule) != {"label", "paths"}:
                raise BoundaryError(f"{CONFIG_NAME}: sensitive[{idx}] must have only 'label' and 'paths'.")
            label = _nonempty_str(rule["label"], f"sensitive[{idx}].label")
            paths = _unique_paths(rule["paths"], f"sensitive[{idx}].paths")
            for path in paths:
                verify(path)
            sensitive.append({"label": label, "paths": paths})

    return {"modules": modules, "descriptions": descriptions, "allow": allow, "deny": deny, "sensitive": sensitive}


def path_matches(path, prefix):
    """Match a declared prefix at component boundaries."""
    path, prefix = os.path.normcase(path), os.path.normcase(prefix)
    if os.sep != "/":
        path, prefix = path.replace(os.sep, "/"), prefix.replace(os.sep, "/")
    return prefix == "." or path == prefix or path.startswith(prefix + "/")


def module_for(rules, path):
    matches = [
        (len(project_path_parts(prefix)), name)
        for name, prefixes in rules["modules"].items()
        for prefix in prefixes
        if path_matches(path, prefix)
    ]
    return min(matches, key=lambda match: (-match[0], match[1]))[1] if matches else None


def module_description(rules, name):
    return rules.get("descriptions", {}).get(name)
