"""真刀真枪测一次自动更新：旧版 exe 从本机的假「GitHub」下载新版、验签、换掉自己、重新启动。
    python tests/run_update_demo.py
要先装 pyinstaller 和 cryptography，并且本机有签名私钥（%USERPROFILE%\\.tuoz1bot\\val_release_private_key.pem）。
做两件事：
  1. 给的安装包被改过一个字节 → 旧版拒绝更新、原样继续跑
  2. 给的是正经签过名的新版 → 旧版换成新版并启动，新版删掉 .old 文件
注意：结束时会把所有叫 Tuoz1ValCompanion.exe 的进程都关掉，别在自己开着插件的时候跑。"""
from __future__ import annotations
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import tuoz1_val_companion as plugin      # noqa: E402

KEY = Path.home() / ".tuoz1bot" / "val_release_private_key.pem"
NAME = plugin.UPDATE_ASSET


def run(args, **kwargs):
    result = subprocess.run(args, capture_output=True, **kwargs)
    if result.returncode != 0:
        raise SystemExit("命令失败：%s\n%s" % (args, (result.stdout + result.stderr).decode("utf-8", "replace")[-1500:]))
    return result


def build(source: Path, work: Path) -> Path:
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console", "--name",
         NAME[:-4], "--distpath", str(work / "dist"), "--workpath", str(work / "work"), "--specpath", str(work),
         str(source)])
    return work / "dist" / NAME


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def kill_all() -> None:
    subprocess.run(["taskkill", "/IM", NAME, "/F", "/T"], capture_output=True)
    time.sleep(1)


def serve(files: dict):
    """files: {路径: 文件}，可以随时换"""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = files.get(self.path.split("?")[0])
            if not path:
                self.send_response(404)
                self.end_headers()
                return
            data = Path(path).read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def start_old(app: Path, base: str, config: Path):
    env = dict(os.environ, VALPLUGIN_UPDATE_BASE=base, VALPLUGIN_SAME_CONSOLE="1", VALPLUGIN_CONFIG_DIR=str(config),
               VALPLUGIN_LOCKFILE=str(config / "no-lockfile"), VALPLUGIN_TICK="0.5")
    return subprocess.Popen([str(app), "--server", "http://127.0.0.1:1", "--token", "demo"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)


def wait_for(check, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    if not KEY.exists():
        print("没有签名私钥，测不了")
        return 1
    temp = Path(tempfile.mkdtemp(prefix="valplugin_update_"))
    current = plugin.VERSION
    newer = ".".join(str(n) for n in plugin.parse_version(current)[:2]) + "." + str(plugin.parse_version(current)[2] + 1)
    print("打包旧版 v%s 和新版 v%s（各要半分钟）……" % (current, newer))
    old_exe = build(ROOT / "tuoz1_val_companion.py", temp / "old")
    source = temp / "newsrc" / "tuoz1_val_companion.py"
    source.parent.mkdir()
    text = (ROOT / "tuoz1_val_companion.py").read_text(encoding="utf-8")
    text, count = re.subn(r'^VERSION = "[^"]+"', 'VERSION = "%s"' % newer, text, flags=re.M)
    assert count == 1
    source.write_text(text, encoding="utf-8")
    new_exe = build(source, temp / "new")
    run([sys.executable, str(ROOT / "tools" / "sign_release.py"), "--exe", str(new_exe), "--key", str(KEY), "--version", newer])
    manifest = new_exe.with_name(NAME + ".sig.json")
    tampered = temp / "tampered.exe"
    data = bytearray(new_exe.read_bytes())
    data[len(data) // 2] ^= 0x01
    tampered.write_bytes(bytes(data))

    files = {"/releases/latest/download/" + NAME + ".sig.json": manifest}
    exe_url = "/releases/download/v%s/%s" % (newer, NAME)
    server = serve(files)
    base = "http://127.0.0.1:%d" % server.server_address[1]
    app = temp / "app" / NAME
    app.parent.mkdir()
    config = temp / "config"
    config.mkdir()
    log = config / "companion.log"
    kill_all()
    try:
        # 1. 安装包被改过
        shutil.copy2(old_exe, app)
        files[exe_url] = tampered
        proc = start_old(app, base, config)
        assert wait_for(lambda: log.exists() and "更新没成功" in log.read_text(encoding="utf-8"), 40), "旧版没有拒绝被改过的安装包"
        assert wait_for(lambda: "插件已启动（v%s）" % current in log.read_text(encoding="utf-8"), 20), "拒绝之后旧版没有继续跑"
        assert sha(app) == sha(old_exe) and proc.poll() is None
        assert not app.with_name(NAME[:-4] + ".new.exe").exists()
        print("ok 被改过一个字节的安装包：拒绝更新，旧版原样继续跑")
        kill_all()

        # 2. 正经签过名的新版
        log.unlink()
        shutil.copy2(old_exe, app)
        files[exe_url] = new_exe
        proc = start_old(app, base, config)
        assert wait_for(lambda: log.exists() and "已更新到 v%s" % newer in log.read_text(encoding="utf-8"), 60), "旧版没有更新"
        assert wait_for(lambda: "插件已启动（v%s）" % newer in log.read_text(encoding="utf-8"), 40), "新版没有启动起来"
        assert sha(app) == sha(new_exe), "exe 没有换成新版"
        assert wait_for(lambda: proc.poll() is not None, 15), "旧版进程没有退出"
        assert wait_for(lambda: not app.with_name(NAME[:-4] + ".old.exe").exists(), 15), "新版没有删掉 .old 文件"
        text = log.read_text(encoding="utf-8")
        assert text.count("已更新到") == 1, "新版启动后又更新了一遍"
        print("ok 签过名的新版：下载、验签、换掉自己、新版启动、.old 已清掉")
        for line in text.splitlines():
            print("   [日志]", line[11:])
    finally:
        kill_all()
        server.shutdown()
        shutil.rmtree(temp, ignore_errors=True)
    print("自动更新实测通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
