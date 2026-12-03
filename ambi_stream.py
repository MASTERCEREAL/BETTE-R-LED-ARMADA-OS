"""BETT-R LED Ambilight: reads gamescope's PipeWire video stream at a tiny size.

Run by main.py as the session user with the system python3 (python3 -I -S ambi_stream.py).
No screenshots and no files: gamescope paints a small copy of the screen straight into
shared memory, and only while a frame is wanted.

Protocol (stdin/stdout, binary):
- On start it connects to gamescope's stream (paused) and writes b"R" once ready.
- Each byte read from stdin asks for one frame: the stream is woken, the first frame
  gamescope paints is taken, the stream is paused again (gamescope paints nothing while
  it's paused) and b"F" + OUT_W*OUT_H*3 RGB bytes are written. b"N" means no frame came
  (gamescope only paints when the screen changes).
- stdin closing ends it. Exit codes: 2 no libpipewire, 3 stream not found or not
  negotiated, 4 stream error / gamescope went away.
Set BETTR_PW_DEBUG=1 to see what happens on stderr (main.py never does: no logs).
"""
import ctypes as C
import os
import struct
import sys
import threading
import time

OUT_W, OUT_H = 32, 18        # what main.py reads (same as the old screenshots)
REQ_W, REQ_H = 64, 48        # size asked of gamescope; it keeps the screen's shape
DEBUG = os.environ.get("BETTR_PW_DEBUG") == "1"

# --- SPA / PipeWire constants (spa/utils/type.h, spa/param/*.h, pipewire/stream.h) ----
SPA_TYPE_Id, SPA_TYPE_Rectangle, SPA_TYPE_Object, SPA_TYPE_Choice = 3, 10, 15, 19
SPA_CHOICE_Range = 1
SPA_TYPE_OBJECT_Format = 0x40003
SPA_PARAM_EnumFormat, SPA_PARAM_Format = 3, 4
SPA_FORMAT_mediaType, SPA_FORMAT_mediaSubtype = 1, 2
SPA_FORMAT_VIDEO_format, SPA_FORMAT_VIDEO_size = 0x20001, 0x20003
SPA_FORMAT_VIDEO_requested_size = 0x70000          # gamescope's own key (pipewire_gamescope.hpp)
SPA_MEDIA_TYPE_video, SPA_MEDIA_SUBTYPE_raw = 2, 1
SPA_VIDEO_FORMAT_BGRx = 8
SPA_CHUNK_FLAG_CORRUPTED = 1
PW_DIRECTION_INPUT = 0
PW_ID_ANY = 0xFFFFFFFF
PW_STREAM_FLAG_AUTOCONNECT, PW_STREAM_FLAG_INACTIVE, PW_STREAM_FLAG_MAP_BUFFERS = 1, 2, 4
PW_STREAM_FLAG_DONT_RECONNECT = 1 << 7
PW_STREAM_STATE_ERROR, PW_STREAM_STATE_UNCONNECTED = -1, 0
PW_STREAM_STATE_PAUSED, PW_STREAM_STATE_STREAMING = 2, 3


def log(*a):
    if DEBUG:
        print("[ambi_stream %.3f]" % time.monotonic(), *a, file=sys.stderr, flush=True)


# --- SPA pod building (the binary format PipeWire uses for formats) ---------------------
def _pod(kind, body):
    return struct.pack("<II", len(body), kind) + body + b"\0" * (-len(body) % 8)


def _id(v):
    return _pod(SPA_TYPE_Id, struct.pack("<I", v))


def _rect(w, h):
    return _pod(SPA_TYPE_Rectangle, struct.pack("<II", w, h))


def _rect_range(default, lo, hi):
    vals = b"".join(struct.pack("<II", *r) for r in (default, lo, hi))
    return _pod(SPA_TYPE_Choice, struct.pack("<IIII", SPA_CHOICE_Range, 0, 8, SPA_TYPE_Rectangle) + vals)


