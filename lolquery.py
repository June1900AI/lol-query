# -*- coding: utf-8 -*-
"""
LOL 战绩查询（免费版）
================================
原理：腾讯/拳头官方客户端 LeagueClientUx 在 127.0.0.1 上开了一个本地 HTTPS 接口
（LCU API），只要本机开着英雄联盟客户端，就可以凭 lockfile / 日志里的
remoting-auth-token 直接调用这些"客户端内部"接口。这些接口读数据时会绕过
"隐藏战绩"的隐私开关，所以能查到别人设成隐私的对局。

依赖：只用 Python 标准库（urllib / ssl / tkinter / json）。
用法：
    python lolquery.py                  # 打开图形界面
    python lolquery.py 名字#1234        # 命令行直接查
    python lolquery.py --json 名字#1234 # 输出 JSON
    python lolquery.py --port 8834 --token xxxx   # 手动指定 LCU 凭据
    python lolquery.py --demo           # 演示模式：虚构数据，不需要客户端
"""

import base64
import io
import json
import os
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

APP_NAME = "LOL 战绩查询（免费版）"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(APP_DIR, "cache")
LOCAL_TZ = datetime.now().astimezone().tzinfo or timezone(timedelta(hours=8))


# ----------------------------------------------------------------------------
# 1. 找到本机 LCU 的端口和密码
# ----------------------------------------------------------------------------
class LcuNotFound(Exception):
    pass


def _parse_lockfile(path):
    """lockfile 内容: LeagueClient:pid:port:password:protocol"""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            raw = f.read().strip()
    except OSError:
        return None
    parts = raw.split(":")
    if len(parts) >= 5 and parts[2].isdigit() and parts[3]:
        return {"port": int(parts[2]), "token": parts[3], "protocol": parts[4] or "https",
                "source": path}
    return None


def _install_roots():
    """猜测客户端安装目录。"""
    roots = []

    def add(p):
        if p and os.path.isdir(p) and p not in roots:
            roots.append(p)

    # 注册表（腾讯客户端 / 国际服）
    try:
        import winreg
        KEY = r"Software\Tencent\LOL InstallPath"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as k:
            add(winreg.QueryValueEx(k, "")[0] if winreg.QueryValueEx(k, "")[0] else None)
    except Exception:
        pass
    try:
        import winreg
        for path in (r"Software\Tencent\LOL InstallPath", r"Software\Tencent\LOL"):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
                    i = 0
                    while True:
                        try:
                            name, val, _ = winreg.EnumValue(k, i)
                            i += 1
                            if isinstance(val, str) and os.path.isdir(val):
                                add(val)
                        except OSError:
                            break
                    try:
                        add(winreg.QueryValueEx(k, "")[0])
                    except Exception:
                        pass
            except OSError:
                continue
    except ImportError:
        pass

    # 从正在运行的进程拿路径（最可靠）
    for exe in ("LeagueClientUx.exe", "LeagueClient.exe"):
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Process -Filter \"name='%s'\").ExecutablePath" % exe],
                capture_output=True, text=True, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for line in (out.stdout or "").splitlines():
                line = line.strip()
                if line.lower().endswith(".exe") and os.path.isfile(line):
                    add(os.path.dirname(os.path.dirname(line)))
        except Exception:
            pass

    # 常见默认路径
    for base in (r"C:\Program Files (x86)\June_Game",
                 r"C:\Program Files\June_Game",
                 r"C:\Riot Games",
                 r"D:\Riot Games",
                 r"D:\Program Files\WeGameApps\英雄联盟",
                 r"C:\Program Files (x86)\WeGameApps\英雄联盟",
                 r"D:\Program Files (x86)\WeGameApps\英雄联盟"):
        if os.path.isdir(base):
            try:
                for name in os.listdir(base):
                    p = os.path.join(base, name)
                    if os.path.isdir(p) and (os.path.isdir(os.path.join(p, "LeagueClient"))
                                             or os.path.isfile(os.path.join(p, "LeagueClient.exe"))):
                        add(p)
            except OSError:
                pass
    return roots


LOG_PORT = re.compile(r"--app-port=(\d+)")
LOG_TOKEN = re.compile(r"remoting-auth-token=([\w\-]+)")


def _from_logs(root):
    """腾讯客户端会把 lockfile 清空，端口/密码还在 LeagueClientUx 的日志里。"""
    logs = []
    for sub in (root, os.path.join(root, "LeagueClient"), os.path.join(root, "Game")):
        if not os.path.isdir(sub):
            continue
        try:
            for name in os.listdir(sub):
                if name.endswith(".log") and ("LeagueClientUx" in name or "LeagueClient" in name):
                    p = os.path.join(sub, name)
                    try:
                        logs.append((os.path.getmtime(p), p))
                    except OSError:
                        pass
        except OSError:
            pass
    logs.sort(reverse=True)
    for _, p in logs[:12]:
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(2000000)
        except OSError:
            continue
        port = LOG_PORT.search(head)
        token = LOG_TOKEN.search(head)
        if port and token:
            return {"port": int(port.group(1)), "token": token.group(1),
                    "protocol": "https", "source": p}
    return None


# LCU 的 platformId（腾讯服）→ 大区中文名
PLATFORM_CN = {
    "HN1": "艾欧尼亚", "HN2": "祖安", "HN3": "诺克萨斯", "HN4": "班德尔城",
    "HN5": "皮尔特沃夫", "HN6": "战争学院", "HN7": "巨神峰", "HN8": "雷瑟守备",
    "HN9": "裁决之地", "HN10": "黑色玫瑰", "HN11": "暗影岛", "HN12": "钢铁烈阳",
    "HN13": "水晶之痕", "HN14": "均衡教派", "HN15": "影流", "HN16": "守望之海",
    "HN17": "征服之海", "HN18": "卡拉曼达", "HN19": "巨龙之巢", "HN20": "皮城警备",
    "HN21": "峡谷之巅", "HN22": "教育网专区", "HN23": "男爵领域", "HN24": "峡谷之巅",
    "HN25": "无畏先锋", "HN26": "恕瑞玛", "HN27": "扭曲丛林", "HN28": "试炼之地",
}


def region_name(pid):
    if not pid:
        return ""
    return PLATFORM_CN.get(str(pid).upper(), str(pid))


# 最近查询历史（存在用户目录，最多 12 条）
HISTORY_MAX = 12


def history_file():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "LOLQuery")
    return os.path.join(d, "history.json")


def load_history():
    try:
        with io.open(history_file(), encoding="utf-8") as f:
            data = json.load(f)
        return [h for h in data if isinstance(h, dict) and h.get("name")][:HISTORY_MAX]
    except Exception:
        return []


def save_history(items):
    try:
        p = history_file()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with io.open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps(items[:HISTORY_MAX], ensure_ascii=False, indent=1))
    except Exception:
        pass


def push_history(items, entry):
    """把一条记录放到最前（同名同区只保留一条），返回新列表。"""
    key = (entry.get("name"), entry.get("tag"), entry.get("region"))
    rest = [h for h in items
            if (h.get("name"), h.get("tag"), h.get("region")) != key]
    out = [entry] + rest
    return out[:HISTORY_MAX]


def discover_lcu(extra_roots=()):
    """返回 {'port','token','protocol','source'}；找不到抛 LcuNotFound。"""
    roots = list(extra_roots) + _install_roots()
    for root in roots:
        for lf in (os.path.join(root, "lockfile"), os.path.join(root, "LeagueClient", "lockfile")):
            info = _parse_lockfile(lf)
            if info:
                return info
    for root in roots:
        info = _from_logs(root)
        if info:
            return info
    raise LcuNotFound(
        "没找到正在运行的游戏客户端。\n"
        "请先打开《英雄联盟》客户端并登录，再点『连接』。\n"
        "（本工具靠客户端自己的本地接口取数据，客户端没登录就查不了。）")


