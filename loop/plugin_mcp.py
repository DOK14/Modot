"""Bounded anonymous streamable-HTTP MCP; no models, local process or secrets.

Only a separately enabled endpoint is contacted. Read-only annotations are a
publisher claim checked before calls, not an OS or remote-server sandbox.
"""
# 主要引用方包括 `plugin_stdio.py` 和 `plugin_connections.py`。
import json
import queue
import re
import socket
import threading
import time
import urllib.request
import urllib.parse
from . import netpath, network_activity, workbench as W

MAX_RESPONSE=1024*1024
GITHUB_RESOURCE = 'https://api.githubcopilot.com/mcp/'
_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
_SECRET_HEADER_RE = re.compile(r'auth|token|secret|key', re.I)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*_args,**_kwargs):raise W.Problem('plugin_redirect','MCP 端点发生重定向，未把工具参数或会话标识转交其他地址',409)


def _merge_headers(base, *layers, authorization=None):
    merged = {}
    key_map = {}
    for layer in (base, *layers):
        if not isinstance(layer, dict):
            continue
        for k, v in layer.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            low = k.lower()
            prev = key_map.get(low)
            if prev is not None and prev != k:
                merged.pop(prev, None)
            merged[k] = v
            key_map[low] = k
    if authorization:
        prev = key_map.get('authorization')
        if prev is not None and prev != 'Authorization':
            merged.pop(prev, None)
        merged['Authorization'] = authorization
    return merged


