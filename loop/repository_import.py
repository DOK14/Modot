"""Approved repository checkout in the current project or the selected work folder."""
# 主要引用方包括 `executor_core.py` 和 `workbench.py`。

from contextlib import closing
import errno
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import ssl
import stat
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

from . import authority_paths, network_activity, permissions, projects, repository_staging, work_folders, workbench as W
from .filelock import FileLock


_TIMEOUT = 90
_PRIVATE_STOP = "repository-import-stop.json"
_IMPORTS = {}
_LOCK = threading.Lock()
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SYNTHETIC_DNS = ipaddress.ip_network("198.18.0.0/15")


def source_url(value):
    if not isinstance(value, str) or len(value) > 1024 or not re.fullmatch(
        r"https://[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9_.~-]+)+", value
    ):
        raise W.Problem("invalid_repository_url", "请输入公开 HTTPS 仓库地址，不附带凭据、端口或查询参数")
    parsed = urlsplit(value)
    host = parsed.hostname
    if not host or "." not in host or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    ) or host.split(".")[-1].isdigit() or any(
        part in {".", "..", ".git"} for part in parsed.path.split("/")
    ):
        raise W.Problem("invalid_repository_url", "请输入公开 HTTPS 仓库的域名和路径")
    return "https://" + host + parsed.path, host, parsed.path.rsplit("/", 1)[-1].removesuffix(".git")


def _public_dns(host):
    # Some local VPN resolvers return synthetic benchmark-range addresses.
    # Resolve the public name over authenticated HTTPS before pinning Git.
    with closing(http.client.HTTPSConnection("cloudflare-dns.com", timeout=6)) as connection:
        connection.request("GET", "/dns-query?name=" + host + "&type=A",
                           headers={"Accept": "application/dns-json"})
        response = connection.getresponse()
        if response.status != 200:
            return set()
        answer = json.loads(response.read(65536))
        if answer.get("Status") != 0:
            return set()
        return {ipaddress.ip_address(row["data"]) for row in answer.get("Answer", []) if row.get("type") == 1}


def public_addresses(host, check):
    # DNS resolution itself can block. A result arriving after cancellation is discarded.
    done = threading.Event()
    addresses = set()

    def resolve():
        try:
            for *_, address in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
                addresses.add(ipaddress.ip_address(address[0]))
            if addresses and all(address in _SYNTHETIC_DNS for address in addresses):
                public = _public_dns(host)
                addresses.clear()
                addresses.update(public)
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            addresses.clear()
        finally:
            done.set()

    threading.Thread(target=resolve, daemon=True, name="repository-dns").start()
    while not done.wait(.1):
        check()
    check()
    if not addresses:
        raise W.Problem("import_network", "无法解析仓库域名，请检查仓库地址与网络", 502)
    if any(not a.is_global or a.is_multicast or a.is_reserved or a.is_loopback or a.is_link_local for a in addresses):
        raise W.Problem("repository_address_denied", "仓库域名必须只解析到公开网络地址", 403)
    return ",".join(str(a) if a.version == 4 else "[" + str(a) + "]" for a in sorted(addresses, key=str))


def directory_identity(path):
    try:
        info = path.lstat()
    except OSError as error:
        raise W.Problem("import_destination_changed", "工作目录不存在或无法读取", 409) from error
    if (not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE
            or path.resolve(strict=True) != path):
        raise W.Problem("import_destination_changed", "工作目录或链接目标已变化", 409)
    return info.st_dev, info.st_ino


def _project_grant(session_id, project_id):
    scope = projects.scope(session_id)
    primary = scope.get("folderResourceId")
    resource = next((r for r in scope["resources"]
                     if primary and (r.get("worktreeOf") or r["id"]) == primary and r["kind"] == "code"), None)
    captured = scope.get("lastRun") or {}
    pinned = next((r for r in captured.get("resources", []) if resource and r["id"] == resource["id"]
                   and r.get("path") == resource["path"] and r.get("permission") == "read"), None)
    inherit_checkout = (
        resource is not None and scope.get("checkoutAccess", {}).get("resourceId") == resource["id"]
        and permissions.call_session() == session_id and permissions.effective_sandbox() != "read-only"
    )
    if (scope["projectId"] != project_id or captured.get("projectId") != project_id or not resource
            or resource["permission"] != "read" or not pinned
            or not projects.run_code_permissions(scope, resource, pinned, inherit_checkout=inherit_checkout)["write"]):
        raise W.Problem("project_import_permission", "请确认本会话已选中项目目录，并在下一轮重试导入", 403)
    return primary, resource["id"], resource["path"], resource.get("permissionAt")


_CLONE_VALUE_FLAGS = frozenset({
    "-b", "--branch", "--depth", "-o", "--origin", "--shallow-since", "--shallow-exclude", "--filter",
})
_CLONE_BOOL_FLAGS = frozenset({
    "--single-branch", "--no-single-branch", "--recursive", "--recurse-submodules",
    "--no-tags", "--tags", "-q", "--quiet", "-v", "--verbose", "--progress",
    "--no-checkout", "-n", "--shallow-submodules", "--ipv4", "-4", "--ipv6", "-6",
})
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_SHELL_META_RE = re.compile(r"[;|&`\r\n<>]|\$\(")


