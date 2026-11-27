"""托子的瓦小警察 插件（Windows）。

跑在玩家自己的电脑上，从登录着的瓦罗兰特客户端拿两样东西交给机器人：
  1. 进对局了：这局的编号、模式、地图，和「自己这一队」里没隐藏名字的队友 → 机器人开盘、查黑名单、播开局情报
  2. 打完了：这一局的完整战绩 → 机器人十几秒内播报（不装插件要等几分钟）

它怎么拿数据（全部只读）：
  - 读 Riot Client 的 lockfile（%LOCALAPPDATA%\\Riot Games\\Riot Client\\Config\\lockfile），问本机 127.0.0.1 上的客户端接口：
    登录凭证、自己的在线状态（在大厅 / 选特工 / 对局中）
  - 用客户端自己的登录凭证，向游戏自己的服务器问：我现在在哪一局、这一局有谁、这一局的战绩、我的段位分变化
  - 读游戏日志（ShooterGame.log）里的区服和客户端版本号

它不做什么：
  - 不碰游戏进程、不读内存、不注入、不改任何游戏文件
  - 登录凭证只在内存里用，只发给 127.0.0.1 和 Riot 自己的服务器（*.a.pvp.net），不发给机器人，不写进任何文件
  - 对面的人一个都不查；队友里隐藏了名字的，不查名字、不把他的编号交给机器人（只告诉机器人「有个人隐藏了，用的是哪个特工」）
  - 选特工阶段什么都不查，进了对局才通知机器人

这不是 Riot 官方工具，用的是客户端自己的非公开接口；用不用由玩家自己决定。

会自己更新：发现 GitHub 上有新版本，验过签名后换掉自己再重新启动（只在不打游戏的时候做）。

只用到 Python 自带的库。打包：build.bat（PyInstaller 单文件）；发版：推一个 v* 的 tag（见 .github/workflows/release.yml）。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.2.1"
APP_NAME = "托子的瓦小警察 插件"
USER_AGENT = "tuoz1-val-companion/" + VERSION
# 机器人的公开地址。玩家也可以在 config.json 里写 "server" 或者用 --server 换一个（自己搭机器人的人才用得上）
DEFAULT_SERVER = "http://api.tuoz1bot.com:5018"
IS_FROZEN = bool(getattr(sys, "frozen", False))        # 是不是打包好的 exe（源码运行不自动更新）
UPDATE_REPO = "juaijuii/Tuoz1ValCompanion"
UPDATE_ASSET = "Tuoz1ValCompanion.exe"
UPDATE_MANIFEST = UPDATE_ASSET + ".sig.json"
UPDATE_CHECK_SECONDS = 30 * 60      # 闲着的时候多久看一次有没有新版本（另外每交完一把战绩马上看一次）

TICK_SECONDS = 3                    # 多久看一次游戏状态（只问本机，不出网）
TOKEN_SECONDS = 40                  # 登录凭证多久重新向本机客户端要一次
START_GIVE_UP_SECONDS = 90          # 状态变成「对局中」之后这么久还问不到是哪一局，就放弃这次开局通知
RESULT_FIRST_WAIT = 8               # 回到大厅后先等这么久再去要战绩（刚打完，服务器还没算好）
RESULT_GIVE_UP_SECONDS = 60 * 60    # 这么久还要不到战绩（比如中途退出、那局还没打完），告诉机器人「我拿不到」
REAL_FLOWS = {"matchmaking", "customgame"}      # 只管真正的对局；靶场、新手教学不管

CLIENT_PLATFORM = base64.b64encode(json.dumps({
    "platformType": "PC", "platformOS": "Windows", "platformOSVersion": "10.0.19042.1.256.64bit",
    "platformChipset": "Unknown"}).encode()).decode()

# 交给机器人之前从战绩里去掉的大块头：坐标、经济、新手引导……机器人算分用不上，去掉之后只剩原来的三分之一
HEAVY_KEYS = {"playerLocations", "plantPlayerLocations", "defusePlayerLocations", "victimLocation", "plantLocation",
              "defuseLocation", "xpModifications", "newPlayerExperienceDetails", "platformInfo", "playerEconomies",
              "playerScores", "economy", "ability", "playerCard", "playerTitle", "preferredLevelBorder",
              "sessionPlaytimeMinutes", "finishingDamage"}


# ---------------- 放配置和日志的地方 ----------------
def app_dir() -> str:
    base = os.environ.get("VALPLUGIN_CONFIG_DIR") or os.path.join(
        os.environ.get("APPDATA") or os.path.expanduser("~"), "Tuoz1ValCompanion")
    os.makedirs(base, exist_ok=True)
    return base


def load_config() -> dict:
    try:
        with open(os.path.join(app_dir(), "config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(config: dict) -> None:
    path = os.path.join(app_dir(), "config.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    os.replace(path + ".tmp", path)


_last_line = ""


def say(text: str, quiet_repeat: bool = True) -> None:
    """在窗口里说一句，同时记进日志文件。连着两句一样的只说一次。凭证之类的东西永远不经过这里"""
    global _last_line
    if quiet_repeat and text == _last_line:
        return
    _last_line = text
    line = time.strftime("%H:%M:%S ") + text
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        path = os.path.join(app_dir(), "companion.log")
        if os.path.exists(path) and os.path.getsize(path) > 400 * 1024:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d ") + line + "\n")
    except OSError:
        pass


# ---------------- 和机器人说话 ----------------
class _V4FirstConnection(http.client.HTTPConnection):
    """连机器人时先试 IPv4 的地址，每个地址最多等几秒。
    机器人的域名同时有 IPv4 和 IPv6 两条记录，而 IPv6 那条路不一定通：照系统默认的顺序会先连 IPv6，
    在一个连不通的地址上干等到超时才换下一个，表现就是「每次连机器人都要卡十几秒」。"""
    PER_ADDRESS_SECONDS = 6

    def connect(self):
        infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        infos.sort(key=lambda info: 0 if info[0] == socket.AF_INET else 1)
        last = None
        for family, kind, proto, _name, address in infos:
            sock = socket.socket(family, kind, proto)
            limit = self.timeout if isinstance(self.timeout, (int, float)) else self.PER_ADDRESS_SECONDS
            sock.settimeout(min(limit, self.PER_ADDRESS_SECONDS))
            try:
                sock.connect(address)
            except OSError as e:
                last = e
                sock.close()
                continue
            sock.settimeout(self.timeout if isinstance(self.timeout, (int, float)) else None)
            self.sock = sock
            return
        raise last or OSError("机器人的域名没有解析出地址")


class _V4FirstHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_V4FirstConnection, req)


# 连机器人先直连（不走系统代理）：机器人用的不是常见端口，开着代理 / 加速器时代理常常不通这个端口，替机器人回一个 502。
# 直连连不上（有的网络只能走代理出去）再照系统的设置试一次
_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), _V4FirstHandler)


def open_bot(request, timeout: float):
    try:
        return _direct.open(request, timeout=timeout)
    except urllib.error.HTTPError:
        raise                       # 机器人答话了（哪怕是 4xx / 5xx）：就是这个结果，不用再换路
    except (OSError, http.client.HTTPException):
        if not urllib.request.getproxies():
            raise
        return urllib.request.urlopen(request, timeout=timeout)


class Bot:
    def __init__(self, server: str, token: str):
        self.server = server.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body=None, timeout: float = 15):
        """返回 (状态码, 回答)。连不上返回 (0, 原因)"""
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.server + path, data=data, method=method)
        request.add_header("Authorization", "Bearer " + self.token)
        request.add_header("User-Agent", USER_AGENT)
        if data is not None:
            request.add_header("Content-Type", "application/json; charset=utf-8")
        try:
            with open_bot(request, timeout) as response:
                return response.status, _json(response.read())
        except urllib.error.HTTPError as e:
            return e.code, _json(e.read())
        except Exception as e:
            return 0, "%s: %s" % (type(e).__name__, str(e)[:120])

    def ping(self, puuid: str = "", state: str = ""):
        query = urllib.parse.urlencode({"puuid": puuid, "state": state}) if puuid else ""
        return self.call("GET", "/api/companion/ping" + ("?" + query if query else ""), timeout=10)


def _json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return raw[:200].decode("utf-8", "replace")


# ---------------- 和游戏客户端说话 ----------------
def _local_only(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1")


class Riot:
    """本机的 Riot Client 接口 + 游戏自己的服务器。登录凭证只存在这个对象里"""

    def __init__(self):
        self.lockfile = os.environ.get("VALPLUGIN_LOCKFILE") or os.path.join(
            os.environ.get("LOCALAPPDATA") or "", "Riot Games", "Riot Client", "Config", "lockfile")
        self.log_path = os.environ.get("VALPLUGIN_LOG") or os.path.join(
            os.environ.get("LOCALAPPDATA") or "", "VALORANT", "Saved", "Logs", "ShooterGame.log")
        # 测试用：把游戏服务器换成本机的假服务器。只认本机地址——凭证绝不能被一个环境变量引到别处去
        self.glz_override = self._test_base("VALPLUGIN_GLZ")
        self.pd_override = self._test_base("VALPLUGIN_PD")
        self.local_scheme = "http" if os.environ.get("VALPLUGIN_LOCAL_HTTP") == "1" and self.glz_override else "https"
        self._insecure = ssl._create_unverified_context()      # 本机接口用的是自签证书
        self.access = self.jwt = self.puuid = ""
        self.token_at = 0.0
        self.region = self.shard = self.version = ""
        self.log_read_at = 0.0

    @staticmethod
    def _test_base(name: str) -> str:
        value = (os.environ.get(name) or "").rstrip("/")
        return value if value and _local_only(value) else ""

    # ---- 本机 ----
    def lock(self):
        """(端口, 密码)；客户端没开返回 None"""
        try:
            with open(self.lockfile, "r", encoding="utf-8", errors="replace") as f:
                parts = f.read(600).strip().split(":")
        except OSError:
            return None
        return (parts[2], parts[3]) if len(parts) >= 5 and parts[2].isdigit() else None

    def local(self, path: str, timeout: float = 4):
        lock = self.lock()
        if not lock:
            return 0, None
        request = urllib.request.Request("%s://127.0.0.1:%s%s" % (self.local_scheme, lock[0], path))
        request.add_header("Authorization", "Basic " + base64.b64encode(("riot:" + lock[1]).encode()).decode())
        try:
            kwargs = {"context": self._insecure} if self.local_scheme == "https" else {}
            with urllib.request.urlopen(request, timeout=timeout, **kwargs) as response:
                return response.status, _json(response.read())
        except urllib.error.HTTPError as e:
            return e.code, None
        except Exception:
            return 0, None

    def login(self, force: bool = False) -> bool:
        """向本机客户端要登录凭证。没登录返回 False"""
        if not force and self.access and time.time() - self.token_at < TOKEN_SECONDS:
            return True
        status, data = self.local("/entitlements/v1/token")
        if status == 200 and isinstance(data, dict) and data.get("accessToken") and data.get("subject"):
            self.access, self.jwt, self.puuid = data["accessToken"], data.get("token") or "", str(data["subject"]).lower()
            self.token_at = time.time()
            return True
        self.access = self.jwt = ""
        return False

    def presence(self):
        """自己的游戏状态：{"state": "MENUS" | "PREGAME" | "INGAME", "queue": 队列代号, "flow": 怎么进的这局}。
        游戏没开返回 None；游戏开着但状态读不出来（客户端改了格式）返回 {"state": ""}"""
        status, data = self.local("/chat/v4/presences")
        if status != 200 or not isinstance(data, dict):
            return None
        for row in data.get("presences") or []:
            if not isinstance(row, dict) or row.get("product") != "valorant" or str(row.get("puuid")).lower() != self.puuid:
                continue
            private = row.get("private") or ""
            try:
                info = json.loads(base64.b64decode(private + "=" * (-len(private) % 4)).decode("utf-8", "replace"))
            except Exception:
                return {"state": "", "queue": "", "flow": ""}
            if not isinstance(info, dict):
                return {"state": "", "queue": "", "flow": ""}
            # 老格式这几个字段在最外层，新格式收进了 matchPresenceData / partyPresenceData：两种都认
            nested = [info] + [v for v in info.values() if isinstance(v, dict)]

            def pick(key):
                return next((str(d[key]) for d in nested if d.get(key)), "")
            return {"state": pick("sessionLoopState").upper(), "queue": pick("queueId").lower(),
                    "flow": pick("provisioningFlow")}
        return None

    def read_log(self, force: bool = False) -> bool:
        """从游戏日志里读区服和客户端版本号。日志有好几 MB，读到了就不再读；force = 游戏重开了，重新读"""
        if self.region and self.version and not force:
            return True
        if time.time() - self.log_read_at < 20 and not force:
            return bool(self.region and self.version)
        self.log_read_at = time.time()
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return False
        hits = re.findall(r"https://glz-([a-z]+)-1\.([a-z]+)\.a\.pvp\.net", text)
        if hits:
            self.region, self.shard = hits[-1]
        version = re.findall(r"CI server version: (\S+)", text)
        if version:
            # 日志里写的是 release-08.00-13-123456，接口要的是 release-08.00-shipping-13-123456
            parts = version[-1].split("-")
            if "shipping" not in parts and len(parts) >= 3:
                parts.insert(2, "shipping")
            self.version = "-".join(parts)
        return bool(self.region and self.version)

    # ---- 游戏服务器 ----
    def _glz(self) -> str:
        return self.glz_override or "https://glz-%s-1.%s.a.pvp.net" % (self.region, self.shard)

    def _pd(self) -> str:
        return self.pd_override or "https://pd.%s.a.pvp.net" % self.shard

    def remote(self, method: str, url: str, body=None, timeout: float = 15):
        if not self.login():
            return 0, None
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", "Bearer " + self.access)
        request.add_header("X-Riot-Entitlements-JWT", self.jwt)
        request.add_header("X-Riot-ClientPlatform", CLIENT_PLATFORM)
        request.add_header("X-Riot-ClientVersion", self.version)
        request.add_header("User-Agent", "ShooterGame/13 Windows/10.0.19042.1.256.64bit")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, _json(response.read())
        except urllib.error.HTTPError as e:
            if e.code == 400:
                self.token_at = 0.0         # 凭证过期一般是 400：下次重新要
            return e.code, None
        except Exception:
            return 0, None

    def current_match_id(self):
        """我现在在哪一局。不在对局里返回 None；(状态码, 编号)"""
        status, data = self.remote("GET", "%s/core-game/v1/players/%s" % (self._glz(), self.puuid))
        return status, (data.get("MatchID") if status == 200 and isinstance(data, dict) else None)

    def current_match(self, match_id: str):
        status, data = self.remote("GET", "%s/core-game/v1/matches/%s" % (self._glz(), match_id))
        return data if status == 200 and isinstance(data, dict) else None

    def names(self, puuids: list) -> dict:
        """{编号: (名字, 标签)}。只拿来查自己和没隐藏名字的队友"""
        if not puuids:
            return {}
        status, data = self.remote("PUT", self._pd() + "/name-service/v2/players", body=puuids)
        if status != 200 or not isinstance(data, list):
            return {}
        return {str(row.get("Subject")).lower(): (row.get("GameName") or "", row.get("TagLine") or "")
                for row in data if isinstance(row, dict)}

    def match_details(self, match_id: str):
        return self.remote("GET", "%s/match-details/v1/matches/%s" % (self._pd(), match_id), timeout=25)

    def rr_change(self, match_id: str):
        """我这一局的段位分变化；还没出就返回 None"""
        url = "%s/mmr/v1/players/%s/competitiveupdates?startIndex=0&endIndex=3&queue=competitive" % (self._pd(), self.puuid)
        status, data = self.remote("GET", url)
        for row in (data.get("Matches") or []) if status == 200 and isinstance(data, dict) else []:
            if isinstance(row, dict) and str(row.get("MatchID")).lower() == match_id.lower():
                return {"match_id": match_id, "earned": row.get("RankedRatingEarned"),
                        "after": row.get("RankedRatingAfterUpdate"), "tier_after": row.get("TierAfterUpdate"),
                        "tier_before": row.get("TierBeforeUpdate")}
        return None


def slim(value):
    """去掉战绩里机器人用不上的大块头"""
    if isinstance(value, dict):
        return {k: slim(v) for k, v in value.items() if k not in HEAVY_KEYS}
    if isinstance(value, list):
        return [slim(v) for v in value]
    return value


def slim_match(raw: dict) -> dict:
    out = slim(raw)
    if out.get("kills"):
        # 击杀在总表和每回合里各有一份，留总表那份就够了
        for rnd in out.get("roundResults") or []:
            for stats in (rnd.get("playerStats") or []) if isinstance(rnd, dict) else []:
                if isinstance(stats, dict):
                    stats.pop("kills", None)
    return out


def build_game_start(riot: Riot, match: dict, queue: str, seen_start: bool) -> dict | None:
    """把「这一局有谁」整理成给机器人的开局通知。只留自己这一队；隐藏名字的队友不交编号、不查名字"""
    players = [p for p in match.get("Players") or [] if isinstance(p, dict) and p.get("Subject")]
    me = next((p for p in players if str(p["Subject"]).lower() == riot.puuid), None)
    if me is None:
        return None
    mates = [p for p in players if p is not me and p.get("TeamID") == me.get("TeamID") and not p.get("IsCoach")]
    shown = [p for p in mates if not (p.get("PlayerIdentity") or {}).get("Incognito")]
    names = riot.names([riot.puuid] + [str(p["Subject"]).lower() for p in shown])
    teammates = []
    for p in mates:
        identity = p.get("PlayerIdentity") or {}
        if p not in shown:
            teammates.append({"hidden": True, "agent_id": p.get("CharacterID") or ""})
            continue
        puuid = str(p["Subject"]).lower()
        name, tag = names.get(puuid, ("", ""))
        if not name:
            teammates.append({"hidden": True, "agent_id": p.get("CharacterID") or ""})    # 查不到名字的也按隐藏处理
            continue
        teammates.append({"puuid": puuid, "game_name": name, "tag_line": tag, "agent_id": p.get("CharacterID") or "",
                          "tier": (p.get("SeasonalBadgeInfo") or {}).get("Rank") or 0,
                          "level": 0 if identity.get("HideAccountLevel") else identity.get("AccountLevel") or 0})
    making = match.get("MatchmakingData") if isinstance(match.get("MatchmakingData"), dict) else {}
    my_name, my_tag = names.get(riot.puuid, ("", ""))
    return {
        "version": VERSION, "puuid": riot.puuid, "region": riot.region,
        "match_id": str(match.get("MatchID") or "").lower(),
        "queue_id": str(making.get("QueueID") or queue or "").lower(),
        "mode_id": match.get("ModeID") or "", "map_id": match.get("MapID") or "",
        "provisioning_flow": match.get("ProvisioningFlow") or "",
        "seen_start": bool(seen_start),
        "game_name": my_name, "tag_line": my_tag, "agent_id": me.get("CharacterID") or "",
        "teammates": teammates,
    }


# ---------------- 自动更新（只对打包成 exe 的形态生效） ----------------
# 每个发布的 exe 都在 GitHub 打包时用私钥签过名（tools/sign_release.py，私钥是仓库的 Actions 密钥），
# 签名清单（版本号、大小、SHA-256、签名）和 exe 一起放在 Release 里。插件用下面内置的公钥验：
# 清单的签名不对、或者下载下来的文件和清单对不上，就不更新。
# 所以新版本从哪下都一样安全：先找 GitHub；连不上 GitHub 的电脑改从机器人下（机器人只是搬运，骗不过验签）。
RELEASE_PUBKEY_N = int("b5c160ee92384b8a4e8978794fadd27fa0f25f59215f04c3efc9ddc2a5b3637bab6d36c286cd76683c3d9d3dec855d48864a661a01bf6d21e1874b18b009b1c1c4308e87bd5b7cf7e4cd80b390e21aeb496022dad931104b31b299c7ffe22f178e7bfaf200acba5b02dbc7c62b4b42cae75bfdd808822a6253845534d5530d0798803ee57d9e651f1b1ef47855c5fbb59f6870e2756483702c7031717f60928be0e24add686f929b85a5c07c3dc4822e535b0421391045c36bb909e61f469b8c5f000326c2e8d336b477e3e1a6dd571147947eebe39e1fc6a8f1f85c33cf18253e7e0b49eecbbc4b5b18d254847781cd28f168c8c3d2740336d8dafd7c880a45c9a4aedd3c180d25937f126f807735fa3d152aef049d454134fa7c942bb8eebdeb0440ce22219a81ac4ea5be5efb1c9e76a982406cce49d0c8ff6a346e39984c7bf4e606e900ee53d5daf0ee8f9c71199ba36a26522271f569e07a9c3e702573b3905e0957dbfe411e8935007e003afd017921752e1d9857e9fc8dc4e87625af", 16)
RELEASE_PUBKEY_E = 65537
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def parse_version(text) -> tuple:
    nums = re.findall(r"\d+", str(text or ""))
    return tuple(int(n) for n in nums[:3]) or (0,)


def _newer(latest: str, mine: str) -> bool:
    return bool(latest) and parse_version(latest) > parse_version(mine)


def release_message(version: str, size: int, sha256: str) -> bytes:
    """被签名的内容。tools/sign_release.py 必须用完全相同的拼法"""
    return ("tuoz1-val-release|%s|%d|%s" % (version, size, sha256)).encode("utf-8")


def verify_signed(message: bytes, sig_hex: str) -> bool:
    """RSA PKCS#1 v1.5 + SHA-256 验签。纯 Python 实现，不需要额外的库。
    整段按标准格式重新拼出来再逐字节比较（不去解析签名里的结构），避免解析类的伪造漏洞"""
    try:
        n, e = RELEASE_PUBKEY_N, RELEASE_PUBKEY_E
        k = (n.bit_length() + 7) // 8
        sig = int(str(sig_hex), 16)
        if k < 256 or not 0 < sig < n or len(str(sig_hex)) > 2 * k:
            return False
        em = pow(sig, e, n).to_bytes(k, "big")
        tail = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
        expected = b"\x00\x01" + b"\xff" * (k - 3 - len(tail)) + b"\x00" + tail
        return hmac.compare_digest(em, expected)
    except Exception:
        return False


def checked_manifest(man) -> dict | None:
    """签名清单 → {version, size, sha256, sig}。样子不对、或者签名验不过，返回 None"""
    if not isinstance(man, dict):
        return None
    try:
        version, size = str(man["version"]).lstrip("v"), int(man["size"])
        sha256, sig = str(man["sha256"]).lower(), str(man["sig"])
    except (KeyError, TypeError, ValueError):
        return None
    if (not re.fullmatch(r"\d+(\.\d+){1,3}", version) or not 0 < size < 200 * 1024 * 1024
            or not re.fullmatch(r"[0-9a-f]{64}", sha256)):
        return None
    if not verify_signed(release_message(version, size, sha256), sig):
        return None
    return {"version": version, "size": size, "sha256": sha256, "sig": sig}


def _update_base() -> str:
    """GitHub 上这个仓库的地址。测试时可以换成本机的假地址（只认本机）"""
    test = (os.environ.get("VALPLUGIN_UPDATE_BASE") or "").rstrip("/")
    return test if test and _local_only(test) else "https://github.com/" + UPDATE_REPO


def _fetch(url: str, headers: dict | None = None, timeout: float = 20) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(4 * 1024 * 1024)


def release_from_github() -> dict | None:
    """GitHub 上最新一版的签名清单（验过签），外加 exe 的下载地址。没有可用的版本返回 None；连不上会抛异常"""
    try:
        raw = _fetch(_update_base() + "/releases/latest/download/" + UPDATE_MANIFEST)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None                 # 还没发过版，或者最新那一版没带签名清单
        raise
    man = checked_manifest(_json(raw))
    if man is None:
        raise RuntimeError("GitHub 上的签名清单验不过")
    man["url"] = "%s/releases/download/v%s/%s" % (_update_base(), man["version"], UPDATE_ASSET)
    man["headers"] = {}
    return man


def release_from_bot(bot) -> dict | None:
    """连不上 GitHub 时问机器人。机器人说没有返回 None"""
    status, data = bot.call("GET", "/api/companion/release", timeout=20)
    if status != 200 or not isinstance(data, dict) or not data.get("ok"):
        return None
    man = checked_manifest(data)
    path = str(data.get("path") or "")
    if man is None or not re.fullmatch(r"/api/companion/download/[A-Za-z0-9._-]+", path):
        raise RuntimeError("机器人给的签名清单验不过")
    man["url"] = bot.server + path
    man["headers"] = {"Authorization": "Bearer " + bot.token}
    return man


def download_release(man: dict, dest: str) -> None:
    """把新版本下到 dest，大小和 SHA-256 都要和（验过签的）清单一样"""
    request = urllib.request.Request(man["url"], headers={"User-Agent": USER_AGENT, **man["headers"]})
    digest, size = hashlib.sha256(), 0
    opener = open_bot if man["headers"] else urllib.request.urlopen        # 带令牌的是机器人，不带的是 GitHub
    with opener(request, timeout=120) as response, open(dest, "wb") as f:
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > man["size"]:
                break
            f.write(chunk)
            digest.update(chunk)
    if size != man["size"] or not hmac.compare_digest(digest.hexdigest(), man["sha256"]):
        raise RuntimeError("下载下来的文件和签名清单对不上（%d / %d 字节）" % (size, man["size"]))


def cleanup_old_binary() -> None:
    """新版本启动后，把上一版留下的 .old 文件删掉"""
    if not IS_FROZEN:
        return
    old = os.path.splitext(sys.executable)[0] + ".old.exe"
    for _ in range(5):
        try:
            if os.path.exists(old):
                os.remove(old)
            return
        except OSError:
            time.sleep(1)


_update_failed = {"version": "", "times": 0, "retry_at": 0.0}     # 这次运行里哪个版本更新失败过、什么时候再试


def check_for_update(bot=None, enabled: bool = True) -> bool:
    """有新版本就下载、验签、换掉自己并启动新版本。返回 True = 当前进程应该马上退出。
    先问 GitHub；连不上又给了 bot，就改问机器人"""
    if not enabled:
        return False
    man, source = None, "GitHub"
    try:
        man = release_from_github()
    except Exception as e:
        if bot is None:
            return False
        source = "机器人"
        try:
            man = release_from_bot(bot)
        except Exception as e2:
            say("没问到有没有新版本（GitHub：%s；机器人：%s）。" % (str(e)[:60], str(e2)[:60]))
            return False
    if not man or not _newer(man["version"], VERSION):
        return False
    version = man["version"]
    again = _update_failed["version"] == version
    if again and time.time() < _update_failed["retry_at"]:
        return False

    def failed(text: str = "") -> bool:
        times = _update_failed["times"] + 1 if again else 1
        wait = min(6 * 3600, UPDATE_CHECK_SECONDS * 2 ** (times - 1))        # 半小时、1 小时、2 小时……越隔越久
        _update_failed.update(version=version, times=times, retry_at=time.time() + wait)
        if text and not again:
            say(text + " 之后还会自己再试；一直不行就到 %s/releases/latest 下载新版本换掉现在这个。"
                % ("https://github.com/" + UPDATE_REPO))
        return False

    if not IS_FROZEN:
        if not again:
            say("有新版本 v%s（现在是 v%s）。你是用源码跑的，不会自动替换，自己更新一下源码。" % (version, VERSION))
        return failed()
    say("发现新版本 v%s（现在是 v%s），正在从%s下载……" % (version, VERSION, source))
    exe = sys.executable
    stem = os.path.splitext(exe)[0]
    new_file, old_file = stem + ".new.exe", stem + ".old.exe"
    try:
        try:
            download_release(man, new_file)
        except Exception as e:
            if source != "GitHub" or bot is None:
                raise
            say("从 GitHub 下载没成功（%s），改从机器人下载……" % str(e)[:80])
            alt = release_from_bot(bot)
            if alt is None or alt["version"] != version:
                raise RuntimeError("GitHub 下载失败，机器人那边也没有这一版") from None
            download_release(alt, new_file)
        if os.path.exists(old_file):
            os.remove(old_file)
        os.rename(exe, old_file)        # Windows 允许给正在运行的 exe 改名
        os.rename(new_file, exe)
    except Exception as e:
        # 回滚的两步分开做：删半截文件失败（杀毒软件锁着）不能连「把旧 exe 改回来」也跳过
        try:
            if os.path.exists(new_file):
                os.remove(new_file)
        except OSError:
            pass
        try:
            if not os.path.exists(exe) and os.path.exists(old_file):
                os.rename(old_file, exe)
        except OSError:
            say("把旧版本改回原名失败，请手动把 %s 改成 %s。" % (os.path.basename(old_file), os.path.basename(exe)))
        return failed("更新没成功（%s），继续用现在这个版本。" % str(e)[:100])
    say("已更新到 v%s，正在重新启动……" % version)
    try:
        args = [exe] + [a for a in sys.argv[1:] if a != "--reset"]
        # PyInstaller 会把 _PYI_ / _MEIPASS2 这些变量留在环境里，新版本继承后会去找已经改了名的旧文件、直接退出
        env = {k: v for k, v in os.environ.items() if not (k.startswith("_PYI_") or k == "_MEIPASS2")}
        flags = 0 if os.environ.get("VALPLUGIN_SAME_CONSOLE") == "1" else getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        release_instance()              # 「只开一个」的位置让给新版本，不然它一起来就以为已经有一个开着
        child = subprocess.Popen(args, cwd=os.path.dirname(exe), env=env, close_fds=True, creationflags=flags)
        time.sleep(3)
        if child.poll() is not None:
            os.startfile(exe)
            time.sleep(2)
    except Exception as e:
        say("新版本没能自己启动（%s），请手动双击 %s。" % (str(e)[:80], os.path.basename(exe)))
        claim_instance()
        return failed()
    return True


# ---------------- 主循环 ----------------
class Companion:
    def __init__(self, bot: Bot, riot: Riot):
        self.bot, self.riot = bot, riot
        self.heartbeat = 45
        self.next_ping = 0.0
        self.state = None               # 上一次看到的游戏状态；None = 游戏没开
        self.seen_outside = False       # 这次运行里看到过「不在对局中」：之后的开局才算亲眼看到的
        self.match_id = ""              # 正在打的这一局
        self.starting_since = 0.0       # 状态变成对局中、但还没问到是哪一局
        self.started_seen = False       # 这一局是不是亲眼看着从大厅 / 选特工进去的
        self.skip_match = False         # 这一局不是真正的对局（靶场等），不管
        self.pending = {}               # 打完等着要战绩的：match_id -> {"since", "next", "tries"}
        self.done = set()               # 已经交给机器人（或者确定不用交）的对局
        self.notes = set()              # 只提醒一次的话
        self.fallback_at = 0.0          # 读不出状态时，上次直接问服务器的时刻
        self.auto_update = True
        self.next_update = time.time() + UPDATE_CHECK_SECONDS       # 启动时已经看过一次
        self.should_exit = False        # 换成新版本了，这个进程该退了

    def once(self, key: str, text: str) -> None:
        if key not in self.notes:
            self.notes.add(key)
            say(text, quiet_repeat=False)

    # ---- 报到 ----
    def ping(self, force: bool = False) -> None:
        if not force and time.time() < self.next_ping:
            return
        playing = self.state is not None and self.riot.puuid
        status, data = self.bot.ping(self.riot.puuid if playing else "", (self.state or "").lower() if playing else "")
        self.next_ping = time.time() + self.heartbeat
        if status == 401:
            self.once("token", "机器人不认这个令牌了（是不是在 Discord 里重新生成过？）。关掉插件，用 --reset 重新填令牌。")
            return
        if status == 429:
            self.next_ping = time.time() + 30       # 机器人嫌问得太勤：歇一会儿，不用告诉玩家
            return
        if status != 200 or not isinstance(data, dict):
            say("连不上机器人（%s），一会儿再试。战绩不会丢：连上之后照常交。" % (status or data))
            self.next_ping = time.time() + 15
            return
        self.heartbeat = max(20, min(int(data.get("heartbeat") or 45), 300))
        if playing and data.get("current_bound") is False:
            self.once("bound:" + self.riot.puuid,
                      "现在登录的这个游戏号是别人绑的，换成你自己的号，或者让对方用他自己的令牌。" if data.get("current_bound_elsewhere")
                      else "现在登录的这个游戏号还没绑定。去 Discord 里用 /绑定 绑上，插件才有用。")
        if _newer(str(data.get("latest_version") or ""), VERSION) and "hint" not in self.notes:
            self.notes.add("hint")
            self.next_update = 0.0          # 机器人说有新版本：不等半小时，下一次空闲就去更新

    # ---- 每一拍 ----
    def tick(self) -> None:
        riot = self.riot
        if not riot.lock():
            self._game_closed("等游戏启动……（Riot Client 没开）")
            self.ping()
            return
        if not riot.login():
            self._game_closed("Riot Client 开着，还没登录。")
            self.ping()
            return
        info = riot.presence()
        if info is None:
            self._game_closed("已登录，等瓦罗兰特启动……")
            self.ping()
            return
        if not riot.read_log():
            say("游戏刚启动，还没读到区服，稍等……")
            self.ping()
            return
        state = info["state"]
        if not state:
            state = self._state_by_asking()
        self._moved(state, info)
        self.ping()
        self._collect_results()
        self._maybe_update()

    def _maybe_update(self) -> None:
        """闲着的时候看看有没有新版本。选特工、对局中、还有战绩没交的时候不动：更新要重启，不能耽误这一把"""
        if not self.auto_update or time.time() < self.next_update:
            return
        if self.state in ("PREGAME", "INGAME") or self.pending:
            return
        self.next_update = time.time() + UPDATE_CHECK_SECONDS
        if check_for_update(self.bot):
            self.should_exit = True

    def _game_closed(self, text: str) -> None:
        if self.state == "INGAME" and self.match_id and not self.skip_match:
            self._left_match()
        say(text)
        if self.state is not None:
            # 游戏关了：下次启动要重新读区服和版本号（日志是新的）
            self.riot.region = self.riot.version = ""
            self.riot.log_read_at = 0.0
        self.state = None
        self.match_id, self.starting_since = "", 0.0
        self._collect_results()
        self._maybe_update()

    def _state_by_asking(self) -> str:
        """在线状态读不出来的时候（客户端改了格式），直接问服务器「我在不在对局里」，15 秒问一次"""
        self.once("fallback", "读不出游戏状态，改成直接问服务器（会慢一点）。")
        if time.time() - self.fallback_at < 15:
            return self.state or "MENUS"
        self.fallback_at = time.time()
        status, match_id = self.riot.current_match_id()
        if status == 200 and match_id:
            return "INGAME"
        return "MENUS" if status == 404 else (self.state or "MENUS")

    def _moved(self, state: str, info: dict) -> None:
        previous = self.state
        self.state = state
        if state != "INGAME":
            self.seen_outside = True
            if previous == "INGAME":
                if self.match_id and not self.skip_match:
                    self._left_match()
                self.match_id, self.starting_since, self.skip_match = "", 0.0, False
            if state != previous:
                say("在选特工。" if state == "PREGAME" else "在大厅，等你开下一把。")
            return
        if previous != "INGAME":
            self.starting_since = time.time()
            self.skip_match = info.get("flow", "").lower() not in REAL_FLOWS and bool(info.get("flow"))
            self.started_seen = bool(self.seen_outside and previous is not None)
            if self.skip_match:
                say("进了靶场 / 教学，这个不管。")
        if self.starting_since and not self.skip_match:
            self._announce_start(info)

    def _announce_start(self, info: dict) -> None:
        riot = self.riot
        status, match_id = riot.current_match_id()
        if not match_id:
            if time.time() - self.starting_since > START_GIVE_UP_SECONDS:
                self.starting_since = 0.0
                say("进了对局，但问不到是哪一局（%s）。这把的开盘和情报没有了，打完的战绩由机器人自己查。" % (status or "连不上"))
            return
        self.starting_since = 0.0
        self.match_id = match_id.lower()
        if self.match_id in self.done or self.match_id in self.pending:
            say("回到了刚才那一局。")           # 掉线重连
            self.pending.pop(self.match_id, None)
            return
        match = riot.current_match(self.match_id)
        if not match:
            say("进了对局，但拿不到这一局的名单，开盘和情报没有了；打完照常交战绩。")
            return
        if str(match.get("ProvisioningFlow") or "").lower() not in REAL_FLOWS:
            self.skip_match = True
            say("进了靶场 / 教学，这个不管。")
            return
        payload = build_game_start(riot, match, info.get("queue", ""), self.started_seen)
        if not payload:
            return
        status, data = self.bot.call("POST", "/api/companion/game_start", payload)
        hidden = sum(1 for t in payload["teammates"] if t.get("hidden"))
        who = "队友 %d 个" % (len(payload["teammates"]) - hidden) + ("（另有 %d 个隐藏了名字，没交）" % hidden if hidden else "")
        if status == 200 and isinstance(data, dict):
            extra = []
            if data.get("opened"):
                extra.append("已开盘")
            if data.get("blacklist_alerted"):
                extra.append("队友里有黑名单上的人，已提醒")
            if data.get("ignored") == "too_late":
                extra.append("中途才打开插件，这把不开盘")
            say("进对局了，已通知机器人。%s%s" % (who, "；" + "，".join(extra) if extra else ""))
        elif status == 422:
            say("进对局了，但这个游戏号没绑定，机器人没理。")
        else:
            say("进对局了，但通知机器人没成功（%s）。打完照常交战绩。" % (status or data))

    def _left_match(self) -> None:
        if self.match_id and self.match_id not in self.done:
            self.pending.setdefault(self.match_id, {"since": time.time(), "next": time.time() + RESULT_FIRST_WAIT, "tries": 0})
            say("这把结束了，等几秒去拿战绩……")

    # ---- 打完要战绩 ----
    def _collect_results(self) -> None:
        now = time.time()
        for match_id, job in list(self.pending.items()):
            if now < job["next"]:
                continue
            job["tries"] += 1
            waited = now - job["since"]
            # 前三分钟问得勤（刚打完十来秒就有了），之后一分钟一次（多半是中途退出，那局还没打完）
            job["next"] = now + (10 if waited < 60 else 20 if waited < 180 else 60)
            if not self.riot.login():
                continue
            status, raw = self.riot.match_details(match_id)
            if status == 200 and isinstance(raw, dict) and (raw.get("matchInfo") or {}).get("isCompleted", True):
                if self._upload(match_id, raw):
                    self.pending.pop(match_id, None)
                    self.done.add(match_id)
                    self.next_update = 0.0      # 刚打完一把，离下一把还有一会儿：这时候更新最不碍事
                continue
            if waited > RESULT_GIVE_UP_SECONDS:
                self.pending.pop(match_id, None)
                self.done.add(match_id)
                self.bot.call("POST", "/api/companion/match_failed",
                              {"puuid": self.riot.puuid, "match_id": match_id, "reason": "战绩接口一直没给（%s）" % status})
                say("那一把的战绩一直拿不到，交给机器人自己查了。")

    def _upload(self, match_id: str, raw: dict) -> bool:
        """把战绩交给机器人。返回 True = 这一局处理完了（交上了，或者确定不用再交）"""
        rr = None
        if str((raw.get("matchInfo") or {}).get("queueID") or "").lower() == "competitive":
            for _ in range(3):              # 段位分比战绩晚几秒出来，等一等；实在没有就不带，机器人自己会查
                rr = self.riot.rr_change(match_id)
                if rr:
                    break
                time.sleep(3)
        payload = {"version": VERSION, "puuid": self.riot.puuid, "region": self.riot.region,
                   "match": slim_match(raw), "rr": rr}
        status, data = self.bot.call("POST", "/api/companion/match", payload, timeout=30)
        if status == 200 and isinstance(data, dict):
            guilds = data.get("guilds") or []
            if any(g.get("status") == "accepted" for g in guilds):
                say("战绩已交给机器人，马上播报。")
            elif guilds and all(g.get("status") == "not_in_voice" for g in guilds):
                say("战绩已交给机器人。你不在语音频道，这把先不播；一会儿进了语音，机器人会补上。")
            elif guilds and all(g.get("status") == "already_processed" for g in guilds):
                say("这把已经播过了（队友的插件先交了）。")
            else:
                say("战绩已交给机器人（%s）。" % (guilds[0].get("detail") or data.get("status") if guilds else data.get("status")))
            return True
        if status == 422:
            say("战绩没交：%s。" % ((data or {}).get("detail") if isinstance(data, dict) else "这个游戏号没绑定"))
            return True
        if status in (400, 413):
            detail = (data or {}).get("detail") if isinstance(data, dict) else ""
            say("机器人没收这把的战绩（%s %s）。这把由机器人自己查。" % (status, detail or ""))
            self.bot.call("POST", "/api/companion/match_failed",
                          {"puuid": self.riot.puuid, "match_id": match_id, "reason": "机器人拒收 %s" % status})
            return True
        if status == 401:
            self.once("token", "机器人不认这个令牌了。关掉插件，用 --reset 重新填令牌。")
            return True
        say("战绩没交上（%s），过会儿再试。" % (status or data))
        return False


# ---------------- 启动 ----------------
_instance = None        # 「只开一个」用的系统锁的句柄


def claim_instance(wait: float = 0.0) -> bool:
    """同时只开一个，免得同一局交两遍。wait：最多等这么久（更新时旧版本要过一两秒才退干净）"""
    global _instance
    if os.name != "nt" or _instance:
        return True
    end = time.time() + wait
    while True:
        try:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.restype = ctypes.c_void_p
            handle = kernel.CreateMutexW(None, False, "Tuoz1ValCompanion")
            if handle and ctypes.get_last_error() != 183:           # 183 = 已经有人占着
                _instance = handle
                return True
            if handle:
                kernel.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            return True
        if time.time() >= end:
            return False
        time.sleep(0.5)


def release_instance() -> None:
    global _instance
    if _instance:
        try:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(_instance))
        except Exception:
            pass
        _instance = None


def ask_token(bot_server: str, config: dict) -> str:
    print()
    print("第一次用，要填一下令牌：在 Discord 里对机器人用 /插件令牌，把给你的那一串粘贴到这里，按回车。")
    while True:
        try:
            token = input("令牌：").strip().strip("`")
        except EOFError:
            return ""
        if not token:
            continue
        status, data = Bot(bot_server, token).ping()
        if status == 200:
            config["token"] = token
            save_config(config)
            print("令牌没问题，已记住（存在 %s）。" % os.path.join(app_dir(), "config.json"))
            return token
        if status == 401:
            print("机器人不认这个令牌，检查一下是不是复制全了。")
        else:
            print("连不上机器人（%s）。检查网络，或者问问机器人主人地址对不对：%s" % (status or data, bot_server))


def check(bot: Bot, riot: Riot) -> None:
    """--check：把插件能看到的东西说一遍，什么都不交给机器人。排查问题用"""
    print("插件版本 %s，机器人地址 %s" % (VERSION, bot.server))
    status, data = bot.ping()
    print("机器人：%s" % ("连得上，令牌有效，绑定了 %d 个号" % len(data.get("bindings") or []) if status == 200 and isinstance(data, dict)
                       else "令牌无效" if status == 401 else "连不上（%s）" % (status or data)))
    if not riot.lock():
        print("Riot Client：没开（找不到 lockfile）")
        return
    print("Riot Client：开着")
    if not riot.login():
        print("登录：还没登录")
        return
    print("登录：已登录，游戏号编号 %s…" % riot.puuid[:8])
    info = riot.presence()
    print("瓦罗兰特：%s" % ("没开" if info is None else "开着，状态 %s，队列 %s" % (info["state"] or "读不出来", info["queue"] or "—")))
    print("区服和版本：%s" % ("%s / %s / %s" % (riot.region, riot.shard, riot.version) if riot.read_log(force=True)
                         else "游戏日志里没读到（进一次游戏大厅再试）"))
    if not riot.region:
        return
    name = riot.names([riot.puuid]).get(riot.puuid)
    print("游戏服务器：%s" % ("问得到，你是 %s#%s" % name if name else "没问到名字（凭证或版本号不对）"))
    status, data = bot.ping(riot.puuid, "menus")
    if status == 200 and isinstance(data, dict):
        print("这个号在机器人那边：%s" % ("已绑定（%s）" % data.get("current_bound_as") if data.get("current_bound")
                                   else "是别人绑的" if data.get("current_bound_elsewhere") else "还没绑定"))


def tolerant_console() -> None:
    """窗口印不出中文的时候（英文系统上输出被接走、老式终端）换成问号，不能因为一句话印不出来就整个退出"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def main() -> int:
    tolerant_console()
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--server", help="机器人地址（一般不用填，已内置）")
    parser.add_argument("--token", help="令牌（一般不用填，第一次运行时会问）")
    parser.add_argument("--reset", action="store_true", help="忘掉存着的令牌，重新填")
    parser.add_argument("--check", action="store_true", help="只检查能不能连上游戏和机器人，不上报任何东西")
    parser.add_argument("--no-update", action="store_true", help="不自动更新")
    args = parser.parse_args()

    print("%s v%s" % (APP_NAME, VERSION))
    print("打游戏时开着这个窗口就行：进对局通知机器人开盘、念情报，打完把战绩交给机器人。")
    print("只读你自己登录着的客户端，不碰游戏进程；登录凭证不离开这台电脑和 Riot 的服务器。")
    print()
    if not claim_instance(wait=8 if IS_FROZEN else 0):
        print("插件已经开着一个了，这个窗口可以关掉。")
        time.sleep(5)
        return 1
    cleanup_old_binary()
    if not args.check and check_for_update(enabled=not args.no_update):
        return 0                    # 已经换成新版本并启动了
    config = load_config()
    if args.reset:
        config.pop("token", None)
        save_config(config)
    server = (args.server or config.get("server") or DEFAULT_SERVER).strip().rstrip("/")
    if not server:
        print("还没有机器人地址。在 %s 里写上 {\"server\": \"http://地址:端口\"}，或者启动时加 --server。"
              % os.path.join(app_dir(), "config.json"))
        time.sleep(15)
        return 1
    if args.server and args.server != config.get("server"):
        config["server"] = server
        save_config(config)
    token = args.token or config.get("token") or ask_token(server, config)
    if not token:
        return 1
    if args.token and args.token != config.get("token"):
        config["token"] = token
        save_config(config)
    bot, riot = Bot(server, token), Riot()
    if args.check:
        check(bot, riot)
        return 0
    companion = Companion(bot, riot)
    companion.auto_update = not args.no_update
    companion.ping(force=True)
    say("插件已启动（v%s）。" % VERSION)
    while True:
        try:
            companion.tick()
        except KeyboardInterrupt:
            return 0
        except Exception as e:          # 一拍出错不能让整个插件退出
            say("出了点问题（%s: %s），继续。" % (type(e).__name__, str(e)[:120]))
        if companion.should_exit:
            return 0
        try:
            time.sleep(float(os.environ.get("VALPLUGIN_TICK") or TICK_SECONDS))
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    sys.exit(main())
