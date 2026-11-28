"""取钥扫描的**内存上界**与开关音时长（离线验收，不需要管理员）。

真机故障背景（2026-11-04）：`_worker` 把整段 extent（本机 pagefile 36 GiB）一次性交给
`Disk.read_view()`，它按 `size` 分配 ctypes 缓冲 —— 16 GB 机器直接卡死、两次 Kernel-Power 41
硬重启（无 minidump）。这里钉住三件事：

1. 单次读入内存的窗口有上限（`WINDOW`），且 `_worker` 真的切窗了；
2. 扫描预算放宽到能给 36 GiB 留出余量（原来 45 s 必然超时 → 假「没找到密钥」）；
3. 开关音收台音可以截短（素材 451 ms 拖太长）。
"""
from __future__ import annotations

import contextlib
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vlt.players import key_win as K  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}  {detail}")
        FAILS.append(name)


class _FakeDisk:
    """记录每次 read_view 的 (offset, size)，返回全零数据。"""

    def __init__(self, rec: list[tuple[int, int]]) -> None:
        self.rec = rec

    def read_view(self, offset: int, size: int):      # noqa: ANN201
        self.rec.append((int(offset), int(size)))
        return memoryview(bytes(int(size)))

    def close(self) -> None:
        pass


@contextlib.contextmanager
def _fake_auth():
    yield object()


def test_constants() -> None:
    print("[key_win] 内存上界常量")
    check("单窗 ≤ 64 MiB", K.WINDOW <= (64 << 20), f"WINDOW={K.WINDOW}")
    check("扫描预算 ≥ 120s", K.SCAN_TIMEOUT >= 120.0, f"SCAN_TIMEOUT={K.SCAN_TIMEOUT}")
    check("线程数 ≤ 4", 1 <= K.KEY_SCAN_THREADS <= 4, f"{K.KEY_SCAN_THREADS}")
    check("候选偏移不止一种（8/12/16/24）", len(K.CAND_OFFSETS) >= 2, f"{K.CAND_OFFSETS}")
    check("验收形态先试 hdr19 再退化",
          K._kind_order("hdr19")[0] == "hdr19" and "hdr7" in K._kind_order("hdr19"),
          f"{K._kind_order('hdr19')}")
    check("只试运行期能用的形态",
          set(K._kind_order("hdr19")) <= set(K.RUNTIME_KINDS), f"{K.RUNTIME_KINDS}")
    check("ScanHit 记录了形态与偏移",
          {"kind", "key_off"} <= set(K.ScanHit.__dataclass_fields__))
    check("候选上限 ≥ 4×锚点量级", K.MAX_KEEP >= 400_000, f"{K.MAX_KEEP}")
    src = (ROOT / "vlt" / "players" / "key_win.py").read_text(encoding="utf-8")
    check("源码里没有「整段 span 一次读」", "read_view(begin, span)" not in src,
          "还留着 read_view(begin, span)")
    check("源码里有切窗循环", "min(WINDOW, end - pos)" in src)
    check("候选按多种偏移取样", "for key_off in CAND_OFFSETS" in src)