def parse_git_source(raw):
    """Parse a raw HTTPS/SSH repo URL or a `git clone ...` command safely without shell execution."""
    if not isinstance(raw, str):
        raise W.Problem("invalid_repository_url", "请输入仓库 HTTPS / SSH 地址或 git clone 命令")
    text = raw.strip()
    if not text or len(text) > 1536 or _SHELL_META_RE.search(text):
        raise W.Problem("invalid_repository_url", "仓库地址或 git clone 命令包含不支持的字符")

    suggested_name = None
    branch_hint = None
    url_token = text

    if re.match(r"^(?:git(?:\.exe)?\s+clone)(?:\s|$)", text, re.IGNORECASE):
        try:
            tokens = shlex.split(text, posix=True)
        except ValueError as error:
            raise W.Problem("invalid_repository_url", "git clone 命令引号未闭合，请检查输入") from error
        if len(tokens) < 3 or tokens[0].lower() not in {"git", "git.exe"} or tokens[1].lower() != "clone":
            raise W.Problem("invalid_repository_url", "请输入有效的 git clone 命令或仓库地址")
        positional = []
        idx = 2
        after_sep = False
        while idx < len(tokens):
            tok = tokens[idx]
            if not after_sep and tok == "--":
                after_sep = True
                idx += 1
                continue
            if not after_sep and tok.startswith("-"):
                flag, eq, val = tok.partition("=")
                if flag in _CLONE_VALUE_FLAGS:
                    if not eq:
                        if idx + 1 >= len(tokens):
                            raise W.Problem("invalid_repository_url", f"git clone 参数 {flag} 缺少值")
                        val = tokens[idx + 1]
                        idx += 2
                    else:
                        idx += 1
                    if flag in ("-b", "--branch") and val:
                        branch_hint = val
                    continue
                if flag in _CLONE_BOOL_FLAGS and not eq:
                    idx += 1
                    continue
                raise W.Problem("invalid_repository_url", f"出于安全隔离考虑，暂不支持 git clone 参数 {flag}")
            positional.append(tok)
            idx += 1
        if not 1 <= len(positional) <= 2:
            raise W.Problem("invalid_repository_url", "未能从 git clone 命令中识别出唯一的仓库地址")
        url_token = positional[0].strip()
        if len(positional) == 2:
            suggested_name = positional[1].strip()
            work_folders.validate_name(suggested_name)

    if url_token.startswith("git@") or url_token.startswith("ssh://"):
        from .repository_ssh import source
        normalized, host, default_name, _, _ = source(url_token)
        return dict(url=normalized, host=host, private=True, mode="ssh",
                    suggestedName=suggested_name or default_name,
                    explicitName=suggested_name, branchHint=branch_hint)
    normalized, host, default_name = source_url(url_token)
    return dict(url=normalized, host=host, private=False, mode="https",
                suggestedName=suggested_name or default_name,
                explicitName=suggested_name, branchHint=branch_hint)


class Destination:
    def __init__(self, url, name=None, *, private=False, session_id=None, project_id=None,
                 destination_dir=None, github_source=None):
        if os.name not in ("nt", "posix"):
            raise W.Problem("unsupported_platform", "当前平台不支持隔离仓库导入", 501)
        self.private = private
        self.github_auth_source = None
        if github_source is not None:
            if not isinstance(github_source, dict):
                raise W.Problem("invalid_repository_url", "GitHub 仓库来源无效")
            repo = github_source.get("repository")
            if not isinstance(repo, str) or not _GITHUB_REPO_RE.fullmatch(repo) or repo.endswith(("/.", "/..")):
                raise W.Problem("invalid_repository_url", "GitHub 仓库名称无效")
            is_priv = bool(github_source.get("private"))
            self.url = f"https://github.com/{repo}.git"
            self.host = "github.com"
            fallback = repo.split("/", 1)[1].removesuffix(".git")
            self.private = False
            if is_priv:
                pid = github_source.get("pluginId")
                server = github_source.get("server")
                if not isinstance(pid, str) or not pid or not isinstance(server, str) or not server:
                    raise W.Problem("plugin_auth_required", "请先连接 GitHub 账号后再导入私有仓库", 401)
                self.github_auth_source = (pid, server, repo)
        elif private:
            from .repository_ssh import source
            self.url, self.host, fallback, self.remote_path, self.port = source(url)
        else:
            self.url, self.host, fallback = source_url(url)
        name = fallback if name is None else name
        work_folders.validate_name(name)
        if name.casefold() == ".git" or name.casefold().startswith(repository_staging.PREFIX):
            raise W.Problem("invalid_name", "请选择项目文件夹名称")
        self.session_id = session_id
        self.project_id = project_id
        self.destination_dir = None
        if project_id:
            self.grant = _project_grant(session_id, project_id)
            _, self.resource_id, path, _ = self.grant
            self.base = self.root = Path(path)
            self.revision = W.digest(json.dumps(self.grant).encode())
        elif destination_dir is not None:
            if not isinstance(destination_dir, str) or not Path(destination_dir).is_absolute():
                raise W.Problem("destination_not_authorized", "请选择有效的本地保存目录", 403)
            try:
                resolved = Path(destination_dir).resolve(strict=True)
                if not resolved.is_dir():
                    raise ValueError("not dir")
            except (OSError, ValueError, RuntimeError) as error:
                raise W.Problem("destination_not_authorized", "所选保存目录不存在或无法访问", 403) from error
            if resolved.is_relative_to(W.P.app_root().resolve()):
                raise W.Problem("destination_not_authorized", "请选择 Modot 程序目录之外的本地保存目录", 403)
            self.root = self.base = resolved
            self.destination_dir = str(resolved)
            self.revision = W.digest(str(resolved).encode("utf-8"))
        else:
            settings = work_folders.settings()
            self.revision = settings["selectionRevision"]
            if not self.revision:
                raise W.Problem("destination_not_authorized", "请先选择工作总目录", 403)
            self.root = Path(settings["path"])
            self.base = Path(settings["projects"])
        self.target = self.base / name
        self.root_identity = directory_identity(self.root)
        self.check()

    def check(self, base_identity=None):
        if self.project_id:
            changed = _project_grant(self.session_id, self.project_id) != self.grant
        elif self.destination_dir is not None:
            changed = False
        else:
            settings = work_folders.settings()
            changed = settings["selectionRevision"] != self.revision or Path(settings["path"]) != self.root
        if (changed or directory_identity(self.root) != self.root_identity
                or base_identity is not None and directory_identity(self.base) != base_identity):
            raise W.Problem("import_destination_changed", "导入位置或目录授权已变化，请重新核对目的地", 409)
        if self.base.exists() or self.base.is_symlink():
            directory_identity(self.base)
        if (authority_paths.protected(self.target, "write", workspace_root=self.base) or
                any(part.casefold() == ".git" for part in self.base.parts) or
                (not self.project_id and W.local_writer_root(self.base) != self.base) or str(self.root).startswith("\\\\")):
            if self.project_id:
                raise W.Problem("project_import_location", "当前项目目录无法用于导入，请使用可写的本地项目根目录", 403)
            raise W.Problem("destination_not_authorized", "请选择 Modot 与现有 Git 检出目录之外的本地工作总目录", 403)
        if os.path.lexists(self.target):
            raise W.Problem("import_destination_exists", "已有同名文件或文件夹，保留原内容，请选择其他名称", 409)