def _prop(key, value):
    return struct.pack("<II", key, 0) + value


def enum_format():
    """BGRx in shared memory (no modifier => gamescope uses MemFd), any size, and
    gamescope's requested_size so it paints a REQ_W x REQ_H copy instead of the full screen."""
    body = struct.pack("<II", SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat) + b"".join((
        _prop(SPA_FORMAT_mediaType, _id(SPA_MEDIA_TYPE_video)),
        _prop(SPA_FORMAT_mediaSubtype, _id(SPA_MEDIA_SUBTYPE_raw)),
        _prop(SPA_FORMAT_VIDEO_format, _id(SPA_VIDEO_FORMAT_BGRx)),
        _prop(SPA_FORMAT_VIDEO_size, _rect_range((REQ_W, REQ_H), (1, 1), (8192, 8192))),
        _prop(SPA_FORMAT_VIDEO_requested_size, _rect(REQ_W, REQ_H)),
    ))
    return _pod(SPA_TYPE_Object, body)


# --- libpipewire structs and callbacks ----------------------------------------------------
class spa_chunk(C.Structure):
    _fields_ = [("offset", C.c_uint32), ("size", C.c_uint32), ("stride", C.c_int32), ("flags", C.c_int32)]


class spa_data(C.Structure):
    _fields_ = [("type", C.c_uint32), ("flags", C.c_uint32), ("fd", C.c_int64), ("mapoffset", C.c_uint32),
                ("maxsize", C.c_uint32), ("data", C.c_void_p), ("chunk", C.POINTER(spa_chunk))]


class spa_buffer(C.Structure):
    _fields_ = [("n_metas", C.c_uint32), ("n_datas", C.c_uint32), ("metas", C.c_void_p),
                ("datas", C.POINTER(spa_data))]


class pw_buffer(C.Structure):
    _fields_ = [("buffer", C.POINTER(spa_buffer)), ("user_data", C.c_void_p), ("size", C.c_uint64),
                ("requested", C.c_uint64)]


STATE_CB = C.CFUNCTYPE(None, C.c_void_p, C.c_int, C.c_int, C.c_char_p)
PARAM_CB = C.CFUNCTYPE(None, C.c_void_p, C.c_uint32, C.c_void_p)
PROCESS_CB = C.CFUNCTYPE(None, C.c_void_p)


class pw_stream_events(C.Structure):
    _fields_ = [("version", C.c_uint32), ("destroy", C.c_void_p), ("state_changed", STATE_CB),
                ("control_info", C.c_void_p), ("io_changed", C.c_void_p), ("param_changed", PARAM_CB),
                ("add_buffer", C.c_void_p), ("remove_buffer", C.c_void_p), ("process", PROCESS_CB),
                ("drained", C.c_void_p), ("command", C.c_void_p), ("trigger_done", C.c_void_p)]


