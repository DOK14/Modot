"""Download an approved public file with the host network into this run's checkout view."""

import http.client
import ipaddress
import re
import socket
import ssl
import time
from contextlib import closing
from urllib.parse import quote, urljoin, urlsplit

from . import code_service, network_activity, permissions, project_task_view, repository_import, workbench as W
from .tools import current_stop


def accepts_thread(thread):
    return bool(thread) and not any(thread.get(key) for key in (
        'subtaskOf', 'readonlyEvidence', 'scheduledRun', 'scheduledPlanId', 'activeDelegation', 'archived'))


def accepts_execution_thread(thread):
    return bool(thread) and not any(thread.get(key) for key in (
        'subtaskOf', 'readonlyEvidence', 'activeDelegation', 'archived'))


def public_url(url):
    if not isinstance(url, str) or not 1 <= len(url) <= 8192 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise W.Problem('invalid_download_url', '请提供完整的公开 HTTP 或 HTTPS 文件地址')
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').encode('idna').decode('ascii')
        port = parts.port
    except (ValueError, UnicodeError) as error:
        raise W.Problem('invalid_download_url', '文件地址或端口无效') from error
    if (parts.scheme not in ('https', 'http') or not host or parts.username is not None
            or parts.password is not None or '\\' in url or '%' in host or port == 0):
        raise W.Problem('invalid_download_url', '仅支持不含账号密码的公开 HTTP 和 HTTPS 文件地址')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.rstrip('.').split('.')
        if len(labels) < 2 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', x) for x in labels):
            raise W.Problem('invalid_download_url', '文件地址需要公开域名或公网 IP')
    else:
        if not address.is_global or address.is_multicast or address.is_reserved:
            raise W.Problem('download_address_denied', '文件下载只允许公网目标', 403)
    return parts._replace(fragment='').geturl()