def _git_runtime(target):
    from .core_runtime import git_for_windows_binaries, git_runtime_files

    for binary in git_for_windows_binaries(W.git_exe()):
        runtime = binary.parent.parent
        helper = runtime / "libexec/git-core/git-remote-https.exe"
        if not helper.is_file():
            helper = runtime / "bin/git-remote-https.exe"
        ca_bundle = runtime / "etc/ssl/certs/ca-bundle.crt"
        if not helper.is_file() or not ca_bundle.is_file():
            continue
        (target / "bin").mkdir(parents=True)
        (target / "git-core").mkdir()
        for file in git_runtime_files(binary):
            shutil.copyfile(file, target / "bin" / file.name)
        shutil.copyfile(helper, target / "git-core/git-remote-https.exe")
        shutil.copyfile(ca_bundle, target / "ca-bundle.crt")
        return
    raise W.Problem("import_git_unavailable", "未找到可隔离运行的 Git for Windows 和 HTTPS 组件", 503)


def _limit_checkout(directory, *, live=False):
    total = count = 0
    pending = [directory]
    while pending:
        folder = pending.pop()
        try:
            entries = os.scandir(folder)
        except FileNotFoundError:
            # Git can remove a queued child during reference migration.
            if live and folder != directory:
                continue
            raise
        with entries:
            for child in entries:
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (getattr(info, "st_file_attributes", 0) & _REPARSE) or stat.S_ISLNK(info.st_mode):
                    raise W.Problem("import_link", "检出包含链接或重解析点，未建立项目", 409)
                count += 1
                if stat.S_ISDIR(info.st_mode):
                    pending.append(child.path)
                else:
                    total += info.st_size
                if count > 50000 or total > 512 * 1024 * 1024:
                    raise W.Problem("import_capacity", "下载与检出超过 512 MiB 或 50000 项，未建立项目", 413)


def _run_git(arguments, cwd, env, profile, checkout, check, *, network=False):
    from . import sandbox_windows

    check()
    try:
        process, family, stdout, stderr = sandbox_windows.launch(
            arguments, cwd, env, profile, internet_client=network, processes=12)
    except OSError as error:
        raise W.Problem("import_isolation", "无法启动隔离的 Git 进程", 503) from error
    output = [bytearray(), bytearray()]

    def read(pipe, saved):
        for block in iter(lambda: pipe.read1(8192), b""):
            saved.extend(block[:max(0, 16384 - len(saved))])

    readers = [threading.Thread(target=read, args=(pipe, buf), daemon=True)
               for pipe, buf in zip((stdout, stderr), output)]
    for reader in readers:
        reader.start()
    try:
        if process.resume() != 1:
            raise W.Problem("import_isolation", "隔离的 Git 进程无法恢复运行", 503)
        while process.poll() is None:
            check()
            _limit_checkout(checkout, live=True)
            time.sleep(.15)
        code = process.returncode
    finally:
        try:
            family.close()
            process.wait(timeout=5)
        finally:
            process._k_close()
            for reader, pipe in zip(readers, (stdout, stderr)):
                reader.join(timeout=5)
                if not reader.is_alive():
                    pipe.close()
    check()
    _limit_checkout(checkout)
    if code:
        # Remote response text is untrusted. Use bounded diagnostics to
        # classify the failure without returning server-controlled output.
        errors = bytes(output[1]).lower()
        if b"unknown option" in errors or b"'refs' is not a git command" in errors:
            raise W.Problem("import_git_version", "当前 Git for Windows 缺少仓库导入所需的引用格式支持", 503)
        if network and any(word in errors for word in (b"not found", b"authentication", b"username", b"403", b"401")):
            raise W.Problem("public_repository_unavailable", "仓库不存在或无法匿名访问", 409)
        if network:
            raise W.Problem("import_network", "HTTPS 下载未完成，请检查网络、证书或仓库地址", 502)
        raise W.Problem("import_checkout", "无法核对检出的提交或文件", 409)
    return bytes(output[0])


def _fetch_github_bundle(destination, bundle, check):
    """Fetch a private GitHub repo's default branch into a Git bundle on the host using GitHub App OAuth.

    No OAuth token ever enters the AppContainer sandbox or `.git/config`, and no objects are unpacked on the host.
    """
    from . import plugin_connections
    try:
        from dulwich.client import Urllib3HttpGitClient
        from dulwich.errors import GitProtocolError, NotGitRepository
        from dulwich.object_store import ObjectStoreGraphWalker
        from dulwich.refs import check_ref_format
        import urllib3
    except ImportError as error:
        raise W.Problem("import_git_unavailable", "GitHub 私有仓库传输组件缺失，请修复 Modot 运行环境。", 503) from error

    check()
    pid, server, repo = destination.github_auth_source
    value, endpoint = plugin_connections.target(pid, server)
    auth = plugin_connections.github_account_authorization(value, endpoint)
    token = auth.removeprefix("Bearer ").strip()
    if not token:
        raise W.Problem("plugin_auth_required", "GitHub 账号授权已失效，请重新登录", 401)

    pool = urllib3.PoolManager(
        cert_reqs="CERT_REQUIRED",
        ssl_context=ssl.create_default_context(),
        retries=urllib3.Retry(total=0, redirect=False),
    )
    client = Urllib3HttpGitClient(
        "https://github.com",
        pool_manager=pool,
        username="x-access-token",
        password=token,
        thin_packs=False,
        include_tags=False,
        quiet=True,
        timeout=25,
    )
    heads = set()
    try:
        with bundle.open("xb") as stream:
            def wants(refs, depth=None):
                check()
                head = refs.get(b"HEAD")
                if not head or not re.fullmatch(b"[a-f0-9]{40}|[a-f0-9]{64}", head):
                    raise W.Problem("import_checkout", "远端没有可检出的默认提交", 409)
                heads.update(
                    ref for ref, oid in refs.items()
                    if oid == head and ref.startswith(b"refs/heads/")
                    and len(ref) < 1024 and check_ref_format(ref)
                )
                if not heads or sum(map(len, heads)) > 1048576:
                    raise W.Problem("import_checkout", "远端默认分支引用无效或过大", 409)
                stream.write(b"# v2 git bundle\n" if len(head) == 40 else b"# v3 git bundle\n@object-format=sha256\n")
                for ref in sorted(heads):
                    stream.write(head + b" " + ref + b"\n")
                stream.write(b"\n")
                return [head]

            def receive(block):
                check()
                if stream.tell() + len(block) > 512 * 1024 * 1024:
                    raise W.Problem("import_capacity", "私库默认分支传输超过 512 MiB，未建立项目", 413)
                return stream.write(block)

            result = client.fetch_pack(
                f"/{repo}.git".encode("ascii"),
                wants,
                ObjectStoreGraphWalker([], lambda _: []),
                receive,
                protocol_version=0,
            )
        branch = result.symrefs.get(b"HEAD")
        if branch is None and len(heads) == 1:
            branch = next(iter(heads))
        if branch not in heads or branch.removeprefix(b"refs/heads/").startswith(b"-"):
            raise W.Problem("import_checkout", "无法确定远端默认分支，未建立项目", 409)
        check()
        return branch.removeprefix(b"refs/heads/").decode("utf-8"), result.refs[b"HEAD"].decode("ascii")
    except W.Problem:
        raise
    except (NotGitRepository, GitProtocolError) as error:
        text = str(error).lower()
        if "401" in text or "unauthorized" in text:
            raise W.Problem("github_auth_expired", "GitHub 账号授权已失效，请前往插件页重新连接 GitHub 账号。", 401) from None
        if "403" in text or "404" in text or "forbidden" in text or "not found" in text:
            raise W.Problem(
                "github_clone_permission",
                "当前 GitHub 授权暂未开通该私有仓库的代码读取权限，可在 GitHub 应用设置补充「Contents: Read」权限，或改用 SSH 地址导入。",
                403,
            ) from None
        raise W.Problem("import_network", "GitHub 私有仓库拉取失败，请检查网络连接与授权状态。", 502) from None
    except Exception:
        raise W.Problem("import_network", "无法连接 GitHub 拉取私有仓库，请检查网络与代理设置。", 502) from None
    finally:
        pool.clear()