def shrink(raw, w, h, stride):
    """BGRx w x h -> OUT_W x OUT_H RGB, averaging up to 4x4 samples per cell."""
    out = bytearray(OUT_W * OUT_H * 3)
    for oy in range(OUT_H):
        y0 = oy * h // OUT_H
        y1 = max(y0 + 1, (oy + 1) * h // OUT_H)
        ys = range(y0, y1, max(1, (y1 - y0) // 4))
        for ox in range(OUT_W):
            x0 = ox * w // OUT_W
            x1 = max(x0 + 1, (ox + 1) * w // OUT_W)
            xs = range(x0, x1, max(1, (x1 - x0) // 4))
            r = g = b = n = 0
            for y in ys:
                row = y * stride
                for x in xs:
                    i = row + x * 4
                    b += raw[i]
                    g += raw[i + 1]
                    r += raw[i + 2]
                    n += 1
            o = (oy * OUT_W + ox) * 3
            out[o], out[o + 1], out[o + 2] = r // n, g // n, b // n
    return bytes(out)


class Stream:
    def __init__(self, pw):
        self.pw = pw
        self.cv = threading.Condition()
        self.state = 0
        self.error = ""
        self.negotiated = False
        self.want = False      # a frame is wanted
        self.frames = []       # (raw, w, h, stride) since the stream was woken
        self.idle = 0          # frames gamescope painted while none was wanted (should stay 0)
        self._cbs = (STATE_CB(self._on_state), PARAM_CB(self._on_param), PROCESS_CB(self._on_process))
        self.events = pw_stream_events(version=2, state_changed=self._cbs[0], param_changed=self._cbs[1],
                                       process=self._cbs[2])
        self.loop = pw.pw_thread_loop_new(b"bettr-ambi", None)
        props = pw.pw_properties_new_string(
            b'media.type=Video media.category=Capture media.role=Screen target.object=gamescope '
            b'node.name=bettr-led-ambilight node.description="BETT-R LED Ambilight" '
            b'node.dont-reconnect=true node.dont-fallback=true')
        self.stream = pw.pw_stream_new_simple(pw.pw_thread_loop_get_loop(self.loop), b"BETT-R LED Ambilight",
                                              props, C.byref(self.events), None)
        if not self.stream:
            raise OSError("pw_stream_new_simple failed")
        self.param = C.create_string_buffer(enum_format())
        params = (C.c_void_p * 1)(C.addressof(self.param))
        pw.pw_thread_loop_start(self.loop)
        pw.pw_thread_loop_lock(self.loop)
        rc = pw.pw_stream_connect(self.stream, PW_DIRECTION_INPUT, PW_ID_ANY,
                                  PW_STREAM_FLAG_AUTOCONNECT | PW_STREAM_FLAG_INACTIVE |
                                  PW_STREAM_FLAG_MAP_BUFFERS | PW_STREAM_FLAG_DONT_RECONNECT, params, 1)
        pw.pw_thread_loop_unlock(self.loop)
        if rc < 0:
            raise OSError(f"pw_stream_connect failed ({rc})")

    # Callbacks run on PipeWire's thread (holding its loop lock).
    def _on_state(self, _data, old, new, err):
        with self.cv:
            self.state = new
            self.error = (err or b"").decode(errors="replace")
            self.cv.notify_all()
        log("state", old, "->", new, self.error)

    def _on_param(self, _data, pid, param):
        if pid == SPA_PARAM_Format and param:
            size, _ = struct.unpack("<II", C.string_at(param, 8))
            with self.cv:
                self.negotiated = True
                self.cv.notify_all()
            log("format negotiated", size, "bytes")

    def _on_process(self, _data):
        pw = self.pw
        b = pw.pw_stream_dequeue_buffer(self.stream)
        if not b:
            return
        try:
            sb = C.cast(b, C.POINTER(pw_buffer)).contents.buffer.contents
            if not self.want:
                self.idle += 1
                return
            if sb.n_datas < 1:
                return
            d = sb.datas[0]
            if not d.data or not d.chunk:
                return
            ch = d.chunk.contents
            stride = ch.stride
            if ch.flags & SPA_CHUNK_FLAG_CORRUPTED or stride <= 0 or ch.size < stride:
                return
            w, h = stride // 4, ch.size // stride
            raw = C.string_at(d.data + ch.offset, stride * h)
            with self.cv:
                self.frames.append((raw, w, h, stride))
                del self.frames[:-2]
                self.cv.notify_all()
        finally:
            pw.pw_stream_queue_buffer(self.stream, b)

    def _set_active(self, on):
        self.pw.pw_thread_loop_lock(self.loop)
        try:
            self.pw.pw_stream_set_active(self.stream, bool(on))
        finally:
            self.pw.pw_thread_loop_unlock(self.loop)

    def wait_ready(self, timeout):
        """Connected to gamescope's node (paused). Negotiation may finish on first wake."""
        end = time.monotonic() + timeout
        with self.cv:
            while self.state not in (PW_STREAM_STATE_PAUSED, PW_STREAM_STATE_STREAMING):
                if self.state == PW_STREAM_STATE_ERROR or not self.cv.wait(max(0, end - time.monotonic())):
                    return False
        return True

    def broken(self):
        return self.state in (PW_STREAM_STATE_ERROR, PW_STREAM_STATE_UNCONNECTED)

    def grab(self, timeout=0.6):
        """Wake the stream, take the first frame gamescope paints, pause it again.
        Nothing is painted while paused, so that frame is always fresh. A still screen
        isn't repainted at all: then there's no frame (the last color stays)."""
        with self.cv:
            self.frames.clear()
            self.want = True
        self._set_active(True)
        try:
            with self.cv:
                end = time.monotonic() + (timeout if self.negotiated else 3.0)
                while not self.frames and not self.broken():
                    if not self.cv.wait(max(0, end - time.monotonic())):
                        break
                got = self.frames[-1] if self.frames else None
                self.want = False
        finally:
            self._set_active(False)
        return got

    def close(self):
        pw = self.pw
        pw.pw_thread_loop_lock(self.loop)
        pw.pw_stream_disconnect(self.stream)
        pw.pw_stream_destroy(self.stream)
        pw.pw_thread_loop_unlock(self.loop)
        pw.pw_thread_loop_stop(self.loop)
        pw.pw_thread_loop_destroy(self.loop)


def load_pw():
    pw = C.CDLL("libpipewire-0.3.so.0")
    vp = C.c_void_p
    sig = {
        "pw_init": (None, [vp, vp]),
        "pw_thread_loop_new": (vp, [C.c_char_p, vp]),
        "pw_thread_loop_get_loop": (vp, [vp]),
        "pw_thread_loop_start": (C.c_int, [vp]),
        "pw_thread_loop_stop": (None, [vp]),
        "pw_thread_loop_destroy": (None, [vp]),
        "pw_thread_loop_lock": (None, [vp]),
        "pw_thread_loop_unlock": (None, [vp]),
        "pw_properties_new_string": (vp, [C.c_char_p]),
        "pw_stream_new_simple": (vp, [vp, C.c_char_p, vp, vp, vp]),
        "pw_stream_connect": (C.c_int, [vp, C.c_int, C.c_uint32, C.c_int, vp, C.c_uint32]),
        "pw_stream_set_active": (C.c_int, [vp, C.c_bool]),
        "pw_stream_dequeue_buffer": (vp, [vp]),
        "pw_stream_queue_buffer": (C.c_int, [vp, vp]),
        "pw_stream_disconnect": (C.c_int, [vp]),
        "pw_stream_destroy": (None, [vp]),
    }
    for name, (res, args) in sig.items():
        f = getattr(pw, name)
        f.restype, f.argtypes = res, args
    pw.pw_init(None, None)
    return pw


def main():
    try:
        pw = load_pw()
    except (OSError, AttributeError) as e:
        log("no libpipewire:", e)
        return 2
    try:
        s = Stream(pw)
    except OSError as e:
        log(e)
        return 3
    try:
        if not s.wait_ready(5.0):
            log("never connected, state", s.state, s.error)
            return 3
        os.write(1, b"R")
        frame_bytes = OUT_W * OUT_H * 3
        while True:
            req = os.read(0, 64)
            if not req:
                return 0
            got = s.grab()
            if s.broken():
                log("stream broke:", s.state, s.error)
                return 4
            if got is None:
                if not s.negotiated:
                    log("no format negotiated with gamescope")
                    return 3
                os.write(1, b"N")
                continue
            raw, w, h, stride = got
            log(f"frame {w}x{h} stride {stride}, painted while paused so far: {s.idle}")
            px = shrink(raw, w, h, stride)
            assert len(px) == frame_bytes
            os.write(1, b"F" + px)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    finally:
        try:
            s.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
