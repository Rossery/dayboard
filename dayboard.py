# -*- coding: utf-8 -*-
"""
Dayboard —— 轻量本地晨间例程 & 定时提醒应用
属于 theProject：environment design 的具体工具。

- 单文件，tkinter GUI + pystray 托盘。数据全部本地（data/ 下 JSON），不出本机。
- 内置调度器实现 "cron 形式" 的循环提醒（晨间例程 / 11:30 手机 / 每周回顾）。
"""
import glob
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, date, timedelta

import tkinter as tk
from tkinter import ttk, messagebox

# 托盘（可选；缺失时自动降级为最小化）
try:
    import pystray
    from PIL import Image, ImageDraw, ImageFont
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

# ---------------------------------------------------------------- 路径与常量
BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
DAILY_DIR = os.path.join(DATA_DIR, "daily")
WEEKLY_DIR = os.path.join(DATA_DIR, "weekly")
CONFIG_PATH = os.path.join(BASE, "config.json")
STATE_PATH = os.path.join(DATA_DIR, "_state.json")
BACKUP_DIR = os.path.join(DATA_DIR, ".backups")  # 自动备份，永不被覆盖逻辑删除
SECRETS_PATH = os.path.join(BASE, "secrets.json")  # gitignore；放 Kimi key / VM 信息

# ---- 配色（柔和、克制，绿色作为强调色，呼应握力曲线） ----
C_BG = "#f4f6f8"      # 窗口底色
C_CARD = "#ffffff"     # 卡片
C_INK = "#283039"      # 主文字
C_SUB = "#7b8794"      # 次要文字
C_LINE = "#e3e8ee"     # 分隔线/边框
C_ACCENT = "#2f9e6f"   # 强调绿
C_ACCENT_D = "#247a56" # 强调绿（深，hover）
C_DONE = "#aeb6bf"     # 已完成的灰
C_LEFT = "#2f9e6f"     # 左手曲线（绿）
C_RIGHT = "#e08539"    # 右手曲线（橙）

FAM = "Microsoft YaHei UI"
F_H1 = (FAM, 16, "bold")
F_H2 = (FAM, 11, "bold")
F = (FAM, 10)
F_SM = (FAM, 9)

WEEKDAYS_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

DEFAULT_CONFIG = {
    "morning_routine_time": "08:00",
    "weekly_review": {"weekday": 6, "time": "20:00"},  # 周一=0 ... 周日=6
    "reminders": [
        {
            "id": "phone_1130",
            "time": "11:30",
            "title": "把手机丢出去",
            "message": "把手机放到另一个房间 / 抽屉里。\n\n物理隔离 > 当场自控。\n这条提醒只是过渡脚手架，目标是让 11:30 放下手机变成默认动作。",
            "snooze": True,
        }
    ],
}