def _fetch_public_https_bundle(destination, bundle, addresses, check):
    """Fetch a public HTTPS repo's default branch into a Git bundle on POSIX using pinned public IP.

    Objects are never unpacked on the host; extraction happens inside the offline POSIX sandbox.
    """
    try:
        from dulwich.client import Urllib3HttpGitClient
        from dulwich.errors import GitProtocolError, NotGitRepository
        from dulwich.object_store import ObjectStoreGraphWalker
        from dulwich.refs import check_ref_format
        import urllib3
    except ImportError as error:
        raise W.Problem("import_git_unavailable", "HTTPS 仓库传输组件缺失，请修复 Modot 运行环境。", 503) from error

    check()
    parsed = urlsplit(destination.url)
    pinned_ip = addresses.split(",")[0].strip("[]")

    class _PinnedHTTPSConnection(urllib3.connection.HTTPSConnection):
        def _new_conn(self):
            orig = self.host
            self.host = pinned_ip
            try:
                return super()._new_conn()
            finally:
                self.host = orig

    class _PinnedHTTPSPool(urllib3.HTTPSConnectionPool):
        ConnectionCls = _PinnedHTTPSConnection

    pool = urllib3.PoolManager(
        cert_reqs="CERT_REQUIRED",
        ssl_context=ssl.create_default_context(),
        retries=urllib3.Retry(total=0, redirect=False),
    )
    pool.pool_classes_by_scheme = dict(pool.pool_classes_by_scheme, https=_PinnedHTTPSPool)
    client = Urllib3HttpGitClient(
        f"https://{parsed.hostname}",
        pool_manager=pool,
        thin_packs=False,
        include_tags=False,
        quiet=True,
        timeout=25,
    )
    heads = set()
    try:
        with bundle.open("xb") as stream:
            def wants(refs, depth=None):
                check()
                head = refs.get(b"HEAD")
                if not head or not re.fullmatch(b"[a-f0-9]{40}|[a-f0-9]{64}", head):
                    raise W.Problem("import_checkout", "远端没有可检出的默认提交", 409)
                heads.update(
                    ref for ref, oid in refs.items()
                    if oid == head and ref.startswith(b"refs/heads/")
                    and len(ref) < 1024 and check_ref_format(ref)
                )
                if not heads or sum(map(len, heads)) > 1048576:
                    raise W.Problem("import_checkout", "远端默认分支引用无效或过大", 409)
                stream.write(b"# v2 git bundle\n" if len(head) == 40 else b"# v3 git bundle\n@object-format=sha256\n")
                for ref in sorted(heads):
                    stream.write(head + b" " + ref + b"\n")
                stream.write(b"\n")
                return [head]

            def receive(block):
                check()
                if stream.tell() + len(block) > 512 * 1024 * 1024:
                    raise W.Problem("import_capacity", "下载与检出超过 512 MiB 或 50000 项，未建立项目", 413)
                return stream.write(block)

            result = client.fetch_pack(
                parsed.path.encode("utf-8"),
                wants,
                ObjectStoreGraphWalker([], lambda _: []),
                receive,
                protocol_version=0,
            )
        branch = result.symrefs.get(b"HEAD")
        if branch is None and len(heads) == 1:
            branch = next(iter(heads))
        if branch not in heads or branch.removeprefix(b"refs/heads/").startswith(b"-"):
            raise W.Problem("import_checkout", "无法确定远端默认分支，未建立项目", 409)
        check()
        return branch.removeprefix(b"refs/heads/").decode("utf-8"), result.refs[b"HEAD"].decode("ascii")
    except W.Problem:
        raise
    except (NotGitRepository, GitProtocolError) as error:
        text = str(error).lower()
        if any(word in text for word in ("not found", "404", "403", "401", "unauthorized", "authentication")):
            raise W.Problem("public_repository_unavailable", "仓库不存在或无法匿名访问", 409) from None
        raise W.Problem("import_network", "HTTPS 下载未完成，请检查网络、证书或仓库地址", 502) from None
    except Exception:
        raise W.Problem("import_network", "HTTPS 下载未完成，请检查网络、证书或仓库地址", 502) from None
    finally:
        pool.clear()


def _posix_git_deps(git_bin):
    resolved = Path(git_bin).resolve()
    for base in (Path("/usr/bin"), Path("/bin"), Path("/Library/Developer/CommandLineTools")):
        try:
            if resolved.is_relative_to(base.resolve()):
                return None
        except OSError:
            pass
    # Homebrew or custom prefix (e.g. /opt/homebrew/bin/git -> /opt/homebrew).
    parent = resolved.parent
    return parent.parent if parent.name == "bin" else parent