# `plugin_runtime.py` 为当前插件连接构造此客户端。
# `session` 记录服务端会话，`seq` 对应 RPC 请求，`deadline` 约束请求时窗，`validate_live` 在调用前复查连接权限。
class Client:
    def __init__(self,url,deadline=None,validate_live=lambda:None,authorization=None,extra_headers=None,transport='streamable-http'):
        self.url=url;self.session='';self.protocol='2025-06-18';self.seq=0;self.deadline=deadline or time.monotonic()+25
        self.validate_live=validate_live
        self.authorization=authorization
        self.extra_headers=dict(extra_headers) if isinstance(extra_headers,dict) else {}
        norm_t=str(transport or 'streamable-http').strip().lower()
        self.transport='streamable-http' if norm_t=='http' else norm_t
        self.list_changed=False
        self._sse_mode=False
        self._sse_endpoint=''
        self._sse_resp=None
        self._sse_thread=None
        self._sse_queue=queue.Queue(maxsize=128)
        self._sse_endpoint_ready=threading.Event()
        self._sse_error=None
        self._sse_closed=False
        host=(urllib.parse.urlsplit(url).hostname or '').lower() if isinstance(url,str) and url else ''
        proxy=None if host in _LOOPBACK_HOSTS else netpath.proxy_setting()
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({'http':proxy,'https':proxy} if proxy else {}),NoRedirect())

    def _extra_secret_values(self):
        secrets=[]
        for k,v in (getattr(self,'extra_headers',None) or {}).items():
            if not isinstance(k,str) or not isinstance(v,str):
                continue
            if not _SECRET_HEADER_RE.search(k):
                continue
            val=v.strip()
            if val.lower().startswith('bearer '):
                val=val[7:].strip()
            if len(val)>=8:
                secrets.append(val)
        return secrets

    def _resolve_sse_endpoint(self, raw_endpoint):
        raw = str(raw_endpoint or '').strip()
        if not raw or len(raw) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in raw):
            raise W.Problem('plugin_protocol', 'MCP SSE 端点地址无效', 502)
        joined = urllib.parse.urljoin(self.url, raw)
        base = urllib.parse.urlsplit(self.url)
        dest = urllib.parse.urlsplit(joined)
        if dest.scheme.lower() not in {'http', 'https'} or dest.username or dest.password or dest.fragment:
            raise W.Problem('plugin_redirect', 'MCP SSE 端点地址无效或包含非法组件', 409)
        base_port = base.port or (443 if base.scheme.lower() == 'https' else 80)
        dest_port = dest.port or (443 if dest.scheme.lower() == 'https' else 80)
        if (dest.scheme.lower() != base.scheme.lower()
                or (dest.hostname or '').lower() != (base.hostname or '').lower()
                or dest_port != base_port):
            raise W.Problem('plugin_redirect', 'MCP SSE 端点指向不同源地址，未转交工具参数或凭据', 409)
        return joined

    def _start_sse_reader(self, response, initial_buffer=b''):
        self._sse_resp = response
        self._sse_closed = False

        def _pump():
            total = len(initial_buffer)
            buf = initial_buffer
            event_name = ''
            data_lines = []
            try:
                while not self._sse_closed:
                    remaining = self.deadline - time.monotonic()
                    if remaining <= 0:
                        self._sse_error = W.Problem('plugin_timeout', 'MCP SSE 响应超过总时限，未自动重试', 504)
                        break
                    while b'\n' in buf:
                        line, buf = buf.split(b'\n', 1)
                        line = line.rstrip(b'\r')
                        if line.startswith(b'event:'):
                            event_name = line[6:].strip().decode('utf8', 'replace').lower()
                        elif line.startswith(b'data:'):
                            data_lines.append(line[5:].lstrip())
                        elif not line:
                            if data_lines:
                                payload = b'\n'.join(data_lines)
                                data_lines = []
                                ev = event_name
                                event_name = ''
                                if ev == 'endpoint':
                                    try:
                                        self._sse_endpoint = self._resolve_sse_endpoint(payload.decode('utf8'))
                                    except W.Problem as err:
                                        self._sse_error = err
                                        self._sse_endpoint_ready.set()
                                        return
                                    self._sse_endpoint_ready.set()
                                else:
                                    try:
                                        self._sse_queue.put_nowait(payload)
                                    except queue.Full:
                                        self._sse_error = W.Problem('plugin_capacity', 'MCP SSE 消息队列溢出', 413)
                                        return
                            else:
                                event_name = ''
                    sock = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
                    if sock is not None:
                        sock.settimeout(min(0.5, max(0.05, remaining)))
                    try:
                        chunk = response.read1(8192)
                    except TimeoutError:
                        continue
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 8 * MAX_RESPONSE:
                        self._sse_error = W.Problem('plugin_capacity', 'MCP SSE 响应流超过容量上限', 413)
                        break
                    buf += chunk
            except Exception as err:
                if not self._sse_closed and self._sse_error is None:
                    self._sse_error = err
            finally:
                self._sse_endpoint_ready.set()
                try:
                    self._sse_queue.put_nowait(self._sse_error or EOFError('SSE closed'))
                except queue.Full:
                    pass

        self._sse_thread = threading.Thread(target=_pump, daemon=True)
        self._sse_thread.start()

    def _open_sse_stream(self, extra_headers=None):
        self.validate_live()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise W.Problem('plugin_timeout', '插件请求超过本次 25 秒总时限；未自动重试', 504)
        headers = _merge_headers(
            {'Accept': 'text/event-stream', 'Cache-Control': 'no-cache'},
            self.extra_headers,
            extra_headers,
            authorization=self.authorization,
        )
        req = urllib.request.Request(self.url, headers=headers, method='GET')
        try:
            with network_activity.observe('mcp', urllib.parse.urlsplit(self.url).hostname, 'sse/connect') as observed:
                response = self.opener.open(req, timeout=min(10, remaining))
                observed('response', httpStatus=getattr(response, 'status', None))
        except W.Problem:
            raise
        except Exception as error:
            code = getattr(error, 'code', None)
            if hasattr(error, 'close'):
                error.close()
            if isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError):
                raise W.Problem('plugin_timeout', 'MCP SSE 连接超时，未自动重试', 504) from error
            if code in (401, 403):
                raise W.Problem('plugin_auth_required', 'MCP 端点要求另行认证；未提供有效凭据或凭据被拒绝', 409) from error
            raise W.Problem('plugin_unavailable', 'MCP SSE 连接未确认（' + ('HTTP ' + str(code) if isinstance(code, int) else type(error).__name__) + '）；未自动重试', 502) from error

        if response.headers.get('Content-Encoding', 'identity') != 'identity':
            response.close()
            raise W.Problem('plugin_encoding', 'MCP 响应使用未支持编码，未作为完整内容读取', 502)
        if 'text/event-stream' not in response.headers.get('Content-Type', '').lower():
            response.close()
            raise W.Problem('plugin_protocol', 'MCP SSE 端点未返回 text/event-stream 响应流', 502)

        self._sse_endpoint_ready.clear()
        self._sse_error = None
        self._start_sse_reader(response)
        while not self._sse_endpoint_ready.wait(0.05):
            self.validate_live()
            if time.monotonic() >= self.deadline:
                self._close_sse()
                raise W.Problem('plugin_timeout', 'MCP SSE 等待端点发现超时，未自动重试', 504)
        if self._sse_error is not None:
            err = self._sse_error
            self._close_sse()
            if isinstance(err, W.Problem):
                raise err
            raise W.Problem('plugin_unavailable', f'MCP SSE 端点发现失败（{type(err).__name__}）', 502) from err
        if not self._sse_endpoint:
            self._close_sse()
            raise W.Problem('plugin_protocol', 'MCP SSE 未返回有效的消息端点', 502)
        self._sse_mode = True

    def _close_sse(self):
        self._sse_closed = True
        resp = self._sse_resp
        self._sse_resp = None
        if resp is not None:
            sock = getattr(getattr(getattr(resp, 'fp', None), 'raw', None), '_sock', None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
            try:
                resp.close()
            except Exception:
                pass
        th = self._sse_thread
        self._sse_thread = None
        if th is not None and th.is_alive():
            th.join(timeout=1.0)

    def _post_sse_message(self, method, raw, notify=False, extra_headers=None):
        self.validate_live()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise W.Problem('plugin_timeout', '插件请求超过本次 25 秒总时限；未自动重试', 504)
        headers = _merge_headers(
            {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream', 'MCP-Protocol-Version': self.protocol},
            self.extra_headers,
            extra_headers,
            authorization=self.authorization,
        )
        if self.session:
            headers['Mcp-Session-Id'] = self.session
        req = urllib.request.Request(self._sse_endpoint, data=raw, headers=headers, method='POST')
        try:
            with network_activity.observe('mcp', urllib.parse.urlsplit(self._sse_endpoint).hostname, method) as observed, \
                    self.opener.open(req, timeout=min(10, remaining)) as response:
                observed('response', httpStatus=getattr(response, 'status', None))
                self.validate_live()
                if response.headers.get('Content-Encoding', 'identity') != 'identity':
                    raise W.Problem('plugin_encoding', 'MCP 响应使用未支持编码，未作为完整内容读取', 502)
                sid = response.headers.get('Mcp-Session-Id')
                if sid:
                    if len(sid) > 512 or any(ord(c) < 32 for c in sid):
                        raise W.Problem('plugin_session', 'MCP 会话标识无效', 502)
                    self.session = sid
                if notify:
                    return {}
                ctype = response.headers.get('Content-Type', '').lower()
                if 'application/json' in ctype:
                    body = response.read(MAX_RESPONSE + 1)
                    if len(body) > MAX_RESPONSE:
                        raise W.Problem('plugin_capacity', 'MCP 响应超过 1MiB，未声称完整结果', 413)
                    if body.strip():
                        direct = self.reply(body)
                        if direct is not None:
                            return direct
                else:
                    # Drain small 202/empty ack body without blocking.
                    _ = response.read(4096)
        except W.Problem:
            raise
        except Exception as error:
            code = getattr(error, 'code', None)
            if hasattr(error, 'close'):
                error.close()
            if isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError):
                raise W.Problem('plugin_timeout', 'MCP SSE 请求超时，未自动重试', 504) from error
            if code in (401, 403):
                raise W.Problem('plugin_auth_required', 'MCP 端点要求另行认证；未提供有效凭据或凭据被拒绝', 409) from error
            raise W.Problem('plugin_unavailable', 'MCP 连接或响应未确认（' + ('HTTP ' + str(code) if isinstance(code, int) else type(error).__name__) + '）；未自动重试', 502) from error

        # Wait for matching JSON-RPC response on the open SSE event stream.
        received = 0
        while received < 256:
            self.validate_live()
            if time.monotonic() >= self.deadline:
                raise W.Problem('plugin_timeout', 'MCP SSE 响应超过总时限，未自动重试', 504)
            try:
                msg = self._sse_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            received += 1
            if isinstance(msg, W.Problem):
                raise msg
            if isinstance(msg, Exception):
                raise W.Problem('plugin_protocol', 'MCP SSE 连接提前结束，未收到完整回执', 502)
            try:
                result = self.reply(msg)
            except W.Problem:
                raise
            except (ValueError, TypeError, AttributeError) as err:
                raise W.Problem('plugin_protocol', 'MCP SSE 返回了非协议内容', 502) from err
            if result is not None:
                return result
        raise W.Problem('plugin_protocol', 'MCP SSE 未收到与当前请求匹配的完整回执', 502)

    def request(self,method,params=None,notify=False,extra_headers=None):
        self.validate_live()
        remaining=self.deadline-time.monotonic()
        if remaining<=0:raise W.Problem('plugin_timeout','插件请求超过本次 25 秒总时限；未自动重试',504)
        self.seq+=1;payload=dict(jsonrpc='2.0',method=method)
        if params is not None:payload['params']=params
        if not notify:payload['id']=self.seq
        raw=json.dumps(payload,ensure_ascii=False).encode()
        if len(raw)>128*1024:raise W.Problem('plugin_capacity','插件请求参数超过 128KiB',413)
        if self.transport=='sse' or self._sse_mode:
            if not self._sse_mode:
                self._open_sse_stream(extra_headers=extra_headers)
            return self._post_sse_message(method, raw, notify=notify, extra_headers=extra_headers)
        headers=_merge_headers(
            {'Content-Type':'application/json','Accept':'application/json, text/event-stream','MCP-Protocol-Version':self.protocol},
            self.extra_headers,
            extra_headers,
            authorization=self.authorization,
        )
        if self.session:headers['Mcp-Session-Id']=self.session
        request=urllib.request.Request(self.url,data=raw,headers=headers,method='POST')
        try:
            with network_activity.observe('mcp', urllib.parse.urlsplit(self.url).hostname, method) as observed:
                response=self.opener.open(request,timeout=min(10,remaining))
                keep_open_for_sse=False
                try:
                    observed('response', httpStatus=getattr(response, 'status', None))
                    self.validate_live()
                    if time.monotonic() >= self.deadline:
                        raise W.Problem('plugin_timeout','MCP 响应超过总时限，未自动重试',504)
                    if response.headers.get('Content-Encoding','identity')!='identity':raise W.Problem('plugin_encoding','MCP 响应使用未支持编码，未作为完整内容读取',502)
                    sid=response.headers.get('Mcp-Session-Id')
                    if sid:
                        if len(sid)>512 or any(ord(c)<32 for c in sid):raise W.Problem('plugin_session','MCP 会话标识无效',502)
                        self.session=sid
                    if notify:return {}
                    total=0;buffer=b'';event=[];event_name=''
                    streaming='text/event-stream' in response.headers.get('Content-Type','').lower()
                    while True:
                        self.validate_live()
                        remaining=self.deadline-time.monotonic()
                        if remaining<=0:raise W.Problem('plugin_timeout','MCP 响应超过总时限，未自动重试',504)
                        # Bound each actual socket read as well as total transfer.
                        sock=getattr(getattr(getattr(response,'fp',None),'raw',None),'_sock',None)
                        if sock is not None:sock.settimeout(min(2,remaining))
                        chunk=response.read1(8192)
                        if not chunk:break
                        total+=len(chunk)
                        if total>MAX_RESPONSE:raise W.Problem('plugin_capacity','MCP 响应超过 1MiB，未声称完整结果',413)
                        buffer+=chunk
                        if streaming:
                            while b'\n' in buffer:
                                line,buffer=buffer.split(b'\n',1);line=line.rstrip(b'\r')
                                if line.startswith(b'event:'):
                                    event_name=line[6:].strip().decode('utf8','replace').lower()
                                elif line.startswith(b'data:'):event.append(line[5:].lstrip())
                                elif not line and event:
                                    data_blob=b'\n'.join(event);event=[];ev_type=event_name;event_name=''
                                    if ev_type=='endpoint' and method=='initialize' and not self._sse_mode:
                                        self._sse_endpoint=self._resolve_sse_endpoint(data_blob.decode('utf8'))
                                        self._sse_mode=True
                                        self._sse_endpoint_ready.set()
                                        keep_open_for_sse=True
                                        self._start_sse_reader(response, initial_buffer=buffer)
                                        break
                                    result=self.reply(data_blob)
                                    if result is not None:return result
                                elif not line:
                                    event_name=''
                            if keep_open_for_sse:
                                break
                    if keep_open_for_sse:
                        return self._post_sse_message(method, raw, notify=notify, extra_headers=extra_headers)
                    if streaming:
                        if buffer.startswith(b'data:'):event.append(buffer[5:].strip())
                        result=self.reply(b'\n'.join(event)) if event else None
                    else:result=self.reply(buffer)
                    if result is None:raise W.Problem('plugin_protocol','未收到与当前请求匹配的完整 MCP 回执',502)
                    return result
                finally:
                    if not keep_open_for_sse:
                        try:response.close()
                        except Exception:pass
        except W.Problem:raise
        except Exception as error:
            code=getattr(error,'code',None)
            if hasattr(error,'close'):error.close()
            if code==405 and method=='initialize' and not self._sse_mode:
                self._open_sse_stream(extra_headers=extra_headers)
                return self._post_sse_message(method, raw, notify=notify, extra_headers=extra_headers)
            if isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError):
                raise W.Problem('plugin_timeout','MCP 连接或读取超时，未自动重试',504) from error
            if code in (401,403):raise W.Problem('plugin_auth_required','MCP 端点要求另行认证；当前匿名适配未提供凭据，也未自动重试',409) from error
            raise W.Problem('plugin_unavailable','MCP 连接或响应未确认（'+('HTTP '+str(code) if isinstance(code,int) else type(error).__name__)+'）；未自动重试',502) from error

    def reply(self,raw):
        value=json.loads(raw.decode('utf8'))
        if not isinstance(value,dict):return None
        if value.get('id') is None:
            if value.get('method')=='notifications/tools/list_changed':
                self.list_changed=True
            return None
        if value.get('id')!=self.seq:return None
        if 'error' in value:raise W.Problem('plugin_remote_error','MCP 服务返回错误，未重试',502)
        result=value.get('result')
        if not isinstance(result,dict):raise W.Problem('plugin_protocol','MCP result 不是对象',502)
        serialized=json.dumps(result,ensure_ascii=False)
        authorization=getattr(self,'authorization',None)
        if authorization and authorization[7:] and authorization[7:] in serialized:
            raise W.Problem('plugin_credential_echo','MCP 回执包含连接凭据，未交给模型或写入回执',502)
        for secret in self._extra_secret_values():
            if secret in serialized:
                raise W.Problem('plugin_credential_echo','MCP 回执包含连接凭据，未交给模型或写入回执',502)
        return result

    def start(self):
        result=self.request('initialize',dict(protocolVersion='2025-06-18',capabilities={},clientInfo=dict(name='harness-plugin-adapter',version='0.1')))
        protocol=result.get('protocolVersion')
        if not isinstance(protocol,str) or not re.fullmatch(r'20\d\d-\d\d-\d\d',protocol):raise W.Problem('plugin_protocol','MCP 协议协商回执无效',502)
        self.protocol=protocol
        self.request('notifications/initialized',notify=True)
        return result

    def tools(self):
        rows=[];cursor=None;seen=set()
        for _ in range(25):
            page=self.request('tools/list',dict(cursor=cursor) if cursor else {})
            tools=page.get('tools')
            if not isinstance(tools,list):raise W.Problem('plugin_protocol','MCP 工具清单无效',502)
            for item in tools:
                if not isinstance(item,dict) or not isinstance(item.get('name'),str) or len(item['name'])>128:raise W.Problem('plugin_protocol','MCP 工具身份无效',502)
                if item['name'] in seen:raise W.Problem('plugin_protocol','MCP 工具身份重复',502)
                seen.add(item['name']);rows.append(item)
            if len(rows)>1000 or len(json.dumps(rows).encode())>MAX_RESPONSE:raise W.Problem('plugin_capacity','MCP 工具目录超过保留边界，未作为完整目录使用',413)
            following=page.get('nextCursor')
            if not following:return rows
            if not isinstance(following,str) or len(following)>4096 or following==cursor:raise W.Problem('plugin_protocol','MCP 分页游标无效',502)
            cursor=following
        raise W.Problem('plugin_capacity','MCP 工具目录超过 25 页，未截断为完整目录',413)

    def close(self):
        self._close_sse()
        remaining = self.deadline - time.monotonic()
        if not self.session or remaining <= 0:
            return
        try:
            self.validate_live()
            headers=_merge_headers({'Mcp-Session-Id':self.session}, self.extra_headers, authorization=self.authorization)
            target_url = self._sse_endpoint or self.url
            with self.opener.open(urllib.request.Request(target_url,method='DELETE',headers=headers),timeout=min(2,remaining)):pass
        except Exception:pass


def readonly(spec, *, endpoint=None):
    hints = spec.get('annotations', {})
    if not isinstance(hints, dict) or hints.get('readOnlyHint') is not True:
        return False
    # Treat readOnlyHint=True without destructiveHint=True as read-only for all MCP-compliant servers;
    # keep explicit destructiveHint=True (or malformed non-boolean values) fail-closed.
    destructive = hints.get('destructiveHint')
    return destructive is False or destructive is None
