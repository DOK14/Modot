"""Fixed parser workers get trusted code and one approved input."""
# 主要引用方包括 `documents.py` 和 `image_processing.py`。
import atexit
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from . import workbench as W, safe_executor as X, sandbox_lifecycle as lifecycle

_deps_lock = threading.Lock()
_deps_cache = {}


# 包装 `safe_executor.py` 创建的原进程。
# 后台线程持续读完管道，`result` 或 `error` 随 `done` 发布给调用方。
class ParserProcess:
    def __init__(self, process):
        self.process = process
        self.isolation = 'appcontainer-parser' if os.name == 'nt' else process.isolation
        self.done = threading.Event()
        self.result = self.error = None
        def collect():
            try:
                self.result = process.communicate()
            except Exception as error:
                self.error = error
            finally:
                self.done.set()
        threading.Thread(target=collect, daemon=True).start()

    def __getattr__(self, name):
        return getattr(self.process, name)

    def communicate(self, input=None, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired('isolated parser', timeout)
        if self.error:
            raise self.error
        return self.result


@contextmanager
def open_attachment(item):
    """Give the fixed worker one read-only seekable handle for a bound attachment."""
    from . import attachment_references
    from .windows_paths import io_path

    path = attachment_references.verify(item)
    try:
        stream = io_path(path).open("rb")
    except OSError as error:
        raise W.Problem("attachment_moved", "资料已移动或无法打开，请重新定位。", 409) from error
    with stream:
        attachment_references.verify(item, opened=stream)
        try:
            yield stream
        finally:
            attachment_references.verify(item, opened=stream)


# 固定解析器提供包名。按包路径和版本指纹复用只读副本，由运行时台账管理回收。
def _shared_dependencies(dependencies):
    if not dependencies:
        return None
    if os.name == 'posix':
        # The signed Python installation is mounted read-only, including the
        # native libraries next to PyAV and Pillow. No Windows ACL pool here.
        roots = set()
        for dependency in dependencies:
            spec = importlib.util.find_spec(dependency)
            if not spec or not spec.submodule_search_locations:
                raise W.Problem('parser_dependency', '缺少随程序安装的解析依赖', 503)
            roots.add(Path(next(iter(spec.submodule_search_locations))).resolve().parent)
        if len(roots) != 1:
            raise W.Problem('parser_dependency', '解析依赖不在同一 Python 安装目录', 503)
        return roots.pop()
    resolved = []
    for dependency in dependencies:
        spec = importlib.util.find_spec(dependency)
        if spec is None or not spec.submodule_search_locations:
            raise W.Problem('parser_dependency', '缺少随程序安装的解析依赖', 503)
        package = Path(next(iter(spec.submodule_search_locations))).resolve()
        av_libs = (package.parent / 'av.libs').resolve() if dependency == 'av' and (package.parent / 'av.libs').is_dir() else None
        resolved.append((dependency, package, X._runtime_fingerprint(package), av_libs,
                         X._runtime_fingerprint(av_libs) if av_libs is not None else None))
    key = tuple((dep, str(pkg), fp, str(libs) if libs else '', lfp) for dep, pkg, fp, libs, lfp in resolved)
    with _deps_lock:
        cached = _deps_cache.get(key)
        if cached is not None and cached.is_dir():
            return cached
        base, _ = lifecycle.allocate('runtime')
        target = base / 'deps'
        try:
            X._acl(base, 'S-1-15-2-1', 'RX')
            X._acl(base, 'S-1-15-2-2', 'RX')
            target.mkdir()
            sizes = {}
            for dependency, package, fp, av_libs, lfp in resolved:
                sizes.update(X._copy(package, target / dependency, trusted=True))
                if X._runtime_fingerprint(package) != fp:
                    raise W.Problem('sandbox_runtime', '解析依赖在准备期间发生变化，未启动解析', 409)
                if av_libs is not None:
                    sizes.update(X._copy(av_libs, target / 'av.libs', trusted=True))
                    if X._runtime_fingerprint(av_libs) != lfp:
                        raise W.Problem('sandbox_runtime', '视频解析依赖在准备期间发生变化，未启动解析', 409)
            lifecycle.runtime_ready(base, sizes)
        except BaseException:
            lifecycle.retire_owned(base)
            raise
        atexit.register(lifecycle.retire_owned, base)
        _deps_cache[key] = target
        return target


# 已保存的原件可使用只读句柄。小文件沿用原有输入副本。
def start(kind, request, *, readonly_input=None):
    if kind not in {'document', 'image', 'video'}:
        raise ValueError('Unknown fixed worker')
    if readonly_input is None:
        with Path(request['path']).open('rb') as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw)>2*1024*1024 or hashlib.sha256(raw).hexdigest()!=request['hash']:
            raise W.Problem('parser_source', '解析输入已变化，未运行', 409)
    # 按解析任务类型准备可复用的共享只读依赖包，避免每次解析都在临时目录重拷一整套第三方库。
    if kind == 'image':
        dependencies = ('PIL',)
    elif kind == 'video':
        dependencies = ('av', 'PIL')
    else:
        dependencies = {'pdf': ('pypdf',), 'xlsx': ('openpyxl', 'et_xmlfile', 'defusedxml')}.get(request.get('format'), ())
    deps_dir = _shared_dependencies(dependencies)
    with tempfile.TemporaryDirectory(prefix='harness-parser-source-') as directory:
        root = Path(directory)
        if readonly_input is None:
            (root/'input').write_bytes(raw)
            worker_request = dict(request, path='input')
        else:
            worker_request = {**request, 'file_input': True}
            worker_request.pop('path', None)
        (root/'request.json').write_text(json.dumps(worker_request), encoding='utf8')
        worker = kind+'_worker.py'
        shutil.copyfile(W.P.app_root()/'loop'/worker, root/worker)
        if os.name == 'posix':
            from .posix_sandbox import start_parser
            return ParserProcess(start_parser(root, worker, deps_dir, readonly_input))
        options = {"readonly_input": readonly_input} if readonly_input is not None else {}
        process = X.start(['python',worker,'request.json'],cwd=root,
                          memory=256*1024*1024,processes=1,time_limit=8,minimal_runtime=True,
                          defer_cleanup=True,extra_pythonpath=(deps_dir,) if deps_dir is not None else (),
                          **options)
    return ParserProcess(process)