def _run_git_posix(arguments, cwd, env, stage, checkout, check, *, deps=None):
    from . import posix_sandbox
    from .core_runtime import tool_python

    check()
    launcher = posix_sandbox._launcher()
    python = Path(tool_python()).resolve(strict=True)
    isolated = posix_sandbox._isolate(launcher, stage, cwd, checkout, python, arguments, parser=False, deps=deps)
    try:
        process = posix_sandbox._spawn(isolated, cwd, env, 1024 * 1024 * 1024, 16, False)
    except OSError as error:
        raise W.Problem("import_isolation", "无法启动隔离的 Git 进程", 503) from error
    output = [bytearray(), bytearray()]

    def read(pipe, saved):
        for block in iter(lambda: pipe.read1(8192), b""):
            saved.extend(block[:max(0, 16384 - len(saved))])

    readers = [threading.Thread(target=read, args=(pipe, buf), daemon=True)
               for pipe, buf in zip((process.stdout, process.stderr), output)]
    for reader in readers:
        reader.start()
    try:
        while process.poll() is None:
            check()
            _limit_checkout(checkout, live=True)
            time.sleep(.15)
        code = process.returncode
    finally:
        try:
            if process.stdin:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass
        for reader, pipe in zip(readers, (process.stdout, process.stderr)):
            reader.join(timeout=5)
            if pipe and not reader.is_alive():
                pipe.close()
    check()
    _limit_checkout(checkout)
    if code:
        raise W.Problem("import_checkout", "无法核对检出的提交或文件", 409)
    return bytes(output[0])


def _download_posix(destination, stage, check):
    git_bin = W.git_exe()
    if not git_bin:
        raise W.Problem("import_git_unavailable", "未找到可用的 Git，无法隔离导入仓库", 503)
    if sys.platform == "darwin" and str(git_bin) == "/usr/bin/git":
        clt_git = Path("/Library/Developer/CommandLineTools/usr/bin/git")
        if clt_git.is_file() and os.access(clt_git, os.X_OK):
            git_bin = str(clt_git)
    checkout, scratch = stage / "checkout", stage / "scratch"
    checkout.mkdir()
    scratch.mkdir()
    (scratch / "hooks").mkdir()
    deps = _posix_git_deps(git_bin)
    git_dir = str(Path(git_bin).resolve().parent)
    env = dict(
        PATH=os.pathsep.join(dict.fromkeys((git_dir, "/usr/bin", "/bin"))),
        HOME=str(scratch), TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch),
        XDG_CONFIG_HOME=str(scratch), LC_ALL="C",
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
        GIT_PROTOCOL_FROM_USER="0", GIT_CEILING_DIRECTORIES=str(stage), GIT_OPTIONAL_LOCKS="0",
    )
    arguments = [
        git_bin, "-c", "core.hooksPath=" + str(scratch / "hooks"),
        "-c", "core.fsmonitor=false", "-c", "core.symlinks=false",
        "-c", "core.protectHFS=true", "-c", "core.protectNTFS=true",
        "-c", "credential.helper=", "-c", "credential.interactive=false",
        "-c", "protocol.allow=never", "-c", "transfer.fsckObjects=true",
    ]
    clone = ["clone", "--single-branch", "--no-tags", "--no-recurse-submodules", "--template="]
    addresses = public_addresses(destination.host, check)
    bundle = stage / "received.bundle"
    if destination.github_auth_source:
        with network_activity.observe('repository', destination.host, 'GitHub OAuth HTTPS') as observed:
            ref, expected_head = _fetch_github_bundle(destination, bundle, check)
            observed('received')
    elif destination.private:
        from .repository_ssh import fetch_bundle
        with network_activity.observe('repository', destination.host, 'SSH') as observed:
            ref, expected_head = fetch_bundle(destination, bundle, addresses.split(",")[0].strip("[]"), check)
            observed('received')
    else:
        with network_activity.observe('repository', destination.host, 'Git HTTPS') as observed:
            ref, expected_head = _fetch_public_https_bundle(destination, bundle, addresses, check)
            observed('received')
    _run_git_posix(
        arguments + ["-c", "protocol.file.allow=always"] + clone + ["--branch", ref, "--", str(bundle), "."],
        checkout, env, stage, checkout, check, deps=deps,
    )
    _run_git_posix(
        arguments + ["remote", "set-url", "origin", destination.url],
        checkout, env, stage, checkout, check, deps=deps,
    )
    head = _run_git_posix(
        arguments + ["rev-parse", "--verify", "HEAD"], checkout, env, stage, checkout, check, deps=deps
    ).decode("ascii").strip()
    branch = _run_git_posix(
        arguments + ["symbolic-ref", "--short", "HEAD"], checkout, env, stage, checkout, check, deps=deps
    ).decode("utf-8").strip()
    if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) or (expected_head and head != expected_head)
            or not branch or (checkout / ".git/HEAD").read_text(encoding="utf-8").strip() != "ref: refs/heads/" + branch
            or _run_git_posix(arguments + ["status", "--porcelain=v1", "--untracked-files=normal"],
                              checkout, env, stage, checkout, check, deps=deps)):
        raise W.Problem("import_checkout", "远端没有可核对的默认分支和干净检出，未建立项目", 409)
    return checkout, head, branch


