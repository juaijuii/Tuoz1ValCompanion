"""自动更新的测试：版本比较、验签、签名清单的检查。直接运行：python tests/test_update.py
加 --manifest 文件：另外检查这份签名清单（发版流程里用来确认刚签出来的清单插件认）。
要签名的那几项需要 cryptography，没装就跳过。"""
from __future__ import annotations
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tuoz1_val_companion as plugin      # noqa: E402


def test_versions():
    assert plugin.parse_version("v1.2.3") == (1, 2, 3) and plugin.parse_version("") == (0,)
    assert plugin._newer("0.2.1", "0.2.0") and plugin._newer("1.0", "0.9.9") and plugin._newer("0.10.0", "0.9.0")
    assert not plugin._newer("0.2.0", "0.2.0") and not plugin._newer("0.1.9", "0.2.0") and not plugin._newer("", "0.1.0")


def test_public_key_is_set():
    assert plugin.RELEASE_PUBKEY_N.bit_length() >= 3000, "插件里还没有公钥：跑 tools/new_signing_key.py"
    assert plugin.release_message("1.2.3", 10, "ab" * 32) == ("tuoz1-val-release|1.2.3|10|" + "ab" * 32).encode()


def test_garbage_is_rejected():
    good_shape = {"version": "9.9.9", "size": 1000, "sha256": "ab" * 32, "sig": "12" * 384}
    assert plugin.checked_manifest(good_shape) is None                  # 样子对、签名是瞎写的
    for bad in (None, [], {}, {"version": "9.9.9"}, dict(good_shape, size=0), dict(good_shape, sha256="xyz"),
                dict(good_shape, version="../../evil"), dict(good_shape, sig="不是十六进制")):
        assert plugin.checked_manifest(bad) is None
    assert not plugin.verify_signed(b"x", "") and not plugin.verify_signed(b"x", "00") and not plugin.verify_signed(b"x", "ff" * 2000)


def test_sign_and_verify_with_a_throwaway_key():
    """用一把临时密钥走一遍「签名 → 验签」，再确认改掉任何一处都验不过"""
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
    except ImportError:
        print("   （没装 cryptography，跳过）")
        return
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    real_n = plugin.RELEASE_PUBKEY_N
    plugin.RELEASE_PUBKEY_N = key.public_key().public_numbers().n
    try:
        data = b"MZ" + os.urandom(5000)
        sha = hashlib.sha256(data).hexdigest()
        sig = key.sign(plugin.release_message("0.9.0", len(data), sha), padding.PKCS1v15(), hashes.SHA256()).hex()
        man = {"version": "0.9.0", "size": len(data), "sha256": sha, "sig": sig}
        assert plugin.checked_manifest(dict(man)) == man
        assert plugin.checked_manifest(dict(man, version="v0.9.0")) == man          # 带不带 v 都认
        assert plugin.checked_manifest(dict(man, version="0.9.1")) is None          # 改版本号
        assert plugin.checked_manifest(dict(man, size=len(data) + 1)) is None       # 改大小
        assert plugin.checked_manifest(dict(man, sha256="cd" * 32)) is None         # 换文件
        other = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        forged = other.sign(plugin.release_message("0.9.0", len(data), sha), padding.PKCS1v15(), hashes.SHA256()).hex()
        assert plugin.checked_manifest(dict(man, sig=forged)) is None               # 别人的密钥签的
        plugin.RELEASE_PUBKEY_N = real_n
        assert plugin.checked_manifest(dict(man)) is None                           # 临时密钥签的，正式公钥不认
    finally:
        plugin.RELEASE_PUBKEY_N = real_n


