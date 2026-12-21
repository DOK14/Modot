"""Process-local macOS FSEvents change watcher for directory_generation and directory_changes.

Uses CoreServices/CoreFoundation FSEvents with synchronous flush on query, never polling threads.
Overflow, dropped events, or root replacement conservatively reset the journal and advance sequence.
"""

import atexit
import ctypes as C
import os
from pathlib import Path
import sys
import threading

_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_K_FS_EVENT_ID_SINCE_NOW = 0xFFFFFFFFFFFFFFFF
_K_FS_CREATE_NO_DEFER = 0x00000002
_K_FS_CREATE_WATCH_ROOT = 0x00000004
_K_FS_CREATE_FILE_EVENTS = 0x00000010

_FLAG_MUST_SCAN = 0x00000001
_FLAG_USER_DROPPED = 0x00000002
_FLAG_KERNEL_DROPPED = 0x00000004
_FLAG_ROOT_CHANGED = 0x00000020
_FLAG_RESET_MASK = _FLAG_MUST_SCAN | _FLAG_USER_DROPPED | _FLAG_KERNEL_DROPPED | _FLAG_ROOT_CHANGED

_FLAG_ITEM_CREATED = 0x00000100
_FLAG_ITEM_REMOVED = 0x00000200
_FLAG_ITEM_RENAMED = 0x00000800

_CALLBACK_TYPE = C.CFUNCTYPE(
    None,
    C.c_void_p,
    C.c_void_p,
    C.c_size_t,
    C.POINTER(C.c_char_p),
    C.POINTER(C.c_uint32),
    C.POINTER(C.c_uint64),
)

_libs_lock = threading.Lock()
_libs = None


def _load_libs():
    global _libs
    if _libs is not None:
        return _libs
    with _libs_lock:
        if _libs is not None:
            return _libs
        cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cs = C.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")

        cf.CFStringCreateWithCString.argtypes = [C.c_void_p, C.c_char_p, C.c_uint32]
        cf.CFStringCreateWithCString.restype = C.c_void_p
        cf.CFArrayCreate.argtypes = [C.c_void_p, C.POINTER(C.c_void_p), C.c_long, C.c_void_p]
        cf.CFArrayCreate.restype = C.c_void_p
        cf.CFRelease.argtypes = [C.c_void_p]
        cf.CFRelease.restype = None
        cf.CFRunLoopGetCurrent.argtypes = []
        cf.CFRunLoopGetCurrent.restype = C.c_void_p
        cf.CFRunLoopRunInMode.argtypes = [C.c_void_p, C.c_double, C.c_bool]
        cf.CFRunLoopRunInMode.restype = C.c_int32

        cs.FSEventStreamCreate.argtypes = [
            C.c_void_p,
            _CALLBACK_TYPE,
            C.c_void_p,
            C.c_void_p,
            C.c_uint64,
            C.c_double,
            C.c_uint32,
        ]
        cs.FSEventStreamCreate.restype = C.c_void_p
        cs.FSEventStreamScheduleWithRunLoop.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p]
        cs.FSEventStreamScheduleWithRunLoop.restype = None
        cs.FSEventStreamStart.argtypes = [C.c_void_p]
        cs.FSEventStreamStart.restype = C.c_bool
        cs.FSEventStreamFlushSync.argtypes = [C.c_void_p]
        cs.FSEventStreamFlushSync.restype = None
        cs.FSEventStreamStop.argtypes = [C.c_void_p]
        cs.FSEventStreamStop.restype = None
        cs.FSEventStreamInvalidate.argtypes = [C.c_void_p]
        cs.FSEventStreamInvalidate.restype = None
        cs.FSEventStreamRelease.argtypes = [C.c_void_p]
        cs.FSEventStreamRelease.restype = None

        mode = C.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode").value
        array_callbacks = C.addressof(C.c_byte.in_dll(cf, "kCFTypeArrayCallBacks"))
        _libs = (cf, cs, mode, array_callbacks)
        return _libs


def _event_action(flags, path_exists):
    if flags & _FLAG_ITEM_RENAMED:
        return 5 if path_exists else 4
    if flags & _FLAG_ITEM_REMOVED and not path_exists:
        return 2
    if flags & _FLAG_ITEM_CREATED:
        return 1
    return 3