def _download(destination, stage, profile, check):
    if os.name == "posix":
        return _download_posix(destination, stage, check)
    from .safe_executor import _acl
    from .contain import sid_str

    checkout, runtime, scratch = (stage / leaf for leaf in ("checkout", "git", "scratch"))
    checkout.mkdir()
    scratch.mkdir()
    (scratch / "hooks").mkdir()
    _git_runtime(runtime)
    sid = sid_str(profile["sid"])
    if not sid:
        raise W.Problem("import_isolation", "无法分配隔离目录权限", 503)
    _acl(stage, sid, "RX", recursive=False)
    _acl(checkout, sid, "M", recursive=False)
    _acl(scratch, sid, "M", recursive=False)
    windows = Path(os.environ.get("SystemRoot", "C:/Windows"))
    # The Git child sees only a fresh profile and trusted runtime. Pin Git's
    # requests to addresses already checked by the host, with normal TLS checks.
    env = dict(SystemRoot=str(windows), WINDIR=str(windows), PATH=os.pathsep.join(
        (str(runtime / "bin"), str(windows / "System32"))), TEMP=str(scratch), TMP=str(scratch),
        HOME=str(scratch), USERPROFILE=str(scratch), XDG_CONFIG_HOME=str(scratch),
        TMPDIR=str(scratch), APPDATA=str(scratch), LOCALAPPDATA=str(scratch),
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
        GIT_EXEC_PATH=str(runtime / "git-core"), GIT_PROTOCOL_FROM_USER="0",
        GIT_CEILING_DIRECTORIES=str(stage), GIT_OPTIONAL_LOCKS="0")
    arguments = [str(runtime / "bin/git.exe"), "-c", "core.hooksPath=" + str(scratch / "hooks"),
                 "-c", "core.fsmonitor=false", "-c", "core.symlinks=false", "-c", "core.longpaths=true",
                 "-c", "core.protectNTFS=true", "-c", "credential.helper=", "-c", "credential.interactive=false",
                 "-c", "protocol.allow=never", "-c", "transfer.fsckObjects=true"]
    clone = ["clone", "--single-branch", "--no-tags", "--no-recurse-submodules", "--template=", "--ref-format=reftable"]
    addresses = public_addresses(destination.host, check)
    expected_head = None
    if destination.github_auth_source:
        bundle = stage / "received.bundle"
        with network_activity.observe('repository', destination.host, 'GitHub OAuth HTTPS') as observed:
            ref, expected_head = _fetch_github_bundle(destination, bundle, check)
            observed('received')
        _acl(bundle, sid, "R", recursive=False)
        _run_git(arguments + ["-c", "protocol.file.allow=always"] + clone + ["--branch", ref, "--", str(bundle), "."],
                 checkout, env, profile, checkout, check)
        _run_git(arguments + ["remote", "set-url", "origin", destination.url], checkout, env, profile, checkout, check)
    elif destination.private:
        from .repository_ssh import fetch_bundle
        bundle = stage / "received.bundle"
        with network_activity.observe('repository', destination.host, 'SSH') as observed:
            ref, expected_head = fetch_bundle(destination, bundle, addresses.split(",")[0].strip("[]"), check)
            observed('received')
        _acl(bundle, sid, "R", recursive=False)
        _run_git(arguments + ["-c", "protocol.file.allow=always"] + clone + ["--branch", ref, "--", str(bundle), "."],
                 checkout, env, profile, checkout, check)
        _run_git(arguments + ["remote", "set-url", "origin", destination.url], checkout, env, profile, checkout, check)
    else:
        https = ["-c", "protocol.https.allow=always",
                 "-c", "http.followRedirects=false", "-c", "http.proxy=", "-c", "http.sslVerify=true",
                 "-c", "http.emptyAuth=false", "-c", "http.sslCAInfo=" + str(runtime / "ca-bundle.crt"),
                 "-c", "http.curloptResolve=" + destination.host + ":443:" + addresses]
        with network_activity.observe('repository', destination.host, 'Git HTTPS') as observed:
            _run_git(arguments + https + clone + ["--depth=1", "--", destination.url, "."],
                     checkout, env, profile, checkout, check, network=True)
            observed('received')
    _run_git(arguments + ["refs", "migrate", "--ref-format=files"], checkout, env, profile, checkout, check)
    head = _run_git(arguments + ["rev-parse", "--verify", "HEAD"], checkout, env, profile, checkout, check).decode("ascii").strip()
    branch = _run_git(arguments + ["symbolic-ref", "--short", "HEAD"], checkout, env, profile, checkout, check).decode("utf-8").strip()
    if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) or (expected_head and head != expected_head)
            or not branch or (checkout / ".git/HEAD").read_text(encoding="utf-8").strip() != "ref: refs/heads/" + branch
            or _run_git(arguments + ["status", "--porcelain=v1", "--untracked-files=normal"], checkout, env,
                        profile, checkout, check)):
        raise W.Problem("import_checkout", "远端没有可核对的默认分支和干净检出，未建立项目", 409)
    return checkout, head, branch


def import_project(destination, stopped, permission_revision):
    from . import contain, netguard
    from .safe_executor import _delete_profile

    deadline = time.monotonic() + _TIMEOUT
    def check():
        if stopped():
            raise W.Problem("cancelled", "已取消仓库导入", 409)
        if permissions.profile(destination.session_id)["revision"] != permission_revision or netguard.offline_on():
            raise W.Problem("approval_revoked", "权限或网络设置已变化，仓库导入已停止", 403)
        if time.monotonic() >= deadline:
            raise W.Problem("import_timeout", "仓库导入超时，未建立项目", 504)
        destination.check()

    try:
        check()
        # The staging directory and final checkout are on the same volume.
        lock = W.home() / "registry.lock" if destination.project_id else work_folders.selection_lock()
        with FileLock(lock, check=check):
            destination.check()
            if not destination.project_id:
                destination.base.mkdir(exist_ok=True)
            base_identity = directory_identity(destination.base)
            staging = repository_staging.create(destination.base, project_id=destination.project_id)
        stage = staging.path
        profile_name = "modot.import." + uuid.uuid4().hex
        published = False
        result = None
        sandbox_kind = "appcontainer"
        try:
            if os.name == "nt":
                profile = contain.ensure_profile(profile_name)
                if not profile["ok"]:
                    raise W.Problem("import_isolation", "无法建立仓库专用 AppContainer", 503)
            else:
                from . import posix_sandbox
                sandbox_kind, _ = posix_sandbox._launcher()
                profile = {"ok": True, "kind": sandbox_kind}
            checkout, head, branch = _download(destination, stage, profile, check)

            def publish(target):
                nonlocal published
                check()
                destination.check(base_identity)
                if target != destination.target or directory_identity(stage) != staging.stage_key[:2]:
                    raise W.Problem("import_destination_changed", "核对后导入目录身份已变化", 409)
                directory_identity(checkout)
                try:
                    if os.name == "nt":
                        # On Windows rename fails if a same-name path was created meanwhile.
                        checkout.rename(target)
                    else:
                        from . import posix_publish
                        posix_publish._rename(checkout, target, exchange=False)
                except OSError as error:
                    if isinstance(error, FileExistsError) or error.errno in {errno.EEXIST, errno.ENOTEMPTY}:
                        raise W.Problem("import_destination_exists", "已有同名文件夹，未覆盖", 409) from error
                    raise
                published = True

            # 项目内导入保存子目录定位，项目外导入登记新项目。两处共用同一检出发布路径。
            if destination.project_id:
                def publish_in_project(data):
                    publish(destination.target)
                    data["threads"][destination.session_id]["workroomLocation"] = dict(
                        projectId=destination.project_id, resourceId=destination.resource_id, directory=destination.target.name)
                W.change_registry(publish_in_project)
                ownership = dict(projectId=destination.project_id, resourceId=destination.resource_id,
                                 relativePath=destination.target.name)
            else:
                with FileLock(lock, check=check):
                    project = projects.open_folder(str(destination.target), True, publish=publish,
                                                   importing_session=destination.session_id)
                    ownership = dict(project=project, projectId=project["id"], resourceId=project["folderResourceId"])
            result = dict(ok=True, **ownership,
                        destination=str(destination.target), url=destination.url, head=head, branch=branch,
                        shallow=os.name == "nt" and not destination.private and not destination.github_auth_source,
                        isolation=(f"github-oauth-{sandbox_kind}-checkout" if destination.github_auth_source
                                   else f"ssh-transport-{sandbox_kind}-checkout" if destination.private
                                   else f"{sandbox_kind}-public-https"),
                        notice=("已导入当前项目，可在本会话按 relativePath 读取仓库。" if destination.project_id
                                else "已登记为项目。可在工作间查看代码。"))
        except (OSError, ValueError, RuntimeError) as error:
            if published:
                raise W.Problem("import_registration_failed",
                    f"检出已下载到 {destination.target}，登记失败，可用「打开已有文件夹」重新关联", 503) from error
            raise
        finally:
            if os.name == "nt":
                _delete_profile(profile_name)
            if not staging.cleanup() and result:
                result["notice"] += " 临时目录仍待清理。"
        return result
    except W.Problem:
        raise
    except (OSError, ValueError, RuntimeError) as error:
        raise W.Problem("import_unavailable", "导入目录或隔离运行时不可用，请检查工作目录和 Git", 503) from error