def test_update_through_the_bot():
    """连不上 GitHub 时改问机器人：清单照样要验签，下载带令牌，下来的文件和清单对不上就不要"""
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
    except ImportError:
        print("   （没装 cryptography，跳过）")
        return
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    data = b"MZ" + os.urandom(20000)
    sha = hashlib.sha256(data).hexdigest()
    sig = key.sign(plugin.release_message("0.9.0", len(data), sha), padding.PKCS1v15(), hashes.SHA256()).hex()
    state = {"body": {"ok": True, "version": "0.9.0", "size": len(data), "sha256": sha, "sig": sig,
                      "path": "/api/companion/download/Tuoz1ValCompanion-0.9.0.exe"}, "file": data, "auth": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state["auth"].append(self.headers.get("Authorization"))
            out = json.dumps(state["body"]).encode() if self.path == "/api/companion/release" else state["file"]
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bot = plugin.Bot("http://127.0.0.1:%d" % server.server_address[1], "my-token")
    real_n = plugin.RELEASE_PUBKEY_N
    plugin.RELEASE_PUBKEY_N = key.public_key().public_numbers().n
    dest = os.path.join(tempfile.mkdtemp(prefix="valplugin_"), "new.exe")
    try:
        man = plugin.release_from_bot(bot)
        assert man["version"] == "0.9.0" and man["url"].endswith("/api/companion/download/Tuoz1ValCompanion-0.9.0.exe")
        plugin.download_release(man, dest)
        with open(dest, "rb") as f:
            assert f.read() == data
        assert state["auth"] == ["Bearer my-token", "Bearer my-token"]
        state["file"] = data[:-1] + bytes([data[-1] ^ 1])               # 机器人（或者冒充它的人）给了个改过的文件
        try:
            plugin.download_release(man, dest)
            raise AssertionError("改过的文件没被拒绝")
        except RuntimeError:
            pass
        state["body"] = dict(state["body"], version="0.9.9")            # 改清单里的版本号：签名就对不上了
        try:
            plugin.release_from_bot(bot)
            raise AssertionError("改过的清单没被拒绝")
        except RuntimeError:
            pass
        state["body"] = dict(state["body"], version="0.9.0", path="/../../evil.exe")
        try:
            plugin.release_from_bot(bot)
            raise AssertionError("奇怪的下载路径没被拒绝")
        except RuntimeError:
            pass
        state["body"] = {"ok": False, "error": "no_release"}
        assert plugin.release_from_bot(bot) is None
    finally:
        plugin.RELEASE_PUBKEY_N = real_n
        server.shutdown()


def test_bot_connection_prefers_ipv4():
    """机器人的域名有 IPv4 和 IPv6 两条记录、IPv6 不通时：先连 IPv4，不在 IPv6 上干等"""
    import socket
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    real = socket.getaddrinfo
    order = []

    def fake(host, p, *args, **kwargs):
        if host != "bot.test":
            return real(host, p, *args, **kwargs)
        # 系统给的顺序：IPv6 在前（一个连不通的地址），IPv4 在后
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", p, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]
    real_connect = socket.socket.connect

    def spy(sock, address):
        order.append(sock.family)
        return real_connect(sock, address)
    socket.getaddrinfo, socket.socket.connect = fake, spy
    try:
        started = time.time()
        status, data = plugin.Bot("http://bot.test:%d" % port, "t").call("GET", "/", timeout=10)
        assert status == 200 and data == {"ok": True}, (status, data)
        assert order[0] == socket.AF_INET, "第一个连的不是 IPv4"
        assert time.time() - started < 3, "在连不通的地址上等了太久"
    finally:
        socket.getaddrinfo, socket.socket.connect = real, real_connect
        server.shutdown()
    assert plugin.DEFAULT_SERVER.startswith("http"), "机器人地址还是空的"


def test_starts_on_a_console_that_cannot_print_chinese():
    """英文系统上输出被接走时（发版打包机就是这样）控制台编码是 cp1252，印中文不能让程序直接退出"""
    import subprocess
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tuoz1_val_companion.py")
    env = dict(os.environ, PYTHONIOENCODING="cp1252")
    done = subprocess.run([sys.executable, script, "--help"], env=env, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr.decode("ascii", "replace")[-400:]
    assert b"--check" in done.stdout


def check_manifest_file(path: str) -> None:
    with open(path, "r", encoding="utf-8") as f:
        man = plugin.checked_manifest(json.load(f))
    assert man is not None, "这份签名清单插件不认"
    assert man["version"] == plugin.VERSION, (man["version"], plugin.VERSION)
    exe = path[:-len(".sig.json")]
    with open(exe, "rb") as f:
        data = f.read()
    assert len(data) == man["size"] and hashlib.sha256(data).hexdigest() == man["sha256"], "清单和 exe 对不上"
    print("ok 签名清单和 exe 对得上，插件认这个签名（v%s）" % man["version"])


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    if "--manifest" in sys.argv:
        check_manifest_file(sys.argv[sys.argv.index("--manifest") + 1])