# ----------------------------------------------------------------------------
# 2. LCU 接口封装
# ----------------------------------------------------------------------------
class Lcu:
    def __init__(self, port=None, token=None, protocol="https"):
        self.port = port
        self.token = token
        self.protocol = protocol
        self.base = "%s://127.0.0.1:%s" % (self.protocol, self.port)
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        auth = base64.b64encode(("riot:%s" % self.token).encode()).decode()
        self.headers = {"Authorization": "Basic " + auth, "Accept": "application/json"}
        self._cache = {}

    # -- 底层 ------------------------------------------------------------
    def _request(self, method, path, body=None, timeout=25):
        url = self.base + path
        data = None
        headers = dict(self.headers)
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=timeout) as r:
                raw = r.read()
                if not raw:
                    return None
                ctype = r.headers.get("Content-Type", "")
                if "json" in ctype:
                    return json.loads(raw.decode("utf-8", "replace"))
                return raw
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw)
                msg = err.get("message") or raw
            except Exception:
                msg = raw
            if e.code == 404 and "No gameflow session" in msg:
                return None
            raise RuntimeError("LCU %s %s -> %s %s" % (method, path, e.code, msg)) from None

    def get(self, path, **kw):
        return self._request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self._request("POST", path, body, **kw)

    # -- 业务 ------------------------------------------------------------
    def current_summoner(self):
        return self.get("/lol-summoner/v1/current-summoner")

    def me(self):
        """当前登录玩家：合并 chat/me（gameTag、platformId）与 current-summoner（等级、头像）。"""
        base = {}
        try:
            base.update(self.get("/lol-summoner/v1/current-summoner") or {})
        except Exception:
            pass
        try:
            chat = self.get("/lol-chat/v1/me") or {}
            base.setdefault("gameName", chat.get("gameName"))
            base.setdefault("tagLine", chat.get("gameTag"))
            base["platformId"] = chat.get("platformId") or base.get("platformId")
        except Exception:
            pass
        if not base.get("tagLine") and base.get("puuid"):
            try:
                v2 = self.get("/lol-summoner/v2/summoners/puuid/%s" % base["puuid"]) or {}
                base["tagLine"] = v2.get("tagLine")
                base.setdefault("summonerLevel", v2.get("summonerLevel"))
                base.setdefault("profileIconId", v2.get("profileIconId"))
            except Exception:
                pass
        return base

    def gameflow_phase(self):
        try:
            return self.get("/lol-gameflow/v1/gameflow-phase")
        except Exception:
            return None

    def resolve_names(self, names):
        """['名字#TAG', ...] -> [summoner dict]（支持一次 10 个批量）"""
        return self.post("/lol-summoner/v2/summoners/names", list(names)) or []

    def summoner_detail(self, puuid):
        return self.get("/lol-summoner/v2/summoners/%s" % puuid)

    def match_list(self, puuid, count=20):
        return self.get("/lol-match-history/v1/products/lol/%s/matches?begIndex=0&endIndex=%d"
                        % (puuid, max(0, count - 1)))

    def match_detail(self, game_id):
        key = ("g", str(game_id))
        if key in self._cache:
            return self._cache[key]
        d = self.get("/lol-match-history/v1/games/%s" % game_id)
        self._cache[key] = d
        return d

    def recently_played(self):
        try:
            return self.get("/lol-match-history/v1/recently-played-summoners") or []
        except Exception:
            return []

    def ranked(self, puuid):
        try:
            return self.get("/lol-ranked/v1/ranked-stats/%s" % puuid)
        except Exception:
            return None

    # -- 静态资源 --------------------------------------------------------
    def _asset(self, name, path):
        if name in self._cache:
            return self._cache[name]
        fpath = os.path.join(CACHE_DIR, name)
        data = None
        try:
            data = self.get(path, timeout=40)
        except Exception:
            data = None
        if data is not None:
            try:
                os.makedirs(CACHE_DIR, exist_ok=True)
                with open(fpath, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
            except OSError:
                pass
        else:
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except OSError:
                data = [] if name != "queues.json" else []
        self._cache[name] = data or []
        return self._cache[name]

    def champions(self):
        raw = self._asset("champions.json",
                          "/lol-game-data/assets/v1/champion-summary.json")
        return {c["id"]: c for c in raw} if isinstance(raw, list) else {}

    def queues(self):
        raw = self._asset("queues.json", "/lol-game-data/assets/v1/queues.json")
        return {q["id"]: q for q in raw} if isinstance(raw, list) else {}

    def items(self):
        raw = self._asset("items.json", "/lol-game-data/assets/v1/items.json")
        return {i["id"]: i for i in raw} if isinstance(raw, list) else {}

    def spells(self):
        raw = self._asset("spells.json", "/lol-game-data/assets/v1/summoner-spells.json")
        return {i["id"]: i for i in raw} if isinstance(raw, list) else {}

    def item_icon(self, iid):
        k = ("iicon", iid)
        if k in self._cache:
            return self._cache[k]
        b = None
        path = (self.item_map().get(iid) or {}).get("iconPath")
        if path:
            try:
                b = self.get(path, timeout=15)
            except Exception:
                b = None
        self._cache[k] = b
        return b

    def spell_icon(self, sid):
        k = ("sicon", sid)
        if k in self._cache:
            return self._cache[k]
        b = None
        path = (self.spell_map().get(sid) or {}).get("iconPath")
        if path:
            try:
                b = self.get(path, timeout=15)
            except Exception:
                b = None
        self._cache[k] = b
        return b

    def item_map(self):
        if not hasattr(self, "_items"):
            try:
                self._items = self.items()
            except Exception:
                self._items = {}
        return self._items

    def spell_map(self):
        if not hasattr(self, "_spells"):
            try:
                self._spells = self.spells()
            except Exception:
                self._spells = {}
        return self._spells

    def champion_icon(self, cid):
        b = self._cache.get(("icon", cid))
        if b is not None:
            return b
        try:
            b = self.get("/lol-game-data/assets/v1/champion-icons/%d.png" % cid, timeout=20)
        except Exception:
            b = None
        self._cache[("icon", cid)] = b
        return b

    def profile_icon(self, icon_id):
        k = ("picon", icon_id)
        if k in self._cache:
            return self._cache[k]
        b = None
        for p in ("/lol-game-data/assets/v1/profile-icons/%s.jpg",
                  "/lol-game-data/assets/v1/profile-icons/%s.png"):
            try:
                b = self.get(p % icon_id, timeout=15)
                if b:
                    break
            except Exception:
                continue
        self._cache[k] = b
        return b


# ----------------------------------------------------------------------------
# MVP / SVP：官方不公开评分算法，这里用 KDA + 伤害 + 补刀 + 经济 + 视野合成，
# 只在同一局里横向排序，胜方最高分记 MVP、负方最高分记 SVP。
# ----------------------------------------------------------------------------
def perf_score(r):
    k = r.get("kills", 0) or 0
    d = r.get("deaths", 0) or 0
    a = r.get("assists", 0) or 0
    kda = (k + a) / float(max(1, d))
    return (kda * 3.0 + k * 0.5 + a * 0.35
            + (r.get("damage", 0) or 0) / 1200.0
            + (r.get("cs", 0) or 0) * 0.02
            + min(r.get("gold", 0) or 0, 20000) / 2000.0
            + (r.get("ward", 0) or 0) * 0.05)


def pick_mvp(rows):
    """返回 (mvp_row, svp_row)。"""
    rows = rows or []
    win = [r for r in rows if r.get("win")]
    lose = [r for r in rows if not r.get("win")]
    mvp = max(win, key=perf_score) if win else None
    svp = max(lose, key=perf_score) if lose else None
    return mvp, svp


def brief_tag(r):
    """给对局卡片/详情行用的 MVP/SVP 摘要。"""
    if not r:
        return None
    return {"name": r.get("name"), "tag": r.get("tag"),
            "champion": r.get("champion"),
            "kda": "%s/%s/%s" % (r.get("kills", 0), r.get("deaths", 0),
                                 r.get("assists", 0)),
            "puuid": r.get("puuid")}


# ----------------------------------------------------------------------------
# 3. 数据整形
# ----------------------------------------------------------------------------
def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(LOCAL_TZ)
    except Exception:
        return None


def fmt_duration(sec):
    try:
        sec = int(sec)
    except Exception:
        return "-"
    if sec > 86400:          # 老接口用的是毫秒
        sec //= 1000
    return "%d:%02d" % (sec // 60, sec % 60)


def fmt_time(dt):
    if not dt:
        return "-"
    now = datetime.now(LOCAL_TZ)
    if dt.date() == now.date():
        return "今天 " + dt.strftime("%H:%M")
    if (now.date() - dt.date()).days == 1:
        return "昨天 " + dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


class Engine:
    """把 LCU 原始数据整理成界面/CLI 用的结构。"""

    def __init__(self, lcu, log=None):
        self.lcu = lcu
        self.log = log or (lambda *a: None)
        self.champs = {}
        self.queues = {}
        self.premade_groups = {}
        self._premade_games = {}

    def warm_up(self):
        try:
            self.champs = self.lcu.champions()
        except Exception as e:
            self.log("英雄数据加载失败：%s" % e)
        try:
            self.queues = self.lcu.queues()
        except Exception as e:
            self.log("队列数据加载失败：%s" % e)

    def champ_name(self, cid):
        c = self.champs.get(cid)
        if not c:
            return "英雄#%s" % cid
        name = c.get("name") or c.get("alias") or str(cid)
        desc = c.get("description") or ""
        return "%s(%s)" % (name, desc) if desc and desc != name else name

    def queue_name(self, qid):
        q = self.queues.get(qid)
        if q:
            for k in ("shortName", "name", "description"):
                if q.get(k):
                    return q[k]
        known = {420: "单双排", 440: "灵活排位", 400: "匹配", 430: "匹配",
                 450: "极地大乱斗", 2400: "海克斯大乱斗", 1700: "斗技场",
                 900: "无限火力", 720: "克隆大作战", 830: "人机", 840: "人机",
                 850: "人机", 1020: "特殊模式", 1300: "训练营", 0: "自定义"}
        return known.get(qid, "模式%s" % qid)

    # -- 玩家信息 --------------------------------------------------------
    def find_summoner(self, text):
        """支持 '名字#TAG'、纯名字、puuid。返回 (summoner_dict, note)"""
        text = text.strip()
        if not text:
            raise ValueError("请输入召唤师名字")
        if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text):
            d = self.lcu.summoner_detail(text)
            if d:
                return d, "按 PUUID 查询"
            raise ValueError("查不到这个 PUUID")
        res = self.lcu.resolve_names([text])
        if res:
            return res[0], "公开信息"
        if "#" in text:
            raise ValueError("查不到「%s」，请确认名字和 #后面的编号" % text)
        # 没写 tag：先试自己好友/最近同场玩家
        for p in self.lcu.recently_played():
            if p.get("gameName") == text:
                full = "%s#%s" % (p.get("gameName"), p.get("tagLine"))
                res = self.lcu.resolve_names([full])
                if res:
                    return res[0], "来自最近同场玩家"
        raise ValueError("请把名字写成「名字#编号」的形式（编号在客户端头像旁边，"
                         "例如 示例玩家#12345），也可以直接粘贴 PUUID。")

    def ranked_summary(self, puuid):
        r = self.lcu.ranked(puuid) or {}
        qmap = r.get("queues") or {}
        if isinstance(qmap, list):      # 新版客户端这里是数组
            qmap = {q.get("queueType"): q for q in qmap if isinstance(q, dict)}
        out = []
        for key, label in (("RANKED_SOLO_5x5", "单双排"),
                           ("RANKED_FLEX_SR", "灵活排位"),
                           ("RANKED_TFT", "云顶")):
            q = qmap.get(key) or {}
            tier = q.get("tier") or ""
            if not tier:
                continue
            div = q.get("division") or ""
            lp = q.get("leaguePoints") or 0
            w, l = q.get("wins") or 0, q.get("losses") or 0
            name = "%s %s %d分" % (tier, div if div not in ("NA", "") else "", lp)
            out.append((label, name.strip(), w, l))
        return out

    # -- 战绩 ------------------------------------------------------------
    def match_brief(self, g, puuid):
        """列表返回的 games[] 只含本人 participant，直接取。"""
        p = (g.get("participants") or [{}])[0]
        st = p.get("stats") or {}
        dt = parse_iso(g.get("gameCreationDate"))
        return {
            "gameId": g.get("gameId"),
            "date": dt,
            "when": fmt_time(dt),
            "queueId": g.get("queueId"),
            "queue": self.queue_name(g.get("queueId")),
            "duration": fmt_duration(g.get("gameDuration")),
            "championId": p.get("championId"),
            "champion": self.champ_name(p.get("championId")),
            "kills": st.get("kills", 0),
            "deaths": st.get("deaths", 0),
            "assists": st.get("assists", 0),
            "win": bool(st.get("win")),
            "cs": (st.get("totalMinionsKilled") or 0) + (st.get("neutralMinionsKilled") or 0),
            "damage": st.get("totalDamageDealtToChampions", 0),
            "gold": st.get("goldEarned", 0),
            "vision": st.get("visionScore", 0),
            "level": st.get("champLevel", 0),
            "items": [st.get("item%d" % i, 0) for i in range(7)],
            "kda": "%.2f" % (((st.get("kills", 0) + st.get("assists", 0)) /
                              max(1, st.get("deaths", 0)))),
        }

    def scan_premade(self, game_ids, min_games=2):
        """扫描最近对局，找出反复同队的人。

        判定：同一队里两个人共同出场 >= min_games 次，就认为是固定开黑。
        返回 {gameId: {puuid: 组号}}，组号从 1 开始；同时 self.premade_groups
        里存 {组号: {"members": [...], "names": [...], "games": n}}。
        """
        details = {}
        names = {}
        for gid in game_ids:
            d = self.lcu.match_detail(gid)
            if not d:
                continue
            ident = {i["participantId"]: (i.get("player") or {})
                     for i in d.get("participantIdentities") or []}
            teams = {}
            for p in d.get("participants") or []:
                pl = ident.get(p.get("participantId"), {})
                k = pl.get("puuid")
                if not k:
                    continue
                teams.setdefault(p.get("teamId"), set()).add(k)
                names[k] = "%s#%s" % (pl.get("gameName") or pl.get("summonerName") or "?",
                                      pl.get("tagLine") or "")
            details[gid] = teams

        pair = {}
        for gid, teams in details.items():
            for ks in teams.values():
                ks = sorted(ks)
                for i in range(len(ks)):
                    for j in range(i + 1, len(ks)):
                        pair[(ks[i], ks[j])] = pair.get((ks[i], ks[j]), 0) + 1

        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for (a, b), n in pair.items():
            if n >= min_games:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra

        # 收集每个连通块（>=2 人）
        comp = {}
        for k in parent:
            comp.setdefault(find(k), set()).add(k)
        groups = {}
        for root, members in comp.items():
            if len(members) < 2:
                continue
            # 同场次数：这一队里至少有 2 个成员同时出现的局数
            games = 0
            for gid, teams in details.items():
                if any(len(members & ks) >= 2 for ks in teams.values()):
                    games += 1
            groups[root] = {"members": sorted(members),
                            "names": [names.get(m, m) for m in sorted(members)],
                            "games": games}

        # 组号按「同场次数」降序，1 号是最稳定的车队
        order = sorted(groups.items(), key=lambda kv: -kv[1]["games"])
        gid_of = {}
        self.premade_groups = {}
        for idx, (root, info) in enumerate(order, 1):
            info["id"] = idx
            self.premade_groups[idx] = info
            for m in info["members"]:
                gid_of[m] = idx

        per_game = {}
        self._premade_games = {}
        for gid, teams in details.items():
            m = {}
            for ks in teams.values():
                for k in ks:
                    if k in gid_of:
                        m[k] = gid_of[k]
            per_game[gid] = m
            self._premade_games[str(gid)] = m
        return per_game

    def player(self, name, count=20):
        """查询一个玩家的完整信息 + 最近战绩。"""
        s, note = self.find_summoner(name)
        puuid = s.get("puuid")
        raw = self.lcu.match_list(puuid, count)
        games = ((raw or {}).get("games") or {})
        glist = games.get("games") or []
        briefs = [self.match_brief(g, puuid) for g in glist][:max(1, count)]
        premade = self.scan_premade([b["gameId"] for b in briefs])
        for b in briefs:
            gmap = premade.get(b["gameId"]) or {}
            mine = gmap.get(puuid)
            # 这一局里、和我同组的实际人数（不是我所在车队的全部人数）
            same = [k for k, g in gmap.items() if g == mine] if mine else []
            info = self.premade_groups.get(mine) or {}
            nmap = dict(zip(info.get("members", []), info.get("names", [])))
            b["premade_id"] = mine
            b["premade_count"] = len(same)
            b["premade_mates"] = [nmap.get(k, k) for k in same if k != puuid]
            b["premade_total"] = len(info.get("members", []))
            try:
                rows = (self.detail_rows(b["gameId"]) or {}).get("rows") or []
                mvp, svp = pick_mvp(rows)
                b["mvp"] = brief_tag(mvp)
                b["svp"] = brief_tag(svp)
                b["i_mvp"] = bool(mvp and mvp.get("puuid") == puuid)
                b["i_svp"] = bool(svp and svp.get("puuid") == puuid)
            except Exception:
                b["mvp"] = b["svp"] = None
                b["i_mvp"] = b["i_svp"] = False
        wins = sum(1 for b in briefs if b["win"])
        total = len(briefs)
        champs = {}
        for b in briefs:
            champs[b["champion"]] = champs.get(b["champion"], 0) + 1
        top = sorted(champs.items(), key=lambda x: -x[1])[:4]
        return {
            "summoner": s,
            "note": note,
            "privacy": s.get("privacy", "?"),
            "level": s.get("summonerLevel"),
            "iconId": s.get("profileIconId"),
            "ranked": self.ranked_summary(puuid),
            "matches": briefs,
            "stats": {
                "total": total,
                "wins": wins,
                "losses": total - wins,
                "winrate": ("%.0f%%" % (wins * 100.0 / total)) if total else "-",
                "top_champs": top,
                "time_span": (
                    (briefs[-1]["date"], briefs[0]["date"]) if briefs else (None, None)
                ),
            },
        }

    def premade_at(self, game_id):
        """某局的开黑分组（需要先跑过 scan_premade）。"""
        return (self._premade_games or {}).get(str(game_id)) or {}

    def detail_rows(self, game_id):
        """某场对局的 10 人数据。"""
        d = self.lcu.match_detail(game_id)
        if not d:
            return None
        idents = {i["participantId"]: (i.get("player") or {})
                  for i in d.get("participantIdentities") or []}
        rows = []
        for p in d.get("participants") or []:
            st = p.get("stats") or {}
            pl = idents.get(p.get("participantId"), {})
            rows.append({
                "name": pl.get("gameName") or pl.get("summonerName") or "?",
                "tag": pl.get("tagLine") or "",
                "puuid": pl.get("puuid"),
                "teamId": p.get("teamId"),
                "champion": self.champ_name(p.get("championId")),
                "kills": st.get("kills", 0),
                "deaths": st.get("deaths", 0),
                "assists": st.get("assists", 0),
                "win": bool(st.get("win")),
                "cs": (st.get("totalMinionsKilled") or 0) + (st.get("neutralMinionsKilled") or 0),
                "gold": st.get("goldEarned", 0),
                "damage": st.get("totalDamageDealtToChampions", 0),
                "level": st.get("champLevel", 0),
                "ward": st.get("visionScore", 0),
                "items": [st.get("item%d" % i, 0) for i in range(7)],
                "spell1": p.get("spell1Id"),
                "spell2": p.get("spell2Id"),
                "championId": p.get("championId"),
                "quadra": st.get("quadraKills", 0),
                "penta": st.get("pentaKills", 0),
                "firstBlood": bool(st.get("firstBloodKill")),
            })
        gmap = self.premade_at(str(game_id))
        for r in rows:
            r["premade_id"] = gmap.get(r.get("puuid"))
        rows.sort(key=lambda r: (r["teamId"], -r["damage"]))
        return {"rows": rows, "game": d,
                "premade_groups": {g: v for g, v in self.premade_groups.items()
                                   if g in set(gmap.values())},
                "queue": self.queue_name(d.get("queueId")),
                "duration": fmt_duration(d.get("gameDuration")),
                "when": fmt_time(parse_iso(d.get("gameCreationDate")))}


# ----------------------------------------------------------------------------
# 4. 导出（GUI 与命令行共用）
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# 5. 命令行
# ----------------------------------------------------------------------------
def cli_main(argv):
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    port = token = None
    limit = 20
    if "--limit" in argv:
        try:
            limit = max(1, min(200, int(argv[argv.index("--limit") + 1])))
        except Exception:
            pass
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    if "--token" in argv:
        token = argv[argv.index("--token") + 1]
    name = None
    skip = set()
    for flag in ("--port", "--token", "--limit"):
        if flag in argv:
            i = argv.index(flag)
            skip.update({i, i + 1})
    for i, a in enumerate(argv):
        if i in skip or a.startswith("--"):
            continue
        name = a
        break
    if not name:
        print(__doc__)
        return 2
    try:
        if port and token:
            info = {"port": port, "token": token, "protocol": "https", "source": "命令行参数"}
        else:
            info = discover_lcu()
    except LcuNotFound as e:
        print(e)
        return 3
    lcu = Lcu(info["port"], info["token"])
    eng = Engine(lcu, log=lambda m: print("[*]", m))
    eng.warm_up()
    try:
        data = eng.player(name, limit)
    except Exception as e:
        print("查询失败：", e)
        return 1

    if as_json:
        out = dict(data)
        out["matches"] = [{k: (v.isoformat() if isinstance(v, datetime) else v)
                           for k, v in m.items()} for m in data["matches"]]
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return 0
    s = data["summoner"]
    print("=" * 78)
    print("%s#%s   等级 %s   战绩隐私：%s" % (s.get("gameName"), s.get("tagLine"),
                                              data["level"], data["privacy"]))
    print("（提示：隐私开关拦不住本工具，LCU 内部接口不做过滤。）" if data["privacy"] == "PRIVATE"
          else "（%s）" % data["note"])
    for label, rank, w, l in data["ranked"]:
        print("   %s：%s   %d胜 %d负" % (label, rank, w, l))
    st = data["stats"]
    print("最近 %d 场：%d胜 %d负  胜率 %s   常用英雄 %s"
          % (st["total"], st["wins"], st["losses"], st["winrate"],
             "、".join("%s×%d" % (k, v) for k, v in st["top_champs"]) or "-"))
    print("=" * 78)
    print("%-12s %-14s %-16s %-6s %-7s %s" %
          ("时间", "模式", "英雄", "结果", "KDA", "时长"))
    print("-" * 78)
    for m in data["matches"]:
        print("%-12s %-14s %-16s %-6s %-7s %s" %
              (m["when"], m["queue"][:12], m["champion"][:14],
               "胜利" if m["win"] else "失败",
               "%d/%d/%d" % (m["kills"], m["deaths"], m["assists"]), m["duration"]))
    return 0


# ----------------------------------------------------------------------------
# 5. 图形界面
# ============================================================================
def _enable_dpi_awareness():
    """先声明 DPI 感知，再把 Tk 的缩放校准回 96DPI，避免高 DPI 下界面被放大。"""
    if sys.platform == "win32":
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)   # 系统级 DPI 感知
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _resource_path(name):
    """打包成 exe 后资源在临时解包目录，源码运行时在当前目录。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


def _set_window_icon(root):
    """窗口图标：优先 ico，其次 png；找不到就静默跳过。"""
    for name in ("lolquery.ico", "lolquery.png"):
        path = _resource_path(name)
        if not os.path.exists(path):
            continue
        try:
            if name.endswith(".ico"):
                root.iconbitmap(default=path)
                return
        except Exception:
            pass
        try:
            img = tk.PhotoImage(file=path)
            root.iconphoto(True, img)
            root._icon_ref = img          # 防止被 GC
            return
        except Exception:
            continue


def _round_corners(img, radius=0):
    """把 PIL 图片裁成圆角（radius=0 表示只做圆形遮罩用不上）。"""
    return img


def gui_main(argv):
    import queue
    import tkinter as tk
    from tkinter import ttk, messagebox

    _enable_dpi_awareness()

    # ---- 配色 ----------------------------------------------------------
    BG = "#11151f"
    CARD = "#1a2030"
    CARD2 = "#212a3d"
    LINE = "#2a3346"
    FG = "#e8edf7"
    DIM = "#8b9ab4"
    ACCENT = "#3ea6ff"
    WIN = "#4ecb71"
    LOSE = "#ff5c5c"
    WIN_BG = "#16281c"
    LOSE_BG = "#2a171b"
    # 开黑组配色（组 1..4）
    SQUAD = ["#ffb44d", "#59d0ff", "#c98bff", "#7ce38b"]
    SQUAD_BG = ["#3a2b12", "#0f2b38", "#241638", "#12301b"]
    WIN_HOV = "#24573a"
    LOSE_HOV = "#5e2a33"

    root = tk.Tk()
    root.title(APP_NAME)
    _set_window_icon(root)
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
    W = int(min(1520 * scale, sw * 0.94))
    H = int(min(880 * scale, sh * 0.88))
    root.geometry("%dx%d+%d+%d" % (W, H, max(0, (sw - W) // 2), max(0, (sh - H) // 3)))
    root.minsize(int(1100 * scale), int(660 * scale))
    root.configure(bg=BG)

    F = "Microsoft YaHei UI"

    def px(v):
        return int(v * scale)

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(".", background=BG, foreground=FG, fieldbackground=CARD2, font=(F, 10))
    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=CARD)
    style.configure("TLabel", background=BG, foreground=FG)
    style.configure("Dim.TLabel", background=BG, foreground=DIM, font=(F, 9))
    style.configure("Title.TLabel", font=(F, 16, "bold"), foreground=ACCENT, background=BG)
    style.configure("Name.TLabel", font=(F, 20, "bold"), background=BG, foreground=FG)
    style.configure("Tag.TLabel", font=(F, 10), background=BG, foreground=DIM)
    style.configure("Big.TLabel", font=(F, 22, "bold"), background=BG, foreground=FG)
    style.configure("TButton", background=CARD2, foreground=FG, borderwidth=0, padding=(10, 6))
    style.map("TButton", background=[("active", "#31405c")])
    style.configure("Accent.TButton", background=ACCENT, foreground="#06101e",
                    font=(F, 10, "bold"), borderwidth=0, padding=(14, 6))
    style.map("Accent.TButton", background=[("active", "#66baff")])
    style.configure("TEntry", fieldbackground=CARD2, foreground=FG, insertcolor=FG,
                    bordercolor=LINE, lightcolor=LINE, darkcolor=LINE)
    style.configure("TSeparator", background=LINE)

    state = {"lcu": None, "eng": None, "data": None, "det": None,
             "q": queue.Queue(), "busy": False, "sel": 0,
             "imgs": {}, "scroll": None,
             "history": load_history(), "me": None}

    # ====================================================================
    # 顶部：标题 + 连接
    # ====================================================================
    top = ttk.Frame(root, padding=(px(16), px(10), px(16), px(4)))
    top.pack(fill="x")
    left_top = ttk.Frame(top)
    left_top.pack(side="left")
    ttk.Label(left_top, text="LOL 战绩查询", style="Title.TLabel").pack(side="left")
    ttk.Label(left_top, text="  免费版 · 本机客户端直查 · 隐藏战绩同样可见",
              style="Dim.TLabel").pack(side="left", pady=(px(6), 0))

    right_top = ttk.Frame(top)
    right_top.pack(side="right")
    conn_lbl = ttk.Label(right_top, text="未连接", style="Dim.TLabel")
    conn_lbl.pack(side="right", padx=(px(10), 0))
    conn_btn = ttk.Button(right_top, text="连接客户端", style="Accent.TButton")
    conn_btn.pack(side="right")

    # ====================================================================
    # 搜索行
    # ====================================================================
    row = ttk.Frame(root, padding=(px(16), px(2), px(16), px(8)))
    row.pack(fill="x")
    ttk.Label(row, text="召唤师", foreground=DIM, background=BG,
              font=(F, 10)).pack(side="left", padx=(0, px(8)))
    name_var = tk.StringVar()
    ent = ttk.Entry(row, textvariable=name_var, width=24, font=(F, 12))
    ent.pack(side="left", ipady=px(3))
    search_btn = ttk.Button(row, text="查询", style="Accent.TButton", width=7)
    search_btn.pack(side="left", padx=px(8))
    ttk.Label(row, text="名字#编号，回车即查", style="Dim.TLabel").pack(side="left", padx=px(10))

    # ====================================================================
    # 玩家卡片
    # ====================================================================
    card = tk.Frame(root, bg=CARD, bd=0, highlightthickness=px(1),
                    highlightbackground=LINE)
    card.pack(fill="x", padx=px(16), pady=(0, px(8)))

    icon_lbl = tk.Label(card, bg=CARD, bd=0)
    icon_lbl.pack(side="left", padx=px(12), pady=px(10))

    who = tk.Frame(card, bg=CARD)
    who.pack(side="left", pady=px(10))
    name_lbl = tk.Label(who, text="未选择玩家", bg=CARD, fg=FG,
                        font=(F, 19, "bold"), anchor="w")
    name_lbl.pack(anchor="w")
    sub_lbl = tk.Label(who, text="点右上角『连接客户端』，启动后自动查你本人；也可输入「名字#编号」查别人",
                       bg=CARD, fg=DIM, font=(F, 9), anchor="w", justify="left")
    sub_lbl.pack(anchor="w", pady=(px(2), 0))

    # 右侧四个统计块
    stats_box = tk.Frame(card, bg=CARD)
    stats_box.pack(side="right", padx=px(14), pady=px(8))

    def stat_cell(parent, title):
        f = tk.Frame(parent, bg=CARD)
        tk.Label(f, text=title, bg=CARD, fg=DIM, font=(F, 9)).pack()
        v = tk.Label(f, text="-", bg=CARD, fg=FG, font=(F, 16, "bold"))
        v.pack()
        f.pack(side="left", padx=px(12))
        return v

    st_win = stat_cell(stats_box, "最近战绩")
    st_rank = stat_cell(stats_box, "排位")

    # ====================================================================
    # 最近查询（头像卡片，点一下直接切过去）
    # ====================================================================
    hist_wrap = tk.Frame(root, bg=BG)

    def _hist_avatar(cv, icon_id, champ_id=None):
        if champ_id:
            _load_champ_icon(cv, champ_id, 34)
            return
        lcu = state["lcu"]
        if not icon_id or lcu is None:
            return

        def work():
            try:
                b = lcu.profile_icon(icon_id)
            except Exception:
                b = None
            photo = _make_img(b, px(34), circle=True) if b else None

            def apply():
                if photo:
                    cv.delete("all")
                    cv.create_image(0, 0, anchor="nw", image=photo)
                    cv.image = photo
            state["q"].put(apply)
        threading.Thread(target=work, daemon=True).start()

    def pick_history(h):
        name_var.set("%s#%s" % (h.get("name"), h.get("tag")))
        do_search()

    def clear_history():
        state["history"] = []
        save_history([])
        render_history()

    def render_history():
        state["hist_cards"] = []
        for w in hist_wrap.winfo_children():
            w.destroy()
        items = state["history"]
        if not items:
            hist_wrap.pack_forget()
            return
        hist_wrap.pack(fill="x", padx=px(16), pady=(0, px(8)), before=card)
        head = tk.Frame(hist_wrap, bg=BG)
        head.pack(side="left", padx=(0, px(8)))
        tk.Label(head, text="最近查询", bg=BG, fg=DIM, font=(F, 9)).pack()
        for h in items[:6]:
            c = tk.Frame(hist_wrap, bg=CARD, bd=0, highlightthickness=px(1),
                         highlightbackground=LINE, cursor="hand2")
            c.pack(side="left", padx=(0, px(6)))
            cv = tk.Canvas(c, width=px(34), height=px(34), bg=CARD2,
                           highlightthickness=0)
            cv.pack(side="left", padx=px(6), pady=px(6))
            if h.get("level"):
                tk.Label(cv, text=str(h["level"]), bg="#2f8f4e", fg="#0b120c",
                         font=(F, 7, "bold"), padx=px(2), pady=0,
                         bd=0).place(relx=0.0, rely=1.0, anchor="sw")
            tx = tk.Frame(c, bg=CARD)
            tx.pack(side="left", padx=(0, px(10)), pady=px(4))
            nm = "%s#%s" % (h.get("name"), h.get("tag") or "")
            tk.Label(tx, text=nm[:14], bg=CARD, fg=FG, font=(F, 10, "bold"),
                     anchor="w").pack(anchor="w")
            tail = h.get("region") or ""
            if h.get("level"):
                tail = (tail + " · Lv.%s" % h["level"]).strip(" ·")
            tk.Label(tx, text=tail, bg=CARD, fg=DIM, font=(F, 8),
                     anchor="w").pack(anchor="w")
            state["hist_cards"].append((c, h))
            bind_clickable(c, HOVER_BG, (lambda hh=h: pick_history(hh)),
                           hint=None)
            _hist_avatar(cv, h.get("iconId"), h.get("champId"))
        clr = tk.Label(hist_wrap, text="清空", bg=BG, fg=DIM, font=(F, 8),
                       cursor="hand2")
        clr.pack(side="left", padx=px(2))
        clr.bind("<Button-1>", lambda e: clear_history())

    # ====================================================================
    # 主体：左侧对局卡片 / 右侧本局详情
    # ====================================================================
    body = ttk.Frame(root, padding=(px(16), 0, px(16), px(4)))
    body.pack(fill="both", expand=True)
    body.columnconfigure(0, weight=6, minsize=px(700))
    body.columnconfigure(1, weight=5, minsize=px(620))
    body.rowconfigure(0, weight=1)

    # ---------- 左：对局卡片列表 ----------
    left_wrap = tk.Frame(body, bg=BG)
    left_wrap.grid(row=0, column=0, sticky="nsew", padx=(0, px(8)))
    lhead = tk.Frame(left_wrap, bg=BG)
    lhead.pack(fill="x", pady=(0, px(4)))
    tk.Label(lhead, text="最近对局", bg=BG, fg=FG, font=(F, 11, "bold")).pack(side="left")
    tk.Label(lhead, text="  点一下展开这一局的 10 人", bg=BG, fg=DIM,
             font=(F, 9)).pack(side="left")

    lv = tk.Frame(left_wrap, bg=BG)
    lv.pack(fill="both", expand=True)
    lcv = tk.Canvas(lv, bg=BG, bd=0, highlightthickness=0)
    lsb = ttk.Scrollbar(lv, orient="vertical", command=lcv.yview)
    lcv.configure(yscrollcommand=lsb.set)
    lsb.pack(side="right", fill="y")
    lcv.pack(side="left", fill="both", expand=True)
    linner = tk.Frame(lcv, bg=BG)
    lwin = lcv.create_window((0, 0), window=linner, anchor="nw")

    def _lresize(_e=None):
        lcv.configure(scrollregion=lcv.bbox("all"))
        lcv.itemconfigure(lwin, width=lcv.winfo_width())
    linner.bind("<Configure>", _lresize)
    lcv.bind("<Configure>", _lresize)

    def _wheel(e):
        lcv.yview_scroll(int(-1 * (e.delta / 120)), "units")
    lcv.bind_all("<MouseWheel>", _wheel)

    # ---------- 右：本局详情 ----------
    right_wrap = tk.Frame(body, bg=BG)
    right_wrap.grid(row=0, column=1, sticky="nsew")
    rhead = tk.Frame(right_wrap, bg=BG)
    rhead.pack(fill="x", pady=(0, px(4)))
    det_title = tk.Label(rhead, text="本局详情", bg=BG, fg=FG,
                         font=(F, 11, "bold"))
    det_title.pack(side="left")
    det_sub = tk.Label(rhead, text="  鼠标移到 ID 上会放大，点一下直接查他", bg=BG, fg=DIM, font=(F, 9))
    det_sub.pack(side="left")

    dv = tk.Frame(right_wrap, bg=BG)
    dv.pack(fill="both", expand=True)
    dcv = tk.Canvas(dv, bg=BG, bd=0, highlightthickness=0)
    dsb = ttk.Scrollbar(dv, orient="vertical", command=dcv.yview)
    dcv.configure(yscrollcommand=dsb.set)
    dsb.pack(side="right", fill="y")
    dcv.pack(side="left", fill="both", expand=True)
    dinner = tk.Frame(dcv, bg=BG)
    dwin = dcv.create_window((0, 0), window=dinner, anchor="nw")

    def _dresize(_e=None):
        dcv.configure(scrollregion=dcv.bbox("all"))
        dcv.itemconfigure(dwin, width=dcv.winfo_width())
    dinner.bind("<Configure>", _dresize)
    dcv.bind("<Configure>", _dresize)

    def _dwheel(e):
        dcv.yview_scroll(int(-1 * (e.delta / 120)), "units")
    dcv.bind("<MouseWheel>", _dwheel)

    # ====================================================================
    # 日志
    # ====================================================================
    logf = tk.Frame(root, bg="#0b0f16")
    logf.pack(fill="x", padx=px(16), pady=(0, px(8)))
    logbox = tk.Text(logf, height=3, bg="#0b0f16", fg="#7f8fa9", bd=0,
                     font=("Consolas", 9), wrap="word", padx=px(8), pady=px(4))
    logbox.pack(fill="x")
    logbox.configure(state="disabled")
    logbox.tag_configure("ok", foreground=WIN)
    logbox.tag_configure("err", foreground=LOSE)
    logbox.tag_configure("hl", foreground=ACCENT)

    def log(msg, tag=None):
        def _():
            logbox.configure(state="normal")
            logbox.insert("end", "[%s] %s\n" % (time.strftime("%H:%M:%S"), msg), tag or ())
            logbox.see("end")
            logbox.configure(state="disabled")
        state["q"].put(_)

    # ====================================================================
    # 图片工具（PIL 缩放 + 圆角，缓存）
    # ====================================================================
    try:
        from PIL import Image, ImageDraw, ImageTk
        HAS_PIL = True
    except Exception:
        HAS_PIL = False

    def _make_img(raw, size, circle=False):
        """raw bytes -> PhotoImage（缩放；circle=True 时裁成圆形）。返回 (photo, kept raw)。"""
        if not raw:
            return None
        key = (hash(raw), size, circle)
        if key in state["imgs"]:
            return state["imgs"][key]
        try:
            if HAS_PIL:
                import io as _io
                im = Image.open(_io.BytesIO(raw)).convert("RGBA")
                im = im.resize((size, size), Image.LANCZOS)
                if circle:
                    mask = Image.new("L", (size, size), 0)
                    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
                    im.putalpha(mask)
                photo = ImageTk.PhotoImage(im)
            else:
                photo = tk.PhotoImage(data=base64.b64encode(raw).decode("ascii"))
        except Exception:
            return None
        state["imgs"][key] = photo
        return photo

    def _fetch_async(fn, cb):
        def work():
            try:
                r = fn()
            except Exception:
                r = None
            state["q"].put(lambda: cb(r))
        threading.Thread(target=work, daemon=True).start()

    # ====================================================================
    # 连接
    # ====================================================================
    def connect(verbose=True):
        try:
            inf = discover_lcu()
        except LcuNotFound as e:
            if verbose:
                log(str(e).replace("\n", " "), "err")
                messagebox.showwarning(APP_NAME, str(e))
            conn_lbl.configure(text="未连接")
            return False
        lcu = Lcu(inf["port"], inf["token"])
        try:
            me = lcu.me()
        except Exception as e:
            log("连接失败：%s" % e, "err")
            conn_lbl.configure(text="未连接")
            return False
        state["lcu"] = lcu
        state["me"] = me
        eng = Engine(lcu, log=lambda m: log(m))
        state["eng"] = eng
        conn_lbl.configure(text="已连接 :%s · %s" % (inf["port"], me.get("gameName", "")))
        log("已连接端口 %s（凭据来自 %s）" % (inf["port"],
                                       os.path.basename(str(inf["source"]))), "ok")
        threading.Thread(target=eng.warm_up, daemon=True).start()
        if not name_var.get().strip():
            name_var.set("%s#%s" % (me.get("gameName"), me.get("tagLine")))
        return True

    def ensure_conn():
        return True if state["lcu"] is not None else connect()

    # ====================================================================
    # 渲染：玩家卡片
    # ====================================================================
    def set_profile_icon(icon_id):
        lcu = state["lcu"]

        def work():
            b = lcu.profile_icon(icon_id) if lcu else None
            photo = _make_img(b, px(64), circle=True) if b else None

            def apply():
                if photo:
                    icon_lbl.configure(image=photo)
                    icon_lbl.image = photo
            state["q"].put(apply)
        threading.Thread(target=work, daemon=True).start()

    def render_player(data):
        state["data"] = data
        s = data["summoner"]
        st = data["stats"]
        name_lbl.configure(text="%s#%s" % (s.get("gameName"), s.get("tagLine")))
        rank_txt = "、".join("%s" % rk for lab, rk, w, l in data["ranked"]) or "无排位"
        ptext = "战绩已隐藏 · 本工具照样能查" if data["privacy"] == "PRIVATE" else "战绩公开"
        sub_lbl.configure(
            text="等级 %s    %s\n%s   最近 %d 场  %d 胜 %d 负" %
                 (data["level"], ptext, rank_txt, st["total"], st["wins"], st["losses"]))
        st_win.configure(text="%s 胜率 %s" % (st["winrate"], ""), fg=(WIN if st["wins"] >= st["losses"] else LOSE))
        st_rank.configure(text=str(data["level"]), fg=FG)
        if data.get("iconChampionId"):
            _load_champ_icon(icon_lbl, data["iconChampionId"], 66)
        elif data.get("iconId") is not None:
            set_profile_icon(data["iconId"])
        log("查询完成：%s#%s，%d 场对局（隐私=%s）" %
            (s.get("gameName"), s.get("tagLine"), st["total"], data["privacy"]), "ok")
        if state.get("demo"):
            build_match_cards(data["matches"])
            clear_detail("点左边的对局卡片，看这一局的 10 人")
            if data["matches"]:
                state["sel"] = 0
                load_detail(0)
            return
        try:
            entry = {"name": s.get("gameName"), "tag": s.get("tagLine"),
                     "region": region_name((state.get("me") or {}).get("platformId")),
                     "level": data["level"], "iconId": data.get("iconId"),
                     "ts": int(time.time())}
            state["history"] = push_history(state["history"], entry)
            save_history(state["history"])
            render_history()
        except Exception:
            pass

        build_match_cards(data["matches"])
        clear_detail("点左边的对局卡片，看这一局的 10 人")
        if data["matches"]:
            state["sel"] = 0
            load_detail(0)

    # ====================================================================
    # 渲染：对局卡片列表
    # ====================================================================
    def _short(t, n):
        t = str(t or "")
        return t if len(t) <= n else t[:n - 1] + "\u2026"

    def icon_box(parent, size, bg, use_grid=None, col=0):
        """固定 size×size 像素的容器 + 内部图片标签。返回 (frame, label)。"""
        f = tk.Frame(parent, bg=bg, width=size, height=size)
        f.pack_propagate(False)
        f.grid_propagate(False)
        lb = tk.Label(f, bg=bg, bd=0)
        lb.pack(fill="both", expand=True)
        if use_grid is None:
            f.pack(side="left")
        else:
            f.grid(row=0, column=col, padx=px(1))
        return f, lb

    def _num(v):
        try:
            v = int(v)
        except Exception:
            return str(v)
        if v >= 10000:
            return "%.1f万" % (v / 10000.0)
        return str(v)

    def clear_children(f):
        for w in f.winfo_children():
            w.destroy()

    # ---- 悬停/单击反馈：整行可点，ID 悬停放大，按下有闪光 ----
    HOVER_BG = "#2e5088"      # 悬停底色：明显偏亮偏蓝
    FLASH_BG = "#4d86d6"      # 按下瞬间
    HINT_FG = "#9fe0ff"

    def _walk(w):
        yield w
        for c in w.winfo_children():
            for x in _walk(c):
                yield x

    def bind_clickable(root_w, hover_bg, on_click, zoom=None,
                       flash_ms=130, delay_ms=0, hint=None, hint_text="查看 \u203a"):
        """整棵子树：悬停换底色 + 放大 zoom 标签 + 浮出提示；单击闪光后执行。

        zoom = (label, font_small, font_big, fg_small, fg_big) 或 None
        hint = 预先建好、宽度固定的 Label（平时空文本），悬停时显示 hint_text
        """
        items = list(_walk(root_w))
        base = []
        for w in items:
            try:
                base.append((w, w.cget("bg")))
            except Exception:
                pass
        st = {"flash": None, "hover": False}

        def paint(bg):
            for w, _b in base:
                try:
                    w.configure(bg=bg)
                except tk.TclError:
                    pass

        def restore():
            for w, b in base:
                try:
                    w.configure(bg=b)
                except tk.TclError:
                    pass

        def zoom_to(big):
            if not zoom:
                return
            lb = zoom[0]
            try:
                if big:
                    lb.configure(font=zoom[2], fg=zoom[4])
                else:
                    lb.configure(font=zoom[1], fg=zoom[3])
            except tk.TclError:
                pass


        def on_enter(_e=None):
            if st["flash"]:
                return
            st["hover"] = True
            paint(hover_bg)
            if hint is not None:
                try:
                    hint.configure(text=hint_text, fg=HINT_FG)
                except tk.TclError:
                    pass
            zoom_to(True)
            try:
                root_w.configure(cursor="hand2")
            except tk.TclError:
                pass

        def on_leave(e=None):
            if st["flash"]:
                return
            # 在行内部子控件之间移动不算离开
            if e is not None:
                try:
                    under = root_w.winfo_containing(e.x_root, e.y_root)
                except Exception:
                    under = None
                if under is not None:
                    u, r = str(under), str(root_w)
                    if u == r or u.startswith(r + "."):
                        return
            st["hover"] = False
            restore()
            zoom_to(False)
            if hint is not None:
                try:
                    hint.configure(text="")
                except tk.TclError:
                    pass

        def do_click(_e=None):
            if st["flash"]:
                return
            paint(FLASH_BG)
            if zoom:
                try:
                    zoom[0].configure(fg="#ffffff")
                except tk.TclError:
                    pass

            def end_flash():
                st["flash"] = None
                if st["hover"]:
                    paint(hover_bg)
                    zoom_to(True)
                else:
                    restore()
                    zoom_to(False)
                if hint is not None:
                    try:
                        hint.configure(text="")
                    except tk.TclError:
                        pass

            st["flash"] = root_w.after(flash_ms, end_flash)
            if delay_ms:
                root_w.after(delay_ms, on_click)
            else:
                on_click()

        for w in items:
            try:
                w.configure(cursor="hand2")
            except tk.TclError:
                pass
            w.bind("<Enter>", on_enter, add="+")
            w.bind("<Leave>", on_leave, add="+")
            w.bind("<Button-1>", do_click, add="+")

    def build_match_cards(matches):
        clear_children(linner)
        state["cards"] = []
        if not matches:
            tk.Label(linner, text="没有对局记录", bg=BG, fg=DIM,
                     font=(F, 10)).pack(anchor="w", pady=px(20), padx=px(10))
            return
        for i, m in enumerate(matches):
            card_bg = WIN_BG if m["win"] else LOSE_BG
            rowf = tk.Frame(linner, bg=card_bg, highlightthickness=px(1),
                            highlightbackground=LINE)
            rowf.pack(fill="x", pady=px(3))
            state.setdefault("cards", []).append((rowf, i))

            # 左侧色条
            bar = tk.Frame(rowf, bg=(WIN if m["win"] else LOSE), width=px(4))
            bar.pack(side="left", fill="y")

            # 英雄头像（固定 52px 容器）
            pbox, ph = icon_box(rowf, px(52), card_bg)
            pbox.pack_configure(padx=(px(8), px(10)), pady=px(8))
            _load_champ_icon(ph, m["championId"], px(52))

            # 中间：英雄名 + 模式/时长
            mid = tk.Frame(rowf, bg=card_bg)
            mid.pack(side="left", fill="x", expand=True, pady=px(8))
            champ_row = tk.Frame(mid, bg=card_bg)
            champ_row.pack(anchor="w", fill="x")
            champ_lbl = tk.Label(champ_row, text=m["champion"], bg=card_bg, fg=FG,
                                 font=(F, 11, "bold"), anchor="w")
            champ_lbl.pack(side="left")
            if m.get("i_mvp"):
                tk.Label(champ_row, text=" MVP ", bg="#c8a132", fg="#1a1400",
                         font=(F, 8, "bold"), padx=px(3)).pack(side="left",
                                                              padx=(px(6), 0))
            elif m.get("i_svp"):
                tk.Label(champ_row, text=" SVP ", bg="#6f7f95", fg="#0d1218",
                         font=(F, 8, "bold"), padx=px(3)).pack(side="left",
                                                              padx=(px(6), 0))
            meta = "%s · %s" % (m["queue"], m["duration"])
            meta_row = tk.Frame(mid, bg=card_bg)
            meta_row.pack(anchor="w", fill="x")
            tk.Label(meta_row, text=meta, bg=card_bg, fg=DIM, font=(F, 9),
                     anchor="w").pack(side="left")
            pc = int(m.get("premade_count") or 0)
            if pc >= 2:
                txt = " 本局 %d 人同队 " % pc
                tag = tk.Label(meta_row, text=txt, bg=SQUAD_BG[0],
                               fg=SQUAD[0], font=(F, 8, "bold"), padx=px(4),
                               pady=0)
                tag.pack(side="left", padx=(px(6), 0))

            # 装备
            items_f = tk.Frame(rowf, bg=card_bg)
            items_f.pack(side="left", padx=px(6))
            for slot, iid in enumerate(m.get("items") or []):
                if not iid:
                    continue
                gbox, il = icon_box(items_f, px(22), card_bg, use_grid=True, col=slot)
                _load_item_icon(il, iid, px(22))

            # KDA（固定宽度，不能用 pack_propagate(False) 会被压成 0）
            kda_f = tk.Frame(rowf, bg=card_bg, width=px(104), height=px(46))
            kda_f.pack(side="left", padx=(px(6), px(2)))
            kda_f.pack_propagate(False)
            kda = "%d / %d / %d" % (m["kills"], m["deaths"], m["assists"])
            tk.Label(kda_f, text=kda, bg=card_bg, fg=FG,
                     font=(F, 12, "bold")).pack(pady=(px(4), 0))
            tk.Label(kda_f, text="KDA %.2f" % float(m.get("kda") or 0), bg=card_bg,
                     fg=(WIN if m["win"] else LOSE), font=(F, 9)).pack()

            # 补刀/伤害
            num_f = tk.Frame(rowf, bg=card_bg, width=px(92), height=px(46))
            num_f.pack(side="left", padx=px(2))
            num_f.pack_propagate(False)
            tk.Label(num_f, text="%d 刀" % m["cs"], bg=card_bg, fg=DIM,
                     font=(F, 9)).pack(pady=(px(4), 0))
            tk.Label(num_f, text="%s 伤害" % _num(m["damage"]), bg=card_bg, fg=DIM,
                     font=(F, 9)).pack()

            # 时间 + 结果
            end_f = tk.Frame(rowf, bg=card_bg, width=px(92), height=px(46))
            end_f.pack(side="right", padx=(0, px(10)))
            end_f.pack_propagate(False)
            res = ("胜利" if m["win"] else "失败")
            tk.Label(end_f, text=res, bg=card_bg, fg=(WIN if m["win"] else LOSE),
                     font=(F, 12, "bold")).pack()
            tk.Label(end_f, text=m["when"], bg=card_bg, fg=DIM,
                     font=(F, 8)).pack()

            # 整卡可点：悬停高亮 + 英雄名放大 + 单击展开
            bind_clickable(
                rowf, WIN_HOV if m["win"] else LOSE_HOV,
                (lambda k=i: select_row(k)),
                zoom=(champ_lbl, (F, 11, "bold"), (F, 14, "bold"), FG, "#ffffff"))

    def select_row(idx):
        state["sel"] = idx
        # 选中卡片常驻蓝色描边，一眼看出右边显示的是哪一局
        for fr, i in state.get("cards") or []:
            try:
                fr.configure(highlightbackground=(ACCENT if i == idx else LINE),
                             highlightthickness=px(2 if i == idx else 1))
            except tk.TclError:
                pass
        load_detail(idx)

    def _load_champ_icon(lbl, cid, size):
        lcu = state["lcu"]
        if not lcu or cid in (None, -1, 0):
            return

        def work():
            b = lcu.champion_icon(cid)
            state["q"].put(lambda: _apply_icon(lbl, b, size, circle=True))
        threading.Thread(target=work, daemon=True).start()

    def _load_item_icon(lbl, iid, size):
        lcu = state["lcu"]
        if not lcu:
            return

        def work():
            b = lcu.item_icon(iid)
            state["q"].put(lambda: _apply_icon(lbl, b, size))
        threading.Thread(target=work, daemon=True).start()

    def _apply_icon(lbl, raw, size, circle=False):
        try:
            if not lbl.winfo_exists():
                return
        except Exception:
            return
        photo = _make_img(raw, size, circle=circle)
        if photo:
            if isinstance(lbl, tk.Canvas):      # 历史卡片用的是 Canvas
                lbl.delete("all")
                lbl.create_image(size // 2, size // 2, image=photo)
            else:
                lbl.configure(image=photo)
            lbl.image = photo

    # ====================================================================
    # 渲染：本局 10 人详情
    # ====================================================================
    def clear_detail(msg=""):
        clear_children(dinner)
        state["det"] = None
        det_title.configure(text="本局详情")
        if msg:
            tk.Label(dinner, text=msg, bg=BG, fg=DIM, font=(F, 10)).pack(
                anchor="w", pady=px(16), padx=px(6))

    def load_detail(idx):
        data = state["data"]
        if not data or idx >= len(data["matches"]):
            return
        m = data["matches"][idx]
        eng = state["eng"]
        log("加载对局 %s …" % m["gameId"], "hl")

        def work():
            try:
                det = eng.detail_rows(m["gameId"])
            except Exception as e:
                msg = str(e)
                state["q"].put(lambda: log("详情加载失败：%s" % msg, "err"))
                return
            state["q"].put(lambda: render_detail(det))
        threading.Thread(target=work, daemon=True).start()

    def render_detail(det):
        clear_children(dinner)
        state["det"] = det
        state["detail_rows"] = []
        if not det:
            clear_detail("这一局的数据取不到")
            return
        det_title.configure(text="本局 · %s" % det["queue"])
        det_sub.configure(text="  %s · %s   （点任意一行的 ID 直接查他的战绩）"
                              % (det["when"], det["duration"]))

        rows = det["rows"]
        mvp, svp = pick_mvp(rows)
        det["mvp"], det["svp"] = brief_tag(mvp), brief_tag(svp)
        if mvp:
            det_sub.configure(text="  %s · %s   MVP %s（%s）  点任意一行可查他"
                                   % (det["when"], det["duration"],
                                      mvp.get("name"), mvp.get("champion")))
        for team, label, color, bgtint in ((100, "胜利方", WIN, WIN_BG),
                                           (200, "失败方", LOSE, LOSE_BG)):
            group = [r for r in rows if r["teamId"] == team]
            if not group:
                continue
            head = tk.Frame(dinner, bg=BG)
            head.pack(fill="x", pady=(px(6), px(2)))
            tk.Label(head, text=label, bg=BG, fg=color,
                     font=(F, 10, "bold")).pack(side="left")
            # 队伍总击杀
            tk.Label(head, text="  %d 击杀 · %d 经济" %
                     (sum(r["kills"] for r in group),
                      int(sum(r["gold"] for r in group))),
                     bg=BG, fg=DIM, font=(F, 9)).pack(side="left")

            for r in group:
                rf = tk.Frame(dinner, bg=CARD, highlightthickness=px(1),
                              highlightbackground=LINE)
                rf.pack(fill="x", pady=px(2))
                rf.columnconfigure(2, weight=1)
                tk.Frame(rf, bg=color, width=px(3)).grid(row=0, column=0, sticky="ns")

                cbox, ch = icon_box(rf, px(32), CARD, use_grid=True, col=1)
                cbox.grid_configure(padx=(px(5), px(6)), pady=px(4))
                _load_champ_icon(ch, r.get("championId"), px(32))
                sq = r.get("premade_id")
                if sq:
                    sc = SQUAD[(sq - 1) % len(SQUAD)]
                    # 组号小角标贴在头像右下角
                    badge = tk.Label(cbox, text=str(sq), bg=sc, fg="#101418",
                                     font=(F, 7, "bold"), bd=0, padx=px(2), pady=0)
                    badge.place(relx=1.0, rely=1.0, anchor="se",
                                x=px(1), y=px(1))
                    # 整行描边也用组色，一眼能看出是一队
                    rf.configure(highlightbackground=sc, highlightthickness=px(2))

                # 名字 + 等级/英雄 两行，靠左（英雄名不截断）
                nf = tk.Frame(rf, bg=CARD)
                nf.grid(row=0, column=2, sticky="ew")
                name_row = tk.Frame(nf, bg=CARD)
                name_row.pack(anchor="w")
                kf_label_name = tk.Label(
                    name_row, text=_short("%s#%s" % (r["name"], r["tag"]), 24),
                    bg=CARD, fg=FG, font=(F, 9, "bold"), anchor="w")
                kf_label_name.pack(side="left")
                if mvp is not None and r is mvp:
                    tk.Label(name_row, text=" MVP ", bg="#c8a132", fg="#1a1400",
                             font=(F, 7, "bold"), padx=px(2)).pack(side="left",
                                                                   padx=(px(4), 0))
                elif svp is not None and r is svp:
                    tk.Label(name_row, text=" SVP ", bg="#6f7f95", fg="#0d1218",
                             font=(F, 7, "bold"), padx=px(2)).pack(side="left",
                                                                   padx=(px(4), 0))
                lv = tk.Label(nf, text="Lv.%s %s" % (r.get("level", "?"),
                                                     r.get("champion") or ""),
                              bg=CARD, fg=DIM, font=(F, 8), anchor="w")
                lv.pack(anchor="w")

                # 中间留白用数据填掉：伤害 / 经济 / 参团
                _tk = sum(x["kills"] for x in group) or 1
                _kp = min(100, int(round(100.0 * (r["kills"] + r["assists"]) / _tk)))
                mid = tk.Label(rf, text="伤害 %s · 经济 %s · 参团 %d%%" % (
                                   _num(r.get("damage") or 0), _num(r.get("gold") or 0), _kp),
                               bg=CARD, fg="#8b97a8", font=(F, 8), anchor="e")
                mid.grid(row=0, column=3, sticky="e", padx=(px(8), px(10)))

                itf = tk.Frame(rf, bg=CARD)
                itf.grid(row=0, column=4, padx=(0, px(6)))
                for slot, iid in enumerate(r.get("items") or []):
                    gbox, il = icon_box(itf, px(18), CARD, use_grid=True, col=slot)
                    if iid:
                        _load_item_icon(il, iid, px(18))

                hint_l2 = tk.Label(rf, text="", bg=CARD, width=5,
                                   font=(F, 8, "bold"), anchor="e")
                hint_l2.grid(row=0, column=6, padx=(0, px(2)), sticky="e")
                rf.columnconfigure(6, minsize=px(46))

                kf = tk.Frame(rf, bg=CARD)
                kf.grid(row=0, column=5, padx=(0, px(8)), sticky="e")
                tk.Label(kf, text="%d/%d/%d" % (r["kills"], r["deaths"], r["assists"]),
                         bg=CARD, fg=FG, font=(F, 9, "bold"), anchor="e").pack(anchor="e")
                tk.Label(kf, text="%s 刀" % _num(r["cs"]),
                         bg=CARD, fg=DIM, font=(F, 8), anchor="e").pack(anchor="e")

                # 悬停：整行亮起 + ID 放大加白；单击直接查这个人
                state["detail_rows"].append(rf)
                bind_clickable(
                    rf, HOVER_BG,
                    (lambda rr=r: goto_player(rr)),
                    zoom=(kf_label_name, (F, 9, "bold"), (F, 12, "bold"), FG, "#ffffff"),
                    delay_ms=60, hint=hint_l2, hint_text="\u67e5\u770b \u203a")

    def goto_player(r):
        target = "%s#%s" % (r["name"], r["tag"])
        name_var.set(target)
        log("查看这一场的玩家：%s" % target, "hl")
        do_search()

    # ====================================================================
    # 动作
    # ====================================================================
    def run_async(fn, done=None):
        if state["busy"]:
            log("上一个查询还没结束…", "err")
            return
        state["busy"] = True
        search_btn.configure(state="disabled")

        def work():
            try:
                r = fn()
            except Exception as e:
                msg = str(e)
                state["q"].put(lambda: log("出错：%s" % msg, "err"))
                state["q"].put(lambda: (state.__setitem__("busy", False),
                                        search_btn.configure(state="normal")))
                return

            def fin():
                state["busy"] = False
                search_btn.configure(state="normal")
                if done:
                    try:
                        done(r)
                    except Exception as e:
                        import traceback
                        traceback.print_exc()
                        log("界面刷新出错：%s" % e, "err")
            state["q"].put(fin)
        threading.Thread(target=work, daemon=True).start()

    def do_search(*_):
        text = name_var.get().strip()
        if not text:
            messagebox.showinfo(APP_NAME, "先输入召唤师名字，格式「名字#编号」\n例如：某某某#12345")
            return
        if not ensure_conn():
            return
        eng = state["eng"]
        if eng is None:
            log("连接正在建立，请稍等一秒再查", "err")
            return
        log("查询 %s …" % text, "hl")
        run_async(lambda: eng.player(text, 20), done=render_player)

    # ---- 绑定 ----------------------------------------------------------
    search_btn.configure(command=do_search)
    conn_btn.configure(command=lambda: (connect(), None))
    ent.bind("<Return>", do_search)

    def pump():
        try:
            while True:
                fn = state["q"].get_nowait()
                try:
                    fn()
                except Exception as e:
                    import traceback
                    traceback.print_exc()
                    try:
                        log("界面错误：%s" % e, "err")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        root.after(50, pump)

    root.after(50, pump)

    # --prefill "名字#编号"：启动后自动查这个玩家（便于分享/快捷方式）
    prefill = ""
    if "--prefill" in argv:
        try:
            prefill = argv[argv.index("--prefill") + 1]
        except IndexError:
            prefill = ""
    if prefill:
        name_var.set(prefill)

    def start_demo():
        data = demo_dataset()
        state["demo"] = True
        state["eng"] = DemoEngine(data)
        conn_lbl.configure(text="演示模式 · 不读任何真实数据")
        name_var.set("%s#%s" % _DEMO_SELF)
        state["history"] = [
            {"name": n, "tag": t, "region": "艾欧尼亚", "level": lv,
             "champId": cid, "ts": int(time.time()) - i * 600}
            for i, ((n, t), lv, cid) in enumerate([
                (_DEMO_SELF, 88, _DEMO_CHAMPS[0][0]),
                (_DEMO_MATES[0], 152, _DEMO_CHAMPS[2][0]),
                (_DEMO_MATES[1], 213, _DEMO_CHAMPS[5][0]),
            ])
        ]
        render_history()
        log("演示模式：当前显示的是虚构数据，不会查询任何真实账号", "hl")
        render_player(data)

    # ====================================================================
    # 实时对局：选人阶段 / 对局中（读 Live Client Data，无需任何凭据）
    # ====================================================================
    live = {"win": None, "after": None, "alias2id": None, "id2name": {},
            "auto": True, "last_phase": "", "dot": None}
    LIVE_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"

    def _https_json(url, timeout=2.0):
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def champ_alias_map():
        if live["alias2id"] is not None:
            return live["alias2id"]
        m = {}
        lcu = state.get("lcu")
        if lcu is not None:
            try:
                for c in lcu.get("/lol-game-data/assets/v1/champion-summary.json") or []:
                    if c.get("alias") and c.get("id", 0) > 0:
                        m[str(c["alias"])] = int(c["id"])
                        live["id2name"][int(c["id"])] = c.get("name") or c["alias"]
            except Exception:
                pass
        live["alias2id"] = m
        return m

    def alias_of(raw):
        return str(raw or "").replace("game_character_displayname_", "")

    def phase_now():
        lcu = state.get("lcu")
        if lcu is None:
            return ""
        try:
            return str(lcu.get("/lol-gameflow/v1/gameflow-phase") or "").strip('"')
        except Exception:
            return ""

    def live_snapshot():
        """返回 ('game', data) / ('champselect', s) / ('wait', phase) / None"""
        if state.get("demo") and state.get("data"):
            return ("game", demo_live_data())
        try:
            return ("game", _https_json(LIVE_URL, 2.0))
        except Exception:
            pass
        ph = phase_now()
        if ph == "ChampSelect":
            lcu = state.get("lcu")
            try:
                return ("champselect", lcu.get("/lol-champ-select/v1/session"))
            except Exception:
                return ("wait", ph)
        if ph in ("GameStart", "InProgress", "Reconnect"):
            return ("wait", ph)
        return None

    def _live_tile(parent, side, cid, name, champion, me=False, on_click=None):
        """一行：英雄头像 + 昵称（点一下查他战绩）+ 英雄名。"""
        row = tk.Frame(parent, bg=CARD if not me else "#20293a")
        row.pack(fill="x", pady=px(1))
        ic = tk.Label(row, bg=CARD2, width=px(30), height=px(30))
        ic.pack(side="left")
        if cid:
            _load_champ_icon(ic, cid, 30)
        tx = tk.Frame(row, bg=row["bg"])
        tx.pack(side="left", padx=(px(8), 0))
        tk.Label(tx, text=name or "?", bg=row["bg"], fg=(FG if not me else "#8fd3ff"),
                 font=(F, 10, "bold"), anchor="w").pack(anchor="w")
        tk.Label(tx, text=champion or "", bg=row["bg"], fg=DIM, font=(F, 8),
                 anchor="w").pack(anchor="w")
        if on_click:
            def _wire(w):
                try:
                    w.configure(cursor="hand2")
                except Exception:
                    pass
                w.bind("<Button-1>", lambda e, f=on_click: f())
                for ch in w.winfo_children():
                    _wire(ch)
            _wire(row)

    def live_goto(full):
        """实时面板里点名字 → 主窗口查他的战绩。"""
        s = (full or "").strip()
        if not s:
            return
        if "#" in s:
            nm, tg = s.rsplit("#", 1)
            target = "%s#%s" % (nm, tg)
        else:
            nm, target = s, s
        live["win"] and live["win"].lift()
        root.lift()
        name_var.set(target)
        log("实时对局 → 查看 %s 的战绩" % target, "hl")
        do_search()

    def render_live(kind, data):
        """只画「双方 10 人：英雄 + 昵称」，不刷实时数据。"""
        win = live["win"]
        if win is None:
            return
        for w in live["body"].winfo_children():
            w.destroy()
        amap = champ_alias_map()

        def _full_id(p):
            """拼出「名字#编号」：优先 summonerName/riotId，退回 riotIdGameName+TagLine。"""
            for k in ("summonerName", "riotId"):
                v = (p.get(k) or "").strip()
                if "#" in v:
                    return v
            nm = (p.get("riotIdGameName") or p.get("summonerName") or "").strip()
            tg = (p.get("riotIdTagLine") or "").strip()
            return ("%s#%s" % (nm, tg)) if (nm and tg) else nm

        if kind == "game":
            players = data.get("allPlayers") or []
            order = [p for p in players if p.get("team") == "ORDER"]
            chaos = [p for p in players if p.get("team") == "CHAOS"]
            live["head"].configure(
                text="本局对局 · %d 人        点昵称即可查他的历史战绩"
                     % len(players), fg=FG)
            for side, group in ((0, order), (1, chaos)):
                col = tk.Frame(live["body"], bg=CARD)
                col.pack(side="left", fill="both", expand=True,
                         padx=(0 if side == 0 else px(8), 0))
                tk.Label(col, text=("蓝方" if side == 0 else "红方"), bg=CARD,
                         fg=(WIN if side == 0 else LOSE), font=(F, 9, "bold"),
                         anchor="w").pack(fill="x", pady=(0, px(2)))
                for p in group:
                    alias = alias_of(p.get("rawChampionName"))
                    cid = amap.get(alias) or amap.get(str(p.get("championName")))
                    cname = live["id2name"].get(cid) or p.get("championName") or alias or ""
                    _live_tile(col, side, cid, _full_id(p),
                               cname, me=(p.get("team") == "ORDER" and
                                          _full_id(p) == (state.get("me") or {}).get("name", "")),
                               on_click=(lambda sn=_full_id(p): live_goto(sn)))
        elif kind == "champselect":
            timer = (data.get("timer") or {})
            left = timer.get("adjustedTimeLeftInPhase") or 0
            live["head"].configure(
                text="选人阶段 · 剩余 %d 秒        点昵称可查历史战绩"
                     % max(0, int(left) // 1000), fg=HL)
            for side, key, title in ((0, "myTeam", "我方"), (1, "theirTeam", "对方")):
                col = tk.Frame(live["body"], bg=CARD)
                col.pack(side="left", fill="both", expand=True,
                         padx=(0 if side == 0 else px(8), 0))
                tk.Label(col, text=title, bg=CARD, fg=(WIN if side == 0 else LOSE),
                         font=(F, 9, "bold"), anchor="w").pack(fill="x", pady=(0, px(2)))
                for p in (data.get(key) or [])[:5]:
                    cid = p.get("championId") or 0
                    pick = p.get("championPickIntent") or 0
                    use = cid or pick
                    _live_tile(col, side, use,
                               live["id2name"].get(use) or ("已选" if cid else "预选"),
                               "已选" if cid else "预选")
        else:
            live["head"].configure(text="当前没有进行中的对局", fg=DIM)
            tk.Label(live["body"],
                     text="进入对局后点右上角「实时对局」即可看到双方 10 人的英雄与昵称；\n"
                          "点任意昵称就能查他的历史战绩。",
                     bg=BG, fg=DIM, font=(F, 9), justify="left",
                     anchor="nw").pack(fill="x", pady=(px(10), 0))

    def live_tick():
        """只读一次：拿双方英雄和昵称，不做定时刷新。"""
        win = live["win"]
        if win is None:
            return
        try:
            snap = live_snapshot()
            if snap:
                render_live(snap[0], snap[1])
            else:
                render_live("idle", None)
        except Exception as e:
            live["head"].configure(text="读取失败：%s" % str(e)[:60], fg=LOSE)

    def close_live():
        if live.get("after"):
            try:
                root.after_cancel(live["after"])
            except Exception:
                pass
            live["after"] = None
        if live["win"] is not None:
            live["win"].destroy()
            live["win"] = None

    def open_live(auto=False):
        if live["win"] is not None:
            live["win"].lift()
            live["win"].focus_force()
            return
        live["auto_open"] = bool(auto)
        win = tk.Toplevel(root)
        win.title("实时对局")
        win.configure(bg=BG)
        win.geometry("%dx%d" % (px(760), px(330)))
        win.transient(root)
        live["win"] = win
        live["head"] = tk.Label(win, text="正在连接…", bg=BG, fg=FG,
                                font=(F, 11, "bold"), anchor="w")
        live["head"].pack(fill="x", padx=px(12), pady=(px(10), px(6)))
        live["body"] = tk.Frame(win, bg=BG)
        live["body"].pack(fill="both", expand=True, padx=px(12), pady=(0, px(4)))
        foot = tk.Frame(win, bg=BG)
        foot.pack(fill="x", padx=px(12), pady=(0, px(8)))
        tk.Label(foot, text="只读取一次 · 点昵称查历史战绩",
                 bg=BG, fg=DIM, font=(F, 8), anchor="w").pack(side="left")
        ttk.Button(foot, text="重新读取", style="TButton",
                   command=live_tick).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", close_live)
        live_tick()

    live["dot"] = tk.Label(right_top, text="", bg=BG, fg=DIM, font=(F, 9, "bold"))
    live["dot"].pack(side="right", padx=(px(10), 0))
    live["dot"].bind("<Button-1>", lambda e: open_live())
    ttk.Button(right_top, text="实时对局", command=open_live).pack(
        side="right", padx=(px(8), 0))

    def watch_phase():
        """每 5 秒看一眼阶段：进入对局就自动弹出实时面板。"""
        if state.get("demo"):
            root.after(5000, watch_phase)
            return
        try:
            ph = phase_now()
            if ph in ("InProgress", "GameStart", "Reconnect") or ph == "ChampSelect":
                live["dot"].configure(text="● 对局中", fg=WIN, cursor="hand2")
                if ph in ("InProgress", "Reconnect") and live["last_phase"] not in (
                        "InProgress", "Reconnect") and live["auto"]:
                    open_live(auto=True)
            else:
                live["dot"].configure(text="", fg=DIM, cursor="")
                if live["win"] is not None and live.get("auto_open"):
                    close_live()
            live["last_phase"] = ph
        except Exception:
            pass
        root.after(5000, watch_phase)

    def boot():
        demo = "--demo" in sys.argv
        if connect(verbose=False) or demo:
            if demo:
                root.after(600, start_demo)
            else:
                root.after(500, do_search)
        else:
            log("没找到本机客户端：先登录 WeGame/客户端，再点右上角『连接客户端』", "err")
    render_history()
    root.after(150, boot)
    root.after(1200, watch_phase)

    root.mainloop()
    return 0



# ============================================================================
# 5.5 演示模式（--demo）
#     不读取任何真实账号，纯虚构数据，用来截图 / 没装客户端时看界面
# ============================================================================
_DEMO_SELF = ("示例玩家", "12345")
_DEMO_MATES = [("蓝色小兵", "20001"), ("会玩的上单", "20002"),
               ("打野不迷路", "20003"), ("辅助是天使", "20004")]
_DEMO_FOES = [("对面一号", "30001"), ("对面二号", "30002"), ("对面三号", "30003"),
              ("对面四号", "30004"), ("对面五号", "30005")]
_DEMO_CHAMPS = [(412, "锤石"), (64, "李青"), (103, "阿狸"), (222, "金克丝"),
                (89, "蕾欧娜"), (157, "亚索"), (99, "拉克丝"), (202, "烬"),
                (1, "安妮"), (22, "艾希"), (51, "凯特琳"), (254, "蔚"),
                (121, "卡兹克"), (105, "菲兹"), (40, "迦娜"), (111, "诺提勒斯")]
_DEMO_ITEM_POOL = [3006, 3009, 3031, 3036, 3072, 3153, 6672, 3033, 3035,
                   3086, 3089, 3100, 3116, 3165, 4645, 6653, 3053, 3078]


def _demo_rows(rng, team, people, champs, team_kills, win):
    rows = []
    for idx, (nm, tg) in enumerate(people):
        cid, cname = champs[idx]
        kills = max(0, int(team_kills * rng.uniform(0.10, 0.32)))
        deaths = max(0, int(rng.uniform(3, 11)))
        assists = max(0, int(rng.uniform(4, 26)))
        rows.append({
            "teamId": team,
            "championId": cid,
            "champion": cname,
            "name": nm,
            "tag": tg,
            "level": rng.randint(12, 18),
            "items": rng.sample(_DEMO_ITEM_POOL, 3) +
                     [0, 0, 0, 0],
            "kills": kills,
            "deaths": deaths,
            "assists": assists,
            "cs": rng.randint(6, 60),
            "damage": rng.randint(9000, 48000),
            "gold": rng.randint(6000, 16000),
            "premade_id": None,
            "win": win,
        })
    return rows


def demo_dataset():
    """构造一份完全虚构的战绩数据，结构和 Engine.player() 一致。"""
    rng = random.Random(20261213)
    now = datetime.now()
    matches, details = [], {}
    for i in range(10):
        win = i % 3 != 1
        c100 = rng.sample(_DEMO_CHAMPS, 5)
        c200 = rng.sample(_DEMO_CHAMPS, 5)
        k100 = rng.randint(28, 62) if win else rng.randint(12, 30)
        k200 = rng.randint(12, 30) if win else rng.randint(28, 62)
        dt = now - timedelta(hours=i * 2 + rng.randint(0, 1), minutes=rng.randint(0, 59))
        secs = rng.randint(9 * 60, 26 * 60)
        gid = 1000000000 + i * 7919
        me = _demo_rows(rng, 100, [_DEMO_SELF], [c100[0]], k100, win)[0]
        rows = [me] + _demo_rows(rng, 100, _DEMO_MATES, c100[1:], k100 - me["kills"], win)
        rows += _demo_rows(rng, 200, _DEMO_FOES, c200, k200, not win)
        if i < 3:                      # 前几局演示“开黑识别”
            for r in rows[0:3]:
                r["premade_id"] = 1
        details[str(gid)] = {
            "queue": "海克斯大乱斗",
            "when": fmt_time(dt),
            "duration": fmt_duration(secs),
            "rows": rows,
        }
        mvp, svp = pick_mvp(rows)
        matches.append({
            "gameId": gid,
            "date": dt,
            "when": fmt_time(dt),
            "queueId": 2400,
            "queue": "海克斯大乱斗",
            "duration": fmt_duration(secs),
            "championId": me["championId"],
            "champion": me["champion"],
            "kills": me["kills"],
            "deaths": me["deaths"],
            "assists": me["assists"],
            "win": win,
            "cs": me["cs"],
            "damage": me["damage"],
            "gold": me["gold"],
            "vision": rng.randint(0, 12),
            "level": me["level"],
            "items": me["items"],
            "kda": "%.2f" % ((me["kills"] + me["assists"]) / max(1, me["deaths"])),
            "premade_id": 1 if i < 3 else None,
            "premade_count": 3 if i < 3 else 0,
            "premade_mates": [n for n, t in _DEMO_MATES[:2]] if i < 3 else [],
            "premade_total": 3 if i < 3 else 0,
            "mvp": brief_tag(mvp),
            "svp": brief_tag(svp),
            "i_mvp": bool(mvp and mvp.get("name") == _DEMO_SELF[0]),
            "i_svp": bool(svp and svp.get("name") == _DEMO_SELF[0]),
        })
    wins = sum(1 for m in matches if m["win"])
    return {
        "summoner": {"gameName": _DEMO_SELF[0], "tagLine": _DEMO_SELF[1]},
        "note": "演示数据",
        "privacy": "PRIVATE",
        "level": 88,
        "iconId": None,
        "iconChampionId": _DEMO_CHAMPS[0][0],
        "ranked": [],
        "matches": matches,
        "details": details,
        "stats": {
            "total": len(matches),
            "wins": wins,
            "losses": len(matches) - wins,
            "winrate": "%.0f%%" % (wins * 100.0 / len(matches)),
            "top_champs": [],
            "time_span": (matches[-1]["date"], matches[0]["date"]),
        },
    }



_LIVE_ALIAS = ["Ahri", "Thresh", "Jinx", "Yasuo", "Leona",
               "Lux", "Ashe", "Vi", "Fizz", "Nautilus"]


def demo_live_data():
    """--demo 时给实时面板喂一份 allgamedata 形状的假数据。"""
    rng = random.Random(7788)
    players = []
    people = [(100, _DEMO_SELF[0])] + [(100, n) for n, t in _DEMO_MATES] + \
             [(200, n) for n, t in _DEMO_FOES]
    for i, (team, nm) in enumerate(people):
        alias = _LIVE_ALIAS[i % len(_LIVE_ALIAS)]
        players.append({
            "summonerName": nm,
            "championName": nm and alias,
            "rawChampionName": "game_character_displayname_" + alias,
            "team": "ORDER" if team == 100 else "CHAOS",
            "level": rng.randint(13, 18),
            "scores": {"kills": rng.randint(0, 14), "deaths": rng.randint(1, 9),
                       "assists": rng.randint(2, 24), "creepScore": rng.randint(4, 60),
                       "wardScore": rng.randint(0, 20)},
            "items": [{"itemID": it, "count": 1}
                      for it in rng.sample(_DEMO_ITEM_POOL, 6)],
        })
    return {"gameData": {"gameTime": 812.4, "gameMode": "ARAM",
                         "mapName": "Map12", "mapNumber": 12},
            "allPlayers": players}


class DemoEngine(object):
    """供 --demo 使用：查谁都返回那份虚构数据，不发任何网络请求。"""

    def __init__(self, data):
        self.data = data

    def player(self, name, count=20):
        d = dict(self.data or {})
        if name:
            d["name"] = name.split("#")[0]
        return d

    def detail_rows(self, game_id):
        return ((self.data or {}).get("details") or {}).get(str(game_id))


# ============================================================================
# 6. 入口
# ============================================================================
def main():
    argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if "--prefill" in argv or "--gui" in argv or "--demo" in argv:
        return gui_main(argv)          # 图形界面（--prefill / --demo 是界面参数）
    if "--cli" in argv or (argv and argv[0] not in ("--gui",)):
        if argv and argv[0] == "--cli":
            argv = argv[1:]
        if argv:
            return cli_main(argv)
    return gui_main(argv)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