def tool(url, name=None):
    return _session_import(url, name, private=False)


def private_tool(url, name=None):
    return _session_import(url, name, private=True)


def cancel_private_import(directory, run_id):
    """Record an explicit Stop separately from step-boundary interjections."""
    if run_id:
        W.atomic_json(Path(directory) / _PRIVATE_STOP, {"runId": run_id})


def _session_import(url, name, *, private):
    from .tools import current_call, current_stop

    call = current_call() or {}
    ident = call.get("sessionId")
    stop_tool = current_stop() or (lambda: False)
    def validate():
        if not ident or not call.get("nativeExecutor") or call.get("role") != "executor":
            raise W.Problem("import_scope", "仓库导入只接受用户会话中的原生执行者申请", 403)
        if permissions.effective_sandbox() == "read-only":
            raise W.Problem("sandbox_read_only", "当前会话只读，不能导入仓库", 403)
        thread = projects.conversation(ident)
        if any(thread.get(field) for field in ("readonlyEvidence", "subtaskOf", "archived", "scheduledRun")):
            raise W.Problem("import_scope", "仓库导入只接受用户会话中的原生执行者申请", 403)
        return thread.get("projectId")

    try:
        project_id = validate()
        destination = Destination(url, name, private=private, session_id=ident, project_id=project_id)
        if private:
            from . import ssh_identities
            destination.ssh_identity = ssh_identities.identity(destination)
        revision = permissions.profile(ident)["revision"]
        run_id = call.get("runId")
        stop_file = W.P.data_root() / "runs" / ident / _PRIVATE_STOP if private and run_id else None

        def stopped():
            if stop_tool():
                return True
            if stop_file is None:
                return False
            requested = W.read(stop_file)
            return isinstance(requested, dict) and requested.get("runId") == run_id

        def validate_destination():
            if validate() != project_id:
                raise W.Problem("import_destination_changed", "会话项目已变化，请重新发起导入", 409)
            if private and stopped():
                raise W.Problem("cancelled", "已取消仓库导入", 409)
            destination.check()
            if permissions.profile(ident)["revision"] != revision:
                raise W.Problem("approval_revoked", "权限配置已改变，请重新核对", 403)

        label = "使用本机 SSH 身份导入私库" if private else "下载公开仓库"
        binding = (dict(projectId=project_id, resourceId=destination.resource_id, projectFolderRevision=destination.revision)
                   if project_id else dict(workFolderRevision=destination.revision))
        permissions.authorize(dict(kind="repository-import", label=label,
            url=destination.url, destination=str(destination.target), **binding,
            **({"sshFingerprint": destination.ssh_identity["fingerprint"]} if private and destination.ssh_identity else {})),
            human_only=True, validate_live=validate_destination)
        if private and ssh_identities.identity(destination) != destination.ssh_identity:
            raise W.Problem("ssh_identity_unavailable", "批准期间所选 SSH 身份已变化，请重新确认", 409)
        return import_project(destination, stopped, revision)
    except W.Problem as error:
        return dict(ok=False, code=error.code, error=error.message)


def _receipt_path(ident):
    if not re.fullmatch(r"[a-f0-9]{32}", ident):
        raise W.Problem("invalid_import", "仓库导入编号无效")
    return W.home() / "repository-imports" / (ident + ".json")


def stop_owned():
    with _LOCK:
        for stop in _IMPORTS.values():
            stop.set()


def _local_github_projects():
    """Map lowercased GitHub `owner/repo` -> active Modot project summary for duplicate detection."""
    from . import github_workroom

    matched = {}
    for proj in (W.registry().get("projects") or {}).values():
        if not isinstance(proj, dict) or proj.get("removed") or proj.get("kind") == "subtask":
            continue
        resources = proj.get("resources") or {}
        folder_id = proj.get("folderResourceId")
        res = resources.get(folder_id) if folder_id else None
        if not isinstance(res, dict) or not res.get("path"):
            res = next((r for r in resources.values() if isinstance(r, dict) and r.get("kind") == "code" and r.get("path")), None)
        if not res:
            continue
        path = Path(res["path"])
        if not (path / ".git").exists():
            continue
        try:
            out = W.git({"path": str(path)}, ["remote", "get-url", "origin"], check=False)
            if out.returncode == 0:
                repo = github_workroom.remote_repository(out.stdout.decode("utf-8", "replace").strip())
                if repo:
                    matched.setdefault(repo.casefold(), {"id": proj["id"], "name": proj.get("name") or repo})
        except Exception:
            continue
    return matched


