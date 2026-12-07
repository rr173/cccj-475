#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纸艺教室 · 镂空纸窗剪裁单后端（本地 HTTP + SQLite，仅用标准库）

规则模型（内部一律使用“纸面基准坐标”，操作员看到的视图坐标经镜像变换换算）：
- 样板：W×H 整数格，K=保留格，.=待去除格；连接按共边（4-邻接）。
- 压夹：占网格外边上一段（某边 [a,b]），分正面/背面；夹印禁区按“面+基准段”记录。
- 裁剪：一次移除一个连通的未剪去除区；其周边线不得经过被压夹覆盖的边；
  剪后每个保留格须经尚在纸上的格连到至少一个压夹接触格（支撑约束）。
- 换夹：先夹后松，每个中间状态都校验支撑。
- 翻面：夹/目标/已剪按镜像对应；仅当另一面夹持单独满足支撑才算完成。
- 剪裁单：同一纸张同时只有一张 ACTIVE；确认步骤须带期望版本号（乐观并发），
  互相竞争的两张剪裁单不能替同一张纸推进到不同纸况。
- 老师中途声明夹印禁区：已剪区域不会回来，剩余动作从当前纸况重排。
"""
import argparse
import json
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB_PATH = "paperclip.db"
LOCK = threading.Lock()  # 演示规模：所有数据库操作串行化

# ---------------------------------------------------------------- 几何与物理规则
DIRS = {"N": (-1, 0), "S": (1, 0), "W": (0, -1), "E": (0, 1)}
SIDE_ORDER = {"N": 0, "S": 1, "W": 2, "E": 3}
SIDES = ("N", "S", "W", "E")


def neigh(cell, W, H):
    r, c = cell
    for dr, dc in DIRS.values():
        nr, nc = r + dr, c + dc
        if 0 <= nr < H and 0 <= nc < W:
            yield (nr, nc)


def components(cells, W, H):
    """4-邻接连通分量，返回 [set(cell), ...]"""
    cells = set(cells)
    comps = []
    while cells:
        seed = cells.pop()
        comp = {seed}
        stack = [seed]
        while stack:
            u = stack.pop()
            for v in neigh(u, W, H):
                if v in cells:
                    cells.discard(v)
                    comp.add(v)
                    stack.append(v)
        comps.append(comp)
    return comps


def clamp_edges(cl, W, H):
    """夹段 (face, side, a, b) 覆盖的边集合 [(cell, dir), ...]"""
    _face, side, a, b = cl
    if side == "N":
        return [((0, c), "N") for c in range(a, b + 1)]
    if side == "S":
        return [((H - 1, c), "S") for c in range(a, b + 1)]
    if side == "W":
        return [((r, 0), "W") for r in range(a, b + 1)]
    return [((r, W - 1), "E") for r in range(a, b + 1)]


def boundary_edges_of(cells, W, H):
    """这些格落在网格外边界上的边"""
    out = []
    for (r, c) in cells:
        if r == 0:
            out.append(((r, c), "N"))
        if r == H - 1:
            out.append(((r, c), "S"))
        if c == 0:
            out.append(((r, c), "W"))
        if c == W - 1:
            out.append(((r, c), "E"))
    return out


class St:
    """规划用的瞬时纸况（全部为基准坐标）"""

    def __init__(self, W, H, keeps, removes, present, clamps, face, forbidden):
        self.W, self.H = W, H
        self.keeps = set(keeps)          # 保留格
        self.removes = set(removes)      # 待去除格
        self.present = set(present)      # 尚在纸上的格
        self.clamps = list(clamps)       # [(face, side, a, b)]
        self.face = face                 # 当前朝上面 FRONT/BACK
        self.forbidden = set(forbidden)  # {(face, side, a, b)}

    def clone(self, **kw):
        st = St(self.W, self.H, self.keeps, self.removes, self.present,
                self.clamps, self.face, self.forbidden)
        for k, v in kw.items():
            setattr(st, k, v)
        return st


def support(st, present, clamps):
    """支撑约束：每个尚在纸上的保留格，经尚在纸上的格连到至少一个压夹接触格。
    返回 (是否满足, 未被支撑的保留格集合)。"""
    anchors = set()
    for cl in clamps:
        for cell, _d in clamp_edges(cl, st.W, st.H):
            if cell in present:
                anchors.add(cell)
    reached = set(anchors)
    stack = list(anchors)
    while stack:
        u = stack.pop()
        for v in neigh(u, st.W, st.H):
            if v in present and v not in reached:
                reached.add(v)
                stack.append(v)
    unsupported = {k for k in st.keeps if k in present and k not in reached}
    return (not unsupported, unsupported)


def perimeter_clear(X, clamps, W, H):
    """裁剪周边线只能经过未被压夹覆盖的边（压夹只占外边界，故只查外边界边）"""
    cov = set()
    for cl in clamps:
        cov |= set(clamp_edges(cl, W, H))
    return all(e not in cov for e in boundary_edges_of(X, W, H))


def cut_ok(st, X, clamps=None):
    """区域 X 现在可剪：周边线无压夹覆盖 且 剪后支撑仍满足"""
    clamps = st.clamps if clamps is None else clamps
    if not perimeter_clear(X, clamps, st.W, st.H):
        return False
    ok, _ = support(st, st.present - set(X), clamps)
    return ok


def clamp_forbidden(cl, forbidden, W, H):
    es = set(clamp_edges(cl, W, H))
    for z in forbidden:
        if z[0] != cl[0]:
            continue
        if es & set(clamp_edges(z, W, H)):
            return True
    return False


def find_anchor_edge(st, present_after, clamps_support, occupied):
    """为当前未被支撑的某个保留格分量找一个可落夹的单边（当前面、非禁区）。
    clamps_support 用于支撑判定；occupied 为落夹瞬间已被占用的边
    （含即将松掉但此刻仍在位的夹），新夹不得与之重叠。"""
    ok, unsup = support(st, present_after, clamps_support)
    if ok:
        return None
    k = min(unsup)
    comp = {k}
    stack = [k]
    while stack:
        u = stack.pop()
        for v in neigh(u, st.W, st.H):
            if v in present_after and v not in comp:
                comp.add(v)
                stack.append(v)
    cands = []
    for cell, d in boundary_edges_of(comp, st.W, st.H):
        if (cell, d) in occupied:
            continue
        if d in ("N", "S"):
            cl = (st.face, d, cell[1], cell[1])
        else:
            cl = (st.face, d, cell[0], cell[0])
        if clamp_forbidden(cl, st.forbidden, st.W, st.H):
            continue
        cands.append(cl)
    if not cands:
        return None
    cands.sort(key=lambda cl: (SIDE_ORDER[cl[1]], cl[2]))
    return cands[0]


def enable_cut(st, X):
    """为让区域 X 可剪，搜索“先加若干夹、再松一个夹”的换夹动作。
    返回 (adds, remove_clamp_or_None) 或 None。任一中间状态均满足支撑。"""
    X = set(X)
    bedges = set(boundary_edges_of(X, st.W, st.H))
    blocking = [cl for cl in st.clamps
                if set(clamp_edges(cl, st.W, st.H)) & bedges]
    for C in [None] + blocking:
        # 执行顺序为“先夹后松”：先加 adds（单调安全），再松 C。
        # 故需校验的中间态是 clamps1+adds（松夹之后、下剪之前），见下方检查。
        clamps1 = [cl for cl in st.clamps if cl != C]
        if not perimeter_clear(X, clamps1, st.W, st.H):
            continue
        adds = []
        done = False
        for _ in range(6):
            ok, _ = support(st, st.present - X, clamps1 + adds)
            if ok:
                done = True
                break
            occupied = set()
            for cl in list(st.clamps) + adds:  # 先夹后松：加夹时 C 仍在位
                occupied |= set(clamp_edges(cl, st.W, st.H))
            cl = find_anchor_edge(st, st.present - X, clamps1 + adds, occupied)
            if cl is None:
                break
            adds.append(cl)
        if not done:
            continue
        ok, _ = support(st, st.present, clamps1 + adds)
        if not ok:
            continue
        if not perimeter_clear(X, clamps1 + adds, st.W, st.H):
            continue
        return adds, C
    return None


def find_flip(st):
    """尝试翻面：新面按基准位置镜像落夹（须非禁区且单独满足支撑），
    且翻面后能继续推进。返回子步骤序列或 None。"""
    other = "BACK" if st.face == "FRONT" else "FRONT"
    for axis in ("V", "H"):
        newclamps = [(other, cl[1], cl[2], cl[3]) for cl in st.clamps]
        if any(clamp_forbidden(cl, st.forbidden, st.W, st.H) for cl in newclamps):
            continue
        ok, _ = support(st, st.present, newclamps)
        if not ok:
            continue
        st2 = st.clone(face=other, clamps=newclamps)
        comps = components(st2.present & st2.removes, st.W, st.H)
        useful = any(cut_ok(st2, X) for X in comps) or \
                 any(enable_cut(st2, X) for X in comps)
        if not useful:
            continue
        steps = [("CLAMP_ADD", cl) for cl in newclamps]
        steps += [("CLAMP_REMOVE", cl) for cl in st.clamps]
        steps.append(("FLIP", axis))
        return steps
    return None


def plan(st, max_flips=4, guard=400):
    """从当前纸况贪心规划：直接剪 -> 换夹后剪 -> 翻面后再剪。
    返回 (steps, outcome, remaining)。steps: [(type, payload), ...]（基准坐标）"""
    flips = 0
    steps = []
    while guard > 0:
        guard -= 1
        rem = st.present & st.removes
        if not rem:
            return steps, "COMPLETE", []
        comps = components(rem, st.W, st.H)
        comps.sort(key=lambda X: (-len(X), min(X)))
        done = False
        for X in comps:
            if cut_ok(st, X):
                steps.append(("CUT", sorted(X)))
                st.present -= set(X)
                done = True
                break
        if done:
            continue
        move = None
        for X in comps:
            m = enable_cut(st, X)
            if m:
                move = m
                break
        if move:
            adds, C = move
            for cl in adds:
                steps.append(("CLAMP_ADD", cl))
                st.clamps.append(cl)
            if C is not None:
                steps.append(("CLAMP_REMOVE", C))
                st.clamps.remove(C)
            continue
        if flips < max_flips:
            fs = find_flip(st)
            if fs:
                for t, p in fs:
                    steps.append((t, p))
                    if t == "CLAMP_ADD":
                        st.clamps.append(p)
                    elif t == "CLAMP_REMOVE":
                        st.clamps.remove(p)
                    elif t == "FLIP":
                        st.face = "BACK" if st.face == "FRONT" else "FRONT"
                flips += 1
                continue
        return steps, "STUCK", [sorted(X) for X in comps]
    return steps, "STUCK", [sorted(X) for X in components(st.present & st.removes, st.W, st.H)]


# ---------------------------------------------------------------- 视图坐标换算
def xform_cell(cell, W, H, mh, mv):
    r, c = cell
    if mh:
        c = W - 1 - c
    if mv:
        r = H - 1 - r
    return (r, c)


def xform_dir(d, mh, mv):
    if mh:
        d = {"E": "W", "W": "E"}.get(d, d)
    if mv:
        d = {"N": "S", "S": "N"}.get(d, d)
    return d


def seg_transform(face, side, a, b, W, H, mh, mv):
    """夹段在基准坐标与视图坐标间互换（镜像变换自逆）"""
    edges = clamp_edges((face, side, a, b), W, H)
    vedges = [(xform_cell(cell, W, H, mh, mv), xform_dir(d, mh, mv))
              for cell, d in edges]
    side2 = vedges[0][1]
    idx = [cell[1] if side2 in ("N", "S") else cell[0] for cell, _ in vedges]
    return (face, side2, min(idx), max(idx))


FACE_ZH = {"FRONT": "正面", "BACK": "背面"}
SIDE_ZH = {"N": "北边(上沿)", "S": "南边(下沿)", "W": "西边(左沿)", "E": "东边(右沿)"}


def seg_zh(seg):
    _f, side, a, b = seg
    return f"{SIDE_ZH[side]} 第{a}~{b}格"


def render_steps(steps, W, H, mh, mv, face):
    """把基准坐标的步骤渲染成视图坐标 + 中文指引；FLIP 会推进镜像状态"""
    out = []
    cur_face = face
    for t, p in steps:
        if t == "CUT":
            vcells = [list(xform_cell(tuple(c), W, H, mh, mv)) for c in p]
            view = {"cells": vcells}
            explain = f"裁剪：移除一个连通去除区，共 {len(p)} 格"
            canon = {"cells": [list(c) for c in p]}
        elif t in ("CLAMP_ADD", "CLAMP_REMOVE"):
            vf, vside, va, vb = seg_transform(p[0], p[1], p[2], p[3], W, H, mh, mv)
            view = {"face": vf, "side": vside, "a": va, "b": vb}
            verb = "加夹" if t == "CLAMP_ADD" else "松夹"
            explain = f"{verb}：{FACE_ZH[p[0]]} {seg_zh(('', vside, va, vb))}"
            canon = {"face": p[0], "side": p[1], "a": p[2], "b": p[3]}
        else:  # FLIP
            to_face = "BACK" if cur_face == "FRONT" else "FRONT"
            view = {"axis": p, "from_face": cur_face, "to_face": to_face}
            explain = ("翻面：左右镜像翻转" if p == "V" else "翻面：上下镜像翻转") + \
                      f"（须确认{FACE_ZH[to_face]}夹持已实际接住纸张）"
            canon = {"axis": p}
            if p == "V":
                mh ^= 1
            else:
                mv ^= 1
            cur_face = to_face
        out.append({"type": t, "canonical": canon, "view": view, "explain": explain})
    return out


# ---------------------------------------------------------------- 数据库
SCHEMA = """
CREATE TABLE IF NOT EXISTS papers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT, width INT, height INT,
  mh INT DEFAULT 0, mv INT DEFAULT 0,
  face TEXT DEFAULT 'FRONT',
  version INT DEFAULT 0,
  created_at REAL);