def _record_events(watch, items):
    """Pure event-journal transition shared by live FSEvents callbacks and unit tests."""
    if not items:
        return
    root_prefix = watch["root_prefix"]
    watch["sequence"] += 1
    seq = watch["sequence"]
    reset = False
    for raw_path, flags in items:
        if flags & _FLAG_RESET_MASK:
            reset = True
            break
        text = raw_path.decode("utf-8", "surrogatepass") if isinstance(raw_path, bytes) else str(raw_path)
        if text == watch["key"]:
            rel = ""
        elif text.startswith(root_prefix):
            rel = text[len(root_prefix):]
        else:
            continue
        if not rel:
            # Non-reset root metadata events (e.g. directory mtime/xattr when creating .git)
            # do not represent source file changes; reset flags are handled conservatively above.
            continue
        action = _event_action(flags, os.path.lexists(text))
        watch["entries"].append((seq, rel, action))
        if rel.split("/", 1)[0].casefold() != ".git":
            watch["source_sequence"] = seq
    if reset or len(watch["entries"]) > 8192:
        watch["source_sequence"] = seq
        watch["entries"].clear()
        watch["floor"] = seq


_watches = {}
_serial = 0


def _close_watch(watch):
    stream = watch.get("stream")
    if not stream:
        return
    watch["stream"] = None
    try:
        _, cs, _, _ = _load_libs()
        cs.FSEventStreamStop(stream)
        cs.FSEventStreamInvalidate(stream)
        cs.FSEventStreamRelease(stream)
    except OSError:
        pass


def _ensure_watch(path):
    global _serial
    if sys.platform != "darwin":
        return None
    try:
        cf, cs, mode, array_callbacks = _load_libs()
    except OSError:
        return None
    root = Path(path).resolve(strict=True)
    key = str(root)
    info = root.stat()
    identity = (info.st_dev, info.st_ino)
    watch = _watches.get(key)
    if watch and watch["identity"] != identity:
        _close_watch(_watches.pop(key))
        watch = None
    if watch is not None:
        cs.FSEventStreamFlushSync(watch["stream"])
        cf.CFRunLoopRunInMode(mode, 0.0, False)
        return watch

    _serial += 1
    watch = dict(
        key=key,
        root_prefix=key.rstrip("/") + "/",
        identity=identity,
        serial=_serial,
        sequence=0,
        source_sequence=0,
        floor=0,
        entries=[],
        stream=None,
        callback=None,
    )

    def _on_events(_stream, _info, count, paths_ptr, flags_ptr, _ids_ptr):
        items = [(paths_ptr[i], int(flags_ptr[i])) for i in range(int(count))]
        _record_events(watch, items)

    cb = _CALLBACK_TYPE(_on_events)
    watch["callback"] = cb
    cf_str = cf.CFStringCreateWithCString(None, os.fsencode(key), _K_CF_STRING_ENCODING_UTF8)
    if not cf_str:
        return None
    cf_arr = None
    try:
        arr_vals = (C.c_void_p * 1)(cf_str)
        cf_arr = cf.CFArrayCreate(None, arr_vals, 1, array_callbacks)
        if not cf_arr:
            return None
        stream = cs.FSEventStreamCreate(
            None,
            cb,
            None,
            cf_arr,
            _K_FS_EVENT_ID_SINCE_NOW,
            0.02,
            _K_FS_CREATE_NO_DEFER | _K_FS_CREATE_WATCH_ROOT | _K_FS_CREATE_FILE_EVENTS,
        )
        if not stream:
            return None
        cs.FSEventStreamScheduleWithRunLoop(stream, cf.CFRunLoopGetCurrent(), mode)
        if not cs.FSEventStreamStart(stream):
            cs.FSEventStreamInvalidate(stream)
            cs.FSEventStreamRelease(stream)
            return None
        cs.FSEventStreamFlushSync(stream)
        cf.CFRunLoopRunInMode(mode, 0.0, False)
        watch["sequence"] = 0
        watch["source_sequence"] = 0
        watch["floor"] = 0
        watch["entries"].clear()
        watch["stream"] = stream
    finally:
        if cf_arr:
            cf.CFRelease(cf_arr)
        cf.CFRelease(cf_str)

    while len(_watches) >= 32:
        _close_watch(_watches.pop(next(iter(_watches))))
    _watches[key] = watch
    return watch


def generation(path):
    watch = _ensure_watch(path)
    if watch is None:
        return None
    return (watch["serial"], watch["sequence"])


def observe(path, cursor, *, source_only, projection=None, with_actions=False, projector=None):
    watch = _ensure_watch(path)
    if watch is None:
        return None, None
    if source_only:
        if projection is not None and projector is not None:
            return projector(watch, *projection), None
        return (watch["serial"], watch["source_sequence"]), None
    current = (watch["serial"], watch["sequence"])
    valid = cursor and cursor[0] == watch["serial"] and watch["floor"] <= cursor[1] <= watch["sequence"]
    if with_actions:
        return current, (
            tuple((name, action) for sequence, name, action in watch["entries"] if sequence > cursor[1])
            if valid else None
        )
    return current, ({name for sequence, name, _ in watch["entries"] if sequence > cursor[1]} if valid else None)


def close():
    for watch in list(_watches.values()):
        _close_watch(watch)
    _watches.clear()


atexit.register(close)