def github_sources(query=None):
    """Detect a connected GitHub MCP plugin account and list repositories authorized for Modot."""
    from . import plugin_connections, plugins

    query = query or {}
    state = plugins.state().get("plugins") or {}
    chosen = None
    installed_plugin_id = None
    for pkg in sorted((p for p in state.values() if isinstance(p, dict) and not p.get("removed")),
                      key=lambda p: p.get("installedAt", 0), reverse=True):
        endpoint = next(
            (s for s in pkg.get("servers", [])
             if s.get("supported") and s.get("url") == plugin_connections.GITHUB_RESOURCE),
            None,
        )
        if not endpoint:
            continue
        if installed_plugin_id is None:
            installed_plugin_id = pkg["id"]
        if pkg.get("connections", {}).get(endpoint["name"], {}).get("method") == "github-device":
            chosen = (pkg, endpoint)
            break

    if chosen is None:
        return {
            "connected": False,
            "pluginInstalled": installed_plugin_id is not None,
            "pluginId": installed_plugin_id,
            "installations": [],
            "repositories": [],
            "nextPage": None,
        }

    pkg, endpoint = chosen
    pid, server, rev = pkg["id"], endpoint["name"], pkg["revision"]
    account = plugin_connections.github_access(pid, server, "github-account", {"revision": [str(rev)], "page": ["1"]})
    installations = account.get("installations") or []
    raw_inst = (query.get("installationId") or [None])[0]
    selected = None
    if raw_inst and re.fullmatch(r"[1-9][0-9]{0,14}", str(raw_inst)):
        selected = next((i for i in installations if i["id"] == int(raw_inst)), None)
    if selected is None:
        selected = next((i for i in installations if i["owner"].casefold() == account["login"].casefold()), None)
    if selected is None and installations:
        selected = installations[0]

    raw_page = (query.get("page") or ["1"])[0]
    page_str = str(raw_page) if re.fullmatch(r"[1-9][0-9]{0,14}", str(raw_page)) else "1"
    repos_out = []
    next_page = None
    if selected is not None:
        page_data = plugin_connections.github_access(
            pid, server, "github-repositories",
            {"revision": [str(rev)], "installationId": [str(selected["id"])], "page": [page_str]},
        )
        local_map = _local_github_projects()
        for row in page_data.get("repositories") or []:
            full = row["fullName"]
            imported = local_map.get(full.casefold())
            repos_out.append({
                "fullName": full,
                "name": full.split("/", 1)[1],
                "private": bool(row["private"]),
                "httpsUrl": f"https://github.com/{full}.git",
                "sshUrl": f"git@github.com:{full}.git",
                "importedProjectId": imported["id"] if imported else None,
                "importedProjectName": imported["name"] if imported else None,
            })
        next_page = page_data.get("nextPage")

    return {
        "connected": True,
        "pluginInstalled": True,
        "pluginId": pid,
        "server": server,
        "revision": rev,
        "login": account["login"],
        "installUrl": account.get("installUrl"),
        "manageUrl": selected.get("manageUrl") if selected else account.get("installUrl"),
        "installations": installations,
        "selectedInstallationId": selected["id"] if selected else None,
        "repositories": repos_out,
        "nextPage": next_page,
    }


def route(method, parts, body, query=None):
    if parts == ["github-sources"] and method == "GET":
        return 200, github_sources(query)
    if parts == ["ssh-identities"]:
        from . import ssh_identities
        if method == "GET":
            return 200, {"identities": ssh_identities.list_public()}
        if method == "POST":
            if body.get("operation") != "create" or body.get("confirm") is not True:
                raise W.Problem("confirmation", "请确认创建新的本机 SSH 密钥", 403)
            return 200, {"identity": ssh_identities.create_public()}
    if not parts and method == "POST":
        allowed_fields = {
            "url", "name", "confirm", "workFolderRevision", "destinationDir",
            "sshIdentityId", "githubSource", "_request_id",
        }
        has_work_rev = "workFolderRevision" in body and body.get("workFolderRevision") is not None
        has_dest_dir = "destinationDir" in body and body.get("destinationDir") is not None
        if (body.get("confirm") is not True or (not has_work_rev and not has_dest_dir)
                or (has_work_rev and has_dest_dir)
                or set(body) - allowed_fields):
            raise W.Problem("confirmation", "请核对仓库地址和本地目的地后确认导入", 403)

        github_source = body.get("githubSource")
        custom_name = body.get("name")
        if github_source is not None:
            destination = Destination(
                None,
                custom_name,
                destination_dir=body.get("destinationDir") if has_dest_dir else None,
                github_source=github_source,
            )
        else:
            parsed = parse_git_source(body.get("url"))
            effective_name = custom_name if custom_name is not None else parsed.get("explicitName")
            destination = Destination(
                parsed["url"],
                effective_name,
                private=parsed["private"],
                destination_dir=body.get("destinationDir") if has_dest_dir else None,
            )
            if parsed["private"] and body.get("sshIdentityId"):
                from . import ssh_identities
                destination.ssh_identity = ssh_identities.resolve_by_id(body.get("sshIdentityId"))

        if has_work_rev and body["workFolderRevision"] != destination.revision:
            raise W.Problem("import_destination_changed", "工作总目录选择已变化，请刷新后确认", 409)
        with _LOCK:
            if len(_IMPORTS) >= 2:
                raise W.Problem("import_busy", "已有仓库正在导入，请等候完成", 409)
            ident = uuid.uuid4().hex
            receipt = dict(id=ident, state="running", url=destination.url, destination=str(destination.target))
            path = _receipt_path(ident)
            revision = permissions.profile()["revision"]
            W.atomic_json(path, receipt)
            stop = threading.Event()
            _IMPORTS[ident] = stop

            def run():
                try:
                    result = import_project(destination, stop.is_set, revision)
                    receipt.update(result, state="completed")
                except W.Problem as error:
                    receipt.update(code=error.code, error=error.message,
                                   state="cancelled" if error.code == "cancelled" else "failed")
                finally:
                    try:
                        W.atomic_json(path, receipt)
                    finally:
                        with _LOCK:
                            _IMPORTS.pop(ident, None)

            worker = threading.Thread(target=run, daemon=True, name="repository-import")
            worker.start()
            return 202, dict(id=ident, state="running", url=destination.url, destination=str(destination.target))
    if parts:
        ident = parts[0]
        with _LOCK:
            row = W.read(_receipt_path(ident))
            stop = _IMPORTS.get(ident)
        if not row:
            raise W.Problem("not_found", "导入回执不存在", 404)
        if row["state"] == "running" and stop is None:
            row.update(state="interrupted", code="import_interrupted",
                       error="导入进程已中断。请核对原目录或项目列表。")
        if len(parts) == 1 and method == "GET":
            return 200, row
        if parts[1:] == ["cancel"] and method == "POST":
            if row["state"] == "running" and stop:
                stop.set()
                row["state"] = "stopping"
            return 200, row
    raise W.Problem("not_found", "仓库导入入口不存在", 404)