# ---------------------------------------------------------------- 数据层
def ensure_dirs():
    for d in (DATA_DIR, DAILY_DIR, WEEKLY_DIR):
        os.makedirs(d, exist_ok=True)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def load_config():
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        save_json(CONFIG_PATH, DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    return cfg


def daily_path(d):
    return os.path.join(DAILY_DIR, d + ".json")


def empty_day(d):
    return {
        "date": d,
        "grip_left": "",
        "grip_right": "",
        "grip_note": "",
        "yesterday_review": "",
        "intentions": "",
        "todos": [],  # [{"text": str, "done": bool}, ...]
    }


def load_day(d):
    rec = load_json(daily_path(d), None)
    if rec is None:
        return empty_day(d)
    base = empty_day(d)
    base.update(rec)
    # 兼容旧版的 plan_text：拆成 to-do
    if not base["todos"] and rec and rec.get("plan_text"):
        for line in rec["plan_text"].splitlines():
            t = line.strip()
            if t:
                base["todos"].append({"text": t, "done": False})
    return base


def backup_existing(path, keep=30):
    """覆盖一条记录前，先把当前磁盘上的旧版本快照到 .backups/。
    只读源文件、只往 .backups/ 里写；裁剪也只删 .backups/ 里的快照，
    绝不碰实时数据。"""
    if not os.path.exists(path):
        return
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = os.path.splitext(os.path.basename(path))[0]
        shutil.copy2(path, os.path.join(BACKUP_DIR, f"{name}.{stamp}.json"))
        snaps = sorted(glob.glob(os.path.join(BACKUP_DIR, f"{name}.*.json")))
        for old in snaps[:-keep]:  # 同一天最多留 keep 份，多的清掉（仅限备份目录）
            try:
                os.remove(old)
            except OSError:
                pass
    except Exception as e:
        print("backup error:", e)


def backup_all():
    """全量快照：把 daily/weekly/config 复制到 .backups/snapshot-时间戳/。
    纯复制，不删不改任何实时数据。返回 (目标目录, 文件数)。"""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(BACKUP_DIR, "snapshot-" + stamp)
    os.makedirs(dst, exist_ok=True)
    n = 0
    for src_dir, sub in ((DAILY_DIR, "daily"), (WEEKLY_DIR, "weekly")):
        if os.path.isdir(src_dir):
            sub_dst = os.path.join(dst, sub)
            os.makedirs(sub_dst, exist_ok=True)
            for fn in os.listdir(src_dir):
                if fn.endswith(".json"):
                    shutil.copy2(os.path.join(src_dir, fn),
                                 os.path.join(sub_dst, fn))
                    n += 1
    if os.path.exists(CONFIG_PATH):
        shutil.copy2(CONFIG_PATH, os.path.join(dst, "config.json"))
        n += 1
    return dst, n


def save_day(rec):
    rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    backup_existing(daily_path(rec["date"]))
    save_json(daily_path(rec["date"]), rec)


def iso_week_key(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def grip_one(rec, key):
    try:
        return float(rec.get(key, ""))
    except (TypeError, ValueError):
        return None


def collect_grip_dual(days=30):
    """返回 [(date, left_or_None, right_or_None), ...]，按时间升序。"""
    today = date.today()
    out = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        rec = load_day(d.isoformat())
        out.append((d, grip_one(rec, "grip_left"), grip_one(rec, "grip_right")))
    return out


# ---------------------------------------------------------------- 密钥 / 外部集成
def load_secrets():
    """读取本地 secrets.json（gitignore，不入库）。缺失则返回 {}。"""
    return load_json(SECRETS_PATH, {})


def kimi_structure_todos(text):
    """把自由文本交给 Moonshot Kimi，整理成结构化待办，返回 [str, ...]。
    key/模型从 secrets.json 读（也兼容环境变量），绝不硬编码进仓库。"""
    sec = load_secrets()
    key = sec.get("moonshot_api_key") or os.environ.get("MOONSHOT_API_KEY", "")
    if not key:
        raise RuntimeError(
            "没配置 Moonshot key。\n在 dayboard\\secrets.json 里填 moonshot_api_key，"
            "或设环境变量 MOONSHOT_API_KEY。")
    base = (sec.get("moonshot_base_url") or "https://api.moonshot.cn/v1").rstrip("/")
    model = sec.get("moonshot_model") or "kimi-k2-0905-preview"
    sys_prompt = (
        "你是一个把零散口语想法整理成当日待办清单的助手。"
        "用户会给你一段随手敲的文字，可能很乱、有口语、有多件事混在一起。"
        "请抽取出其中可执行的待办项，每条简洁、动词开头、一件事一条，"
        "保持用户原本的语言（中文就中文）。不要编造用户没提到的任务，"
        "不要加序号。只输出 JSON：{\"todos\": [\"...\", \"...\"]}。")
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": text.strip()},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.load(r)
    content = resp["choices"][0]["message"]["content"]
    try:
        data = json.loads(content)
        items = data.get("todos", []) if isinstance(data, dict) else data
    except (json.JSONDecodeError, AttributeError):
        # 兜底：按行拆
        items = [ln.strip(" -•\t") for ln in content.splitlines() if ln.strip()]
    return [str(t).strip() for t in items if str(t).strip()]


def build_day_markdown(rec):
    """把一天的记录渲染成给 OpenClaw 看的 Markdown 摘要。"""
    d = rec.get("date", "")
    lines = [f"# Dayboard · {d}", ""]
    gl, gr = rec.get("grip_left", ""), rec.get("grip_right", "")
    if gl or gr:
        note = rec.get("grip_note", "")
        lines.append(f"**握力**：左 {gl or '-'} / 右 {gr or '-'} kg"
                     + (f"（{note}）" if note else ""))
    intent = (rec.get("intentions") or "").strip()
    if intent:
        lines += ["", "**今日意图**", intent]
    todos = rec.get("todos", [])
    if todos:
        done = sum(1 for it in todos if it.get("done"))
        lines += ["", f"**今日 to-do（{done}/{len(todos)}）**"]
        for it in todos:
            lines.append(f"- [{'x' if it.get('done') else ' '}] {it.get('text','')}")
    review = (rec.get("yesterday_review") or "").strip()
    if review:
        lines += ["", "**昨日回顾**", review]
    lines.append("")
    return "\n".join(lines)


def push_to_openclaw_sync(rec):
    """把当日摘要单向 SSH 推送到 VM（OpenClaw 工作目录）。
    复用免密 SSH；非阻塞由调用方用线程包。返回 (ok, msg)。"""
    oc = load_secrets().get("openclaw", {})
    if not oc.get("enabled"):
        return False, "未启用（secrets.json 里 openclaw.enabled=false）"
    host = oc.get("ssh_host", "")
    user = oc.get("ssh_user", "")
    remote_dir = oc.get("remote_dir", "~/workspace/dayboard")
    if not host or not user:
        return False, "secrets.json 里缺 openclaw.ssh_host / ssh_user"
    md = build_day_markdown(rec)
    tmp = os.path.join(DATA_DIR, ".oc_push.md")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(md)
    target = f"{user}@{host}"
    remote_file = remote_dir.rstrip("/") + "/" + rec.get("date", "day") + ".md"
    no_window = {"creationflags": 0x08000000} if os.name == "nt" else {}
    common = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
              "-o", "StrictHostKeyChecking=accept-new"]
    try:
        # 先确保远端目录存在
        subprocess.run(["ssh"] + common + [target, f"mkdir -p {remote_dir}"],
                       capture_output=True, timeout=20, **no_window)
        r = subprocess.run(
            ["scp"] + common + [tmp, f"{target}:{remote_file}"],
            capture_output=True, timeout=25, **no_window)
        if r.returncode == 0:
            return True, f"已推送到 {target}:{remote_file}"
        return False, (r.stderr.decode("utf-8", "ignore").strip()
                       or f"scp 退出码 {r.returncode}")
    except FileNotFoundError:
        return False, "找不到 ssh/scp 命令（需要 Windows OpenSSH 客户端）"
    except subprocess.TimeoutExpired:
        return False, "连接超时——VM 没开机或不在同一网络？"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------- 样式
def setup_style(root):
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    root.configure(bg=C_BG)
    style.configure(".", background=C_BG, foreground=C_INK, font=F)
    style.configure("TFrame", background=C_BG)
    style.configure("Card.TFrame", background=C_CARD)
    style.configure("TLabel", background=C_BG, foreground=C_INK, font=F)
    style.configure("Card.TLabel", background=C_CARD, foreground=C_INK)
    style.configure("Sub.TLabel", background=C_BG, foreground=C_SUB, font=F_SM)
    style.configure("CardSub.TLabel", background=C_CARD, foreground=C_SUB, font=F_SM)
    style.configure("H1.TLabel", background=C_BG, foreground=C_INK, font=F_H1)
    style.configure("H2.TLabel", background=C_CARD, foreground=C_INK, font=F_H2)

    # 按钮：扁平
    style.configure("TButton", font=F, padding=(12, 6), relief="flat",
                    background="#e7ebf0", foreground=C_INK, borderwidth=0)
    style.map("TButton", background=[("active", "#d8dee6")])
    style.configure("Accent.TButton", background=C_ACCENT, foreground="#ffffff",
                    font=(FAM, 10, "bold"), padding=(14, 7), borderwidth=0)
    style.map("Accent.TButton",
              background=[("active", C_ACCENT_D), ("pressed", C_ACCENT_D)])
    style.configure("Ghost.TButton", background=C_CARD, foreground=C_SUB,
                    padding=(6, 2))
    style.map("Ghost.TButton", background=[("active", "#f0f2f5")],
              foreground=[("active", "#e0533d")])

    # Notebook
    style.configure("TNotebook", background=C_BG, borderwidth=0, tabmargins=(8, 8, 8, 0))
    style.configure("TNotebook.Tab", font=(FAM, 10, "bold"), padding=(18, 8),
                    background="#e7ebf0", foreground=C_SUB, borderwidth=0)
    style.map("TNotebook.Tab",
              background=[("selected", C_CARD)],
              foreground=[("selected", C_ACCENT)])

    # 卡片式 LabelFrame
    style.configure("Card.TLabelframe", background=C_CARD, borderwidth=1,
                    relief="solid", bordercolor=C_LINE)
    style.configure("Card.TLabelframe.Label", background=C_CARD,
                    foreground=C_ACCENT, font=F_H2)

    style.configure("TEntry", fieldbackground="#ffffff", bordercolor=C_LINE,
                    relief="flat", padding=4)
    style.configure("TCombobox", fieldbackground="#ffffff", padding=4)
    return style


def card(parent, title=None):
    """白色圆角感卡片（用边框模拟）。"""
    lf = ttk.Labelframe(parent, text=(" " + title + " ") if title else "",
                        style="Card.TLabelframe")
    return lf


# ---------------------------------------------------------------- 调度器
class Scheduler(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app
        self.stop_flag = threading.Event()

    def _state(self):
        st = load_json(STATE_PATH, {"date": "", "fired": []})
        today = date.today().isoformat()
        if st.get("date") != today:
            st = {"date": today, "fired": []}
            save_json(STATE_PATH, st)
        return st

    def _mark(self, st, key):
        if key not in st["fired"]:
            st["fired"].append(key)
            save_json(STATE_PATH, st)

    def run(self):
        while not self.stop_flag.is_set():
            try:
                self.tick()
            except Exception as e:
                print("scheduler tick error:", e)
            self.stop_flag.wait(15)

    def tick(self):
        cfg = self.app.config_data
        now = datetime.now()
        hhmm = now.strftime("%H:%M")
        st = self._state()
        fired = st["fired"]

        if hhmm == cfg.get("morning_routine_time") and "morning" not in fired:
            self._mark(st, "morning")
            self.app.events.put(("morning", None))

        wr = cfg.get("weekly_review", {})
        if (now.weekday() == wr.get("weekday") and hhmm == wr.get("time")
                and "weekly" not in fired):
            self._mark(st, "weekly")
            self.app.events.put(("weekly", None))

        for rem in cfg.get("reminders", []):
            key = "rem_" + rem.get("id", rem.get("time", ""))
            if hhmm == rem.get("time") and key not in fired:
                self._mark(st, key)
                self.app.events.put(("reminder", rem))


# ---------------------------------------------------------------- 主应用
class Dayboard(tk.Tk):
    def __init__(self):
        super().__init__()
        ensure_dirs()
        self.config_data = load_config()
        self.events = queue.Queue()
        self._hint_shown = False
        self.tray = None

        setup_style(self)
        self.title("Dayboard · theProject")
        self.geometry("820x720")
        self.minsize(720, 600)
        try:
            self.iconphoto(True, _make_icon_photo())
        except Exception:
            pass

        self._build_menu()
        header = ttk.Frame(self)
        header.pack(fill="x", padx=18, pady=(14, 0))
        ttk.Label(header, text="Dayboard", style="H1.TLabel").pack(side="left")
        ttk.Label(header, text="  environment design · 数据只在本机",
                  style="Sub.TLabel").pack(side="left", pady=(6, 0))

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=14, pady=12)
        self.tab_today = TodayTab(self.nb, self)
        self.tab_trend = TrendTab(self.nb, self)
        self.tab_settings = SettingsTab(self.nb, self)
        self.nb.add(self.tab_today, text="  今日  ")
        self.nb.add(self.tab_trend, text="  握力趋势  ")
        self.nb.add(self.tab_settings, text="  设置  ")

        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.scheduler = Scheduler(self)
        self.scheduler.start()
        if HAS_TRAY:
            self._start_tray()
        self.after(800, self.poll_events)
        self.after(1500, self.catchup_missed)  # 启动补弹当天错过的提醒

    def _build_menu(self):
        m = tk.Menu(self)
        filem = tk.Menu(m, tearoff=0)
        filem.add_command(label="隐藏到托盘", command=self.on_close)
        filem.add_separator()
        filem.add_command(label="退出（停止所有提醒）", command=self.real_quit)
        m.add_cascade(label="文件", menu=filem)
        self.configure(menu=m)

    # ---- 托盘 ----
    def _start_tray(self):
        image = _make_tray_image()
        menu = pystray.Menu(
            pystray.MenuItem("打开 Dayboard", lambda: self.events.put(("show", None)),
                             default=True),
            pystray.MenuItem("退出", lambda: self.events.put(("quit", None))),
        )
        self.tray = pystray.Icon("dayboard", image, "Dayboard", menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def on_close(self):
        """关闭窗口：有托盘就隐藏到托盘，否则最小化。"""
        if self.tray is not None:
            if not self._hint_shown:
                self._hint_shown = True
                messagebox.showinfo(
                    "已收进托盘",
                    "窗口已隐藏到右下角托盘，提醒仍会照常弹出。\n"
                    "双击托盘图标可重新打开；右键 → 退出 可彻底关闭。")
            self.withdraw()
        else:
            self.iconify()

    def show_window(self):
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.after(400, lambda: self.attributes("-topmost", False))
        self.focus_force()

    def real_quit(self):
        try:
            self.scheduler.stop_flag.set()
        except Exception:
            pass
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        self.destroy()

    # ---- 事件循环（主线程） ----
    def poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "morning":
                    self.fire_morning()
                elif kind == "weekly":
                    self.fire_weekly()
                elif kind == "reminder":
                    self.fire_reminder(payload)
                elif kind == "show":
                    self.show_window()
                elif kind == "quit":
                    self.real_quit()
                    return
        except queue.Empty:
            pass
        self.after(800, self.poll_events)

    def catchup_missed(self):
        """启动时补弹『当天、此刻之前、还没弹过』的提醒；昨天及更早的不补。
        靠 _state.json 里按天重置的 fired 记录判断有没有弹过。"""
        try:
            cfg = self.config_data
            now_hm = datetime.now().strftime("%H:%M")
            st = self.scheduler._state()  # 跨天会自动清空
            fired = st["fired"]

            def due(t):  # 合法 HH:MM 且时间点已过
                return isinstance(t, str) and len(t) == 5 and t <= now_hm

            missed = []
            if due(cfg.get("morning_routine_time")) and "morning" not in fired:
                self.scheduler._mark(st, "morning")
                missed.append(("morning", None))
            wr = cfg.get("weekly_review", {})
            if (date.today().weekday() == wr.get("weekday") and due(wr.get("time"))
                    and "weekly" not in fired):
                self.scheduler._mark(st, "weekly")
                missed.append(("weekly", None))
            for rem in cfg.get("reminders", []):
                key = "rem_" + rem.get("id", rem.get("time", ""))
                if due(rem.get("time")) and key not in fired:
                    self.scheduler._mark(st, key)
                    missed.append(("reminder", rem))
            for ev in missed:
                self.events.put(ev)
            if missed:
                print(f"catch-up: 补弹 {len(missed)} 条当天错过的提醒")
        except Exception as e:
            print("catchup error:", e)

    def fire_morning(self):
        self.show_window()
        self.nb.select(self.tab_today)
        self.tab_today.reload()
        self.tab_today.focus_grip()
        messagebox.showinfo(
            "晨间例程",
            "先测握力 → 列今天的 to-do → 回顾昨天 → 写今日意图。\n填完点『保存今日』。",
            parent=self)

    def fire_weekly(self):
        WeeklyReviewWindow(self)

    def fire_reminder(self, rem):
        ReminderPopup(self, rem)


# ---------------------------------------------------------------- 今日 Tab
class TodayTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="TFrame")
        self.app = app
        self.today = date.today().isoformat()
        self.rec = load_day(self.today)
        self._build()
        self.reload()

    def _build(self):
        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=(8, 4))
        self.lbl_date = ttk.Label(top, text="", style="H1.TLabel")
        self.lbl_date.pack(side="left")
        ttk.Button(top, text="保存今日", style="Accent.TButton",
                   command=self.save).pack(side="right")

        # 握力卡片
        grip = card(self, "握力 · 精神状态 & 悬垂训练反馈")
        grip.pack(fill="x", padx=6, pady=6)
        row = ttk.Frame(grip, style="Card.TFrame")
        row.pack(fill="x", padx=12, pady=12)
        ttk.Label(row, text="左手", style="Card.TLabel").pack(side="left")
        self.e_left = ttk.Entry(row, width=6)
        self.e_left.pack(side="left", padx=(6, 2))
        ttk.Label(row, text="kg", style="CardSub.TLabel").pack(side="left", padx=(0, 18))
        ttk.Label(row, text="右手", style="Card.TLabel").pack(side="left")
        self.e_right = ttk.Entry(row, width=6)
        self.e_right.pack(side="left", padx=(6, 2))
        ttk.Label(row, text="kg", style="CardSub.TLabel").pack(side="left", padx=(0, 18))
        ttk.Label(row, text="备注", style="Card.TLabel").pack(side="left")
        self.e_note = ttk.Entry(row)
        self.e_note.pack(side="left", fill="x", expand=True, padx=6)

        # to-do 卡片
        todo = card(self, "今日 to-do")
        todo.pack(fill="both", expand=True, padx=6, pady=6)
        add = ttk.Frame(todo, style="Card.TFrame")
        add.pack(fill="x", padx=12, pady=(12, 6))
        self.e_new = ttk.Entry(add)
        self.e_new.pack(side="left", fill="x", expand=True)
        self.e_new.bind("<Return>", lambda e: self.add_todo())
        ttk.Button(add, text="添加", style="Accent.TButton",
                   command=self.add_todo).pack(side="left", padx=(8, 0))
        ttk.Button(add, text="✨ AI 整理", command=self.open_kimi).pack(
            side="left", padx=(6, 0))

        # 可滚动的 to-do 列表
        wrap = ttk.Frame(todo, style="Card.TFrame")
        wrap.pack(fill="both", expand=True, padx=8, pady=(0, 10))
        self.canvas = tk.Canvas(wrap, bg=C_CARD, highlightthickness=0)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        sb.pack(side="right", fill="y")
        self.canvas.configure(yscrollcommand=sb.set)
        self.todo_frame = ttk.Frame(self.canvas, style="Card.TFrame")
        self._win = self.canvas.create_window((0, 0), window=self.todo_frame, anchor="nw")
        self.todo_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind(
            "<Configure>", lambda e: self.canvas.itemconfig(self._win, width=e.width))
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)

        # 昨日 / 今日意图
        bottom = ttk.Frame(self)
        bottom.pack(fill="both", expand=True, padx=6, pady=6)
        left = card(bottom, "昨日回顾 · 对照昨天的计划写")
        left.pack(side="left", fill="both", expand=True, padx=(0, 4))
        # 只读对照面板：昨天的意图 + 昨天列的 to-do 及完成情况
        self.t_yref = tk.Text(left, height=7, font=F_SM, wrap="word", relief="flat",
                              bg="#f1f6f3", fg=C_INK, padx=10, pady=8,
                              highlightthickness=1, highlightbackground=C_LINE,
                              cursor="arrow")
        self.t_yref.pack(fill="x", padx=6, pady=(8, 4))
        self.t_yref.tag_config("head", foreground=C_ACCENT, font=(FAM, 9, "bold"))
        self.t_yref.tag_config("intent", foreground=C_SUB, font=F_SM)
        self.t_yref.tag_config("done", foreground=C_DONE,
                               font=(FAM, 9, "overstrike"))
        self.t_yref.tag_config("undone", foreground=C_INK, font=F_SM)
        self.t_yref.config(state="disabled")
        ttk.Label(left, text="对照上面，写今天的回顾：",
                  style="CardSub.TLabel").pack(anchor="w", padx=12, pady=(2, 0))
        self.t_review = tk.Text(left, height=4, font=F, wrap="word", relief="flat",
                                bg=C_CARD, fg=C_INK, padx=10, pady=8,
                                highlightthickness=0)
        self.t_review.pack(fill="both", expand=True, padx=6, pady=(2, 8))

        right = card(bottom, "今日意图")
        right.pack(side="left", fill="both", expand=True, padx=(4, 0))
        self.t_intent = tk.Text(right, height=5, font=F, wrap="word", relief="flat",
                                bg=C_CARD, fg=C_INK, padx=10, pady=8,
                                highlightthickness=0)
        self.t_intent.pack(fill="both", expand=True, padx=6, pady=8)

    def _on_wheel(self, e):
        try:
            self.canvas.yview_scroll(int(-e.delta / 120), "units")
        except Exception:
            pass

    # ---- to-do ----
    def render_todos(self):
        for w in self.todo_frame.winfo_children():
            w.destroy()
        if not self.rec["todos"]:
            ttk.Label(self.todo_frame, text="还没有待办。在上面输入框敲一条，回车添加。",
                      style="CardSub.TLabel").pack(anchor="w", padx=6, pady=10)
            return
        for i, item in enumerate(self.rec["todos"]):
            self._todo_row(i, item)

    def _todo_row(self, i, item):
        row = tk.Frame(self.todo_frame, bg=C_CARD)
        row.pack(fill="x", padx=4, pady=2)
        var = tk.BooleanVar(value=item.get("done", False))
        fg = C_DONE if item.get("done") else C_INK
        cb = tk.Checkbutton(
            row, variable=var, bg=C_CARD, activebackground=C_CARD,
            highlightthickness=0, bd=0, selectcolor=C_CARD,
            command=lambda idx=i, v=var: self.toggle_todo(idx, v))
        cb.pack(side="left")
        text = item["text"]
        lbl = tk.Label(row, text=("✓ " if item.get("done") else "") + text,
                       bg=C_CARD, fg=fg, font=(FAM, 10,
                       "overstrike" if item.get("done") else "normal"),
                       anchor="w", justify="left", wraplength=560)
        lbl.pack(side="left", fill="x", expand=True, padx=(2, 6))
        tk.Button(row, text="✕", bg=C_CARD, fg=C_SUB, bd=0, relief="flat",
                  activebackground="#f0f2f5", activeforeground="#e0533d",
                  cursor="hand2", command=lambda idx=i: self.del_todo(idx)
                  ).pack(side="right")

    def add_todo(self):
        t = self.e_new.get().strip()
        if not t:
            return
        self.rec["todos"].append({"text": t, "done": False})
        self.e_new.delete(0, "end")
        save_day(self.rec)
        self.render_todos()

    def open_kimi(self):
        """弹出输入框：自由文本 → Kimi → 结构化待办，自动加入今日。"""
        dlg = tk.Toplevel(self)
        dlg.title("Kimi 整理成待办")
        dlg.configure(bg=C_CARD)
        dlg.geometry("480x380")
        dlg.attributes("-topmost", True)
        tk.Label(dlg, text="把今天想做的事随手敲下来，Kimi 帮你拆成待办",
                 bg=C_CARD, fg=C_INK, font=F_H2).pack(anchor="w", padx=16, pady=(14, 2))
        tk.Label(dlg, text="（一段话、口语、几件事混着写都行）",
                 bg=C_CARD, fg=C_SUB, font=F_SM).pack(anchor="w", padx=16)
        txt = tk.Text(dlg, height=8, font=F, wrap="word", relief="flat",
                      bg="#f7f9fb", fg=C_INK, padx=10, pady=8,
                      highlightthickness=1, highlightbackground=C_LINE)
        txt.pack(fill="both", expand=True, padx=16, pady=10)
        txt.focus_set()
        status = tk.Label(dlg, text="", bg=C_CARD, fg=C_SUB, font=F_SM)
        status.pack(anchor="w", padx=16)
        bar = tk.Frame(dlg, bg=C_CARD)
        bar.pack(fill="x", padx=16, pady=(0, 14))
        btn = ttk.Button(bar, text="整理成待办", style="Accent.TButton")
        btn.pack(side="right")
        ttk.Button(bar, text="取消", command=dlg.destroy).pack(side="right", padx=8)

        def done(items):
            if not items:
                status.config(text="没解析出待办，换种说法再试？")
                btn.config(state="normal")
                return
            for t in items:
                self.rec["todos"].append({"text": t, "done": False})
            save_day(self.rec)
            self.render_todos()
            dlg.destroy()
            messagebox.showinfo("已添加",
                                f"Kimi 整理出 {len(items)} 条待办，已加入今日。",
                                parent=self)

        def fail(msg):
            btn.config(state="normal")
            status.config(text="失败：" + msg.splitlines()[0])
            messagebox.showerror("Kimi 整理失败", msg, parent=dlg)

        def run():
            raw = txt.get("1.0", "end").strip()
            if not raw:
                status.config(text="先写点东西。")
                return
            btn.config(state="disabled")
            status.config(text="Kimi 整理中…")

            def work():
                try:
                    items = kimi_structure_todos(raw)
                    self.app.after(0, lambda: done(items))
                except Exception as e:
                    msg = str(e)
                    self.app.after(0, lambda: fail(msg))
            threading.Thread(target=work, daemon=True).start()

        btn.config(command=run)

    def toggle_todo(self, idx, var):
        self.rec["todos"][idx]["done"] = bool(var.get())
        save_day(self.rec)
        self.render_todos()

    def del_todo(self, idx):
        del self.rec["todos"][idx]
        save_day(self.rec)
        self.render_todos()

    # ---- 整页 ----
    def reload(self):
        self.today = date.today().isoformat()
        self.rec = load_day(self.today)
        wd = WEEKDAYS_CN[date.today().weekday()]
        self.lbl_date.config(text=f"{self.today}  ·  {wd}")
        self._set_entry(self.e_left, self.rec["grip_left"])
        self._set_entry(self.e_right, self.rec["grip_right"])
        self._set_entry(self.e_note, self.rec["grip_note"])
        self._set_text(self.t_review, self.rec["yesterday_review"])
        self._set_text(self.t_intent, self.rec["intentions"])
        self.render_todos()
        self.render_yesterday()

    def render_yesterday(self):
        """把昨天的意图 + 昨天列的 to-do（带勾选）渲染到只读对照面板。"""
        y = date.today() - timedelta(days=1)
        yr = load_day(y.isoformat())
        t = self.t_yref
        t.config(state="normal")
        t.delete("1.0", "end")
        t.insert("end", f"昨天 {y.strftime('%m-%d')} {WEEKDAYS_CN[y.weekday()]}\n",
                 "head")
        intent = yr["intentions"].strip()
        t.insert("end", "意图：" + (intent or "（空）") + "\n", "intent")
        todos = yr["todos"]
        if todos:
            done = sum(1 for it in todos if it.get("done"))
            t.insert("end", f"计划完成度 {done}/{len(todos)}：\n", "head")
            for it in todos:
                mark = "✓ " if it.get("done") else "✗ "
                tag = "done" if it.get("done") else "undone"
                t.insert("end", mark + it["text"] + "\n", tag)
        else:
            t.insert("end", "昨天没有列 to-do。\n", "intent")
        t.config(state="disabled")

    def focus_grip(self):
        self.e_left.focus_set()

    def save(self):
        self.rec["grip_left"] = self.e_left.get().strip()
        self.rec["grip_right"] = self.e_right.get().strip()
        self.rec["grip_note"] = self.e_note.get().strip()
        self.rec["yesterday_review"] = self.t_review.get("1.0", "end").strip()
        self.rec["intentions"] = self.t_intent.get("1.0", "end").strip()
        save_day(self.rec)
        if hasattr(self.app, "tab_trend"):
            self.app.tab_trend.redraw()
        self.maybe_push_openclaw()
        messagebox.showinfo("已保存", "今日记录已保存到本地。", parent=self)

    def maybe_push_openclaw(self):
        """启用了就在后台单向推一份当日摘要到 VM（OpenClaw 能看到），不阻塞 UI。"""
        if not load_secrets().get("openclaw", {}).get("enabled"):
            return
        rec = json.loads(json.dumps(self.rec))  # 快照，避免线程里被改

        def work():
            ok, msg = push_to_openclaw_sync(rec)
            print(("openclaw push ok: " if ok else "openclaw push fail: ") + msg)
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _set_entry(e, v):
        e.delete(0, "end")
        e.insert(0, v or "")

    @staticmethod
    def _set_text(t, v):
        t.delete("1.0", "end")
        t.insert("1.0", v or "")