def _response(parts, check):
    host = parts.hostname.encode('idna').decode('ascii')
    # Reuse the Git import resolver, including its handling of VPN synthetic DNS.
    # Connect to the already checked addresses; keep the original name for TLS and Host.
    try:
        addresses = repository_import.public_addresses(host, check)
    except W.Problem as error:
        if error.code == 'import_network':
            raise W.Problem('download_network', '宿主无法解析下载地址', 502) from error
        if error.code == 'repository_address_denied':
            raise W.Problem('download_address_denied', '下载地址解析到了非公网目标', 403) from error
        raise
    tls = parts.scheme == 'https'
    port = parts.port or (443 if tls else 80)
    connection = http.client.HTTPConnection(host, port, timeout=12)
    path = quote(parts.path or '/', safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += '?' + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    try:
        last_error = None
        for address in addresses.split(','):
            check()
            try:
                connection.sock = socket.create_connection((address.strip('[]'), port), timeout=12)
                break
            except OSError as error:
                last_error = error
        else:
            raise last_error or OSError('no public endpoint')
        if tls:
            connection.sock = ssl.create_default_context().wrap_socket(connection.sock, server_hostname=host)
        check()
        # Supply the authority explicitly: HTTPConnection's default port is 80 even on this TLS socket.
        authority = '[' + host + ']' if ':' in host else host
        if parts.port:
            authority += ':' + str(port)
        connection.request('GET', path, headers={'Host': authority, 'Accept-Encoding': 'identity'})
        return connection, connection.getresponse()
    except BaseException:
        connection.close()
        raise


def download_chunks(url, check, check_length=None):
    seen = set()
    try:
        while url not in seen and len(seen) <= 5:
            seen.add(url)
            check()
            parts = urlsplit(url)
            with network_activity.observe('download', parts.hostname, 'GET') as observed:
                connection, response = _response(parts, check)
                with closing(connection), response:
                    observed('response', httpStatus=response.status)
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.getheader('Location')
                        if not location:
                            raise W.Problem('download_redirect', '下载重定向缺少地址', 502)
                        url = public_url(urljoin(url, location))
                        if parts.scheme == 'https' and urlsplit(url).scheme != 'https':
                            raise W.Problem('download_redirect', 'HTTPS 文件下载不能降级到 HTTP', 403)
                        continue
                    if response.status != 200:
                        raise W.Problem('download_http', f'文件服务器返回 HTTP {response.status}，未暂存', 502)
                    length = response.getheader('Content-Length')
                    if length is not None:
                        if not re.fullmatch(r'[0-9]{1,20}', length) or response.chunked:
                            raise W.Problem('download_length', '文件长度声明无效', 502)
                        length = int(length)
                        if check_length is not None:
                            check_length(length)
                    size = 0
                    while True:
                        check()
                        block = response.read1(256 * 1024)
                        if not block:
                            break
                        size += len(block)
                        yield block
                    if length is not None and size != length:
                        raise W.Problem('download_incomplete', '下载提前结束，未暂存不完整的文件', 502)
                    observed('received', bytesReceived=size)
                    return
        raise W.Problem('download_redirect', '下载重定向过多或形成循环', 502)
    except (OSError, http.client.HTTPException) as error:
        raise W.Problem('download_network', '宿主下载连接失败或传输中断，未暂存文件', 502) from error


def run(root, resource_id, url, relative_path, replace_existing=False, expected_sha256=None):
    url = public_url(url)
    if type(replace_existing) is not bool or (expected_sha256 is not None and
            (not isinstance(expected_sha256, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', expected_sha256))):
        raise W.Problem('invalid_arguments', '请提供有效的覆盖选择和 SHA-256')
    with project_task_view.action_gate(resource_id):
        thread, resource, ws, owner = code_service.context_resource(root, resource_id, 'write')
        if (not owner.get('nativeExecutor') or owner.get('role') != 'executor' or
                not accepts_execution_thread(thread)):
            raise W.Problem('download_scope', '文件下载需要当前项目会话的执行权限', 403)
        # 公网文件下载始终通过暂存区流式落盘并核对 SHA-256，不受日常代码编辑的沙箱草稿开关影响。
        view = project_task_view.for_action(root, thread, resource, ws, owner, 'write', force_stage=True)
        if view is None:
            raise W.Problem('download_scope', '当前运行没有项目暂存区', 403)
        try:
            name = view.normalize(relative_path)
        except PermissionError as error:
            raise W.Problem('download_destination_denied', '所给下载目标路径受保护，未开始下载。请填写项目中的最终文件路径，临时文件由工具管理。', 403) from error
        try:
            previous = view.download_base(name)
        except FileNotFoundError as error:
            raise W.Problem('download_directory_missing', '目标父目录不存在，请先在本轮项目中建立目录', 404) from error
        if previous is not None and not replace_existing:
            raise W.Problem('download_file_exists', '目标文件已存在，替换此文件需要明确选择覆盖', 409)
        revision = permissions.profile(thread['id'])['revision']
        stop = current_stop()
        def live():
            if (stop and stop()) or permissions.profile(thread['id'])['revision'] != revision:
                raise W.Problem('approval_revoked', '下载已停止或权限已变化，项目原件未改动', 403)
            view.guard()
            code_service.context_resource(root, resource_id, 'write', register_workspace=False)

        expected = expected_sha256.lower() if expected_sha256 else None
        permissions.authorize(dict(kind='project-download', url=url, destination=name, resourceId=resource_id,
                                   replaceExisting=replace_existing, expectedSha256=expected), validate_live=live)
        live()
        checked = 0.0
        deadline = time.monotonic() + 30 * 60
        def check():
            nonlocal checked
            now = time.monotonic()
            if now >= deadline:
                raise W.Problem('download_timeout', '下载超过 30 分钟，未暂存不完整的文件', 504)
            if now - checked >= .2:
                live()
                checked = now

        def check_length(length):
            view.download_space(length, 0, view.download_backup_bytes(name))

        with closing(download_chunks(url, check, check_length)) as blocks:
            size, digest = view.receive_file(name, previous, blocks, live, expected)
        return dict(ok=True, state='staged', staged=True, path=name, bytes=size, sha256=digest,
                    projectRevision=view.revision())