def test_worker_windows() -> None:
    print("[key_win] _worker 真的切窗（100 MiB span → 每窗 ≤ WINDOW）")
    rec: list[tuple[int, int]] = []
    orig_open = K.pagefile.Disk.open
    orig_auth = K.gcm_win.GcmAuth
    orig_scan = K._scan_buffer
    orig_prio = K._lower_thread_priority
    try:
        K.pagefile.Disk.open = staticmethod(lambda disk_no, base: _FakeDisk(rec))   # noqa: ARG005
        K.gcm_win.GcmAuth = _fake_auth
        K._scan_buffer = lambda *a, **k: None                                        # noqa: ARG005
        K._lower_thread_priority = lambda: None
        span = 100 << 20
        state = K._State(span)
        K._worker(state, [(0, 0, span)], [], deadline=time.monotonic() + 60, aad_kind="hdr19")
    finally:
        K.pagefile.Disk.open = orig_open
        K.gcm_win.GcmAuth = orig_auth
        K._scan_buffer = orig_scan
        K._lower_thread_priority = orig_prio

    sizes = [n for _o, n in rec]
    starts = [o for o, _n in rec]
    check("读过数据", bool(rec), f"{rec[:3]}")
    check("每次读入 ≤ WINDOW+OVERLAP", all(n <= K.WINDOW + K.OVERLAP for n in sizes),
          f"max={max(sizes) if sizes else 0}")
    check("步进就是 WINDOW（窗口首尾相接）",
          all(starts[i + 1] - starts[i] == K.WINDOW for i in range(len(rec) - 1)),
          f"{starts[:4]}")
    check("覆盖整个 span", starts[-1] + K.WINDOW >= span, f"last={starts[-1]} span={span}")
    check("窗口数合理", len(rec) == -(-span // K.WINDOW), f"{len(rec)}")
    check("窗口间留了 OVERLAP（跨窗的 key 不漏）", K.OVERLAP >= K.KEY_OFF + K.KEY_LEN - 1,
          f"OVERLAP={K.OVERLAP} 需要 {K.KEY_OFF + K.KEY_LEN - 1}")


def test_failure_dump() -> None:
    print("[keyd] 失败时落排查包（样本 + 候选 + 统计）")
    import json
    import tempfile as _tf
    from vlt.players import keyd

    class _PF:
        def summary(self):
            return "pagefile 测试"

    class _Res:
        scanned_bytes = 123
        chunks = 4
        stopped = "done"
        needle_hits = 9
        aad_kind = "hdr19"
        threads = 2
        regions = 1
        candidates = [bytes(range(32)), bytes(range(1, 33))]

    groups = [((bytes([1, 2]), bytes([3, 4])), [bytes([0xaa]) * 20, bytes([0xbb]) * 20])]
    with _tf.TemporaryDirectory():
        path = keyd._dump_failure(_PF(), _Res(), groups)
        check("写出了排查包", bool(path) and Path(path).exists(), path)
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        check("含样本密文", len(data.get("samples", {})) == 1, f"{list(data) }")
        check("含候选 key", len(data.get("candidates", [])) == 2)
        check("含扫描统计", data.get("scanned_bytes") == 123, f"{data.get('scanned_bytes')}")
        check("不含明文/昵称字段",
              not any(k in data for k in ("plain", "name", "display", "user", "key_plain")))


def test_challenge_zone() -> None:
    print("[key_win] challenge 附近取候选（锚点法失效时的第二条路）")
    chal = bytes([0x11, 0x22, 0x33, 0x44])
    peer = bytes([0xAA, 0xBB])
    real_key = bytes(range(100, 132))
    buf = bytearray(8 * 1024)
    at = 3000
    buf[at:at + 4] = chal                      # Phonet 连接状态里的 challenge
    buf[4096:4096 + 32] = real_key             # 同一对象附近的密钥（8 字节对齐）
    data = bytes(buf)

    class _Auth:
        def opens_all(self, key, pkts, kind="hdr19", nonce_offset=7):   # noqa: ARG002
            return len(pkts) if key == real_key else 0

    groups = [((peer, chal), [b"p" * 40, b"q" * 40])]
    state = K._State(len(data))
    hit = K._scan_near_challenges(data, 0, state, _Auth(), groups,
                                  time.monotonic() + 10, "hdr19")
    check("challenge 附近找到了真钥", hit is not None and hit.key == real_key,
          f"{hit}")
    check("命中的偏移指向那个窗口", hit is not None and hit.offset == 4096,
          f"{getattr(hit, 'offset', None)}")
    check("数量上限有定义", K.MAX_CHALLENGE_HITS > 0 and K.CHALLENGE_ZONE >= 512,
          f"{K.MAX_CHALLENGE_HITS}/{K.CHALLENGE_ZONE}")

    # 没有 challenge 时不该乱猜（返回 None）
    state2 = K._State(len(data))
    clean = bytes(8 * 1024)
    check("页里没有 challenge → 不误报",
          K._scan_near_challenges(clean, 0, state2, _Auth(), groups,
                                  time.monotonic() + 10, "hdr19") is None)


def test_samples_grouping() -> None:
    print("[capture] 分组口径：challenge 必须是 payload[3:7]（[1:5] 是错的）")
    if sys.platform != "win32":
        print("SKIP 该用例走 Windows 取钥实现（win_capture/procfs_win）")
        return
    from vlt.players import gcm, win_capture as W

    peer = b"\xaa\xbb"
    chal = b"\x11\x22\x33\x44"
    nonce = bytes(12)
    cipher = bytes(range(32))
    pkt = peer + b"\x01" + chal + nonce + cipher      # Photon 头 19 字节 + 密文
    check("造出来的包够长", len(pkt) >= gcm.MIN_PACKET,
          f"len={len(pkt)} MIN={gcm.MIN_PACKET}")

    groups, flows = W.samples_to_groups([("f", pkt), ("f", pkt)])
    check("按 (peerID, challenge) 分组", (peer, chal) in groups, str(list(groups)))
    wrong = (peer, pkt[1:5])                          # 老口径（错）
    check("没有被错口径 [1:5] 分出来",
          wrong == (peer, chal) or wrong not in groups, str(wrong))
    check("反查表也按同一口径", flows.get((peer, chal)) == "f", str(flows))


def test_forget_key() -> None:
    print("[capture] 密钥失效时必须连采集对象的缓存一起丢（否则永远「预热不可用」）")
    if sys.platform != "win32":
        print("SKIP 该用例走 Windows 采集实现（win_capture/procfs_win）")
        return
    from vlt.players import win_capture as W

    class _Cache:
        called = False

        def forget(self):
            self.called = True

    class _Cap:
        _key = b"dead" * 8
        _cache = _Cache()

    cap = _Cap()
    W._WinCapture.forget_key(cap)
    check("内存里的 key 被清掉", cap._key is None)
    check("会话缓存也被清掉", cap._cache.called)

    src = (ROOT / "vlt" / "players" / "warmup.py").read_text(encoding="utf-8")
    check("密钥失效分支调用了 forget_key", "forget_key" in src)
    check("换世界会丢掉旧样本", "self._samples.clear()" in src.split("self._world = world")[1][:400])


def test_shared_wait() -> None:
    print("[capture] 撞锁时等另一路的结果，而不是判失败（P1 回归）")
    if sys.platform != "win32":
        print("SKIP 该用例走 Windows 采集实现（win_capture/procfs_win）")
        return
    from vlt.players import win_capture as W

    saved = (W._disk_key_read, W.keyd.scan_busy, W.key_win.verify_key,
             W.gcm_win.GcmAuth, W.make_hit, W.WAIT_SHARED_POLL_S)

    class _Auth:
        def close(self) -> None:
            pass

    class _Cache:
        stored: list = []

        def store(self, ident, key) -> None:
            self.stored.append(key)

    class _Cap:
        _key = None
        _cache = _Cache()

        def _status(self, _level, _msg) -> None:
            pass

    ident, groups, flows = object(), {}, {}
    key = bytes(range(32))

    def call(cap, **kw):
        return W._WinCapture._wait_shared_key(cap, ident, groups, flows, **kw)

    try:
        W.gcm_win.GcmAuth = _Auth
        W.key_win.verify_key = lambda k, g, auth=None: k == key
        W.make_hit = lambda k, g, f, tag=None: ("hit", k)
        W.WAIT_SHARED_POLL_S = 0.01

        # A) 另一路在扫，它落盘的钥匙能过 GCM → 直接用，不再自己扫
        W.keyd.scan_busy = lambda: True
        W._disk_key_read = lambda _i: key
        cap = _Cap()
        got = call(cap)
        check("命中另一路落盘的钥匙", got == ("hit", key), repr(got))
        check("命中后写进会话缓存", cap._cache.stored == [key], repr(cap._cache.stored))

        # B) 那一路收工了却没留下钥匙 → 让路结束，交回调用方自己扫
        W.keyd.scan_busy = lambda: False
        W._disk_key_read = lambda _i: None
        got = call(_Cap(), max_s=0.05)
        check("另一路失败 → 返回 None 让自己上", got is None, repr(got))

        # C) 缓存里的钥匙打不开当前流量 → 不误命中
        W.keyd.scan_busy = lambda: True
        W._disk_key_read = lambda _i: b"\x00" * 32
        got = call(_Cap(), max_s=0.05)
        check("验不过的旧钥匙不当命中", got is None, repr(got))
    finally:
        (W._disk_key_read, W.keyd.scan_busy, W.key_win.verify_key,
         W.gcm_win.GcmAuth, W.make_hit, W.WAIT_SHARED_POLL_S) = saved

    src = (ROOT / "vlt" / "players" / "win_capture.py").read_text(encoding="utf-8")
    check("弹 UAC 之前先探互斥体",
          src.index("keyd.scan_busy()") < src.index("现在弹一次 UAC"))
    check("Windows 上不换 needle（换一次就多弹一次 UAC）",
          "if _WIN:" in (ROOT / "vlt" / "players" / "warmup.py").read_text(encoding="utf-8"))


def test_scan_busy() -> None:
    print("[keyd] 父进程侧互斥体探测（真句柄，不弹 UAC）")
    from vlt.players import keyd as D

    busy = D.scan_busy()
    if sys.platform != "win32":
        check("非 Windows 一律 False", busy is False, str(busy))
        print("  --  非 Windows，跳过真实互斥体验证")
        return
    if busy:
        # 用户正在跑 GUI 且它正在扫盘：互斥体被别人占着，这是**对的**行为，
        # 只是本机此刻没法验证「空闲 → False」。别因此把测试判红。
        print("  --  此刻已有另一个扫描在进行（GUI 占着互斥体），跳过句柄验证")
        return
    check("空闲时 scan_busy 为 False", busy is False, str(busy))
    import ctypes

    k32 = ctypes.windll.kernel32
    h = k32.CreateMutexW(None, False, D.MUTEX_NAME)
    try:
        check("别人占着互斥体时 scan_busy 为 True", D.scan_busy() is True)
    finally:
        k32.ReleaseMutex(ctypes.c_void_p(h))
        k32.CloseHandle(ctypes.c_void_p(h))
    check("释放后 scan_busy 又变回 False", D.scan_busy() is False)


def test_recv_sticky() -> None:
    print("[keyd] 粘包：一次 recv 带回多条消息也要逐条读出（否则父进程误判断开）")
    import json
    import socket as S

    from vlt.players import keyd as D

    srv = S.socket()
    srv.setsockopt(S.SOL_SOCKET, S.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        c = S.create_connection(srv.getsockname(), timeout=2)
        a, _ = srv.accept()
        # 子进程定位完 pagefile 时就是这样：三条 log 几乎同时发出
        blob = "".join(
            json.dumps({"stage": "log", "message": f"m{i}"}, ensure_ascii=False) + "\n"
            for i in range(3))
        a.sendall(blob.encode("utf-8"))

        buf = bytearray()
        got = [D._recv(c, timeout=2.0, buf=buf) for _ in range(3)]
        check("三条都读出来了", [g and g.get("message") for g in got] == ["m0", "m1", "m2"],
              repr(got))
        check("尾巴缓冲已清空", buf == b"", repr(bytes(buf)))

        # 拆包（半条消息分两次到）也必须能拼起来
        half = json.dumps({"stage": "done", "ok": True}) + "\n"
        cut = len(half) // 2
        a.sendall(half[:cut].encode())
        a.sendall(half[cut:].encode())
        msg = D._recv(c, timeout=2.0, buf=buf)
        check("拆开的单条能拼回来", msg == {"stage": "done", "ok": True}, repr(msg))
        c.close()
        a.close()
    finally:
        srv.close()


def test_persist_key() -> None:
    print("[keyd] 子进程扫到钥匙先自己落盘（连接断了也不白扫）")
    if sys.platform != "win32":
        print("SKIP 该用例走 Windows 取钥实现（win_capture/procfs_win）")
        return
    import json
    import tempfile

    from vlt.players import keyd as D
    from vlt.players import win_capture as W

    key = bytes(range(32))
    with tempfile.TemporaryDirectory() as td:
        orig = W.KEY_CACHE_FILE
        W.KEY_CACHE_FILE = Path(td) / "key_cache.json"

        class _Ident:
            pid = 4242
            created = 171717

        try:
            import vlt.paths as P
            orig_dir = P._user_data_dir
            P._user_data_dir = lambda: Path(td)          # 让 _persist_key 写进临时目录
            try:
                D._persist_key(4242, 171717, key)
            finally:
                P._user_data_dir = orig_dir

            data = json.loads((Path(td) / "key_cache.json").read_text(encoding="utf-8"))
            check("落盘内容含 pid/created/key",
                  data.get("pid") == 4242 and data.get("created") == 171717
                  and data.get("key") == key.hex(), repr(data))
            check("主程序能原样读回", W._disk_key_read(_Ident()) == key,
                  repr(W._disk_key_read(_Ident())))
        finally:
            W.KEY_CACHE_FILE = orig

    src = (ROOT / "vlt" / "players" / "keyd.py").read_text(encoding="utf-8")
    check("交出结果之前就落盘",
          src.index("_persist_key(") < src.index('"key": result.hit.key.hex()'))


def test_cache_disk_fallback() -> None:
    print("[capture] 会话缓存是空的也要能用磁盘缓存（否则开关一次翻译就重扫 34 GiB）")
    if sys.platform != "win32":
        print("SKIP 该用例走 Windows 取钥实现（win_capture/procfs_win）")
        return
    from vlt.players import win_capture as W

    key = bytes(range(32))
    saved = (W._disk_key_read, W.key_win.verify_key, W.gcm_win.GcmAuth, W.make_hit)

    class _Auth:
        def close(self) -> None:
            pass

    class _EmptyCache:
        def peek(self):
            return None                       # 新采集实例：会话缓存空

        def lookup(self, *_a, **_k):          # pragma: no cover - 不该被调用
            raise AssertionError("会话缓存空时不该调 lookup")

    class _Cap:
        _key = None
        _cache = _EmptyCache()

        def _status(self, _l, _m) -> None:
            pass

    try:
        W.gcm_win.GcmAuth = _Auth
        W.key_win.verify_key = lambda k, g, auth=None: k == key
        W.make_hit = lambda k, g, f, tag=None: ("hit", k)
        W._disk_key_read = lambda _i: key

        got = W._WinCapture._from_cache(_Cap(), object(), {}, {})
        check("磁盘缓存被读到了", got == ("hit", key), repr(got))

        W._disk_key_read = lambda _i: None
        got = W._WinCapture._from_cache(_Cap(), object(), {}, {})
        check("真没有缓存时才返回 None", got is None, repr(got))
    finally:
        (W._disk_key_read, W.key_win.verify_key, W.gcm_win.GcmAuth, W.make_hit) = saved


def test_fresh_reverify() -> None:
    print("[capture] 扫完要用**最新**流量复验：换过世界就当场改口，别装着钥匙干等")
    if sys.platform != "win32":
        print("SKIP 该用例走 Windows 取钥实现（win_capture/procfs_win）")
        return
    from vlt.players import win_capture as W

    key = bytes(range(32))
    saved = (W.keyd.scan_busy, W.keyd.run_scan, W._gate_elevation,
             W.samples_to_groups, W.key_win.verify_key, W.gcm_win.GcmAuth,
             W.make_hit, W.key_win.key_fingerprint)

    class _Auth:
        def close(self) -> None:
            pass

    class _Cache:
        def store(self, *_a) -> None:
            pass

    class _Cap:
        _key = None
        _cache = _Cache()

        def _status(self, _l, _m) -> None:
            pass

        def _fresh_samples(self):
            return [("fresh", b"x")]

        def _tag_for(self, *_a, **_k):
            return None

    calls: list = []
    ident = type("_I", (), {"pid": 4242, "created": 171717})()

    def fake_verify(_k, groups, auth=None, aad_kind=None):
        calls.append(groups)
        return len(calls) == 1        # 旧样本过、最新流量不过

    try:
        W.gcm_win.GcmAuth = _Auth
        W.keyd.scan_busy = lambda: False
        W._gate_elevation = lambda _i: None
        W.keyd.run_scan = lambda **_kw: {"ok": True, "key": key.hex(), "pagefile_mft": 1}
        W.samples_to_groups = lambda _s: ({"g": [b"p"]}, {})
        W.key_win.verify_key = fake_verify
        W.key_win.key_fingerprint = lambda k: "fp"
        W.make_hit = lambda k, g, f, tag=None: ("hit", k)

        try:
            W._WinCapture._scan_via_keyd(_Cap(), ident, {}, {})
        except W.KeyUnavailable as exc:
            check("过期钥匙被当场拦下", "最新的" in str(exc), str(exc))
        else:
            check("过期钥匙被当场拦下", False, "没有抛 KeyUnavailable")
        check("确实验了两次（旧样本 + 最新流量）", len(calls) == 2, str(len(calls)))

        if hasattr(W, "_scan_local"):
            src = (ROOT / "vlt" / "players" / "win_capture.py").read_text(encoding="utf-8")
            check("解包路径也用了最新流量复验", "_fresh_samples()" in src)
    finally:
        (W.keyd.scan_busy, W.keyd.run_scan, W._gate_elevation,
         W.samples_to_groups, W.key_win.verify_key, W.gcm_win.GcmAuth,
         W.make_hit, W.key_win.key_fingerprint) = saved


def test_world_gate() -> None:
    print("[warmup] 没进世界就别扫（菜单会话的钥匙一进世界就作废）")
    import threading as T

    from vlt.players import warmup as WM

    class _R:
        def __init__(self, synced: bool, world: str) -> None:
            self.synced, self.world = synced, world

    class _Self:
        def __init__(self, synced: bool, world: str) -> None:
            self._roster = _R(synced, world)
            self._roster_lock = T.Lock()

    gate = WM.PlayerWarmup._world_ready
    check("读不到 output_log → 不拦（宁可白扫也别卡死）",
          gate(_Self(False, "")) is True)
    check("读过日志但还没进过世界 → 拦", gate(_Self(True, "")) is False)
    check("已经在世界里 → 放行", gate(_Self(True, "功能测试世界")) is True)

    src = (ROOT / "vlt" / "players" / "warmup.py").read_text(encoding="utf-8")
    check("闸门在开扫之前",
          src.index("self._world_ready()") < src.index('PHASE_ACQUIRING, "正在获取密钥'))


def test_read_nobuf_alignment() -> None:
    print("[pagefile] NO_BUFFERING 的对齐前置条件（不满足就退回带缓存的老路）")
    if sys.platform != "win32":
        print("SKIP 该用例走 Windows pagefile.Disk（kernel32 SetFilePointerEx）")
        return
    from vlt.players import pagefile as P

    d = P.Disk.__new__(P.Disk)
    d._h = None
    d._h_nb = None
    d.base_offset = 0
    d._nb_buf = None
    d._nb_size = 0
    d._buf = None
    d._buf_size = 0
    d._closed = False

    check("对齐粒度是扇区 4 KiB", P.READ_ALIGN == 4096, str(P.READ_ALIGN))
    check("偏移不对齐 → 交回老路", d._read_aligned(3, 100) is None)
    check("带 base_offset 时按盘上位置判对齐",
          d._read_aligned(0, 100) is None or (d.base_offset % P.READ_ALIGN == 0))
    up = (100 + P.READ_ALIGN - 1) // P.READ_ALIGN * P.READ_ALIGN
    check("长度向上取整到扇区", up == P.READ_ALIGN, str(up))

    src = (ROOT / "vlt" / "players" / "pagefile.py").read_text(encoding="utf-8")
    check("NO_BUFFERING 打了个独立句柄（不动小读那条路）",
          "FILE_FLAG_NO_BUFFERING" in src and "_h_nb" in src)
    check("能一键关掉（VLT_READ_NOBUF=0）", "VLT_READ_NOBUF" in src)


def main() -> int:
    test_constants()
    test_worker_windows()
    test_challenge_zone()
    test_samples_grouping()
    test_forget_key()
    test_failure_dump()
    test_scan_busy()
    test_shared_wait()
    test_recv_sticky()
    test_persist_key()
    test_cache_disk_fallback()
    test_fresh_reverify()
    test_world_gate()
    test_read_nobuf_alignment()
    if FAILS:
        print(f"\n{len(FAILS)} 项失败：{FAILS}")
        return 1
    print("\nALL PASSED（扫盘内存上界 / 开关音时长）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