# ---------------------------------------------------------------- 趋势 Tab
class TrendTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="TFrame")
        self.app = app
        self.days = 30
        self._build()
        self.redraw()

    def _build(self):
        top = ttk.Frame(self)
        top.pack(fill="x", padx=10, pady=10)
        ttk.Label(top, text="握力趋势", style="H1.TLabel").pack(side="left")
        ttk.Label(top, text="  左右手分开", style="Sub.TLabel").pack(
            side="left", pady=(6, 0))
        ttk.Button(top, text="刷新", command=self.redraw).pack(side="right")

        cardf = ttk.Frame(self, style="Card.TFrame")
        cardf.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self.canvas = tk.Canvas(cardf, bg=C_CARD, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=8, pady=8)
        self.lbl_stats = ttk.Label(self, text="", style="Sub.TLabel")
        self.lbl_stats.pack(anchor="w", padx=14, pady=(0, 12))
        self.canvas.bind("<Configure>", lambda e: self.draw())

    def redraw(self):
        self.series = collect_grip_dual(self.days)
        self.draw()
        lefts = [l for _, l, _ in self.series if l is not None]
        rights = [r for _, _, r in self.series if r is not None]
        if lefts or rights:
            def stat(vals):
                return (f"平均 {sum(vals)/len(vals):.1f} · 最高 {max(vals):.0f}"
                        if vals else "无数据")
            self.lbl_stats.config(
                text=f"近 {self.days} 天   左手：{stat(lefts)}   |   右手：{stat(rights)}（kg）")
        else:
            self.lbl_stats.config(text="还没有握力数据。去『今日』填一笔，曲线就出来了。")

    def draw(self):
        c = self.canvas
        c.delete("all")
        w = c.winfo_width() or 740
        h = c.winfo_height() or 380
        pad_l, pad_r, pad_t, pad_b = 46, 18, 34, 30
        x0, y0, x1, y1 = pad_l, h - pad_b, w - pad_r, pad_t

        pts = getattr(self, "series", [])
        allvals = [v for _, l, r in pts for v in (l, r) if v is not None]
        if not allvals:
            c.create_text(w / 2, h / 2, text="暂无数据", fill=C_SUB, font=F)
            return
        vmin, vmax = min(allvals), max(allvals)
        if vmax == vmin:
            vmax += 1; vmin -= 1
        # 上下各留一点边距
        pad_v = (vmax - vmin) * 0.1 or 1
        vmin -= pad_v; vmax += pad_v
        span = vmax - vmin

        for frac in (0, 0.25, 0.5, 0.75, 1.0):
            val = vmin + span * frac
            yy = y0 - (y0 - y1) * frac
            c.create_line(x0, yy, x1, yy, fill="#eef1f4")
            c.create_text(x0 - 10, yy, text=f"{val:.0f}", anchor="e",
                          fill=C_SUB, font=F_SM)

        n = len(pts)
        X = lambda i: x0 + (x1 - x0) * (i / max(1, n - 1))
        Y = lambda v: y0 - (y0 - y1) * ((v - vmin) / span)

        def plot(getter, color):
            prev = None
            for i, row in enumerate(pts):
                v = getter(row)
                if v is None:
                    prev = None
                    continue
                xx, yy = X(i), Y(v)
                if prev is not None:
                    c.create_line(prev[0], prev[1], xx, yy, fill=color, width=2,
                                  capstyle="round")
                prev = (xx, yy)
            for i, row in enumerate(pts):
                v = getter(row)
                if v is None:
                    continue
                xx, yy = X(i), Y(v)
                c.create_oval(xx - 3, yy - 3, xx + 3, yy + 3, fill=color, outline="")

        plot(lambda row: row[1], C_LEFT)   # 左手
        plot(lambda row: row[2], C_RIGHT)  # 右手

        for i in (0, n // 2, n - 1):
            c.create_text(X(i), y0 + 15, text=pts[i][0].strftime("%m-%d"),
                          fill=C_SUB, font=F_SM)

        # 图例
        lx, ly = x0 + 6, y1 - 20
        c.create_line(lx, ly, lx + 22, ly, fill=C_LEFT, width=3, capstyle="round")
        c.create_text(lx + 28, ly, text="左手", anchor="w", fill=C_SUB, font=F_SM)
        c.create_line(lx + 78, ly, lx + 100, ly, fill=C_RIGHT, width=3, capstyle="round")
        c.create_text(lx + 106, ly, text="右手", anchor="w", fill=C_SUB, font=F_SM)


# ---------------------------------------------------------------- 设置 Tab
class SettingsTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="TFrame")
        self.app = app
        self._build()

    def _build(self):
        cfg = self.app.config_data

        # 开机自启卡片（醒目，带当前状态）
        au = card(self, "开机自启")
        au.pack(fill="x", padx=8, pady=8)
        r = ttk.Frame(au, style="Card.TFrame")
        r.pack(fill="x", padx=12, pady=12)
        self.lbl_auto = ttk.Label(r, text="", style="Card.TLabel")
        self.lbl_auto.pack(side="left")
        self.btn_auto = ttk.Button(r, text="", command=self.toggle_autostart)
        self.btn_auto.pack(side="right")
        self._refresh_autostart()

        f1 = card(self, "晨间例程")
        f1.pack(fill="x", padx=8, pady=8)
        r = ttk.Frame(f1, style="Card.TFrame"); r.pack(fill="x", padx=12, pady=12)
        ttk.Label(r, text="每天提醒时间 (HH:MM)", style="Card.TLabel").pack(side="left")
        self.e_morning = ttk.Entry(r, width=8)
        self.e_morning.insert(0, cfg["morning_routine_time"])
        self.e_morning.pack(side="left", padx=8)

        f2 = card(self, "每周回顾")
        f2.pack(fill="x", padx=8, pady=8)
        r = ttk.Frame(f2, style="Card.TFrame"); r.pack(fill="x", padx=12, pady=12)
        ttk.Label(r, text="星期", style="Card.TLabel").pack(side="left")
        self.cb_wday = ttk.Combobox(r, values=WEEKDAYS_CN, width=6, state="readonly")
        self.cb_wday.current(cfg["weekly_review"]["weekday"])
        self.cb_wday.pack(side="left", padx=8)
        ttk.Label(r, text="时间 (HH:MM)", style="Card.TLabel").pack(side="left")
        self.e_wtime = ttk.Entry(r, width=8)
        self.e_wtime.insert(0, cfg["weekly_review"]["time"])
        self.e_wtime.pack(side="left", padx=8)

        f3 = card(self, "定时提醒")
        f3.pack(fill="both", expand=True, padx=8, pady=8)
        self.rem_rows = []
        self.rem_box = ttk.Frame(f3, style="Card.TFrame")
        self.rem_box.pack(fill="x", padx=12, pady=12)
        self._render_reminders()
        ttk.Button(f3, text="+ 新增提醒", command=self._add_reminder).pack(
            anchor="w", padx=12, pady=(0, 12))

        f4 = ttk.Frame(self)
        f4.pack(fill="x", padx=8, pady=10)
        ttk.Button(f4, text="保存设置", style="Accent.TButton",
                   command=self.save).pack(side="left")
        ttk.Button(f4, text="测试一下弹窗", command=self.test_popup).pack(
            side="left", padx=8)
        ttk.Button(f4, text="立即备份数据", command=self.do_backup).pack(
            side="left", padx=8)

    def do_backup(self):
        try:
            dst, n = backup_all()
            messagebox.showinfo(
                "备份完成",
                f"已快照 {n} 个文件到：\n{dst}\n\n（每次保存也会自动留旧版本到 "
                "data\\.backups，不会再丢数据。）", parent=self)
        except Exception as e:
            messagebox.showerror("备份失败", str(e), parent=self)

    def _refresh_autostart(self):
        on = is_autostart()
        self.lbl_auto.config(
            text=("当前：✓ 已开启（登录后自动后台启动）" if on
                  else "当前：✕ 未开启 —— 重启后提醒不会自动恢复，建议开启"))
        self.btn_auto.config(text=("取消自启" if on else "开启开机自启"),
                             style=("TButton" if on else "Accent.TButton"))

    def toggle_autostart(self):
        ok, msg = set_autostart(not is_autostart())
        self._refresh_autostart()
        messagebox.showinfo("开机自启", msg, parent=self)

    def _render_reminders(self):
        for w in self.rem_box.winfo_children():
            w.destroy()
        self.rem_rows = []
        head = ["时间", "标题", "弹窗内容", ""]
        for col, t in enumerate(head):
            ttk.Label(self.rem_box, text=t, style="CardSub.TLabel").grid(
                row=0, column=col, sticky="w", padx=2)
        for i, rem in enumerate(self.app.config_data["reminders"], start=1):
            e_t = ttk.Entry(self.rem_box, width=8)
            e_t.insert(0, rem.get("time", "")); e_t.grid(row=i, column=0, padx=2, pady=3)
            e_title = ttk.Entry(self.rem_box, width=14)
            e_title.insert(0, rem.get("title", "")); e_title.grid(row=i, column=1, padx=2)
            e_msg = ttk.Entry(self.rem_box, width=42)
            e_msg.insert(0, rem.get("message", "").replace("\n", " / "))
            e_msg.grid(row=i, column=2, padx=2, sticky="we")
            ttk.Button(self.rem_box, text="删", width=3, style="Ghost.TButton",
                       command=lambda idx=i - 1: self._del_reminder(idx)
                       ).grid(row=i, column=3, padx=2)
            self.rem_rows.append((rem.get("id"), e_t, e_title, e_msg))
        self.rem_box.columnconfigure(2, weight=1)

    def _add_reminder(self):
        self._sync_reminders_from_ui()
        self.app.config_data["reminders"].append(
            {"id": f"r{int(time.time())}", "time": "12:00", "title": "新提醒",
             "message": "", "snooze": True})
        self._render_reminders()

    def _del_reminder(self, idx):
        self._sync_reminders_from_ui()
        del self.app.config_data["reminders"][idx]
        self._render_reminders()

    def _sync_reminders_from_ui(self):
        new = []
        for rid, e_t, e_title, e_msg in self.rem_rows:
            new.append({
                "id": rid or f"r{int(time.time())}{len(new)}",
                "time": e_t.get().strip(),
                "title": e_title.get().strip(),
                "message": e_msg.get().strip().replace(" / ", "\n"),
                "snooze": True,
            })
        self.app.config_data["reminders"] = new

    def save(self):
        self._sync_reminders_from_ui()
        cfg = self.app.config_data
        cfg["morning_routine_time"] = self.e_morning.get().strip()
        cfg["weekly_review"] = {"weekday": self.cb_wday.current(),
                                "time": self.e_wtime.get().strip()}
        save_json(CONFIG_PATH, cfg)
        save_json(STATE_PATH, {"date": date.today().isoformat(), "fired": []})
        messagebox.showinfo("已保存", "设置已保存，调度器会按新时间提醒。", parent=self)

    def test_popup(self):
        rem = (self.app.config_data["reminders"][0]
               if self.app.config_data["reminders"]
               else {"title": "测试", "message": "这是一个测试弹窗。", "snooze": True})
        ReminderPopup(self.app, rem)