CREATE TABLE IF NOT EXISTS cells(
  paper_id INT, r INT, c INT, kind TEXT, present INT DEFAULT 1,
  PRIMARY KEY(paper_id, r, c));
CREATE TABLE IF NOT EXISTS clamps(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  paper_id INT, face TEXT, side TEXT, a INT, b INT, active INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS forbidden(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  paper_id INT, face TEXT, side TEXT, a INT, b INT, note TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS sheets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  paper_id INT, status TEXT, outcome TEXT, base_version INT,
  remaining_json TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS steps(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sheet_id INT, seq INT, type TEXT, payload TEXT, view_payload TEXT,
  explain TEXT, status TEXT DEFAULT 'PENDING', confirmed_at REAL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  paper_id INT, type TEXT, payload TEXT, created_at REAL);
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with LOCK:
        conn = db()
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()


def add_event(conn, paper_id, etype, payload):
    conn.execute("INSERT INTO events(paper_id,type,payload,created_at) VALUES(?,?,?,?)",
                 (paper_id, etype, json.dumps(payload, ensure_ascii=False), time.time()))


def load_state(conn, pid):
    p = conn.execute("SELECT * FROM papers WHERE id=?", (pid,)).fetchone()
    if not p:
        return None, None
    keeps, removes, present = set(), set(), set()
    for row in conn.execute("SELECT r,c,kind,present FROM cells WHERE paper_id=?", (pid,)):
        cell = (row["r"], row["c"])
        (keeps if row["kind"] == "K" else removes).add(cell)
        if row["present"]:
            present.add(cell)
    clamps = [(r["face"], r["side"], r["a"], r["b"]) for r in
              conn.execute("SELECT face,side,a,b FROM clamps WHERE paper_id=? AND active=1 ORDER BY id", (pid,))]
    forbidden = [(r["face"], r["side"], r["a"], r["b"]) for r in
                 conn.execute("SELECT face,side,a,b FROM forbidden WHERE paper_id=?", (pid,))]
    st = St(p["width"], p["height"], keeps, removes, present, clamps, p["face"], forbidden)
    return p, st


def get_paper_row(conn, pid):
    return conn.execute("SELECT * FROM papers WHERE id=?", (pid,)).fetchone()


# ---------------------------------------------------------------- 视图组装
def paper_json(conn, pid):
    p = get_paper_row(conn, pid)
    if not p:
        return None
    W, H, mh, mv = p["width"], p["height"], p["mh"], p["mv"]
    keeps, removes, present = set(), set(), set()
    for row in conn.execute("SELECT r,c,kind,present FROM cells WHERE paper_id=?", (pid,)):
        cell = (row["r"], row["c"])
        (keeps if row["kind"] == "K" else removes).add(cell)
        if row["present"]:
            present.add(cell)
    clamps = []
    for r in conn.execute("SELECT id,face,side,a,b FROM clamps WHERE paper_id=? AND active=1 ORDER BY id", (pid,)):
        vf, vs, va, vb = seg_transform(r["face"], r["side"], r["a"], r["b"], W, H, mh, mv)
        clamps.append({"id": r["id"],
                       "canonical": {"face": r["face"], "side": r["side"], "a": r["a"], "b": r["b"]},
                       "view": {"face": vf, "side": vs, "a": va, "b": vb}})
    forbidden = []
    for r in conn.execute("SELECT id,face,side,a,b,note FROM forbidden WHERE paper_id=? ORDER BY id", (pid,)):
        vf, vs, va, vb = seg_transform(r["face"], r["side"], r["a"], r["b"], W, H, mh, mv)
        forbidden.append({"id": r["id"], "note": r["note"],
                          "canonical": {"face": r["face"], "side": r["side"], "a": r["a"], "b": r["b"]},
                          "view": {"face": vf, "side": vs, "a": va, "b": vb}})
    regions = []
    for comp in sorted(components(present & removes, W, H), key=lambda X: (min(X), len(X))):
        cells_v = sorted(xform_cell(c, W, H, mh, mv) for c in comp)
        regions.append({"size": len(comp), "cells_view": [list(c) for c in cells_v]})
    sheets = []
    for r in conn.execute("SELECT id,status,outcome FROM sheets WHERE paper_id=? ORDER BY id", (pid,)):
        total = conn.execute("SELECT COUNT(*) n FROM steps WHERE sheet_id=?", (r["id"],)).fetchone()["n"]
        done = conn.execute("SELECT COUNT(*) n FROM steps WHERE sheet_id=? AND status='CONFIRMED'", (r["id"],)).fetchone()["n"]
        sheets.append({"id": r["id"], "status": r["status"], "outcome": r["outcome"],
                       "steps_confirmed": done, "steps_total": total})
    grid = []
    for vr in range(H):
        line = []
        for vc in range(W):
            cell = xform_cell((vr, vc), W, H, mh, mv)
            if cell not in present:
                line.append("·")   # 已剪空
            elif cell in keeps:
                line.append("K")   # 保留格
            else:
                line.append("x")   # 待去除格（仍在纸上）
        grid.append("".join(line))
    return {"id": pid, "name": p["name"], "width": W, "height": H,
            "face": p["face"], "mirror": {"mh": mh, "mv": mv}, "version": p["version"],
            "counts": {"keeps_present": len(keeps & present),
                       "removes_present": len(removes & present),
                       "cut": len((keeps | removes) - present)},
            "clamps": clamps, "forbidden": forbidden,
            "remaining_regions": regions, "sheets": sheets, "grid_view": grid}


def sheet_json(conn, sid):
    s = conn.execute("SELECT * FROM sheets WHERE id=?", (sid,)).fetchone()
    if not s:
        return None
    p = get_paper_row(conn, s["paper_id"])
    W, H, mh, mv = p["width"], p["height"], p["mh"], p["mv"]
    steps = []
    for r in conn.execute("SELECT seq,type,payload,view_payload,explain,status,confirmed_at FROM steps WHERE sheet_id=? ORDER BY seq", (sid,)):
        steps.append({"seq": r["seq"], "type": r["type"],
                      "view": json.loads(r["view_payload"]),
                      "canonical": json.loads(r["payload"]),
                      "explain": r["explain"], "status": r["status"],
                      "confirmed_at": r["confirmed_at"]})
    remaining = []
    for comp in json.loads(s["remaining_json"] or "[]"):
        cells_v = sorted(xform_cell(tuple(c), W, H, mh, mv) for c in comp)
        remaining.append({"size": len(comp), "cells_view": [list(c) for c in cells_v]})
    return {"id": sid, "paper_id": s["paper_id"], "status": s["status"],
            "outcome": s["outcome"], "base_version": s["base_version"],
            "remaining_regions": remaining, "steps": steps}


def insert_sheet(conn, pid, base_version, steps_rendered, outcome, remaining):
    """建立剪裁单并取代同纸 ACTIVE 旧单；返回新单 id"""
    old = conn.execute("SELECT id FROM sheets WHERE paper_id=? AND status='ACTIVE'", (pid,)).fetchall()
    for r in old:
        conn.execute("UPDATE sheets SET status='SUPERSEDED' WHERE id=?", (r["id"],))
    if old:
        add_event(conn, pid, "SHEET_SUPERSEDED", {"sheet_ids": [r["id"] for r in old]})
    status = "ACTIVE"
    if not steps_rendered:
        status = "DONE" if outcome == "COMPLETE" else "STUCK"
    cur = conn.execute(
        "INSERT INTO sheets(paper_id,status,outcome,base_version,remaining_json,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (pid, status, outcome, base_version,
         json.dumps(remaining, ensure_ascii=False), time.time()))
    sid = cur.lastrowid
    for i, st in enumerate(steps_rendered, 1):
        conn.execute(
            "INSERT INTO steps(sheet_id,seq,type,payload,view_payload,explain) VALUES(?,?,?,?,?,?)",
            (sid, i, st["type"], json.dumps(st["canonical"], ensure_ascii=False),
             json.dumps(st["view"], ensure_ascii=False), st["explain"]))
    add_event(conn, pid, "SHEET_CREATED",
              {"sheet_id": sid, "outcome": outcome, "steps": len(steps_rendered),
               "supersedes": [r["id"] for r in old]})
    return sid


def plan_from_db(conn, pid):
    """读取当前纸况并规划，返回 (paper_row, steps_rendered, outcome, remaining)"""
    p, st = load_state(conn, pid)
    steps, outcome, remaining = plan(st)
    rendered = render_steps(steps, p["width"], p["height"], p["mh"], p["mv"], p["face"])
    return p, rendered, outcome, remaining


# ---------------------------------------------------------------- 业务动作
class ApiError(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg


def valid_segment(W, H, seg):
    side, a, b = seg.get("side"), seg.get("a"), seg.get("b")
    if side not in SIDES or not isinstance(a, int) or not isinstance(b, int) or a > b:
        return False
    n = W if side in ("N", "S") else H
    return 0 <= a and b < n


def act_create_paper(body):
    name = str(body.get("name", "未命名"))
    W, H = body.get("width"), body.get("height")
    grid = body.get("grid")
    if not isinstance(W, int) or not isinstance(H, int) or not (2 <= W <= 80 and 2 <= H <= 80):
        raise ApiError(400, "width/height 非法")
    if not isinstance(grid, list) or len(grid) != H or any(not isinstance(row, str) or len(row) != W for row in grid):
        raise ApiError(400, "grid 必须是 height 行、每行 width 个字符")
    if any(ch not in "K." for row in grid for ch in row):
        raise ApiError(400, "grid 只能含 'K'(保留) 与 '.'(待去除)")
    if not any("K" in row for row in grid):
        raise ApiError(400, "样板至少要有一个保留格")
    init_clamps = body.get("initial_clamps", [])
    forb = body.get("forbidden", [])
    for seg in init_clamps:
        if not valid_segment(W, H, seg):
            raise ApiError(400, f"初始压夹段非法: {seg}")
    for z in forb:
        if not valid_segment(W, H, z):
            raise ApiError(400, f"夹印禁区段非法: {z}")
        if z.get("face", "FRONT") not in ("FRONT", "BACK"):
            raise ApiError(400, "face 只能是 FRONT/BACK")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "INSERT INTO papers(name,width,height,created_at) VALUES(?,?,?,?)",
                (name, W, H, time.time()))
            pid = cur.lastrowid
            for r, row in enumerate(grid):
                for c, ch in enumerate(row):
                    conn.execute("INSERT INTO cells(paper_id,r,c,kind,present) VALUES(?,?,?,?,1)",
                                 (pid, r, c, "K" if ch == "K" else "X"))
            forbidden = []
            for z in forb:
                face = z.get("face", "FRONT")
                conn.execute("INSERT INTO forbidden(paper_id,face,side,a,b,note,created_at) VALUES(?,?,?,?,?,?,?)",
                             (pid, face, z["side"], z["a"], z["b"], z.get("note", ""), time.time()))
                forbidden.append((face, z["side"], z["a"], z["b"]))
            for seg in init_clamps:
                cl = ("FRONT", seg["side"], seg["a"], seg["b"])
                if clamp_forbidden(cl, forbidden, W, H):
                    raise ApiError(400, f"初始压夹落在夹印禁区内: {seg}")
                conn.execute("INSERT INTO clamps(paper_id,face,side,a,b,active) VALUES(?,?,?,?,?,1)",
                             (pid, "FRONT", seg["side"], seg["a"], seg["b"]))
            add_event(conn, pid, "PAPER_CREATED",
                      {"name": name, "width": W, "height": H,
                       "initial_clamps": init_clamps, "forbidden": forb})
            conn.commit()
            return 201, paper_json(conn, pid)
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_create_sheet(pid):
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            p = get_paper_row(conn, pid)
            if not p:
                raise ApiError(404, "纸张不存在")
            _p, rendered, outcome, remaining = plan_from_db(conn, pid)
            sid = insert_sheet(conn, pid, p["version"], rendered, outcome, remaining)
            conn.commit()
            return 201, sheet_json(conn, sid)
        finally:
            conn.close()


def act_add_restriction(pid, body):
    """老师中途声明：某夹印区（当前朝上面、视图坐标）不能再夹。
    已剪区域不会回来；作废旧单，从当前纸况重排剩余动作。"""
    seg = {"side": body.get("side"), "a": body.get("a"), "b": body.get("b")}
    note = str(body.get("note", ""))
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            p = get_paper_row(conn, pid)
            if not p:
                raise ApiError(404, "纸张不存在")
            W, H = p["width"], p["height"]
            if not valid_segment(W, H, seg):
                raise ApiError(400, "夹印禁区段非法")
            cf, cs, ca, cb = seg_transform(p["face"], seg["side"], seg["a"], seg["b"],
                                           W, H, p["mh"], p["mv"])
            conn.execute("INSERT INTO forbidden(paper_id,face,side,a,b,note,created_at) VALUES(?,?,?,?,?,?,?)",
                         (pid, p["face"], cs, ca, cb, note, time.time()))
            conn.execute("UPDATE papers SET version=version+1 WHERE id=?", (pid,))
            add_event(conn, pid, "RESTRICTION_ADDED",
                      {"face": p["face"], "side": cs, "a": ca, "b": cb, "note": note})
            invalidated = []
            for r in conn.execute("SELECT id FROM sheets WHERE paper_id=? AND status='ACTIVE'", (pid,)):
                conn.execute("UPDATE sheets SET status='INVALIDATED' WHERE id=?", (r["id"],))
                invalidated.append(r["id"])
            if invalidated:
                add_event(conn, pid, "SHEET_INVALIDATED",
                          {"sheet_ids": invalidated, "reason": "夹印限制变动，剩余动作从当前纸况重排"})
            _p, rendered, outcome, remaining = plan_from_db(conn, pid)
            sid = insert_sheet(conn, pid, p["version"] + 1, rendered, outcome, remaining)
            conn.commit()
            return 201, {"forbidden_zone": {"face": p["face"], "side": cs, "a": ca, "b": cb, "note": note},
                         "invalidated_sheets": invalidated,
                         "new_sheet": sheet_json(conn, sid),
                         "paper": paper_json(conn, pid)}
        finally:
            conn.close()


def act_confirm_step(sid, seq, body):
    expected = body.get("expected_version")
    if not isinstance(expected, int):
        raise ApiError(400, "必须携带整数 expected_version（乐观并发校验）")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            s = conn.execute("SELECT * FROM sheets WHERE id=?", (sid,)).fetchone()
            if not s:
                raise ApiError(404, "剪裁单不存在")
            if s["status"] != "ACTIVE":
                raise ApiError(409, f"剪裁单状态为 {s['status']}，不能继续推进（竞争单已被取代或作废）")
            step = conn.execute("SELECT * FROM steps WHERE sheet_id=? AND seq=?", (sid, seq)).fetchone()
            if not step:
                raise ApiError(404, "步骤不存在")
            p = get_paper_row(conn, s["paper_id"])
            if step["status"] == "CONFIRMED":
                conn.commit()  # 幂等重放：不重复推进纸况
                return 200, {"idempotent": True, "paper": paper_json(conn, p["id"]),
                             "sheet": sheet_json(conn, sid)}
            prev = conn.execute(
                "SELECT COUNT(*) n FROM steps WHERE sheet_id=? AND seq<? AND status!='CONFIRMED'",
                (sid, seq)).fetchone()["n"]
            if prev:
                raise ApiError(409, "必须按步骤顺序确认")
            if p["version"] != expected:
                raise ApiError(409, f"版本不符：期望 {expected}，当前 {p['version']}（纸况已被他人推进）")
            pid, W, H = p["id"], p["width"], p["height"]
            payload = json.loads(step["payload"])
            t = step["type"]
            _pr, st = load_state(conn, pid)
            if t == "CUT":
                cells = {tuple(c) for c in payload["cells"]}
                if not cells or not cells <= (st.present & st.removes):
                    raise ApiError(409, "裁剪目标不在纸上或不是待去除格")
                if len(components(cells, W, H)) != 1:
                    raise ApiError(409, "一次实际裁剪仅移除一个连通的未剪去除区")
                if not perimeter_clear(cells, st.clamps, W, H):
                    raise ApiError(409, "裁剪周边线经过了被压夹覆盖的边")
                ok, unsup = support(st, st.present - cells, st.clamps)
                if not ok:
                    raise ApiError(409, f"剪后支撑不满足，未支撑保留格: {sorted(unsup)[:5]}")
                for (r, c) in cells:
                    conn.execute("UPDATE cells SET present=0 WHERE paper_id=? AND r=? AND c=?", (pid, r, c))
            elif t == "CLAMP_ADD":
                cl = (payload["face"], payload["side"], payload["a"], payload["b"])
                if not valid_segment(W, H, payload):
                    raise ApiError(409, "夹段非法")
                if clamp_forbidden(cl, st.forbidden, W, H):
                    raise ApiError(409, "该夹段落在夹印禁区内")
                es = set(clamp_edges(cl, W, H))
                for other in st.clamps:
                    if other[0] == cl[0] and es & set(clamp_edges(other, W, H)):
                        raise ApiError(409, "与同面已有压夹重叠")
                conn.execute("INSERT INTO clamps(paper_id,face,side,a,b,active) VALUES(?,?,?,?,?,1)",
                             (pid, cl[0], cl[1], cl[2], cl[3]))
            elif t == "CLAMP_REMOVE":
                cl = (payload["face"], payload["side"], payload["a"], payload["b"])
                row = conn.execute(
                    "SELECT id FROM clamps WHERE paper_id=? AND face=? AND side=? AND a=? AND b=? AND active=1",
                    (pid, cl[0], cl[1], cl[2], cl[3])).fetchone()
                if not row:
                    raise ApiError(409, "找不到对应的活动压夹")
                rest = [c for c in st.clamps if c != cl]
                ok, unsup = support(st, st.present, rest)
                if not ok:
                    raise ApiError(409, f"松夹后支撑不满足，未支撑保留格: {sorted(unsup)[:5]}")
                conn.execute("UPDATE clamps SET active=0 WHERE id=?", (row["id"],))
            elif t == "FLIP":
                to_face = "BACK" if p["face"] == "FRONT" else "FRONT"
                other_side = [c for c in st.clamps if c[0] == to_face]
                ok, unsup = support(st, st.present, other_side)
                if not ok:
                    raise ApiError(409, "另一面的夹持尚未实际接住纸张，不能完成翻面")
                mh, mv = p["mh"], p["mv"]
                if payload["axis"] == "V":
                    mh ^= 1
                else:
                    mv ^= 1
                conn.execute("UPDATE papers SET face=?, mh=?, mv=? WHERE id=?",
                             (to_face, mh, mv, pid))
            else:
                raise ApiError(500, "未知步骤类型")
            conn.execute("UPDATE steps SET status='CONFIRMED', confirmed_at=? WHERE id=?",
                         (time.time(), step["id"]))
            conn.execute("UPDATE papers SET version=version+1 WHERE id=?", (pid,))
            left = conn.execute(
                "SELECT COUNT(*) n FROM steps WHERE sheet_id=? AND status='PENDING'", (sid,)).fetchone()["n"]
            if left == 0:
                conn.execute("UPDATE sheets SET status='DONE' WHERE id=?", (sid,))
            add_event(conn, pid, "STEP_CONFIRMED",
                      {"sheet_id": sid, "seq": seq, "type": t, "payload": payload})
            conn.commit()
            return 200, {"idempotent": False, "paper": paper_json(conn, pid),
                         "sheet": sheet_json(conn, sid)}
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------- HTTP 层
def send_json(h, code, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            raise ApiError(400, "请求体不是合法 JSON")

    def _route(self, method):
        path = self.path.split("?", 1)[0]
        try:
            if method == "GET":
                if path in ("/", "/health"):
                    return send_json(self, 200, {"ok": True, "service": "paperclip"})
                m = re.fullmatch(r"/papers/(\d+)", path)
                if m:
                    with LOCK:
                        conn = db()
                        obj = paper_json(conn, int(m.group(1)))
                        conn.close()
                    if not obj:
                        raise ApiError(404, "纸张不存在")
                    return send_json(self, 200, obj)
                m = re.fullmatch(r"/papers/(\d+)/events", path)
                if m:
                    with LOCK:
                        conn = db()
                        rows = conn.execute(
                            "SELECT id,type,payload,created_at FROM events WHERE paper_id=? ORDER BY id",
                            (int(m.group(1)),)).fetchall()
                        conn.close()
                    return send_json(self, 200, {"events": [
                        {"id": r["id"], "type": r["type"],
                         "payload": json.loads(r["payload"]), "at": r["created_at"]} for r in rows]})
                m = re.fullmatch(r"/sheets/(\d+)", path)
                if m:
                    with LOCK:
                        conn = db()
                        obj = sheet_json(conn, int(m.group(1)))
                        conn.close()
                    if not obj:
                        raise ApiError(404, "剪裁单不存在")
                    return send_json(self, 200, obj)
            else:
                body = self._body()
                if path == "/papers":
                    code, obj = act_create_paper(body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/papers/(\d+)/sheets", path)
                if m:
                    code, obj = act_create_sheet(int(m.group(1)))
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/papers/(\d+)/restrictions", path)
                if m:
                    code, obj = act_add_restriction(int(m.group(1)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/sheets/(\d+)/steps/(\d+)/confirm", path)
                if m:
                    code, obj = act_confirm_step(int(m.group(1)), int(m.group(2)), body)
                    return send_json(self, code, obj)
            raise ApiError(404, "未知路由")
        except ApiError as e:
            send_json(self, e.code, {"error": e.msg})
        except Exception as e:  # pragma: no cover
            send_json(self, 500, {"error": f"内部错误: {e}"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")


def main():
    ap = argparse.ArgumentParser(description="纸艺教室 · 镂空纸窗剪裁单后端")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--db", default="paperclip.db")
    args = ap.parse_args()
    global DB_PATH
    DB_PATH = args.db
    init_db()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"剪裁单后端已启动: http://{args.host}:{args.port}  (db={args.db})")
    print("路由: POST /papers | GET /papers/{id} | POST /papers/{id}/sheets | "
          "POST /papers/{id}/restrictions | GET /papers/{id}/events | "
          "GET /sheets/{id} | POST /sheets/{id}/steps/{seq}/confirm")
    srv.serve_forever()


if __name__ == "__main__":
    main()