# ---------------------------------------------------------------- 提醒弹窗
class ReminderPopup(tk.Toplevel):
    def __init__(self, app, rem):
        super().__init__(app)
        self.app = app
        self.rem = rem
        self.title(rem.get("title", "提醒"))
        self.configure(bg=C_CARD)
        self.attributes("-topmost", True)
        self.resizable(False, False)

        bar = tk.Frame(self, bg=C_ACCENT, height=6)
        bar.pack(fill="x")
        frm = tk.Frame(self, bg=C_CARD, padx=24, pady=20)
        frm.pack(fill="both", expand=True)
        tk.Label(frm, text=rem.get("title", "提醒"), bg=C_CARD, fg=C_INK,
                 font=F_H1).pack(anchor="w")
        tk.Label(frm, text=rem.get("message", ""), bg=C_CARD, fg=C_INK, font=F,
                 wraplength=380, justify="left").pack(anchor="w", pady=(10, 18))
        btns = tk.Frame(frm, bg=C_CARD)
        btns.pack(anchor="e")
        if rem.get("snooze", True):
            ttk.Button(btns, text="5 分钟后再提醒", command=self.snooze).pack(
                side="left", padx=6)
        ttk.Button(btns, text="已完成", style="Accent.TButton",
                   command=self.destroy).pack(side="left")

        self.update_idletasks()
        self._center()
        self.lift(); self.focus_force(); self.bell()

    def _center(self):
        w, h = self.winfo_width(), self.winfo_height()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"+{(sw - w) // 2}+{(sh - h) // 3}")

    def snooze(self):
        self.destroy()
        self.app.after(5 * 60 * 1000, lambda: ReminderPopup(self.app, self.rem))


# ---------------------------------------------------------------- 每周回顾
class WeeklyReviewWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        setup_style(self)
        self.key = iso_week_key(date.today())
        self.path = os.path.join(WEEKLY_DIR, self.key + ".json")
        self.title(f"每周回顾 · {self.key}")
        self.geometry("580x540")
        self.configure(bg=C_BG)
        self.attributes("-topmost", True)
        self.after(500, lambda: self.attributes("-topmost", False))

        rec = load_json(self.path, {"week": self.key, "review": "", "plan": ""})
        frm = ttk.Frame(self); frm.pack(fill="both", expand=True, padx=16, pady=14)
        ttk.Label(frm, text=f"本周回顾 · {self.key}", style="H1.TLabel").pack(anchor="w")
        self.t_review = tk.Text(frm, height=9, font=F, wrap="word", relief="flat",
                                bg=C_CARD, padx=10, pady=8, highlightthickness=1,
                                highlightbackground=C_LINE)
        self.t_review.pack(fill="both", expand=True, pady=(4, 12))
        self.t_review.insert("1.0", rec.get("review", ""))
        ttk.Label(frm, text="下周规划", style="H2.TLabel",
                  background=C_BG).pack(anchor="w")
        self.t_plan = tk.Text(frm, height=9, font=F, wrap="word", relief="flat",
                              bg=C_CARD, padx=10, pady=8, highlightthickness=1,
                              highlightbackground=C_LINE)
        self.t_plan.pack(fill="both", expand=True, pady=(4, 12))
        self.t_plan.insert("1.0", rec.get("plan", ""))
        ttk.Button(frm, text="保存", style="Accent.TButton",
                   command=self.save).pack(anchor="e")
        self.focus_force()

    def save(self):
        save_json(self.path, {
            "week": self.key,
            "review": self.t_review.get("1.0", "end").strip(),
            "plan": self.t_plan.get("1.0", "end").strip(),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        messagebox.showinfo("已保存", "每周回顾已保存。", parent=self)
        self.destroy()


# ---------------------------------------------------------------- 图标
def _draw_logo(size):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = max(1, size // 16)
    d.rounded_rectangle([pad, pad, size - pad, size - pad],
                        radius=size // 5, fill=(47, 158, 111, 255))
    # 一条上扬的小折线，呼应趋势
    pts = [(size * 0.28, size * 0.66), (size * 0.45, size * 0.52),
           (size * 0.58, size * 0.6), (size * 0.74, size * 0.34)]
    d.line(pts, fill=(255, 255, 255, 255), width=max(2, size // 14), joint="curve")
    return img


def _make_tray_image():
    return _draw_logo(64)


def _make_icon_photo():
    """给主窗口左上角用的 PhotoImage（无 PIL 时退回纯色）。"""
    if HAS_TRAY:
        img = _draw_logo(32)
        bio = img.tobytes()
        # 用 PhotoImage 直接从 PIL 需要 ImageTk；避免额外依赖，这里用占位
    ph = tk.PhotoImage(width=16, height=16)
    ph.put("#2f9e6f", to=(0, 0, 16, 16))
    return ph


# ---------------------------------------------------------------- 开机自启
def startup_dir():
    return os.path.join(os.environ.get("APPDATA", ""),
                        "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def autostart_path():
    return os.path.join(startup_dir(), "Dayboard.vbs")


def is_autostart():
    return os.path.exists(autostart_path())


def set_autostart(enable):
    target = autostart_path()
    if not enable:
        try:
            if os.path.exists(target):
                os.remove(target)
            return True, "已取消开机自启。"
        except Exception as e:
            return False, f"取消失败：{e}"
    try:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(pyw):
            pyw = sys.executable
        script = os.path.join(BASE, "dayboard.py")
        # 用 Chr(34) 拼引号，避开 VBScript 双引号转义的坑（旧版多了一个引号导致
        # 启动脚本语法错误、登录时静默失败）。Windows 路径不含引号，直接内嵌安全。
        vbs = (
            'Set s = CreateObject("WScript.Shell")\r\n'
            'q = Chr(34)\r\n'
            's.Run q & "' + pyw + '" & q & " " & q & "' + script + '" & q, 0, False\r\n'
        )
        os.makedirs(startup_dir(), exist_ok=True)
        with open(target, "w", encoding="ascii") as f:
            f.write(vbs)
        return True, f"已开启开机自启。\n登录 Windows 后会自动在后台启动。\n({target})"
    except Exception as e:
        return False, f"设置失败：{e}"


# ---------------------------------------------------------------- main
if __name__ == "__main__":
    app = Dayboard()
    app.mainloop()
