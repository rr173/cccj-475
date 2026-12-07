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


# ---------------------------------------------------------------- 余料套料：几何与配料求解
# 片形一律先归一化（最小行/列平移到 0），只允许“平移 + 直角旋转”，不允许镜像/拼接。
PIECE_ROTATIONS = (0, 90, 180, 270)
KIT_BATCH_MAX = 8
KIT_PIECES_MAX = 4
SOLVE_NODE_BUDGET = 400000


def normalize_cells(cells):
    cells = {(int(r), int(c)) for r, c in cells}
    if not cells:
        return frozenset()
    mr = min(r for r, c in cells)
    mc = min(c for r, c in cells)
    return frozenset((r - mr, c - mc) for r, c in cells)


def rotate_cw90(cells):
    """行/列网格中顺时针 90°：(r,c) -> (c,-r)，再归一化。"""
    return normalize_cells({(c, -r) for r, c in cells})


def rotated_shape(cells, deg):
    """返回按 deg（0/90/180/270）旋转并归一化后的排序格表。"""
    k = (int(deg) // 90) % 4
    s = normalize_cells(cells)
    for _ in range(k):
        s = rotate_cw90(s)
    return sorted(s)


def rotation_point_map(cells, deg):
    """带身份的顺时针直角旋转映射。

    输入一组格（任意坐标，内部先按最小行/列归一化），返回
    {输入归一化格 (r,c): 旋转并再次归一化后的格 (rr,cc)}。
    与 rotated_shape 同一几何（(r,c)->(c,-r) 顺时针），但保留每个格的对应关系，
    供贴入/移贴把“原余料基准格 / 来源板格”逐格映射到目标板格。
    """
    k = (int(deg) // 90) % 4
    norm = normalize_cells(cells)
    mapped = {}
    for cell in norm:
        rr, cc = cell
        for _ in range(k):
            rr, cc = cc, -rr
        mapped[cell] = (rr, cc)
    min_r = min(v[0] for v in mapped.values())
    min_c = min(v[1] for v in mapped.values())
    return {src: (rr - min_r, cc - min_c) for src, (rr, cc) in mapped.items()}


def map_shape_to_board(base_cells, deg, pos_r, pos_c):
    """把一组实际纸片基准格（原余料坐标）旋转 deg 后，以外接框左上角 (pos_r,pos_c)
    放到板上。返回 [(base_cell, board_cell), ...]（按基准格排序），越界由调用方判定。"""
    base = sorted({(int(r), int(c)) for r, c in base_cells})
    mr = min(r for r, c in base)
    mc = min(c for r, c in base)
    norm = {(r - mr, c - mc) for r, c in base}
    rmap = rotation_point_map(norm, deg)
    out = []
    for b in base:
        n = (b[0] - mr, b[1] - mc)
        rr, cc = rmap[n]
        out.append((b, (pos_r + rr, pos_c + cc)))
    return out


def validate_piece_spec(p):
    """校验一片申请：颜色 + 共边连通格形 + 允许旋转。返回规范化规格 dict。"""
    if not isinstance(p, dict):
        raise ApiError(400, "片规格必须是对象")
    color = str(p.get("color", "")).strip()
    if not color or len(color) > 20:
        raise ApiError(400, "每片必须提供非空 color（颜色，<=20 字）")
    raw = p.get("cells")
    if raw is None:
        raw = p.get("shape")  # 兼容以 shape 命名格形的调用方
    if not isinstance(raw, list) or not (1 <= len(raw) <= 64):
        raise ApiError(400, f"片 {color} 的 cells/shape 必须是 1~64 个格的列表")
    cells = set()
    for rc in raw:
        if not isinstance(rc, (list, tuple)) or len(rc) != 2 or \
                not all(isinstance(v, int) for v in rc):
            raise ApiError(400, f"片 {color} 格坐标必须是 [r,c] 整数对")
        r, c = rc
        if not (-80 <= r <= 80 and -80 <= c <= 80):
            raise ApiError(400, f"片 {color} 坐标越界")
        cells.add((r, c))
    if len(cells) != len(raw):
        raise ApiError(400, f"片 {color} 格坐标重复")
    norm = normalize_cells(cells)
    if len(components(norm, 128, 128)) != 1:
        raise ApiError(400, f"片 {color} 的格形必须共边连通（不能是多块拼接）")
    rots = p.get("rotations", [0])
    if not isinstance(rots, list) or not rots or \
            any(r not in PIECE_ROTATIONS for r in rots) or len(set(rots)) != len(rots):
        raise ApiError(400, f"片 {color} 的 rotations 只能取 0/90/180/270 且不重复")
    return {"color": color, "shape": sorted(norm),
            "rotations": sorted(int(r) for r in rots)}


def piece_candidates(spec, lot):
    """一片在一块余料上的全部合规落点候选。
    lot = {'id', 'color', 'cells': set(基准格), 'free': set(当前可约格)}。
    候选只使用 lot['free']（已排除预约/实取/坏格），返回
    [{'scrap_id','rotation','dr','dc','cells':[...]}]，确定性排序。"""
    if spec["color"] != lot["color"]:
        return []
    lot_cells = lot["cells"]
    free = lot["free"]
    rows = sorted({r for r, c in lot_cells})
    cols = sorted({c for r, c in lot_cells})
    out = []
    for deg in spec["rotations"]:
        shape = rotated_shape(spec["shape"], deg)
        sr_max = max(r for r, c in shape)
        sc_max = max(c for r, c in shape)
        for dr in rows:  # 归一化后最小行=0，故原点行必为余料中某行
            for dc in cols:
                placed = [(r + dr, c + dc) for r, c in shape]
                pset = set(placed)
                if not pset <= lot_cells:
                    continue
                if not pset <= free:
                    continue
                # 额外保护：形状本身的外接范围不越界（子集判定已足够）
                if dr + sr_max > max(rows) or dc + sc_max > max(cols):
                    continue
                out.append({"scrap_id": lot["id"], "rotation": deg,
                            "dr": dr, "dc": dc, "cells": sorted(pset)})
    out.sort(key=lambda q: (q["scrap_id"], q["rotation"], q["dr"], q["dc"]))
    return out


def solve_kits(kits, lots):
    """为一批套料求“最多整套满足 + 同数优先名单靠前申请”的合规落点。
    kits: [[piece_spec, ...], ...]（按名单顺序，每套 1~4 片）。
    lots: 余料上下文列表（见 piece_candidates）。
    返回 (chosen_indices, assignment)；assignment[(kit_i, piece_i)] = candidate。
    找不到任何整套时 chosen=[]、assignment={}。落点任选第一组合规解。"""
    n = len(kits)
    # 预计算每片候选；无候选的片直接使所属套不可行
    cand = {}
    for ki, kit in enumerate(kits):
        for pi, spec in enumerate(kit):
            cs = []
            for lot in lots:
                cs.extend(piece_candidates(spec, lot))
            cand[(ki, pi)] = cs

    budget = [SOLVE_NODE_BUDGET]

    def search_subset(subset):
        """对给定套集合做联合不相交落位回溯；成功返回 assignment，否则 None。"""
        keys = [(ki, pi) for ki in subset for pi in range(len(kits[ki]))]
        # MRV：候选少的片先放（候选数为 0 立刻失败）
        keys.sort(key=lambda k: (len(cand[k]), k[0], k[1]))
        if any(not cand[k] for k in keys):
            return None
        busy = set()  # (scrap_id, r, c)，不同余料的同坐标格互不冲突
        assign = {}

        def bt(idx):
            budget[0] -= 1
            if budget[0] <= 0:
                raise SolveBudget
            if idx == len(keys):
                return True
            key = keys[idx]
            for q in cand[key]:
                cs = {(q["scrap_id"], r, c) for r, c in q["cells"]}
                if cs & busy:
                    continue
                busy.update(cs)
                assign[key] = q
                if bt(idx + 1):
                    return True
                busy.difference_update(cs)
                del assign[key]
            return False

        try:
            ok = bt(0)
        except SolveBudget:
            return None
        return assign if ok else None

    # 先最大化套数 k，再按字典序枚举下标组合（最靠前的申请优先）
    from itertools import combinations
    for k in range(n, -1, -1):
        for subset in combinations(range(n), k):
            assign = search_subset(list(subset))
            if assign is not None:
                return list(subset), assign
    return [], {}


class SolveBudget(Exception):
    pass


def load_lot_context(conn):
    """读取全部余料及其当前可约格（FREE 且非坏格）。"""
    lots = []
    for sc in conn.execute("SELECT * FROM scraps ORDER BY id"):
        cells = {tuple(c) for c in json.loads(sc["cells_json"])}
        status = {}
        bad = set()
        for row in conn.execute("SELECT r,c,status,bad FROM scrap_cells WHERE scrap_id=?",
                                (sc["id"],)):
            cell = (row["r"], row["c"])
            status[cell] = row["status"]
            if row["bad"]:
                bad.add(cell)
        free = {cell for cell in cells
                if status.get(cell, "FREE") == "FREE" and cell not in bad}
        lots.append({"id": sc["id"], "color": sc["color"], "cells": cells,
                     "free": free, "_status": status, "_bad": bad})
    return lots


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

-- ===== 余料配套发放子系统 =====
-- 每把已确认的 CUT 刀登记为一块余料（唯一来源 = 剪裁单+步骤号，每刀只入库一次）
CREATE TABLE IF NOT EXISTS scraps(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  paper_id INT, sheet_id INT, seq INT,
  color TEXT NOT NULL, width INT, height INT,
  cells_json TEXT NOT NULL,          -- 该刀形状（纸张基准坐标，排序）
  note TEXT DEFAULT '',
  created_at REAL,
  UNIQUE(sheet_id, seq));
-- 余料格级台账：status = FREE(在库可约) / RESERVED(已被落点预约) / PICKED(实取已出库)
-- bad=1 表示老师补登的污损格（可与任意 status 并存）
CREATE TABLE IF NOT EXISTS scrap_cells(
  scrap_id INT, r INT, c INT,
  status TEXT DEFAULT 'FREE', bad INT DEFAULT 0,
  PRIMARY KEY(scrap_id, r, c));
CREATE TABLE IF NOT EXISTS scrap_damage(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scrap_id INT, cells_json TEXT, note TEXT,
  request_id TEXT UNIQUE,
  affected_json TEXT, created_at REAL);
-- 一批有顺序的套料申请（最多 8 套）
CREATE TABLE IF NOT EXISTS kit_batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ref TEXT UNIQUE,                   -- 可选幂等键 request_id
  item_count INT, allocated_count INT,
  result_json TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS kits(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INT, ord INT,             -- 批次名单内的顺序（0 起）
  recipient TEXT DEFAULT '',         -- 学员（这一批能发给谁）
  status TEXT,                       -- UNMATCHED/RESERVED/READY/SHORT/DISTRIBUTED/RECALL_PENDING/RECALLED
  reason TEXT DEFAULT '',            -- 未配齐原因等
  demand_json TEXT,                  -- 原始各片规格
  distributed_at REAL, recall_json TEXT,
  created_at REAL,
  UNIQUE(batch_id, ord));
CREATE TABLE IF NOT EXISTS kit_pieces(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kit_id INT, ord INT,               -- 片序号（与申请中 pieces 顺序一致）
  color TEXT, shape_json TEXT, rotations_json TEXT,
  status TEXT,                       -- RESERVED/PICKED/SCRAPPED/CANCELLED
  current_placement_id INT,
  picked_at REAL, pick_ref TEXT, bad_hit INT DEFAULT 0,
  UNIQUE(kit_id, ord));
CREATE TABLE IF NOT EXISTS placements(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kit_id INT, piece_id INT, scrap_id INT,
  rotation INT, dr INT, dc INT,     -- 允许直角旋转（0/90/180/270）+ 平移（基准坐标）
  cells_json TEXT,                  -- 落点实际占用的基准格
  state TEXT,                       -- ACTIVE/PICKED/CANCELLED
  damage_resolved INT DEFAULT 0,     -- 污损相交是否已处理（取消/判废/召回）
  created_at REAL, picked_at REAL, pick_ref TEXT);
-- 全局一致办理顺序台账（并发操作经全局锁+立即事务串行化，id 即办理序）
CREATE TABLE IF NOT EXISTS ops(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT, ref TEXT, request_id TEXT, payload TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS idem(
  key TEXT PRIMARY KEY, code INT, response TEXT, created_at REAL);

-- ===== 展板叠贴子系统（拼贴作品上板 / 揭层移贴 / 挂展返修） =====
-- 展板：固定 W×H 整数格面；status = IDLE(未挂展,可改动) / HANGING(挂展中,纸层冻结)
--       / WITHDRAW_PENDING(污损触发的待撤展,须先确认撤回才能返修)
CREATE TABLE IF NOT EXISTS boards(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT UNIQUE,                  -- 展板编号（甲/乙/A1…），可空则自动生成
  name TEXT DEFAULT '',
  width INT NOT NULL, height INT NOT NULL,
  status TEXT NOT NULL DEFAULT 'IDLE',
  hang_at REAL, withdraw_at REAL,
  created_at REAL);
-- 首次贴入凭证：一片已发放纸片只能首次贴入一次（UNIQUE(kit_id,piece_ord)）
CREATE TABLE IF NOT EXISTS board_pastes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  board_id INT NOT NULL,
  kit_id INT NOT NULL, piece_ord INT NOT NULL,
  placement_id INT, scrap_id INT NOT NULL,
  rotation INT NOT NULL, pos_r INT NOT NULL, pos_c INT NOT NULL,  -- 旋转后外接框左上角
  mapping_json TEXT NOT NULL,        -- [{scrap_id,base_cell,norm_cell,board_cell,layer_id}]
  request_id TEXT, op_seq INT,
  created_at REAL,
  UNIQUE(kit_id, piece_ord));
-- 一次移贴凭证：来源共边格组 + 每格揭层数 + 旋转/目标；mapping 记录每个揭取层的去向
CREATE TABLE IF NOT EXISTS board_moves(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_board_id INT NOT NULL, target_board_id INT NOT NULL,
  rotation INT NOT NULL, pos_r INT NOT NULL, pos_c INT NOT NULL,
  group_json TEXT NOT NULL,          -- 来源格组（排序 [r,c]）
  peel_json TEXT NOT NULL,           -- { "r,c": k } 每格从最上层连续揭取的正数层
  mapping_json TEXT NOT NULL,        -- [{src_cell,dst_cell,layer_ids(底→顶)}]
  request_id TEXT UNIQUE, op_seq INT,
  created_at REAL);
-- 格级纸层台账：一行 = 某个原余料基准格对应的一片纸层实例；
-- 移贴时原地更新 board/r/c（稳定 layer_id 贯穿“分开/再次旋转”），pos 为同格自底向上序号
CREATE TABLE IF NOT EXISTS board_layers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  board_id INT NOT NULL, r INT NOT NULL, c INT NOT NULL,
  pos INT NOT NULL DEFAULT 0,
  kit_id INT, piece_ord INT, placement_id INT,
  scrap_id INT NOT NULL, base_r INT NOT NULL, base_c INT NOT NULL,
  paste_id INT, move_id INT,
  trail_json TEXT DEFAULT '[]',      -- 移贴轨迹 [{move_id,from_board,from_cell,to_board,to_cell}]
  created_at REAL);
CREATE INDEX IF NOT EXISTS idx_board_layers_cell ON board_layers(board_id,r,c,pos);
CREATE INDEX IF NOT EXISTS idx_board_layers_scrap ON board_layers(scrap_id,base_r,base_c);
CREATE TABLE IF NOT EXISTS board_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  board_id INT, type TEXT, payload TEXT, created_at REAL);

-- ===== 巡展交接子系统（巡展单 / 运单 / 两端补传扫描 / 逐板认定与占用） =====
-- 地点台账：CLASSROOM=纸艺教室（固定起点/终点），其余为校外场馆（code 唯一）
CREATE TABLE IF NOT EXISTS tour_locations(
  code TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'VENUE',   -- CLASSROOM / VENUE
  created_at REAL);
-- 巡展单：创建后始终为 OPEN（办理中）；板的逐板终点由运单确认事实表达
CREATE TABLE IF NOT EXISTS tours(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT UNIQUE,                    -- 可选编号（如 T1-2026秋），省略自动 巡展单#id
  name TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'OPEN',
  note TEXT DEFAULT '',
  request_id TEXT,
  created_at REAL);
-- 巡展单名单：一份单可同时含两类板
  -- role=CLASSROOM 教室起运板（开单即占用，起点=CLASSROOM，start_effective=1）
  -- role=RELAY   在外接棒板（指定 from_tour_id 当前巡展单 + relay_venue 约定接棒场馆；
  --               起点待旧单接棒运单确认后才生效）
  -- state: ACTIVE(在本单路径上) / WAITING_RELAY(接棒等待中) / RETURNED(本单回校终点)
  --        / HANDED_RELAY(本单接棒终点，已进入下一单) / WITHDRAWN(无扫描撤出) / CANCELLED(预订被回校关闭)
CREATE TABLE IF NOT EXISTS tour_boards(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tour_id INTEGER NOT NULL,
  board_id INTEGER NOT NULL,
  role TEXT NOT NULL,
  ord INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'ACTIVE',
  from_tour_id INTEGER,                -- RELAY：指定的当前巡展单
  relay_venue TEXT,                    -- RELAY：约定接棒场馆 code（接棒运单目的地须一致）
  start_effective INT NOT NULL DEFAULT 0,
  start_source_wb_id INTEGER,          -- 使接棒起点生效的已确认接棒运单
  created_at REAL,
  UNIQUE(tour_id, board_id));
CREATE INDEX IF NOT EXISTS idx_tour_boards_board ON tour_boards(board_id);
-- 运单（运输段/同馆交接段）：seq=单内登记先后，是同前序备选同时就绪时的裁决次序
-- kind=NORMAL（发出/接收须不同）/ RELAY（须指定 next_tour_id，目的地=约定接棒场馆，可同地点）
CREATE TABLE IF NOT EXISTS tour_waybills(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tour_id INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  code TEXT DEFAULT '',
  from_loc TEXT NOT NULL,
  to_loc TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'NORMAL',
  next_tour_id INTEGER,
  note TEXT DEFAULT '',
  request_id TEXT,
  created_at REAL,
  UNIQUE(tour_id, seq));
CREATE INDEX IF NOT EXISTS idx_tour_wb_tour ON tour_waybills(tour_id);
-- 运单计划板 + 每板直接前序（pred_type=START 引用本板本单起点；WAYBILL 引用本单已登记运单）
-- confirm_state: PENDING / CONFIRMED（两端扫到且前序就绪，逐板认定）/ BLOCKED（支路失去前序等）
CREATE TABLE IF NOT EXISTS tour_waybill_boards(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  waybill_id INTEGER NOT NULL,
  tour_id INTEGER NOT NULL,
  board_id INTEGER NOT NULL,
  ord INTEGER NOT NULL DEFAULT 0,
  pred_type TEXT NOT NULL,            -- START / WAYBILL
  pred_waybill_id INTEGER,
  confirm_state TEXT NOT NULL DEFAULT 'PENDING',
  confirmed_at REAL,
  confirm_op_seq INTEGER,
  confirmed_msg_ids TEXT DEFAULT '[]',
  block_reason TEXT,
  block_detail TEXT DEFAULT '{}',
  UNIQUE(waybill_id, board_id));
CREATE INDEX IF NOT EXISTS idx_tour_wbb_board ON tour_waybill_boards(board_id, confirm_state);
CREATE INDEX IF NOT EXISTS idx_tour_wbb_tour_board ON tour_waybill_boards(tour_id, board_id);
-- 扫描消息：msg_id 在巡展内唯一；同号同运单/同端/同板集合重送返回原回执，改内容 409
CREATE TABLE IF NOT EXISTS tour_scan_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tour_id INTEGER NOT NULL,
  msg_id TEXT NOT NULL,
  waybill_id INTEGER NOT NULL,
  end_side TEXT NOT NULL,             -- FROM(发出端) / TO(接收端)
  board_ids_json TEXT NOT NULL,
  board_count INTEGER NOT NULL DEFAULT 0,
  request_id TEXT,
  receipt_code INTEGER,
  receipt_json TEXT,
  created_at REAL,
  UNIQUE(tour_id, msg_id));
-- 逐板扫描命中（一条消息拆成多行；同一运单同端同板可由多条消息分次补扫）
CREATE TABLE IF NOT EXISTS tour_scan_hits(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id INTEGER NOT NULL,
  tour_id INTEGER NOT NULL,
  waybill_id INTEGER NOT NULL,
  end_side TEXT NOT NULL,
  board_id INTEGER NOT NULL,
  created_at REAL,
  UNIQUE(message_id, board_id));
CREATE INDEX IF NOT EXISTS idx_tour_hits_lookup ON tour_scan_hits(waybill_id, end_side, board_id);
-- 板的巡展占用台账：同一板至多一条 ACTIVE（部分唯一索引）；
-- 教室起运开单即建；接棒确认时 tour_id 顺延到下一单（全程占用）；回校确认置 RELEASED
CREATE TABLE IF NOT EXISTS tour_occupancies(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  board_id INTEGER NOT NULL,
  tour_id INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'ACTIVE',  -- ACTIVE / RELEASED
  reason TEXT DEFAULT '',
  created_at REAL, released_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tour_occ_active
  ON tour_occupancies(board_id) WHERE state='ACTIVE';
CREATE TABLE IF NOT EXISTS tour_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tour_id INTEGER, board_id INTEGER, type TEXT, payload TEXT, created_at REAL);
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with LOCK:
        conn = db()
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO tour_locations(code,name,kind,created_at) VALUES(?,?,?,?)",
                     (TOUR_CLASSROOM, TOUR_CLASSROOM_NAME, LOC_KIND_CLASS, time.time()))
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


# ---------------------------------------------------------------- 余料配套：序列化与业务动作
def record_op(conn, kind, ref="", request_id=None, payload=None):
    cur = conn.execute(
        "INSERT INTO ops(kind,ref,request_id,payload,created_at) VALUES(?,?,?,?,?)",
        (kind, str(ref), request_id,
         json.dumps(payload or {}, ensure_ascii=False), time.time()))
    return cur.lastrowid


def idem_lookup(conn, key):
    row = conn.execute("SELECT code,response FROM idem WHERE key=?", (key,)).fetchone()
    return (row["code"], json.loads(row["response"])) if row else None


def idem_store(conn, key, code, obj):
    conn.execute("INSERT OR REPLACE INTO idem(key,code,response,created_at) VALUES(?,?,?,?)",
                 (key, code, json.dumps(obj, ensure_ascii=False), time.time()))


def placement_view(conn, p):
    sc = conn.execute("SELECT id,paper_id,sheet_id,seq,color FROM scraps WHERE id=?",
                      (p["scrap_id"],)).fetchone()
    return {"placement_id": p["id"], "state": p["state"],
            "damage_resolved": bool(p["damage_resolved"]),
            "rotation": p["rotation"], "translation": [p["dr"], p["dc"]],
            "cells": [list(c) for c in json.loads(p["cells_json"])],
            "picked_at": p["picked_at"], "pick_ref": p["pick_ref"],
            "source": ({"scrap_id": sc["id"], "paper_id": sc["paper_id"],
                        "sheet_id": sc["sheet_id"], "seq": sc["seq"],
                        "color": sc["color"]} if sc else None)}


def scrap_json(conn, sid):
    sc = conn.execute("SELECT * FROM scraps WHERE id=?", (sid,)).fetchone()
    if not sc:
        return None
    cells = {tuple(c) for c in json.loads(sc["cells_json"])}
    cell_rows = {(r["r"], r["c"]): r for r in
                 conn.execute("SELECT * FROM scrap_cells WHERE scrap_id=?", (sid,))}
    res_map = {}
    for p in conn.execute("SELECT * FROM placements WHERE scrap_id=? AND state='ACTIVE'", (sid,)):
        for cell in json.loads(p["cells_json"]):
            res_map[(cell[0], cell[1])] = p
    remaining = {cell for cell in cells if cell_rows[cell]["status"] != "PICKED"}
    fragments = []
    for comp in sorted(components(remaining, sc["width"], sc["height"]),
                       key=lambda X: (min(X), len(X))):
        fc = []
        for cell in sorted(comp):
            row = cell_rows[cell]
            q = {"r": cell[0], "c": cell[1], "bad": bool(row["bad"])}
            if row["status"] == "RESERVED":
                q["state"] = "RESERVED"
                p = res_map.get(cell)
                if p:
                    kp = conn.execute("SELECT ord FROM kit_pieces WHERE id=?",
                                      (p["piece_id"],)).fetchone()
                    q["reservation"] = {"placement_id": p["id"], "kit_id": p["kit_id"],
                                        "piece_ord": kp["ord"] if kp else None}
            else:
                q["state"] = "FREE"  # FREE 格；坏格另由 bad 标出
            fc.append(q)
        fragments.append({"size": len(comp), "cells": fc,
                          "reserved_cells": sum(1 for q in fc if q["state"] == "RESERVED"),
                          "bad_cells": sum(1 for q in fc if q["bad"])})
    counts = {"total": len(cells),
              "picked": sum(1 for r in cell_rows.values() if r["status"] == "PICKED"),
              "reserved": sum(1 for r in cell_rows.values() if r["status"] == "RESERVED"),
              "free": sum(1 for r in cell_rows.values() if r["status"] == "FREE"),
              "bad": sum(1 for r in cell_rows.values() if r["bad"])}
    step = conn.execute(
        "SELECT seq,type,status FROM steps WHERE sheet_id=? AND seq=?",
        (sc["sheet_id"], sc["seq"])).fetchone()
    sheet = conn.execute("SELECT id,status FROM sheets WHERE id=?",
                         (sc["sheet_id"],)).fetchone()
    reports = [{"id": r["id"], "cells": json.loads(r["cells_json"]), "note": r["note"],
                "affected": json.loads(r["affected_json"] or "[]"), "at": r["created_at"]}
               for r in conn.execute(
                   "SELECT * FROM scrap_damage WHERE scrap_id=? ORDER BY id", (sid,))]
    board_locations = [board_layer_view(conn, lr) for lr in conn.execute(
        "SELECT * FROM board_layers WHERE scrap_id=? ORDER BY board_id,r,c,pos,id", (sid,))]
    return {"id": sid, "paper_id": sc["paper_id"], "color": sc["color"], "note": sc["note"],
            "source": {"sheet_id": sc["sheet_id"], "seq": sc["seq"],
                       "sheet_status": sheet["status"] if sheet else None,
                       "step_status": step["status"] if step else None,
                       "step_type": step["type"] if step else None},
            "width": sc["width"], "height": sc["height"],
            "cells": [list(c) for c in sorted(cells)],
            "counts": counts, "fragments": fragments, "damage_reports": reports,
            "board_locations": board_locations,
            "created_at": sc["created_at"]}


def kit_json(conn, kid):
    k = conn.execute("SELECT * FROM kits WHERE id=?", (kid,)).fetchone()
    if not k:
        return None
    pieces, missing, affected = [], [], []
    for kp in conn.execute("SELECT * FROM kit_pieces WHERE kit_id=? ORDER BY ord", (kid,)):
        pls = [placement_view(conn, p) for p in
               conn.execute("SELECT * FROM placements WHERE piece_id=? ORDER BY id", (kp["id"],))]
        cur = None
        if kp["current_placement_id"]:
            p = conn.execute("SELECT * FROM placements WHERE id=?",
                             (kp["current_placement_id"],)).fetchone()
            if p:  # 无论 ACTIVE/PICKED 都是该片当前来源（取消的落点已在历史中）
                cur = placement_view(conn, p)
        if kp["status"] in ("CANCELLED", "SCRAPPED"):
            missing.append(kp["ord"])
        if kp["bad_hit"]:
            affected.append(kp["ord"])
        pieces.append({"ord": kp["ord"], "color": kp["color"],
                       "shape": json.loads(kp["shape_json"]),
                       "rotations": json.loads(kp["rotations_json"]),
                       "status": kp["status"], "bad_hit": bool(kp["bad_hit"]),
                       "picked_at": kp["picked_at"], "pick_ref": kp["pick_ref"],
                       "current_placement": cur, "placements": pls})
    return {"id": kid, "batch_id": k["batch_id"], "ord": k["ord"],
            "recipient": k["recipient"], "status": k["status"], "reason": k["reason"],
            "demand": json.loads(k["demand_json"] or "[]"),
            "pieces": pieces, "missing_pieces": missing,
            "affected_pieces": affected,
            "distributed_at": k["distributed_at"],
            "recall": json.loads(k["recall_json"]) if k["recall_json"] else None,
            "created_at": k["created_at"]}


def validate_coord_list(body, key="cells"):
    raw = body.get(key)
    if raw is None and body.get("cell") is not None:
        raw = [body["cell"]]
    if not isinstance(raw, list) or not raw:
        raise ApiError(400, f"必须提供 {key}（基准格 [r,c] 列表）")
    coords = []
    for rc in raw:
        if not isinstance(rc, (list, tuple)) or len(rc) != 2 or \
                not all(isinstance(v, int) for v in rc):
            raise ApiError(400, f"格坐标必须是 [r,c] 整数对: {rc!r}")
        coords.append((rc[0], rc[1]))
    if len(set(coords)) != len(coords):
        raise ApiError(400, "污损格位重复")
    return coords


def act_register_scrap(body):
    sheet_id, seq = body.get("sheet_id"), body.get("seq")
    color = str(body.get("color", "")).strip()
    note = str(body.get("note", ""))
    if not isinstance(sheet_id, int) or not isinstance(seq, int):
        raise ApiError(400, "必须提供整数 sheet_id 与 seq（原剪裁单及步骤号）")
    if not color or len(color) > 20:
        raise ApiError(400, "必须提供非空 color（实际收回余料的颜色，<=20 字）")
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if req:
                hit = idem_lookup(conn, f"register:{req}")
                if hit:
                    return hit
            step = conn.execute(
                "SELECT st.payload,st.type,st.status AS step_status,s.paper_id AS paper_id "
                "FROM steps st JOIN sheets s ON s.id=st.sheet_id "
                "WHERE st.sheet_id=? AND st.seq=?", (sheet_id, seq)).fetchone()
            if not step:
                raise ApiError(404, f"剪裁单#{sheet_id} 步骤{seq} 不存在")
            if step["type"] != "CUT":
                raise ApiError(400, f"步骤{seq} 类型为 {step['type']}，只有已确认的 CUT 剪除步骤能登记余料")
            if step["step_status"] != "CONFIRMED":
                raise ApiError(409, f"步骤{seq} 尚未确认（status={step['step_status']}），不能登记余料")
            existing = conn.execute("SELECT id FROM scraps WHERE sheet_id=? AND seq=?",
                                    (sheet_id, seq)).fetchone()
            if existing:  # 每刀只入库一次：重复登记幂等返回原余料（即使原单已被取代）
                obj = {"idempotent": True, "scrap": scrap_json(conn, existing["id"])}
                if req:
                    idem_store(conn, f"register:{req}", 200, obj)
                conn.commit()
                return 200, obj
            p = get_paper_row(conn, step["paper_id"])
            cells = {tuple(c) for c in json.loads(step["payload"])["cells"]}
            if not cells:
                raise ApiError(409, "该剪除步骤没有格形数据")
            cur = conn.execute(
                "INSERT INTO scraps(paper_id,sheet_id,seq,color,width,height,cells_json,note,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (step["paper_id"], sheet_id, seq, color, p["width"], p["height"],
                 json.dumps(sorted(cells), ensure_ascii=False), note, time.time()))
            sid = cur.lastrowid
            for r, c in sorted(cells):
                conn.execute("INSERT INTO scrap_cells(scrap_id,r,c,status,bad) VALUES(?,?,?,'FREE',0)",
                             (sid, r, c))
            add_event(conn, step["paper_id"], "SCRAP_REGISTERED",
                      {"scrap_id": sid, "sheet_id": sheet_id, "seq": seq,
                       "color": color, "cells": len(cells)})
            opseq = record_op(conn, "SCRAP_REGISTERED", sid, req,
                              {"sheet_id": sheet_id, "seq": seq, "color": color, "cells": len(cells)})
            obj = {"idempotent": False, "op_seq": opseq, "scrap": scrap_json(conn, sid)}
            if req:
                idem_store(conn, f"register:{req}", 201, obj)
            conn.commit()
            return 201, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_list_scraps():
    with LOCK:
        conn = db()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM scraps ORDER BY id")]
            return 200, {"scraps": [scrap_json(conn, i) for i in ids]}
        finally:
            conn.close()


def act_get_scrap(sid):
    with LOCK:
        conn = db()
        try:
            obj = scrap_json(conn, sid)
            if not obj:
                raise ApiError(404, "余料编号不存在")
            return 200, obj
        finally:
            conn.close()


def _unmatched_reason(specs, lots):
    for pi, spec in enumerate(specs):
        cs = []
        for lot in lots:
            cs.extend(piece_candidates(spec, lot))
        if not cs:
            colors = sorted({l["color"] for l in lots})
            if not any(l["color"] == spec["color"] for l in lots):
                return (f"第{pi + 1}片需要颜色「{spec['color']}」，但在库没有同色余料"
                        f"（在库颜色：{'、'.join(colors) if colors else '无'}）")
            return f"第{pi + 1}片（{spec['color']}，{len(spec['shape'])}格）在同色余料上没有允许旋转方向内的合规落点"
    ok, _ = solve_kits([specs], lots)
    if not ok:
        return "各片虽有候选格，但无法在同块余料不相交、不覆盖坏格/预约的条件下组成整套"
    return "本批按“最多整套 + 名单靠前优先”录取，该申请未进入选中的最大集合"


def act_create_kit_batch(body):
    items = body.get("items")
    if items is None:
        items = body.get("applications")
    if not isinstance(items, list) or not (1 <= len(items) <= KIT_BATCH_MAX):
        raise ApiError(400, f"一批必须包含 1~{KIT_BATCH_MAX} 套申请（字段 items）")
    ref = body.get("request_id")
    if ref is not None and not isinstance(ref, str):
        raise ApiError(400, "request_id 必须是字符串")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if ref:
                hit = idem_lookup(conn, f"batch:{ref}")
                if hit:
                    return hit
            kits_spec = []
            for i, item in enumerate(items):
                if not isinstance(item, dict):
                    raise ApiError(400, f"第 {i + 1} 套申请必须是对象")
                recipient = str(item.get("recipient", item.get("student", "")) or "").strip()[:30]
                pieces_raw = item.get("pieces")
                if not isinstance(pieces_raw, list) or \
                        not (1 <= len(pieces_raw) <= KIT_PIECES_MAX):
                    raise ApiError(400, f"第 {i + 1} 套必须有 1~{KIT_PIECES_MAX} 片（pieces）")
                specs = [validate_piece_spec(p) for p in pieces_raw]
                kits_spec.append((recipient, specs))
            lots = load_lot_context(conn)
            chosen, assign = solve_kits([s for _r, s in kits_spec], lots)
            chosen_set = set(chosen)
            bid = conn.execute(
                "INSERT INTO kit_batches(ref,item_count,allocated_count,created_at) VALUES(?,?,?,?)",
                (ref, len(items), len(chosen), time.time())).lastrowid
            kit_objs, allocated, unmatched = [], [], []
            for i, (recipient, specs) in enumerate(kits_spec):
                if i in chosen_set:
                    kid = conn.execute(
                        "INSERT INTO kits(batch_id,ord,recipient,status,reason,demand_json,created_at)"
                        " VALUES(?,?,?,'RESERVED','',?,?)",
                        (bid, i, recipient,
                         json.dumps(specs, ensure_ascii=False), time.time())).lastrowid
                    for pi, spec in enumerate(specs):
                        q = assign[(i, pi)]
                        kpid = conn.execute(
                            "INSERT INTO kit_pieces(kit_id,ord,color,shape_json,rotations_json,status)"
                            " VALUES(?,?,?,?,?, 'RESERVED')",
                            (kid, pi, spec["color"], json.dumps(spec["shape"]),
                             json.dumps(spec["rotations"]))).lastrowid
                        plid = conn.execute(
                            "INSERT INTO placements(kit_id,piece_id,scrap_id,rotation,dr,dc,"
                            "cells_json,state,created_at) VALUES(?,?,?,?,?,?,?, 'ACTIVE', ?)",
                            (kid, kpid, q["scrap_id"], q["rotation"], q["dr"], q["dc"],
                             json.dumps(q["cells"]), time.time())).lastrowid
                        conn.execute("UPDATE kit_pieces SET current_placement_id=? WHERE id=?",
                                     (plid, kpid))
                        for r, c in q["cells"]:
                            conn.execute(
                                "UPDATE scrap_cells SET status='RESERVED' "
                                "WHERE scrap_id=? AND r=? AND c=?",
                                (q["scrap_id"], r, c))
                    kobj = kit_json(conn, kid)
                    kit_objs.append(kobj)
                    allocated.append({"kit_id": kid, "ord": i, "recipient": recipient,
                                      "pieces": kobj["pieces"]})
                else:
                    reason = _unmatched_reason(specs, lots)
                    kid = conn.execute(
                        "INSERT INTO kits(batch_id,ord,recipient,status,reason,demand_json,created_at)"
                        " VALUES(?,?,?,'UNMATCHED',?,?,?)",
                        (bid, i, recipient, reason,
                         json.dumps(specs, ensure_ascii=False), time.time())).lastrowid
                    kobj = kit_json(conn, kid)
                    kit_objs.append(kobj)
                    unmatched.append({"kit_id": kid, "ord": i, "recipient": recipient,
                                      "reason": reason})
            opseq = record_op(conn, "KIT_BATCH_CREATED", bid, ref,
                               {"items": len(items), "allocated": chosen,
                                "unmatched": [u["ord"] for u in unmatched]})
            result = {"batch_id": bid, "op_seq": opseq, "item_count": len(items),
                      "allocated_count": len(chosen),
                      "allocated": allocated, "unmatched": unmatched, "kits": kit_objs}
            conn.execute("UPDATE kit_batches SET result_json=? WHERE id=?",
                         (json.dumps({"allocated": chosen,
                                      "unmatched": [u["ord"] for u in unmatched]},
                                     ensure_ascii=False), bid))
            if ref:
                idem_store(conn, f"batch:{ref}", 201, result)
            conn.commit()
            return 201, result
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_list_kits():
    with LOCK:
        conn = db()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM kits ORDER BY id")]
            return 200, {"kits": [kit_json(conn, i) for i in ids]}
        finally:
            conn.close()


def act_get_kit(kid):
    with LOCK:
        conn = db()
        try:
            obj = kit_json(conn, kid)
            if not obj:
                raise ApiError(404, "套料单不存在")
            return 200, obj
        finally:
            conn.close()


def act_pick_piece(kid, pord, body):
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            kit = conn.execute("SELECT * FROM kits WHERE id=?", (kid,)).fetchone()
            if not kit:
                raise ApiError(404, "套料单不存在")
            kp = conn.execute("SELECT * FROM kit_pieces WHERE kit_id=? AND ord=?",
                               (kid, pord)).fetchone()
            if not kp:
                raise ApiError(404, f"套料单#{kid} 没有第 {pord} 片")
            if kp["status"] == "PICKED":
                conn.commit()  # 幂等重送：状态迁移只发生一次，绝不重复耗用
                return 200, {"idempotent": True, "kit_id": kid, "piece_ord": pord,
                             "kit": kit_json(conn, kid)}
            if kp["status"] == "SCRAPPED":
                raise ApiError(409, f"第 {pord} 片已因污损判废（原耗用保留），请请求补齐缺片")
            if kp["status"] == "CANCELLED":
                raise ApiError(409, f"第 {pord} 片的落点已因污损取消，请请求补齐缺片")
            p = conn.execute("SELECT * FROM placements WHERE id=?",
                             (kp["current_placement_id"],)).fetchone()
            if not p or p["state"] != "ACTIVE":
                raise ApiError(409, "该片没有有效的预约落点，不能实取")
            pcells = [tuple(c) for c in json.loads(p["cells_json"])]
            for r, c in pcells:
                row = conn.execute(
                    "SELECT status FROM scrap_cells WHERE scrap_id=? AND r=? AND c=?",
                    (p["scrap_id"], r, c)).fetchone()
                if not row or row["status"] != "RESERVED":
                    raise ApiError(409, "预约格状态异常（可能已被报坏取消），不能实取")
            now = time.time()
            conn.execute("UPDATE placements SET state='PICKED', picked_at=?, pick_ref=? WHERE id=?",
                         (now, req, p["id"]))
            conn.execute("UPDATE kit_pieces SET status='PICKED', picked_at=?, pick_ref=? WHERE id=?",
                         (now, req, kp["id"]))
            for r, c in pcells:  # 预约只占格；实取这一刻才把格从库中移除
                conn.execute(
                    "UPDATE scrap_cells SET status='PICKED' WHERE scrap_id=? AND r=? AND c=? "
                    "AND status='RESERVED'", (p["scrap_id"], r, c))
            left = conn.execute(
                "SELECT COUNT(*) n FROM kit_pieces WHERE kit_id=? AND status!='PICKED'",
                (kid,)).fetchone()["n"]
            if left == 0 and kit["status"] not in ("DISTRIBUTED", "RECALL_PENDING", "RECALLED"):
                conn.execute("UPDATE kits SET status='READY' WHERE id=?", (kid,))
            sc = conn.execute("SELECT paper_id FROM scraps WHERE id=?", (p["scrap_id"],)).fetchone()
            add_event(conn, sc["paper_id"], "KIT_PIECE_PICKED",
                      {"kit_id": kid, "piece_ord": pord, "scrap_id": p["scrap_id"],
                       "placement_id": p["id"], "cells": pcells})
            opseq = record_op(conn, "PIECE_PICKED", f"{kid}:{pord}", req,
                              {"kit_id": kid, "piece_ord": pord, "placement_id": p["id"],
                               "scrap_id": p["scrap_id"], "cells": [list(c) for c in pcells]})
            conn.commit()
            return 200, {"idempotent": False, "op_seq": opseq, "kit_id": kid,
                         "piece_ord": pord, "kit": kit_json(conn, kid)}
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_distribute_kit(kid, body):
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            kit = conn.execute("SELECT * FROM kits WHERE id=?", (kid,)).fetchone()
            if not kit:
                raise ApiError(404, "套料单不存在")
            if kit["status"] == "DISTRIBUTED":
                conn.commit()
                return 200, {"idempotent": True, "kit": kit_json(conn, kid)}
            if kit["status"] in ("RECALL_PENDING", "RECALLED"):
                raise ApiError(409, "该套已因污损标记召回，不能发放")
            if kit["status"] == "UNMATCHED":
                raise ApiError(409, "该申请未配齐，没有可发放的套料单")
            not_picked = [r["ord"] for r in conn.execute(
                "SELECT ord FROM kit_pieces WHERE kit_id=? AND status!='PICKED' ORDER BY ord",
                (kid,))]
            if not_picked:
                raise ApiError(409, f"还有片未实际取齐（片序号 {not_picked}），整套合格片取齐后才可发放")
            now = time.time()
            conn.execute("UPDATE kits SET status='DISTRIBUTED', distributed_at=? WHERE id=?",
                         (now, kid))
            opseq = record_op(conn, "KIT_DISTRIBUTED", kid, body.get("request_id"),
                              {"recipient": kit["recipient"]})
            for r in conn.execute(
                    "SELECT DISTINCT sc.paper_id pid FROM placements p "
                    "JOIN scraps sc ON sc.id=p.scrap_id WHERE p.kit_id=?", (kid,)):
                add_event(conn, r["pid"], "KIT_DISTRIBUTED",
                          {"kit_id": kid, "recipient": kit["recipient"]})
            conn.commit()
            return 200, {"idempotent": False, "op_seq": opseq, "kit": kit_json(conn, kid)}
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_replenish_kit(kid, body):
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    only = body.get("pieces")
    if only is not None and (not isinstance(only, list) or
                             not all(isinstance(x, int) for x in only)):
        raise ApiError(400, "pieces 必须是片序号整数列表（可省略表示补全部缺片）")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if req:
                hit = idem_lookup(conn, f"replenish:{kid}:{req}")
                if hit:
                    return hit
            kit = conn.execute("SELECT * FROM kits WHERE id=?", (kid,)).fetchone()
            if not kit:
                raise ApiError(404, "套料单不存在")
            if kit["status"] == "UNMATCHED":
                raise ApiError(409, "未配齐的申请不占料，也没有补配流程；请重新提交套料申请")
            if kit["status"] == "DISTRIBUTED":
                raise ApiError(409, "已发放套料遇污损应走召回标记，不能直接补配")
            if kit["status"] in ("RECALL_PENDING", "RECALLED"):
                raise ApiError(409, "该套已进入召回流程")
            miss = conn.execute(
                "SELECT * FROM kit_pieces WHERE kit_id=? AND status IN ('CANCELLED','SCRAPPED') "
                "ORDER BY ord", (kid,)).fetchall()
            if only is not None:
                miss = [m for m in miss if m["ord"] in only]
                requested = set(only)
                existing_missing = {m["ord"] for m in
                                    conn.execute(
                                        "SELECT ord FROM kit_pieces WHERE kit_id=? "
                                        "AND status IN ('CANCELLED','SCRAPPED')", (kid,))}
                unknown = requested - existing_missing
                if unknown:
                    raise ApiError(400, f"指定片 {sorted(unknown)} 不是缺片")
            if not miss:
                obj = {"changed": False, "reason": "当前没有需要补齐的缺片",
                       "kit": kit_json(conn, kid)}
                if req:
                    idem_store(conn, f"replenish:{kid}:{req}", 200, obj)
                conn.commit()
                return 200, obj
            specs = [{"color": m["color"], "shape": json.loads(m["shape_json"]),
                      "rotations": json.loads(m["rotations_json"])} for m in miss]
            lots = load_lot_context(conn)
            chosen, assign = solve_kits([specs], lots)  # 缺片作为一组：有解才一并预约
            if not chosen:
                raise ApiError(409, "当前库中找不到能同时补齐全部缺片的合规落点；"
                                    "未预约任何新落点，可在新余料入库或报坏释放后重试")
            new_placements = []
            for idx, m in enumerate(miss):
                q = assign[(0, idx)]
                plid = conn.execute(
                    "INSERT INTO placements(kit_id,piece_id,scrap_id,rotation,dr,dc,"
                    "cells_json,state,created_at) VALUES(?,?,?,?,?,?,?, 'ACTIVE', ?)",
                    (kid, m["id"], q["scrap_id"], q["rotation"], q["dr"], q["dc"],
                     json.dumps(q["cells"]), time.time())).lastrowid
                conn.execute(
                    "UPDATE kit_pieces SET status='RESERVED', current_placement_id=?, "
                    "picked_at=NULL, pick_ref=NULL WHERE id=?", (plid, m["id"]))
                for r, c in q["cells"]:
                    conn.execute(
                        "UPDATE scrap_cells SET status='RESERVED' WHERE scrap_id=? AND r=? AND c=?",
                        (q["scrap_id"], r, c))
                new_placements.append({"piece_ord": m["ord"], "placement": placement_view(
                    conn, conn.execute("SELECT * FROM placements WHERE id=?", (plid,)).fetchone())})
            conn.execute("UPDATE kits SET status='RESERVED' WHERE id=?", (kid,))
            opseq = record_op(conn, "KIT_REPLENISH", kid, req,
                              {"pieces": [m["ord"] for m in miss],
                               "placements": [p["placement"]["placement_id"] for p in new_placements]})
            obj = {"changed": True, "op_seq": opseq, "new_placements": new_placements,
                   "kit": kit_json(conn, kid)}
            if req:
                idem_store(conn, f"replenish:{kid}:{req}", 200, obj)
            conn.commit()
            return 200, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_recall_kit(kid, body):
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            kit = conn.execute("SELECT * FROM kits WHERE id=?", (kid,)).fetchone()
            if not kit:
                raise ApiError(404, "套料单不存在")
            if kit["status"] == "RECALLED":
                conn.commit()
                return 200, {"idempotent": True, "kit": kit_json(conn, kid)}
            if kit["status"] != "RECALL_PENDING":
                raise ApiError(409, f"套料状态为 {kit['status']}，只有待召回(RECALL_PENDING)套料可确认召回")
            conn.execute("UPDATE kits SET status='RECALLED' WHERE id=?", (kid,))
            opseq = record_op(conn, "KIT_RECALLED", kid, body.get("request_id"), {})
            conn.commit()
            return 200, {"idempotent": False, "op_seq": opseq, "kit": kit_json(conn, kid)}
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_scrap_damage(sid, body):
    coords = validate_coord_list(body)
    note = str(body.get("note", ""))
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if req:
                hit = idem_lookup(conn, f"damage:{sid}:{req}")
                if hit:
                    return hit
            sc = conn.execute("SELECT * FROM scraps WHERE id=?", (sid,)).fetchone()
            if not sc:
                raise ApiError(404, "余料编号不存在")
            valid = {(r["r"], r["c"]) for r in
                     conn.execute("SELECT r,c FROM scrap_cells WHERE scrap_id=?", (sid,))}
            bad_coords = []
            for cell in coords:
                if cell not in valid:
                    raise ApiError(400, f"基准格位 ({cell[0]},{cell[1]}) 不属于余料#{sid} 的形状")
                bad_coords.append(list(cell))
            did = conn.execute(
                "INSERT INTO scrap_damage(scrap_id,cells_json,note,request_id,created_at)"
                " VALUES(?,?,?,?,?)",
                (sid, json.dumps(bad_coords), note, req, time.time())).lastrowid
            for r, c in coords:
                conn.execute("UPDATE scrap_cells SET bad=1 WHERE scrap_id=? AND r=? AND c=?",
                             (sid, r, c))
            coord_set = set(coords)
            affected, recall_map = [], {}
            for p in conn.execute(
                    "SELECT * FROM placements WHERE scrap_id=? AND state IN ('ACTIVE','PICKED') "
                    "ORDER BY id", (sid,)):
                pcells = {tuple(c) for c in json.loads(p["cells_json"])}
                hit_cells = sorted(pcells & coord_set)
                if not hit_cells or p["damage_resolved"]:
                    continue
                kp = conn.execute("SELECT * FROM kit_pieces WHERE id=?",
                                  (p["piece_id"],)).fetchone()
                kit = conn.execute("SELECT * FROM kits WHERE id=?",
                                   (p["kit_id"],)).fetchone()
                if p["state"] == "ACTIVE":
                    # 未取的片：取消该落点，释放其中完好格（坏格保留 bad 标记）
                    conn.execute("UPDATE placements SET state='CANCELLED', damage_resolved=1 WHERE id=?",
                                 (p["id"],))
                    conn.execute("UPDATE kit_pieces SET status='CANCELLED', current_placement_id=NULL "
                                 "WHERE id=?", (kp["id"],))
                    for cell in pcells:
                        row = conn.execute(
                            "SELECT bad,status FROM scrap_cells WHERE scrap_id=? AND r=? AND c=?",
                            (sid, cell[0], cell[1])).fetchone()
                        if row["status"] == "RESERVED":
                            conn.execute(
                                "UPDATE scrap_cells SET status='FREE' WHERE scrap_id=? AND r=? AND c=?",
                                (sid, cell[0], cell[1]))
                    info = {"kit_id": kit["id"], "recipient": kit["recipient"],
                            "piece_ord": kp["ord"], "placement_id": p["id"],
                            "action": "PLACEMENT_CANCELLED",
                            "released_cells": [list(c) for c in sorted(pcells - coord_set)],
                            "damaged_cells": [list(c) for c in hit_cells]}
                    affected.append(info)
                    record_op(conn, "DAMAGE_CANCEL_PLACEMENT", p["id"], req, info)
                else:  # PICKED：格已实取出库，原耗用保留
                    conn.execute("UPDATE placements SET damage_resolved=1 WHERE id=?", (p["id"],))
                    conn.execute("UPDATE kit_pieces SET bad_hit=1 WHERE id=?", (kp["id"],))
                    if kit["status"] in ("DISTRIBUTED", "RECALL_PENDING"):
                        conn.execute("UPDATE kits SET status='RECALL_PENDING' WHERE id=?", (kit["id"],))
                        info = {"kit_id": kit["id"], "recipient": kit["recipient"],
                                "piece_ord": kp["ord"], "placement_id": p["id"],
                                "action": "KIT_RECALL", "damaged_cells": [list(c) for c in hit_cells]}
                        affected.append(info)
                        recall_map.setdefault(kit["id"], []).append(
                            {"piece_ord": kp["ord"], "placement_id": p["id"],
                             "scrap_id": sid, "cells": [list(c) for c in hit_cells],
                             "damage_id": did})
                        record_op(conn, "DAMAGE_KIT_RECALL", kit["id"], req, info)
                        add_event(conn, sc["paper_id"], "KIT_RECALL_PENDING",
                                  {"kit_id": kit["id"], "piece_ord": kp["ord"],
                                   "damage_id": did})
                    else:
                        conn.execute("UPDATE kit_pieces SET status='SCRAPPED' WHERE id=?", (kp["id"],))
                        if kit["status"] == "READY":
                            conn.execute("UPDATE kits SET status='SHORT' WHERE id=?", (kit["id"],))
                        info = {"kit_id": kit["id"], "recipient": kit["recipient"],
                                "piece_ord": kp["ord"], "placement_id": p["id"],
                                "action": "PIECE_SCRAPPED",
                                "consumed_cells": [list(c) for c in sorted(pcells)],
                                "damaged_cells": [list(c) for c in hit_cells]}
                        affected.append(info)
                        record_op(conn, "DAMAGE_PIECE_SCRAPPED", kp["id"], req, info)
                        add_event(conn, sc["paper_id"], "KIT_PIECE_SCRAPPED", info)
            for kid, hits in recall_map.items():
                k = conn.execute("SELECT recall_json FROM kits WHERE id=?", (kid,)).fetchone()
                recall = json.loads(k["recall_json"]) if k["recall_json"] else \
                    {"at": time.time(), "affected": []}
                recall.setdefault("reports", []).append({"damage_id": did, "at": time.time(),
                                                         "cells": bad_coords})
                recall["affected"].extend(hits)
                conn.execute("UPDATE kits SET recall_json=? WHERE id=?",
                             (json.dumps(recall, ensure_ascii=False), kid))
            # 展板台账联动：报坏基准格若已贴在板上任一层（含被盖住的层），
            # 标明当前板格与受影响层；挂展中的板同事务转待撤展。
            board_impacts = scan_board_damage(conn, sid, coord_set, did, req)
            conn.execute("UPDATE scrap_damage SET affected_json=? WHERE id=?",
                         (json.dumps(affected, ensure_ascii=False), did))
            opseq = record_op(conn, "SCRAP_DAMAGE_REPORTED", sid, req,
                              {"cells": bad_coords, "affected": affected,
                               "board_impacts": board_impacts})
            obj = {"damage_id": did, "op_seq": opseq, "scrap_id": sid,
                   "cells": bad_coords, "affected": affected,
                   "board_impacts": board_impacts, "scrap": scrap_json(conn, sid)}
            if req:
                idem_store(conn, f"damage:{sid}:{req}", 200, obj)
            conn.commit()
            return 200, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_list_ops(limit=500):
    with LOCK:
        conn = db()
        try:
            rows = conn.execute("SELECT id,kind,ref,request_id,payload,created_at "
                                "FROM ops ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return 200, {"ops": [{"seq": r["id"], "kind": r["kind"], "ref": r["ref"],
                                  "request_id": r["request_id"],
                                  "payload": json.loads(r["payload"] or "{}"),
                                  "at": r["created_at"]} for r in reversed(rows)]}
        finally:
            conn.close()


# ---------------------------------------------------------------- 展板叠贴子系统
BOARD_IDLE = "IDLE"                # 未挂展：空板 / 已撤展 / 已确认撤回，可改动纸层
BOARD_HANGING = "HANGING"          # 挂展中：纸层冻结，任何贴入/移贴都拒绝
BOARD_PENDING = "WITHDRAW_PENDING"  # 污损触发的待撤展：先确认撤回才能返修
BOARD_STATUS_ZH = {BOARD_IDLE: "未挂展", BOARD_HANGING: "挂展中", BOARD_PENDING: "待撤展"}
BOARD_MAX_SIDE = 80


def add_board_event(conn, bid, etype, payload):
    conn.execute("INSERT INTO board_events(board_id,type,payload,created_at) VALUES(?,?,?,?)",
                 (bid, etype, json.dumps(payload, ensure_ascii=False), time.time()))


def parse_board_position(body, key="position"):
    """目标位置 = 旋转后格形外接框左上角 [r,c]；接受 [r,c] 或 {r,c}/{row,col}。"""
    pos = body.get(key, body.get("pos"))
    if isinstance(pos, dict):
        pr = pos.get("r", pos.get("row"))
        pc = pos.get("c", pos.get("col"))
    elif isinstance(pos, (list, tuple)) and len(pos) == 2:
        pr, pc = pos
    else:
        raise ApiError(400, "必须提供目标位置 position=[r,c]（旋转后外接框左上角）")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (pr, pc)):
        raise ApiError(400, "位置坐标必须是整数 [r,c]")
    return int(pr), int(pc)


def parse_peel_spec(body, group):
    """解析“各格要揭取的层数”，返回 {cell: positive_int}。

    支持：
      peel: [k0,k1,...]（与 cells 平行）/ {"r,c": k} 映射；
      peel_counts: 平行列表别名；
      layers: [{"cell":[r,c], "layers":k} | {"cell":[r,c],"count":k}]。
    """
    gset = set(group)
    result = {}
    raw = body.get("peel", body.get("peel_counts"))
    if isinstance(raw, list):
        if len(raw) != len(group):
            raise ApiError(400, f"peel 列表长度必须与来源格组数一致（{len(group)}）")
        for cell, k in zip(group, raw):
            if not isinstance(k, int) or isinstance(k, bool) or k <= 0:
                raise ApiError(400, f"格 {list(cell)} 的揭取层数必须是正整数")
            result[cell] = k
    elif isinstance(raw, dict):
        for key, k in raw.items():
            try:
                rs, cs = str(key).split(",")
                cell = (int(rs), int(cs))
            except Exception:
                raise ApiError(400, f"peel 映射键必须是 'r,c'：{key!r}")
            if cell not in gset:
                raise ApiError(400, f"peel 指定格 {list(cell)} 不在来源格组内")
            if not isinstance(k, int) or isinstance(k, bool) or k <= 0:
                raise ApiError(400, f"格 {list(cell)} 的揭取层数必须是正整数")
            result[cell] = k
    elif isinstance(body.get("layers"), list):
        for item in body["layers"]:
            if not isinstance(item, dict) or not isinstance(item.get("cell"), (list, tuple)) \
                    or len(item["cell"]) != 2:
                raise ApiError(400, "layers 项必须是 {cell:[r,c], layers:k}")
            cell = (int(item["cell"][0]), int(item["cell"][1]))
            k = item.get("layers", item.get("count"))
            if cell not in gset:
                raise ApiError(400, f"layers 指定格 {list(cell)} 不在来源格组内")
            if not isinstance(k, int) or isinstance(k, bool) or k <= 0:
                raise ApiError(400, f"格 {list(cell)} 的揭取层数必须是正整数")
            result[cell] = k
    else:
        raise ApiError(400, "必须提供各格揭取层数 peel（与 cells 平行的正整数列表）")
    missing = [list(c) for c in group if c not in result]
    if missing:
        raise ApiError(400, f"以下来源格缺少揭取层数: {missing}")
    return result


def board_layer_view(conn, lr, rank=None, stack_size=None):
    sc = conn.execute("SELECT color FROM scraps WHERE id=?", (lr["scrap_id"],)).fetchone()
    scc = conn.execute("SELECT bad FROM scrap_cells WHERE scrap_id=? AND r=? AND c=?",
                       (lr["scrap_id"], lr["base_r"], lr["base_c"])).fetchone()
    recipient = None
    if lr["kit_id"] is not None:
        kr = conn.execute("SELECT recipient FROM kits WHERE id=?", (lr["kit_id"],)).fetchone()
        recipient = kr["recipient"] if kr else None
    if rank is None or stack_size is None:
        rows = conn.execute(
            "SELECT id FROM board_layers WHERE board_id=? AND r=? AND c=? ORDER BY pos,id",
            (lr["board_id"], lr["r"], lr["c"])).fetchall()
        ids = [r["id"] for r in rows]
        rank = ids.index(lr["id"]) + 1 if lr["id"] in ids else lr["pos"] + 1
        stack_size = len(ids)
    return {"layer_id": lr["id"], "pos": lr["pos"],
            "from_bottom": rank, "from_top": stack_size - rank + 1,
            "board_id": lr["board_id"], "cell": [lr["r"], lr["c"]],
            "scrap_id": lr["scrap_id"], "scrap_color": sc["color"] if sc else None,
            "base_cell": [lr["base_r"], lr["base_c"]],
            "bad": bool(scc and scc["bad"]),
            "kit_id": lr["kit_id"], "kit_recipient": recipient, "piece_ord": lr["piece_ord"],
            "placement_id": lr["placement_id"], "paste_id": lr["paste_id"],
            "last_move_id": lr["move_id"],
            "trail": json.loads(lr["trail_json"] or "[]")}


def board_grid_view(conn, b, cells_map):
    W, H = b["width"], b["height"]
    bad_pairs = {(row["scrap_id"], row["base_r"], row["base_c"])
                 for row in conn.execute("SELECT scrap_id,base_r,base_c FROM board_layers")}
    bad_scrap_cells = {(r["scrap_id"], r["r"], r["c"])
                       for r in conn.execute("SELECT scrap_id,r,c FROM scrap_cells WHERE bad=1")}
    bad_keys = bad_pairs & bad_scrap_cells
    lines = []
    for r in range(H):
        line = []
        for c in range(W):
            rows = cells_map.get((r, c))
            if not rows:
                line.append("·")
                continue
            if any((lr["scrap_id"], lr["base_r"], lr["base_c"]) in bad_keys for lr in rows):
                line.append("!")
            else:
                n = len(rows)
                line.append(str(n) if n <= 9 else "#")
        lines.append("".join(line))
    return lines


def board_json(conn, bid, with_events=True):
    b = conn.execute("SELECT * FROM boards WHERE id=?", (bid,)).fetchone()
    if not b:
        return None
    layer_rows = conn.execute(
        "SELECT * FROM board_layers WHERE board_id=? ORDER BY r,c,pos,id", (bid,)).fetchall()
    cells_map = {}
    for lr in layer_rows:
        cells_map.setdefault((lr["r"], lr["c"]), []).append(lr)
    cell_views, bad_layers = [], 0
    damage_hits = []
    for (r, c), rows in sorted(cells_map.items()):
        rows.sort(key=lambda x: (x["pos"], x["id"]))
        n = len(rows)
        layers = []
        for i, lr in enumerate(rows):
            v = board_layer_view(conn, lr, rank=i + 1, stack_size=n)
            layers.append(v)
            if v["bad"]:
                bad_layers += 1
                damage_hits.append({"cell": [r, c], "layer_id": lr["id"],
                                    "scrap_id": lr["scrap_id"], "base_cell": [lr["base_r"], lr["base_c"]],
                                    "kit_id": lr["kit_id"], "piece_ord": lr["piece_ord"],
                                    "from_bottom": i + 1, "from_top": n - i})
        cell_views.append({"r": r, "c": c, "stack_height": n, "layers": layers})
    occupied = len(cells_map)
    can_hang = occupied > 0 and bad_layers == 0
    blockers = []
    if occupied == 0:
        blockers.append({"code": "EMPTY", "message": "空板没有任何纸层，不能挂展"})
    if bad_layers:
        blockers.append({"code": "DAMAGED_LAYERS",
                         "message": f"全板 {bad_layers} 个纸层对应的原余料基准格已报污损（含被盖住的层）",
                         "layers": damage_hits})
    obj = {"id": b["id"], "code": b["code"], "name": b["name"],
           "width": b["width"], "height": b["height"],
           "status": b["status"], "status_zh": BOARD_STATUS_ZH.get(b["status"], b["status"]),
           "created_at": b["created_at"], "hang_at": b["hang_at"], "withdraw_at": b["withdraw_at"],
           "counts": {"occupied_cells": occupied, "layers": len(layer_rows),
                      "bad_layers": bad_layers},
           "can_hang": can_hang, "hang_blockers": blockers,
           "grid_view": board_grid_view(conn, b, cells_map),
           "cells": cell_views,
           "tour": board_tour_summary(conn, bid)}
    if with_events:
        obj["events"] = [{"id": r["id"], "type": r["type"],
                          "payload": json.loads(r["payload"] or "{}"), "at": r["created_at"]}
                         for r in conn.execute(
                             "SELECT id,type,payload,created_at FROM board_events WHERE board_id=? ORDER BY id",
                             (bid,))]
    return obj


def act_create_board(body):
    code = body.get("code", body.get("number", body.get("board_code")))
    if code is not None:
        code = str(code).strip()
        if not code or len(code) > 20:
            raise ApiError(400, "展板编号 code/number 必须是 1~20 字非空字符串（或省略自动编号）")
    name = str(body.get("name", "") or "").strip()[:40]
    W, H = body.get("width"), body.get("height")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (W, H)) or \
            not (1 <= W <= BOARD_MAX_SIDE and 1 <= H <= BOARD_MAX_SIDE):
        raise ApiError(400, f"展板 width/height 必须是 1~{BOARD_MAX_SIDE} 的整数格面")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if code and conn.execute("SELECT 1 FROM boards WHERE code=?", (code,)).fetchone():
                raise ApiError(409, f"展板编号「{code}」已存在")
            cur = conn.execute(
                "INSERT INTO boards(code,name,width,height,status,created_at) VALUES(?,?,?,?,?,?)",
                (code, name, W, H, BOARD_IDLE, time.time()))
            bid = cur.lastrowid
            if not code:
                code = f"板#{bid}"
                conn.execute("UPDATE boards SET code=? WHERE id=?", (code, bid))
            add_board_event(conn, bid, "BOARD_CREATED",
                            {"code": code, "name": name, "width": W, "height": H})
            opseq = record_op(conn, "BOARD_CREATED", bid, body.get("request_id"),
                              {"code": code, "width": W, "height": H})
            conn.commit()
            return 201, {"idempotent": False, "op_seq": opseq, "board": board_json(conn, bid)}
        except ApiError:
            conn.rollback()
            raise
        except sqlite3.IntegrityError:
            conn.rollback()
            raise ApiError(409, "展板编号唯一约束冲突")
        finally:
            conn.close()


def act_list_boards():
    with LOCK:
        conn = db()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM boards ORDER BY id")]
            boards = [board_json(conn, i) for i in ids]
            return 200, {"boards": boards,
                         "hangable_ids": [b["id"] for b in boards if b["can_hang"]]}
        finally:
            conn.close()


def act_get_board(bid):
    with LOCK:
        conn = db()
        try:
            obj = board_json(conn, bid)
            if not obj:
                raise ApiError(404, "展板不存在")
            return 200, obj
        finally:
            conn.close()


def require_board_mutable(b, action):
    if b["status"] == BOARD_HANGING:
        raise ApiError(409, f"展板「{b['code']}」正在挂展中，纸层冻结，不能{action}；请先撤展")
    if b["status"] == BOARD_PENDING:
        raise ApiError(409, f"展板「{b['code']}」因补登污损处于待撤展，"
                            f"请先调用 POST /boards/{b['id']}/withdraw 确认撤回，再办理{action}")


def act_hang_board(bid, body):
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            b = conn.execute("SELECT * FROM boards WHERE id=?", (bid,)).fetchone()
            if not b:
                raise ApiError(404, "展板不存在")
            require_board_tour_free(conn, bid, "申请挂展")
            if b["status"] == BOARD_HANGING:
                conn.commit()  # 挂展状态幂等
                return 200, {"idempotent": True, "board": board_json(conn, bid)}
            if b["status"] == BOARD_PENDING:
                raise ApiError(409, "该板处于待撤展状态，请先确认撤回（或先移走受污损材料后再申请挂展）")
            bj = board_json(conn, bid)
            if not bj["can_hang"]:
                msg = "；".join(x["message"] for x in bj["hang_blockers"])
                raise ApiError(409, f"不能挂展：{msg}")
            now = time.time()
            conn.execute("UPDATE boards SET status=?, hang_at=? WHERE id=?",
                        (BOARD_HANGING, now, bid))
            add_board_event(conn, bid, "BOARD_HUNG",
                            {"counts": bj["counts"], "request_id": body.get("request_id")})
            opseq = record_op(conn, "BOARD_HUNG", bid, body.get("request_id"),
                              {"counts": bj["counts"]})
            conn.commit()
            return 200, {"idempotent": False, "op_seq": opseq, "board": board_json(conn, bid)}
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_withdraw_board(bid, body):
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            b = conn.execute("SELECT * FROM boards WHERE id=?", (bid,)).fetchone()
            if not b:
                raise ApiError(404, "展板不存在")
            if b["status"] == BOARD_IDLE:
                conn.commit()
                return 200, {"idempotent": True, "previous_status": BOARD_IDLE,
                             "board": board_json(conn, bid)}
            previous = b["status"]
            kind = "BOARD_CONFIRM_WITHDRAW" if previous == BOARD_PENDING else "BOARD_WITHDRAW"
            now = time.time()
            conn.execute("UPDATE boards SET status=?, withdraw_at=? WHERE id=?",
                        (BOARD_IDLE, now, bid))
            add_board_event(conn, bid, kind, {"previous_status": previous,
                                              "request_id": body.get("request_id")})
            opseq = record_op(conn, kind, bid, body.get("request_id"),
                              {"previous_status": previous})
            conn.commit()
            return 200, {"idempotent": False, "op_seq": opseq, "previous_status": previous,
                         "board": board_json(conn, bid)}
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def _validate_rotation(body):
    deg = body.get("rotation", 0)
    if not isinstance(deg, int) or isinstance(deg, bool) or deg not in PIECE_ROTATIONS:
        raise ApiError(400, "rotation 只能取顺时针直角角度 0/90/180/270")
    return deg


def _next_pos(conn, bid, r, c):
    row = conn.execute(
        "SELECT COALESCE(MAX(pos),-1)+1 AS p FROM board_layers WHERE board_id=? AND r=? AND c=?",
        (bid, r, c)).fetchone()
    return row["p"]


def act_paste_piece(bid, body):
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    deg = _validate_rotation(body)
    pr, pc = parse_board_position(body)
    kit_id, pord = body.get("kit_id"), body.get("piece_ord")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (kit_id, pord)) \
            or pord < 0:
        raise ApiError(400, "必须提供整数 kit_id 与非负整数 piece_ord（已发放套料单与片序号）")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if req:
                hit = idem_lookup(conn, f"board-paste:{req}")
                if hit:
                    return hit
            b = conn.execute("SELECT * FROM boards WHERE id=?", (bid,)).fetchone()
            if not b:
                raise ApiError(404, "展板不存在")
            require_board_mutable(b, "贴入新材料")
            require_board_tour_free(conn, bid, "贴入新纸")
            kit = conn.execute("SELECT * FROM kits WHERE id=?", (kit_id,)).fetchone()
            if not kit:
                raise ApiError(404, f"套料单#{kit_id} 不存在")
            kp = conn.execute("SELECT * FROM kit_pieces WHERE kit_id=? AND ord=?",
                              (kit_id, pord)).fetchone()
            if not kp:
                raise ApiError(404, f"套料单#{kit_id} 没有第 {pord} 片")
            dup = conn.execute("SELECT id FROM board_pastes WHERE kit_id=? AND piece_ord=?",
                              (kit_id, pord)).fetchone()
            if dup:
                raise ApiError(409, f"套料单#{kit_id} 第{pord}片已首次贴入"
                                    f"（贴入凭证#{dup['id']}）；一片只能首次贴入一次，"
                                    f"后续移位请用移贴 /boards/{bid}/move")
            if kp["status"] != "PICKED":
                raise ApiError(409, f"第{pord}片当前状态为 {kp['status']}，"
                                    "不是发放时实际交付的纸片（须先实取并发放）")
            if not kit["distributed_at"]:
                raise ApiError(409, f"套料单#{kit_id} 尚未发放，不能把其中的片贴入展板")
            p = conn.execute("SELECT * FROM placements WHERE id=?",
                             (kp["current_placement_id"],)).fetchone()
            if not p or p["state"] != "PICKED":
                raise ApiError(409, "该片没有已实取交付的落点记录，不能贴入")
            base_cells = [tuple(c) for c in json.loads(p["cells_json"])]
            bad = []
            for r, c in base_cells:
                row = conn.execute(
                    "SELECT bad FROM scrap_cells WHERE scrap_id=? AND r=? AND c=?",
                    (p["scrap_id"], r, c)).fetchone()
                if row and row["bad"]:
                    bad.append([r, c])
            if bad:
                raise ApiError(409, f"第{pord}片含有已报污损的原余料基准格 {bad}，"
                                    "不能贴入已经报坏的片；请先移走/隔离或走补配")
            mapping_geom = map_shape_to_board(base_cells, deg, pr, pc)
            W, H = b["width"], b["height"]
            oob = [bc for _base, bc in mapping_geom
                   if not (0 <= bc[0] < H and 0 <= bc[1] < W)]
            if oob:
                raise ApiError(409, f"旋转{deg}°后格形外接框左上角=({pr},{pc}) 越界，"
                                     f"越界板格 {sorted(oob)}；整次贴入拒绝")
            now = time.time()
            pid = conn.execute(
                "INSERT INTO board_pastes(board_id,kit_id,piece_ord,placement_id,scrap_id,"
                "rotation,pos_r,pos_c,mapping_json,request_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (bid, kit_id, pord, p["id"], p["scrap_id"], deg, pr, pc, "[]", req, now)
            ).lastrowid
            mapping_out = []
            for base_cell, board_cell in mapping_geom:
                br, bc = board_cell
                pos = _next_pos(conn, bid, br, bc)
                lid = conn.execute(
                    "INSERT INTO board_layers(board_id,r,c,pos,kit_id,piece_ord,placement_id,"
                    "scrap_id,base_r,base_c,paste_id,move_id,trail_json,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'[]',?)",
                    (bid, br, bc, pos, kit_id, pord, p["id"], p["scrap_id"],
                     base_cell[0], base_cell[1], pid, None, now)).lastrowid
                mapping_out.append({"scrap_id": p["scrap_id"], "base_cell": list(base_cell),
                                    "board_cell": list(board_cell), "layer_id": lid})
            conn.execute("UPDATE board_pastes SET mapping_json=? WHERE id=?",
                         (json.dumps(mapping_out, ensure_ascii=False), pid))
            add_board_event(conn, bid, "BOARD_PASTED",
                           {"paste_id": pid, "kit_id": kit_id, "piece_ord": pord,
                            "scrap_id": p["scrap_id"], "rotation": deg,
                            "position": [pr, pc], "mapping": mapping_out})
            opseq = record_op(conn, "BOARD_PASTED", pid, req,
                              {"board_id": bid, "kit_id": kit_id, "piece_ord": pord,
                               "scrap_id": p["scrap_id"], "rotation": deg,
                               "position": [pr, pc], "layers": len(mapping_out)})
            receipt = {"paste_id": pid, "kit_id": kit_id, "piece_ord": pord,
                       "scrap_id": p["scrap_id"], "placement_id": p["id"],
                       "rotation": deg, "position": [pr, pc], "mapping": mapping_out}
            obj = {"idempotent": False, "op_seq": opseq, "paste_id": pid,
                   "receipt": receipt, "board": board_json(conn, bid)}
            if req:
                idem_store(conn, f"board-paste:{req}", 201, obj)
            conn.commit()
            return 201, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_move_layers(source_id, body):
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    target_id = body.get("target_board_id", body.get("target_board"))
    if not isinstance(target_id, int) or isinstance(target_id, bool):
        raise ApiError(400, "必须提供整数 target_board_id（另一块展板）")
    if target_id == source_id:
        raise ApiError(400, "一次移贴必须指定两块不同的板")
    raw_cells = body.get("cells")
    if not isinstance(raw_cells, list) or not raw_cells:
        raise ApiError(400, "必须提供来源板上一组共边相连的格 cells=[[r,c],...]")
    group = []
    seen = set()
    for rc in raw_cells:
        if not isinstance(rc, (list, tuple)) or len(rc) != 2 or \
                not all(isinstance(v, int) and not isinstance(v, bool) for v in rc):
            raise ApiError(400, f"来源格坐标必须是整数 [r,c]：{rc!r}")
        cell = (rc[0], rc[1])
        if cell in seen:
            raise ApiError(400, f"来源格重复: {list(cell)}")
        seen.add(cell)
        group.append(cell)
    peel = parse_peel_spec(body, group)
    deg = _validate_rotation(body)
    pr, pc = parse_board_position(body)
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if req:
                hit = idem_lookup(conn, f"board-move:{req}")
                if hit:
                    return hit
            src = conn.execute("SELECT * FROM boards WHERE id=?", (source_id,)).fetchone()
            dst = conn.execute("SELECT * FROM boards WHERE id=?", (target_id,)).fetchone()
            if not src:
                raise ApiError(404, f"来源展板#{source_id} 不存在")
            if not dst:
                raise ApiError(404, f"目标展板#{target_id} 不存在")
            if src["id"] == dst["id"]:
                raise ApiError(400, "来源板与目标板必须不同")
            require_board_mutable(src, "移贴（作为来源板）")
            require_board_mutable(dst, "移贴（作为目标板）")
            require_board_tour_free(conn, source_id, "移入/移出纸层（作为来源板）")
            require_board_tour_free(conn, target_id, "移入/移出纸层（作为目标板）")
            SW, SH = src["width"], src["height"]
            for g in group:
                if not (0 <= g[0] < SH and 0 <= g[1] < SW):
                    raise ApiError(409, f"来源格 {list(g)} 超出展板「{src['code']}」{SH}×{SW} 格面")
            if len(components(set(group), SW, SH)) != 1:
                raise ApiError(409, "来源格组必须 4-共边相连（不能是多块不相连的格）")
            geom = map_shape_to_board(group, deg, pr, pc)
            dmap = dict(geom)
            TW, TH = dst["width"], dst["height"]
            oob = [list(dmap[g]) for g in group
                   if not (0 <= dmap[g][0] < TH and 0 <= dmap[g][1] < TW)]
            if oob:
                raise ApiError(409, f"旋转{deg}°后目标位置({pr},{pc}) 越界，越界目标格 {sorted(oob)}；"
                                    "整次移贴拒绝，不留下半次移贴")
            # 先完整取证与规划：任一格取不到指定层则整次拒绝（此时尚未写任何数据）
            plan = []  # (src_cell, dst_cell, k, peeled_rows bottom→top)
            for g in group:
                stack = conn.execute(
                    "SELECT * FROM board_layers WHERE board_id=? AND r=? AND c=? ORDER BY pos,id",
                    (source_id, g[0], g[1])).fetchall()
                k = peel[g]
                if k > len(stack):
                    raise ApiError(409, f"来源格 {list(g)} 从最上层连续只有 {len(stack)} 层，"
                                        f"指定揭取 {k} 层，取不到指定层；整次移贴拒绝")
                peeled = list(stack[len(stack) - k:])  # 顶层 k 层；切片保持原底→顶顺序
                plan.append((g, dmap[g], k, peeled))
            now = time.time()
            mid = conn.execute(
                "INSERT INTO board_moves(source_board_id,target_board_id,rotation,pos_r,pos_c,"
                "group_json,peel_json,mapping_json,request_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (source_id, target_id, deg, pr, pc,
                 json.dumps([list(g) for g in group]),
                 json.dumps({f"{g[0]},{g[1]}": peel[g] for g in group}, ensure_ascii=False),
                 "[]", req, now)).lastrowid
            mapping_out = []
            moved_ids = []
            for g, d, k, peeled in plan:
                base_pos = conn.execute(
                    "SELECT COALESCE(MAX(pos),-1) AS p FROM board_layers "
                    "WHERE board_id=? AND r=? AND c=?", (target_id, d[0], d[1])).fetchone()["p"]
                ids_here = []
                for i, lr in enumerate(peeled):  # 保持原有上下顺序：原下层先落、原上层后落
                    new_pos = base_pos + 1 + i
                    trail = json.loads(lr["trail_json"] or "[]")
                    trail.append({"move_id": mid, "at": now,
                                  "from_board_id": source_id, "from_cell": [g[0], g[1]],
                                  "to_board_id": target_id, "to_cell": [d[0], d[1]]})
                    conn.execute(
                        "UPDATE board_layers SET board_id=?,r=?,c=?,pos=?,move_id=?,trail_json=? "
                        "WHERE id=?",
                        (target_id, d[0], d[1], new_pos, mid,
                         json.dumps(trail, ensure_ascii=False), lr["id"]))
                    ids_here.append(lr["id"])
                    moved_ids.append(lr["id"])
                mapping_out.append({"src_cell": [g[0], g[1]], "dst_cell": [d[0], d[1]],
                                    "peel": k, "layer_ids": ids_here})
            conn.execute("UPDATE board_moves SET mapping_json=? WHERE id=?",
                         (json.dumps(mapping_out, ensure_ascii=False), mid))
            add_board_event(conn, source_id, "BOARD_MOVE_OUT",
                            {"move_id": mid, "target_board_id": target_id, "rotation": deg,
                             "position": [pr, pc], "mapping": mapping_out})
            add_board_event(conn, target_id, "BOARD_MOVE_IN",
                            {"move_id": mid, "source_board_id": source_id, "rotation": deg,
                             "position": [pr, pc], "mapping": mapping_out})
            opseq = record_op(conn, "BOARD_MOVED", mid, req,
                              {"source_board_id": source_id, "target_board_id": target_id,
                               "rotation": deg, "position": [pr, pc],
                               "group": [list(g) for g in group],
                               "peel": {f"{g[0]},{g[1]}": peel[g] for g in group},
                               "mapping": mapping_out, "moved_layer_ids": moved_ids})
            receipt = {"move_id": mid, "source_board_id": source_id,
                       "target_board_id": target_id, "rotation": deg, "position": [pr, pc],
                       "group": [list(g) for g in group],
                       "peel": {f"{g[0]},{g[1]}": peel[g] for g in group},
                       "mapping": mapping_out, "moved_layer_ids": moved_ids}
            obj = {"idempotent": False, "op_seq": opseq, "move_id": mid, "receipt": receipt,
                   "source_board": board_json(conn, source_id),
                   "target_board": board_json(conn, target_id)}
            if req:
                idem_store(conn, f"board-move:{req}", 201, obj)
            conn.commit()
            return 201, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def scan_board_damage(conn, scrap_id, coord_set, damage_id, req):
    """报坏格若已贴在某板任一层（哪怕被盖住）：逐板逐层标明当前板格与层位；
    挂展中的受影响板在同一事务内转为待撤展。返回 board_impacts。"""
    impacts = []
    by_board = {}
    for r, c in sorted(coord_set):
        for lr in conn.execute(
                "SELECT * FROM board_layers WHERE scrap_id=? AND base_r=? AND base_c=? ORDER BY id",
                (scrap_id, r, c)):
            by_board.setdefault(lr["board_id"], []).append((lr, (r, c)))
    for bid in sorted(by_board):
        b = conn.execute("SELECT * FROM boards WHERE id=?", (bid,)).fetchone()
        before = b["status"]
        hits = []
        for lr, base_cell in by_board[bid]:
            stack = conn.execute(
                "SELECT id FROM board_layers WHERE board_id=? AND r=? AND c=? ORDER BY pos,id",
                (bid, lr["r"], lr["c"])).fetchall()
            ids = [x["id"] for x in stack]
            rank = ids.index(lr["id"]) + 1 if lr["id"] in ids else lr["pos"] + 1
            hits.append({"layer_id": lr["id"], "cell": [lr["r"], lr["c"]],
                         "pos_from_bottom": rank, "stack_height": len(ids),
                         "scrap_id": scrap_id, "base_cell": list(base_cell),
                         "kit_id": lr["kit_id"], "piece_ord": lr["piece_ord"],
                         "paste_id": lr["paste_id"], "last_move_id": lr["move_id"]})
        after = before
        auto = False
        if before == BOARD_HANGING:
            conn.execute("UPDATE boards SET status=? WHERE id=?", (BOARD_PENDING, bid))
            after = BOARD_PENDING
            auto = True
            add_board_event(conn, bid, "BOARD_AUTO_WITHDRAW_DAMAGE",
                            {"damage_id": damage_id, "scrap_id": scrap_id,
                             "cells": [list(x) for x in coord_set], "hits": hits})
            record_op(conn, "BOARD_AUTO_WITHDRAW", bid, req,
                      {"damage_id": damage_id, "scrap_id": scrap_id,
                       "cells": [list(x) for x in coord_set], "hits": hits})
        impacts.append({"board_id": bid, "code": b["code"], "name": b["name"],
                        "status_before": before, "status_after": after,
                        "auto_withdrawn": auto, "hits": hits})
    return impacts


# ---------------------------------------------------------------- 巡展交接子系统
TOUR_CLASSROOM = "CLASSROOM"
TOUR_CLASSROOM_NAME = "纸艺教室"
LOC_KIND_CLASS = "CLASSROOM"
LOC_KIND_VENUE = "VENUE"

T_ROLE_CLASS = "CLASSROOM"        # 教室起运板
T_ROLE_RELAY = "RELAY"            # 在外接棒板（纳入下一单等待接棒）

M_ACTIVE = "ACTIVE"                # 已在本单路径上（教室板开单即此；接棒起点生效后转此）
M_WAITING = "WAITING_RELAY"       # 接棒名单已建、接棒运单尚未确认
M_RETURNED = "RETURNED"           # 本单内回校交接已确认（板在本单终点）
M_HANDED = "HANDED_RELAY"        # 本单内向下一单接棒已确认（旧单终点）
M_WITHDRAWN = "WITHDRAWN"         # 教室起运板无任何扫描，单独撤出
M_CANCELLED = "CANCELLED"         # 预订的后继接棒因回校等被关闭

WB_PENDING = "PENDING"
WB_CONFIRMED = "CONFIRMED"
WB_BLOCKED = "BLOCKED"

END_FROM = "FROM"                 # 发出端扫描
END_TO = "TO"                     # 接收端扫描
END_ZH = {END_FROM: "发出端", END_TO: "接收端"}
WB_STATE_ZH = {WB_PENDING: "待认定", WB_CONFIRMED: "已确认交接", WB_BLOCKED: "无法接续"}
MEMBER_STATE_ZH = {
    M_ACTIVE: "在本单巡展路径上", M_WAITING: "等待接棒", M_RETURNED: "已回校（本单终点）",
    M_HANDED: "已接棒下一单（本单终点）", M_WITHDRAWN: "已撤出", M_CANCELLED: "接棒预订已关闭"}

BLOCK_REASONS_ZH = {
    "ALTERNATIVE_NOT_SELECTED": "同一前序的多个备选同时就绪，按运单登记先后只确认最早一张，"
                                "本备选未中选；后来就绪的旧备选不能改判",
    "START_ALREADY_USED": "本板在本单的起点已被更早确认的运单使用，本段引用同一旧起点，无法再接续",
    "PREDECESSOR_NOT_LATEST": "直接前序之后已有更新的确认交接，本段前序不再是本板最近确认的交接",
    "PREDECESSOR_BLOCKED": "直接前序支路已失去前序/被阻断，本支路保留原扫描但无法接续",
    "BOARD_WITHDRAWN": "该教室起运板在没有任何本单扫描时已单独撤出并解除占用",
    "RESERVATION_CANCELLED": "原预订的接棒因该板已确认回校而关闭，其下游段保留扫描但无法接续",
    "BOOKING_CANCELLED": "该接棒预订已因回校关闭，未履行的接棒运单不再认定",
    "MEMBER_CANCELLED": "本板在该单的接棒名单已关闭",
    "PREDECESSOR_MISSING": "声明的直接前序运单/板段不存在",
    "MEMBER_MISSING": "该板不在本巡展单名单中",
}


def add_tour_event(conn, tid, bid, etype, payload):
    conn.execute("INSERT INTO tour_events(tour_id,board_id,type,payload,created_at) VALUES(?,?,?,?,?)",
                 (tid, bid, etype, json.dumps(payload, ensure_ascii=False), time.time()))


def as_int(v, what):
    if isinstance(v, bool) or not isinstance(v, int):
        raise ApiError(400, f"{what} 必须是整数")
    return v


def resolve_location(conn, loc):
    """把地点输入（'CLASSROOM'/'教室'/'场馆码' 或 {code,name}）解析为 (code,name,kind) 并登记。"""
    if isinstance(loc, str):
        s = loc.strip()
        if not s:
            raise ApiError(400, "地点 code/名称不能为空")
        if s in ("CLASSROOM", "classroom", "教室", "纸艺教室", "学校"):
            return TOUR_CLASSROOM, TOUR_CLASSROOM_NAME, LOC_KIND_CLASS
        row = conn.execute("SELECT name,kind FROM tour_locations WHERE code=?", (s,)).fetchone()
        if row:
            return s, row["name"], row["kind"]
        code, name, kind = s, s, LOC_KIND_VENUE
    elif isinstance(loc, dict):
        code = loc.get("code", loc.get("id", loc.get("key")))
        name = loc.get("name", loc.get("label"))
        if code is None:
            raise ApiError(400, "地点对象必须包含 code（或直接传地点名字符串）")
        code = str(code).strip()
        if not code:
            raise ApiError(400, "地点 code 不能为空")
        if code in ("CLASSROOM", "classroom", "教室", "纸艺教室", "学校"):
            return TOUR_CLASSROOM, TOUR_CLASSROOM_NAME, LOC_KIND_CLASS
        name = str(name).strip() if name else code
        kind = loc.get("kind") or LOC_KIND_VENUE
        if kind not in (LOC_KIND_CLASS, LOC_KIND_VENUE):
            kind = LOC_KIND_VENUE
    else:
        raise ApiError(400, "地点必须是字符串或 {code,name} 对象")
    conn.execute(
        "INSERT INTO tour_locations(code,name,kind,created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(code) DO UPDATE SET name=excluded.name, kind=excluded.kind",
        (code, name, kind, time.time()))
    return code, name, kind


def location_view(conn, code):
    r = conn.execute("SELECT code,name,kind FROM tour_locations WHERE code=?", (code,)).fetchone()
    if r:
        return {"code": r["code"], "name": r["name"], "kind": r["kind"],
                "is_classroom": r["kind"] == LOC_KIND_CLASS}
    return {"code": code, "name": code, "kind": LOC_KIND_VENUE, "is_classroom": False}


def active_occupancy(conn, bid):
    return conn.execute(
        "SELECT * FROM tour_occupancies WHERE board_id=? AND state='ACTIVE'", (bid,)).fetchone()


def tour_member(conn, tid, bid):
    return conn.execute("SELECT * FROM tour_boards WHERE tour_id=? AND board_id=?",
                        (tid, bid)).fetchone()


def require_board_tour_free(conn, bid, action):
    """巡展占用期间禁止经既有接口贴新纸/移层/挂展（污损等其他规则不受影响）。"""
    occ = active_occupancy(conn, bid)
    if occ:
        t = conn.execute("SELECT code,name FROM tours WHERE id=?", (occ["tour_id"],)).fetchone()
        label = (t["code"] or t["name"]) if t else f"巡展单#{occ['tour_id']}"
        raise ApiError(409, f"展板正在巡展交接中（占用自巡展单「{label}」，"
                            f"当前办理单#{occ['tour_id']}），占用未解除，不能{action}；"
                            f"请先完成回校确认或按规则撤出")


def parse_end_side(v):
    s = str(v if v is not None else "").strip().upper()
    if s in (END_FROM, "ORIGIN", "OUT", "SEND", "DEPART", "发出", "发出端", "起点"):
        return END_FROM
    if s in (END_TO, "DEST", "DESTINATION", "IN", "RECEIVE", "ARRIVE", "接收", "接收端", "终点"):
        return END_TO
    raise ApiError(400, "扫描端 end 必须是 FROM（发出端）或 TO（接收端）")


def parse_pred_spec(p):
    """规范化每板直接前序：{'type':'START'} 或 {'type':'WAYBILL','waybill_id':N}。"""
    if p is None:
        return None
    if not isinstance(p, dict):
        raise ApiError(400, "前序 pred 必须是 {type:'START'} 或 {type:'WAYBILL',waybill_id:N}")
    raw = str(p.get("type", p.get("ref_type", ""))).strip().upper()
    if raw in ("START", "START_POINT", "ANCHOR", "CLASSROOM", "RELAY_START", "起点"):
        return {"type": "START"}
    if raw in ("WAYBILL", "SEGMENT", "LEG", "TRANSPORT", "运单", "运输段"):
        wid = p.get("waybill_id", p.get("wb_id", p.get("id")))
        return {"type": "WAYBILL", "waybill_id": as_int(wid, "前序运单 waybill_id")}
    raise ApiError(400, f"无法识别的前序类型 {p.get('type')!r}：只支持 START / WAYBILL")


def pred_ref_dict(wbb):
    if wbb["pred_type"] == "START":
        return {"type": "START"}
    return {"type": "WAYBILL", "waybill_id": wbb["pred_waybill_id"]}


def board_confirmed_path(conn, bid):
    """该板跨所有巡展单的已确认交接链（按全局办理序 confirm_op_seq 排列）。"""
    rows = conn.execute(
        "SELECT wb.id AS wbb_id, wb.waybill_id, wb.pred_type, wb.pred_waybill_id, "
        "wb.confirmed_at, wb.confirm_op_seq, wb.confirmed_msg_ids, "
        "w.seq AS wseq, w.code AS wcode, w.from_loc, w.to_loc, w.kind, w.next_tour_id, w.tour_id AS wtour "
        "FROM tour_waybill_boards wb JOIN tour_waybills w ON w.id=wb.waybill_id "
        "WHERE wb.board_id=? AND wb.confirm_state='CONFIRMED' "
        "ORDER BY wb.confirm_op_seq ASC, wb.id ASC", (bid,)).fetchall()
    out = []
    for r in rows:
        out.append({
            "wbb_id": r["wbb_id"], "waybill_id": r["waybill_id"], "tour_id": r["wtour"],
            "seq": r["wseq"], "code": r["wcode"] or "", "kind": r["kind"],
            "next_tour_id": r["next_tour_id"],
            "from": location_view(conn, r["from_loc"]),
            "to": location_view(conn, r["to_loc"]),
            "confirmed_at": r["confirmed_at"], "op_seq": r["confirm_op_seq"],
            "message_ids": json.loads(r["confirmed_msg_ids"] or "[]"),
            "pred": ({"type": "START"} if r["pred_type"] == "START"
                     else {"type": "WAYBILL", "waybill_id": r["pred_waybill_id"]})})
    return out


def board_current_custody(conn, bid):
    """最后确认的保管方：占用中=当前办理单内最近确认段的接收地；
    本单尚无确认段时取已生效起点（教室/约定接棒场馆）；占用解除=教室。"""
    occ = active_occupancy(conn, bid)
    path = board_confirmed_path(conn, bid)
    last_global = path[-1] if path else None
    if occ is None:
        code = TOUR_CLASSROOM
        if last_global and last_global["to"]["code"] != TOUR_CLASSROOM:
            code = last_global["to"]["code"]
        return {"occupied": False, "tour_id": None, "location": location_view(conn, code),
                "basis": "RELEASED" if path else "NEVER_TOUR", "last": last_global}
    tid = occ["tour_id"]
    tb = tour_member(conn, tid, bid)
    last_here = None
    for e in path:
        if e["tour_id"] == tid:
            last_here = e
    if last_here is not None:
        return {"occupied": True, "tour_id": tid, "location": last_here["to"],
                "basis": "SEGMENT_CONFIRMED", "last": last_here}
    if tb is not None and tb["role"] == T_ROLE_RELAY:
        code = tb["relay_venue"] or TOUR_CLASSROOM
        basis = "RELAY_START_EFFECTIVE" if tb["start_effective"] else "RELAY_START_WAITING"
    else:
        code, basis = TOUR_CLASSROOM, "CLASSROOM_START"
    return {"occupied": True, "tour_id": tid, "location": location_view(conn, code),
            "basis": basis, "last": last_global}


def board_tour_summary(conn, bid):
    occ = active_occupancy(conn, bid)
    custody = board_current_custody(conn, bid)
    pending = conn.execute(
        "SELECT * FROM tour_boards WHERE board_id=? AND role=? AND state=? ORDER BY id DESC LIMIT 1",
        (bid, T_ROLE_RELAY, M_WAITING)).fetchone()
    return {
        "occupied": occ is not None,
        "occupancy": ({"id": occ["id"], "tour_id": occ["tour_id"], "state": occ["state"],
                       "created_at": occ["created_at"], "released_at": occ["released_at"],
                       "reason": occ["reason"]} if occ else None),
        "reusable_in_classroom": occ is None,
        "custodian": custody["location"],
        "custody_basis": custody["basis"],
        "current_tour_id": custody["tour_id"],
        "last_confirmed": custody["last"],
        "confirmed_path": board_confirmed_path(conn, bid),
        "pending_relay": ({"tour_id": pending["tour_id"], "from_tour_id": pending["from_tour_id"],
                           "relay_venue": location_view(conn, pending["relay_venue"]),
                           "state": pending["state"]} if pending else None)}


def wbb_scan_state(conn, wbb):
    ends = {}
    for side in (END_FROM, END_TO):
        rows = conn.execute(
            "SELECT m.msg_id AS msg_id FROM tour_scan_hits h "
            "JOIN tour_scan_messages m ON m.id=h.message_id "
            "WHERE h.waybill_id=? AND h.board_id=? AND h.end_side=? ORDER BY h.id",
            (wbb["waybill_id"], wbb["board_id"], side)).fetchall()
        ends[side] = {"scanned": bool(rows), "message_ids": [r["msg_id"] for r in rows]}
    missing = [s for s in (END_FROM, END_TO) if not ends[s]["scanned"]]
    return ends, missing


def wbb_predicate(conn, wbb):
    """直接前序是否已是“最近确认的交接”或“已生效、尚未使用的起点”。
    返回 (ready, code, message, detail)。"""
    bid = wbb["board_id"]
    if wbb["pred_type"] == "START":
        tb = tour_member(conn, wbb["tour_id"], bid)
        if not tb:
            return False, "MEMBER_MISSING", "该板不在本巡展单名单中", {}
        if not tb["start_effective"]:
            anchor = location_view(conn, tb["relay_venue"] or TOUR_CLASSROOM)
            return (False, "WAIT_START_EFFECTIVE",
                    f"本板在本单的起点「{anchor['name']}」尚未随旧单接棒运单确认生效，扫描先保留",
                    {"relay_venue": tb["relay_venue"], "from_tour_id": tb["from_tour_id"]})
        winner = conn.execute(
            "SELECT w.id AS wid, w.seq AS wseq FROM tour_waybill_boards wb "
            "JOIN tour_waybills w ON w.id=wb.waybill_id "
            "WHERE wb.tour_id=? AND wb.board_id=? AND wb.pred_type='START' "
            "AND wb.confirm_state='CONFIRMED' AND wb.id<>? ORDER BY wb.id LIMIT 1",
            (wbb["tour_id"], bid, wbb["id"])).fetchone()
        if winner:
            return (False, "START_USED",
                    f"本单起点已被运单#{winner['wid']}（登记序{winner['wseq']}）使用，"
                    f"本段不能再引用同一未使用起点",
                    {"winner_waybill_id": winner["wid"]})
        return True, "OK", "", {}
    p = conn.execute("SELECT * FROM tour_waybill_boards WHERE waybill_id=? AND board_id=?",
                     (wbb["pred_waybill_id"], bid)).fetchone()
    if not p:
        return False, "PREDECESSOR_MISSING", "声明的前序运单不含该板", {}
    if p["confirm_state"] != WB_CONFIRMED:
        return (False, "WAIT_PREDECESSOR",
                f"直接前序运单#{p['waybill_id']} 对该板的交接尚未确认（当前 {p['confirm_state']}），"
                f"本段扫描保留，待前序确认后自动认定",
                {"pred_waybill_id": p["waybill_id"], "pred_state": p["confirm_state"]})
    later = conn.execute(
        "SELECT wb.id AS wid FROM tour_waybill_boards wb "
        "WHERE wb.board_id=? AND wb.pred_type='WAYBILL' AND wb.pred_waybill_id=? "
        "AND wb.confirm_state='CONFIRMED' AND wb.id<>? LIMIT 1",
        (bid, p["waybill_id"], wbb["id"])).fetchone()
    if later:
        return (False, "PREDECESSOR_ADVANCED",
                f"前序运单#{p['waybill_id']} 之后已有更新的确认交接（板段#{later['wid']}），"
                f"本前序不是该板最近确认的交接",
                {"later_wbb_id": later["wid"]})
    return True, "OK", "", {"pred_wbb_id": p["id"]}


def mark_blocked(conn, wbb, reason, detail=None):
    if wbb["confirm_state"] == WB_CONFIRMED:
        return
    conn.execute(
        "UPDATE tour_waybill_boards SET confirm_state=?, block_reason=?, block_detail=? "
        "WHERE id=? AND confirm_state<>?",
        (WB_BLOCKED, reason, json.dumps(detail or {}, ensure_ascii=False), wbb["id"], WB_CONFIRMED))


def apply_terminal_effects(conn, bid, w, wbb, report):
    """一段对板 B 的交接刚确认后的终点副作用：回校释放占用并关闭未履行接棒；
    接棒的起点生效在 reconcile 主循环下一轮处理。"""
    now = time.time()
    if w["to_loc"] != TOUR_CLASSROOM:
        return
    occ = active_occupancy(conn, bid)
    if occ:
        conn.execute(
            "UPDATE tour_occupancies SET state='RELEASED', released_at=?, reason='RETURN_CONFIRMED' "
            "WHERE id=?", (now, occ["id"]))
    tb = tour_member(conn, w["tour_id"], bid)
    if tb and tb["state"] != M_WITHDRAWN:
        conn.execute("UPDATE tour_boards SET state=? WHERE id=?", (M_RETURNED, tb["id"]))
    opseq = record_op(conn, "TOUR_BOARD_RETURNED", f"{w['tour_id']}:{w['id']}:{bid}", None,
                      {"board_id": bid, "tour_id": w["tour_id"], "waybill_id": w["id"],
                       "to": w["to_loc"], "wbb_id": wbb["id"]})
    add_tour_event(conn, w["tour_id"], bid, "TOUR_BOARD_RETURNED",
                   {"waybill_id": w["id"], "wbb_id": wbb["id"], "op_seq": opseq})
    report["effects"].append({"type": "RETURNED", "op_seq": opseq,
                              "tour_id": w["tour_id"], "waybill_id": w["id"], "board_id": bid})
    # 关闭该板所有“已预订但尚未履行”的后继接棒及其下游
    pendings = conn.execute(
        "SELECT * FROM tour_boards WHERE board_id=? AND role=? AND state=? ORDER BY id",
        (bid, T_ROLE_RELAY, M_WAITING)).fetchall()
    for tb3 in pendings:
        conn.execute("UPDATE tour_boards SET state=? WHERE id=?", (M_CANCELLED, tb3["id"]))
        op2 = record_op(conn, "TOUR_RELAY_BOOKING_CANCELLED", f"{tb3['tour_id']}:{bid}", None,
                        {"board_id": bid, "booking_tour_id": tb3["tour_id"],
                         "from_tour_id": tb3["from_tour_id"], "relay_venue": tb3["relay_venue"],
                         "reason": "BOARD_RETURNED"})
        add_tour_event(conn, tb3["tour_id"], bid, "TOUR_RELAY_BOOKING_CANCELLED",
                       {"reason": "BOARD_RETURNED", "op_seq": op2,
                        "from_tour_id": tb3["from_tour_id"], "relay_venue": tb3["relay_venue"]})
        report["effects"].append({"type": "RELAY_BOOKING_CANCELLED", "op_seq": op2,
                                  "booking_tour_id": tb3["tour_id"], "board_id": bid})
        for row in conn.execute(
                "SELECT * FROM tour_waybill_boards WHERE tour_id=? AND board_id=? "
                "AND confirm_state=?", (tb3["tour_id"], bid, WB_PENDING)).fetchall():
            mark_blocked(conn, row, "RESERVATION_CANCELLED",
                         {"booking_tour_id": tb3["tour_id"], "relay_venue": tb3["relay_venue"]})
            report["blocked"].append({"wbb_id": row["id"], "waybill_id": row["waybill_id"],
                                      "tour_id": tb3["tour_id"], "reason": "RESERVATION_CANCELLED"})
        for row in conn.execute(
                "SELECT wb.* FROM tour_waybill_boards wb JOIN tour_waybills w ON w.id=wb.waybill_id "
                "WHERE wb.board_id=? AND wb.confirm_state=? AND w.tour_id=? "
                "AND w.kind='RELAY' AND w.next_tour_id=?",
                (bid, WB_PENDING, tb3["from_tour_id"], tb3["tour_id"])).fetchall():
            mark_blocked(conn, row, "BOOKING_CANCELLED",
                         {"booking_tour_id": tb3["tour_id"], "relay_waybill_id": row["waybill_id"]})
            report["blocked"].append({"wbb_id": row["id"], "waybill_id": row["waybill_id"],
                                      "tour_id": tb3["from_tour_id"], "reason": "BOOKING_CANCELLED"})


def propagate_blocks(conn, bid, report):
    """把结构性不可能再确认的 PENDING 板段标记 BLOCKED，并沿下游传播。"""
    changed = False
    rows = conn.execute(
        "SELECT * FROM tour_waybill_boards WHERE board_id=? AND confirm_state=?",
        (bid, WB_PENDING)).fetchall()
    for wbb in rows:
        tb = tour_member(conn, wbb["tour_id"], bid)
        if tb and tb["state"] == M_WITHDRAWN:
            mark_blocked(conn, wbb, "BOARD_WITHDRAWN", {"tour_id": wbb["tour_id"]})
            report["blocked"].append({"wbb_id": wbb["id"], "waybill_id": wbb["waybill_id"],
                                      "reason": "BOARD_WITHDRAWN"})
            changed = True
            continue
        if tb and tb["state"] == M_CANCELLED:
            mark_blocked(conn, wbb, "RESERVATION_CANCELLED", {"tour_id": wbb["tour_id"]})
            report["blocked"].append({"wbb_id": wbb["id"], "waybill_id": wbb["waybill_id"],
                                      "reason": "RESERVATION_CANCELLED"})
            changed = True
            continue
        # 直接前序支路已阻断 → 下游无条件继承“无法接续”（扫描保留）
        if wbb["pred_type"] == "WAYBILL":
            p = conn.execute("SELECT confirm_state,block_reason FROM tour_waybill_boards "
                             "WHERE waybill_id=? AND board_id=?",
                             (wbb["pred_waybill_id"], bid)).fetchone()
            if p and p["confirm_state"] == WB_BLOCKED:
                mark_blocked(conn, wbb, "PREDECESSOR_BLOCKED",
                             {"pred_waybill_id": wbb["pred_waybill_id"],
                              "pred_reason": p["block_reason"]})
                report["blocked"].append({"wbb_id": wbb["id"], "waybill_id": wbb["waybill_id"],
                                          "reason": "PREDECESSOR_BLOCKED"})
                changed = True
                continue
        ready, code, _msg, detail = wbb_predicate(conn, wbb)
        if ready or code in ("WAIT_START_EFFECTIVE", "WAIT_PREDECESSOR"):
            continue  # 仍在等待扫描或前序，保留
        reason = {"START_USED": "START_ALREADY_USED",
                  "PREDECESSOR_ADVANCED": "PREDECESSOR_NOT_LATEST",
                  "PREDECESSOR_MISSING": "PREDECESSOR_MISSING",
                  "MEMBER_MISSING": "MEMBER_MISSING"}.get(code, code)
        mark_blocked(conn, wbb, reason, detail)
        report["blocked"].append({"wbb_id": wbb["id"], "waybill_id": wbb["waybill_id"], "reason": reason})
        changed = True
    return changed


def reconcile_board(conn, bid, report=None):
    """单块板的逐板认定固定点：
    1) 已确认接棒运单 → 下一单起点生效、占用顺延；
    2) 两端扫齐且直接前序是最近确认交接/有效未用起点的段，按前序分组、
       同组多备选按运单登记先后只确认最早一张（同一次补传同时就绪也如此）；
    3) 级联认定已补齐扫描的后续段；落选/失前序支路与下游置 BLOCKED（扫描保留）。
    全部写操作在调用方事务内，与本次补传一起原子生效。"""
    if report is None:
        report = {"confirmed": [], "blocked": [], "effects": []}
    for _ in range(256):
        progressed = False
        # A. 接棒起点生效（旧单接棒运单已确认 → 成为下一单起点凭据并立即生效）
        for tb in conn.execute(
                "SELECT * FROM tour_boards WHERE board_id=? AND role=? AND state=?",
                (bid, T_ROLE_RELAY, M_WAITING)).fetchall():
            r = conn.execute(
                "SELECT wb.*, w.kind AS wkind, w.next_tour_id AS wnext, w.to_loc AS wto, "
                "w.tour_id AS wtour, w.seq AS wseq "
                "FROM tour_waybill_boards wb JOIN tour_waybills w ON w.id=wb.waybill_id "
                "WHERE wb.board_id=? AND wb.confirm_state='CONFIRMED' AND w.kind='RELAY' "
                "AND w.next_tour_id=? AND w.tour_id=? AND w.to_loc=?",
                (bid, tb["tour_id"], tb["from_tour_id"], tb["relay_venue"])).fetchone()
            if not r:
                continue
            conn.execute(
                "UPDATE tour_boards SET state=?, start_effective=1, start_source_wb_id=? WHERE id=?",
                (M_ACTIVE, r["waybill_id"], tb["id"]))
            occ = active_occupancy(conn, bid)
            if occ and occ["tour_id"] != tb["tour_id"]:
                conn.execute("UPDATE tour_occupancies SET tour_id=? WHERE id=?",
                             (tb["tour_id"], occ["id"]))
            old = tour_member(conn, tb["from_tour_id"], bid)
            if old and old["state"] in (M_ACTIVE, M_WAITING):
                conn.execute("UPDATE tour_boards SET state=? WHERE id=?", (M_HANDED, old["id"]))
            payload = {"board_id": bid, "from_tour_id": tb["from_tour_id"],
                       "tour_id": tb["tour_id"], "relay_venue": tb["relay_venue"],
                       "relay_waybill_id": r["waybill_id"]}
            add_tour_event(conn, tb["tour_id"], bid, "TOUR_RELAY_START_ACTIVE", payload)
            add_tour_event(conn, tb["from_tour_id"], bid, "TOUR_RELAY_HANDED", payload)
            opseq = record_op(conn, "TOUR_RELAY_HANDOVER",
                              f"{tb['from_tour_id']}->{tb['tour_id']}:{bid}", None, payload)
            report["effects"].append({"type": "RELAY_ACTIVE", "op_seq": opseq, **payload})
            progressed = True
        # B. 收集当前可确认段（两端扫齐 + 前序就绪）
        candidates = []
        for wbb in conn.execute(
                "SELECT * FROM tour_waybill_boards WHERE board_id=? AND confirm_state=?",
                (bid, WB_PENDING)).fetchall():
            _ends, missing = wbb_scan_state(conn, wbb)
            if missing:
                continue
            ready, _code, _msg, _d = wbb_predicate(conn, wbb)
            if not ready:
                continue
            w = conn.execute("SELECT * FROM tour_waybills WHERE id=?", (wbb["waybill_id"],)).fetchone()
            candidates.append((wbb, w))
        if not candidates:
            break
        groups = {}
        for wbb, w in candidates:
            key = (wbb["pred_type"],
                   wbb["pred_waybill_id"] if wbb["pred_type"] == "WAYBILL" else wbb["tour_id"])
            groups.setdefault(key, []).append((wbb, w))
        for group in groups.values():
            group.sort(key=lambda x: (x[1]["seq"], x[1]["id"]))  # 登记先后即裁决次序
            win_wbb, win_w = group[0]
            opseq = record_op(conn, "TOUR_SEGMENT_CONFIRMED", win_wbb["id"], None,
                              {"board_id": bid, "tour_id": win_w["tour_id"],
                               "waybill_id": win_w["id"], "seq": win_w["seq"],
                               "from": win_w["from_loc"], "to": win_w["to_loc"],
                               "kind": win_w["kind"], "pred": pred_ref_dict(win_wbb)})
            conn.execute(
                "UPDATE tour_waybill_boards SET confirm_state=?, confirmed_at=?, "
                "confirm_op_seq=?, block_reason=NULL, block_detail='{}' WHERE id=?",
                (WB_CONFIRMED, time.time(), opseq, win_wbb["id"]))
            ends, _missing = wbb_scan_state(conn, win_wbb)
            msg_ids = sorted({m for e in ends.values() for m in e["message_ids"]})
            conn.execute("UPDATE tour_waybill_boards SET confirmed_msg_ids=? WHERE id=?",
                         (json.dumps(msg_ids, ensure_ascii=False), win_wbb["id"]))
            add_tour_event(conn, win_w["tour_id"], bid, "TOUR_SEGMENT_CONFIRMED",
                            {"waybill_id": win_w["id"], "seq": win_w["seq"],
                             "from": win_w["from_loc"], "to": win_w["to_loc"],
                             "kind": win_w["kind"], "message_ids": msg_ids, "op_seq": opseq})
            report["confirmed"].append(
                {"wbb_id": win_wbb["id"], "waybill_id": win_w["id"], "tour_id": win_w["tour_id"],
                 "seq": win_w["seq"], "kind": win_w["kind"],
                 "from": win_w["from_loc"], "to": win_w["to_loc"],
                 "op_seq": opseq, "message_ids": msg_ids})
            for lose_wbb, lose_w in group[1:]:
                detail = {"selected_waybill_id": win_w["id"], "selected_seq": win_w["seq"],
                          "registered_seq": lose_w["seq"]}
                mark_blocked(conn, lose_wbb, "ALTERNATIVE_NOT_SELECTED", detail)
                report["blocked"].append({"wbb_id": lose_wbb["id"], "waybill_id": lose_w["id"],
                                          "tour_id": lose_w["tour_id"],
                                          "reason": "ALTERNATIVE_NOT_SELECTED"})
            apply_terminal_effects(conn, bid, win_w, win_wbb, report)
            progressed = True
        if not progressed:
            break
    for _ in range(128):
        if not propagate_blocks(conn, bid, report):
            break
    return report


def reconcile_tour(conn, tid):
    bids = [r["board_id"] for r in conn.execute(
        "SELECT DISTINCT board_id FROM tour_boards WHERE tour_id=?", (tid,))]
    reports = {}
    for bid in bids:
        reports[bid] = reconcile_board(conn, bid)
    return reports


def reconcile_all():
    """启动时防御性重放认定（所有事实均已持久化，正常路径下补传事务已收敛）。"""
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for r in conn.execute("SELECT DISTINCT board_id FROM tour_boards").fetchall():
                reconcile_board(conn, r["board_id"])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def wbb_json(conn, wbb):
    w = conn.execute(
        "SELECT seq,code,from_loc,to_loc,kind,tour_id,next_tour_id FROM tour_waybills WHERE id=?",
        (wbb["waybill_id"],)).fetchone()
    ends, missing = wbb_scan_state(conn, wbb)
    state = wbb["confirm_state"]
    if state == WB_CONFIRMED:
        diag_code, diag_msg, detail = ("CONFIRMED",
            "两端都扫到该板，且直接前序已是最近确认交接/有效未用起点：本段交接已确认",
            {"message_ids": json.loads(wbb["confirmed_msg_ids"] or "[]"),
             "op_seq": wbb["confirm_op_seq"]})
    elif state == WB_BLOCKED:
        reason = wbb["block_reason"] or "UNKNOWN"
        diag_code, diag_msg, detail = reason, BLOCK_REASONS_ZH.get(reason, reason), \
            json.loads(wbb["block_detail"] or "{}")
    else:
        if missing:
            diag_code = "MISSING_SCAN"
            diag_msg = "缺少" + "、".join(END_ZH[s] for s in missing) + \
                       "扫描；两端补齐且前序就绪后由补传事务自动认定"
            detail = {"missing_ends": missing}
        else:
            ready, code, msg, d = wbb_predicate(conn, wbb)
            if ready:
                diag_code, diag_msg, detail = "READY", "两端扫描已齐且前序就绪", d
            else:
                diag_code, diag_msg, detail = code, msg, d
    return {
        "id": wbb["id"], "waybill_id": wbb["waybill_id"], "tour_id": wbb["tour_id"],
        "board_id": wbb["board_id"], "ord": wbb["ord"], "pred": pred_ref_dict(wbb),
        "state": state, "state_zh": WB_STATE_ZH.get(state, state),
        "waybill_seq": w["seq"] if w else None, "waybill_code": w["code"] if w else "",
        "from": location_view(conn, w["from_loc"]) if w else None,
        "to": location_view(conn, w["to_loc"]) if w else None,
        "kind": w["kind"] if w else None, "next_tour_id": w["next_tour_id"] if w else None,
        "scan_ends": {s: {"scanned": ends[s]["scanned"], "message_ids": ends[s]["message_ids"]}
                      for s in (END_FROM, END_TO)},
        "missing_ends": missing,
        "confirmed_at": wbb["confirmed_at"], "confirm_op_seq": wbb["confirm_op_seq"],
        "confirmed_message_ids": json.loads(wbb["confirmed_msg_ids"] or "[]"),
        "block_reason": wbb["block_reason"],
        "block_detail": json.loads(wbb["block_detail"] or "{}"),
        "diagnosis": {"code": diag_code, "message": diag_msg, "detail": detail}}


def waybill_json(conn, w):
    rows = conn.execute(
        "SELECT * FROM tour_waybill_boards WHERE waybill_id=? ORDER BY ord,id", (w["id"],)).fetchall()
    return {
        "id": w["id"], "tour_id": w["tour_id"], "seq": w["seq"], "code": w["code"],
        "kind": w["kind"],
        "kind_zh": "接棒运单（指定下一单）" if w["kind"] == "RELAY" else "普通运输",
        "from": location_view(conn, w["from_loc"]), "to": location_view(conn, w["to_loc"]),
        "next_tour_id": w["next_tour_id"], "note": w["note"], "request_id": w["request_id"],
        "created_at": w["created_at"],
        "boards": [wbb_json(conn, x) for x in rows]}


def tour_message_json(conn, m):
    return {"id": m["id"], "msg_id": m["msg_id"], "tour_id": m["tour_id"],
            "waybill_id": m["waybill_id"], "end_side": m["end_side"],
            "end_zh": END_ZH[m["end_side"]], "boards": json.loads(m["board_ids_json"]),
            "board_count": m["board_count"], "request_id": m["request_id"],
            "created_at": m["created_at"]}


def tour_member_json(conn, tb):
    b = conn.execute("SELECT code,name FROM boards WHERE id=?", (tb["board_id"],)).fetchone()
    summary = board_tour_summary(conn, tb["board_id"])
    anchor_code = tb["relay_venue"] if tb["role"] == T_ROLE_RELAY else TOUR_CLASSROOM
    segs = conn.execute(
        "SELECT * FROM tour_waybill_boards WHERE tour_id=? AND board_id=? ORDER BY id",
        (tb["tour_id"], tb["board_id"])).fetchall()
    from_code = None
    if tb["from_tour_id"]:
        ft = conn.execute("SELECT code,name FROM tours WHERE id=?", (tb["from_tour_id"],)).fetchone()
        from_code = {"id": tb["from_tour_id"], "code": ft["code"] if ft else None,
                     "name": ft["name"] if ft else None}
    return {
        "id": tb["id"], "tour_id": tb["tour_id"], "board_id": tb["board_id"],
        "board_code": b["code"] if b else f"板#{tb['board_id']}",
        "board_name": b["name"] if b else "",
        "role": tb["role"],
        "role_zh": "教室起运板" if tb["role"] == T_ROLE_CLASS else "在外接棒板",
        "ord": tb["ord"], "state": tb["state"], "state_zh": MEMBER_STATE_ZH.get(tb["state"], tb["state"]),
        "from_tour": from_code,
        "relay_venue": location_view(conn, tb["relay_venue"]) if tb["relay_venue"] else None,
        "start": {"location": location_view(conn, anchor_code),
                  "effective": bool(tb["start_effective"]),
                  "source_waybill_id": tb["start_source_wb_id"]},
        "occupation": {"occupied": summary["occupied"],
                       "current_tour_id": summary["current_tour_id"]},
        "custodian": summary["custodian"], "custody_basis": summary["custody_basis"],
        "reusable_in_classroom": summary["reusable_in_classroom"],
        "pending_relay": summary["pending_relay"],
        "confirmed_path": summary["confirmed_path"],
        "segments": [wbb_json(conn, x) for x in segs]}


def tour_json(conn, tid):
    t = conn.execute("SELECT * FROM tours WHERE id=?", (tid,)).fetchone()
    if not t:
        return None
    locs = [location_view(conn, r["code"]) for r in
            conn.execute("SELECT code FROM tour_locations ORDER BY rowid")]
    mrows = conn.execute("SELECT * FROM tour_boards WHERE tour_id=? ORDER BY ord,id", (tid,)).fetchall()
    members = [tour_member_json(conn, x) for x in mrows]
    wrows = conn.execute("SELECT * FROM tour_waybills WHERE tour_id=? ORDER BY seq,id", (tid,)).fetchall()
    wbs = [waybill_json(conn, w) for w in wrows]
    msgs = [tour_message_json(conn, m) for m in conn.execute(
        "SELECT * FROM tour_scan_messages WHERE tour_id=? ORDER BY id", (tid,)).fetchall()]
    events = [{"id": r["id"], "type": r["type"], "board_id": r["board_id"],
               "payload": json.loads(r["payload"] or "{}"), "at": r["created_at"]}
              for r in conn.execute(
                  "SELECT id,board_id,type,payload,created_at FROM tour_events WHERE tour_id=? ORDER BY id",
                  (tid,)).fetchall()]
    confirmed_segments = sum(1 for m in members for s in m["segments"] if s["state"] == WB_CONFIRMED)
    blocked_segments = sum(1 for m in members for s in m["segments"] if s["state"] == WB_BLOCKED)
    return {
        "id": t["id"], "code": t["code"], "name": t["name"], "status": t["status"],
        "status_zh": "办理中" if t["status"] == "OPEN" else t["status"],
        "note": t["note"], "request_id": t["request_id"], "created_at": t["created_at"],
        "locations": locs, "boards": members, "waybills": wbs, "messages": msgs, "events": events,
        "summary": {"board_count": len(members),
                    "classroom_boards": sum(1 for m in members if m["role"] == T_ROLE_CLASS),
                    "relay_boards": sum(1 for m in members if m["role"] == T_ROLE_RELAY),
                    "occupied_count": sum(1 for m in members if m["occupation"]["occupied"]),
                    "reusable_count": sum(1 for m in members if m["reusable_in_classroom"]),
                    "confirmed_segments": confirmed_segments,
                    "blocked_segments": blocked_segments}}


# ---- 开巡展单（整体受理或拒绝） ----
def act_create_tour(body):
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    code = body.get("code")
    if code is not None:
        code = str(code).strip() or None
        if code and len(code) > 40:
            raise ApiError(400, "巡展单编号 code 最长 40 字")
    name = str(body.get("name", "") or "").strip()[:60]
    note = str(body.get("note", "") or "").strip()[:200]
    raw_boards = body.get("boards", body.get("items"))
    if not isinstance(raw_boards, list) or not raw_boards:
        raise ApiError(400, "必须提供非空 boards 名单，每项 {board_id, kind:'CLASSROOM'|'RELAY', ...}")
    entries, seen = [], set()
    for i, e in enumerate(raw_boards):
        if isinstance(e, int):
            e = {"board_id": e}
        if not isinstance(e, dict):
            raise ApiError(400, f"boards[{i}] 必须是板编号整数或对象")
        bid = e.get("board_id", e.get("board", e.get("id")))
        bid = as_int(bid, f"boards[{i}].board_id")
        if bid in seen:
            raise ApiError(400, f"同一张板 #{bid} 在一张巡展单内只能出现一次")
        seen.add(bid)
        raw_role = str(e.get("kind", e.get("role", "CLASSROOM")) or "CLASSROOM").strip().upper()
        if raw_role in ("CLASSROOM", "CLASS", "START", "CLASSROOM_START", "教室", "教室起运"):
            role = T_ROLE_CLASS
        elif raw_role in ("RELAY", "HANDOVER", "NEXT", "RELAY_START", "接棒", "在外接棒", "接棒板"):
            role = T_ROLE_RELAY
        else:
            raise ApiError(400, f"boards[{i}] 的 kind 只能是 CLASSROOM（教室起运）或 RELAY（在外接棒）")
        entries.append({"board_id": bid, "role": role, "raw": e})
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if req:
                hit = idem_lookup(conn, f"tour-open:{req}")
                if hit:
                    return hit
            if code and conn.execute("SELECT 1 FROM tours WHERE code=?", (code,)).fetchone():
                raise ApiError(409, f"巡展单编号「{code}」已存在")
            for loc in (body.get("locations") or []):
                resolve_location(conn, loc)
            cur = conn.execute(
                "INSERT INTO tours(code,name,status,note,request_id,created_at) VALUES(?,?,?,?,?,?)",
                (code, name, "OPEN", note, req, time.time()))
            tid = cur.lastrowid
            if not code:
                code = f"巡展单#{tid}"
                conn.execute("UPDATE tours SET code=? WHERE id=?", (code, tid))
            for ord_i, ent in enumerate(entries):
                bid, role, raw = ent["board_id"], ent["role"], ent["raw"]
                b = conn.execute("SELECT * FROM boards WHERE id=?", (bid,)).fetchone()
                if not b:
                    raise ApiError(404, f"展板 #{bid} 不存在")
                layer_n = conn.execute("SELECT COUNT(*) n FROM board_layers WHERE board_id=?",
                                       (bid,)).fetchone()["n"]
                if layer_n <= 0:
                    raise ApiError(409, f"展板「{b['code']}」没有任何纸层，不能开巡展单")
                if b["status"] != BOARD_IDLE:
                    raise ApiError(409, f"展板「{b['code']}」当前状态 {b['status']}（{BOARD_STATUS_ZH.get(b['status'])}），"
                                        f"未挂展（IDLE）的板才能从教室起运")
                if role == T_ROLE_CLASS:
                    occ = active_occupancy(conn, bid)
                    if occ:
                        t = conn.execute("SELECT code FROM tours WHERE id=?", (occ["tour_id"],)).fetchone()
                        raise ApiError(409, f"展板「{b['code']}」已被巡展单"
                                            f"「{t['code'] if t else occ['tour_id']}」占用，"
                                            f"未回校解除前不能再从教室起运")
                    conn.execute(
                        "INSERT INTO tour_boards(tour_id,board_id,role,ord,state,start_effective,created_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (tid, bid, T_ROLE_CLASS, ord_i, M_ACTIVE, 1, time.time()))
                    conn.execute(
                        "INSERT INTO tour_occupancies(board_id,tour_id,state,reason,created_at) "
                        "VALUES(?,?, 'ACTIVE','TOUR_OPEN_CLASSROOM',?)", (bid, tid, time.time()))
                    add_tour_event(conn, tid, bid, "TOUR_BOARD_ADDED_CLASSROOM",
                                   {"board_code": b["code"], "ord": ord_i})
                else:
                    ftid = raw.get("from_tour_id", raw.get("current_tour_id", raw.get("from_tour")))
                    ftid = as_int(ftid, "RELAY 板的 from_tour_id（指定当前巡展单）")
                    ft = conn.execute("SELECT * FROM tours WHERE id=?", (ftid,)).fetchone()
                    if not ft:
                        raise ApiError(404, f"指定的当前巡展单 #{ftid} 不存在")
                    venue_raw = raw.get("relay_venue", raw.get("handover_venue", raw.get("venue")))
                    if venue_raw is None:
                        raise ApiError(400, f"外接棒板 #{bid} 必须指定 relay_venue（约定接棒场馆）")
                    vcode, vname, vkind = resolve_location(conn, venue_raw)
                    if vkind != LOC_KIND_VENUE:
                        raise ApiError(400, "约定接棒场馆必须是校外场馆，不能是纸艺教室")
                    custody = board_current_custody(conn, bid)
                    if not custody["occupied"] or custody["tour_id"] != ftid:
                        raise ApiError(409, f"展板「{b['code']}」当前不在巡展单 #{ftid} 的在外占用中，"
                                            f"不能把它作为该单的在外板纳入下一单")
                    if custody["location"]["kind"] != LOC_KIND_VENUE:
                        raise ApiError(409, f"展板「{b['code']}」尚未确认到达校外场馆"
                                            f"（当前保管地点=「{custody['location']['name']}」），不能预约接棒")
                    wait = conn.execute(
                        "SELECT tb.id,tb.tour_id,t.code FROM tour_boards tb LEFT JOIN tours t ON t.id=tb.tour_id "
                        "WHERE tb.board_id=? AND tb.role=? AND tb.state=? ORDER BY tb.id LIMIT 1",
                        (bid, T_ROLE_RELAY, M_WAITING)).fetchone()
                    if wait:
                        raise ApiError(409, f"展板「{b['code']}」已有尚未接棒的后继预订"
                                            f"（下一单#{wait['tour_id']}「{wait['code']}」）；"
                                            f"每块在外的板只能从当前办理中的巡展预订一个后继")
                    conn.execute(
                        "INSERT INTO tour_boards(tour_id,board_id,role,ord,state,from_tour_id,"
                        "relay_venue,start_effective,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (tid, bid, T_ROLE_RELAY, ord_i, M_WAITING, ftid, vcode, 0, time.time()))
                    add_tour_event(conn, tid, bid, "TOUR_BOARD_ADDED_RELAY",
                                   {"board_code": b["code"], "from_tour_id": ftid,
                                    "relay_venue": vcode, "relay_venue_name": vname})
            opseq = record_op(conn, "TOUR_OPENED", tid, req,
                              {"code": code, "boards": [{"board_id": e["board_id"], "role": e["role"]}
                                                        for e in entries]})
            obj = {"idempotent": False, "op_seq": opseq, "tour": tour_json(conn, tid)}
            if req:
                idem_store(conn, f"tour-open:{req}", 201, obj)
            conn.commit()
            return 201, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


def act_list_tours():
    with LOCK:
        conn = db()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM tours ORDER BY id")]
            return 200, {"tours": [tour_json(conn, i) for i in ids], "count": len(ids)}
        finally:
            conn.close()


def act_get_tour(tid):
    with LOCK:
        conn = db()
        try:
            obj = tour_json(conn, tid)
            if not obj:
                raise ApiError(404, "巡展单不存在")
            return 200, obj
        finally:
            conn.close()


# ---- 登记运单（运输段 / 接棒段 / 备选） ----
def act_create_waybill(tid, body):
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    code = str(body.get("code", "") or "").strip()[:40]
    note = str(body.get("note", "") or "").strip()[:200]
    kind_raw = str(body.get("kind", "") or "").strip().upper()
    next_tour = body.get("next_tour_id", body.get("next_tour"))
    if next_tour is not None:
        next_tour = as_int(next_tour, "next_tour_id")
    is_relay = kind_raw == "RELAY" or next_tour is not None or kind_raw in ("HANDOVER", "接棒")
    if kind_raw in ("NORMAL", "TRANSPORT", "普通") and next_tour is not None:
        raise ApiError(400, "指定 next_tour_id 的运单必须是 RELAY 接棒运单")
    raw_specs = body.get("boards")
    preds_map = body.get("predecessors")
    board_ids = body.get("board_ids")
    specs = []  # (bid, pred_dict)
    if isinstance(raw_specs, list) and raw_specs:
        for i, e in enumerate(raw_specs):
            if isinstance(e, int):
                bid, pred = e, None
            elif isinstance(e, dict):
                bid = e.get("board_id", e.get("board", e.get("id")))
                pred = e.get("pred", e.get("predecessor"))
                if pred is None and "pred_type" in e:
                    pred = {"type": e["pred_type"], "waybill_id": e.get("pred_waybill_id")}
            else:
                raise ApiError(400, f"boards[{i}] 必须是板编号或 {{board_id,pred}} 对象")
            bid = as_int(bid, f"boards[{i}].board_id")
            if pred is None and isinstance(preds_map, dict):
                pred = preds_map.get(str(bid), preds_map.get(bid))
            pred = parse_pred_spec(pred)
            if pred is None:
                raise ApiError(400, f"运单必须注明板 #{bid} 的直接前序 pred（START 或 WAYBILL）")
            specs.append((bid, pred))
    elif isinstance(board_ids, list) and board_ids:
        if not isinstance(preds_map, dict):
            raise ApiError(400, "使用 board_ids 时必须同时提供 predecessors 映射")
        for bid0 in board_ids:
            bid = as_int(bid0, "board_ids[]")
            pred = parse_pred_spec(preds_map.get(str(bid), preds_map.get(bid)))
            if pred is None:
                raise ApiError(400, f"predecessors 缺少板 #{bid} 的直接前序")
            specs.append((bid, pred))
    else:
        raise ApiError(400, "必须提供 boards:[{board_id,pred}]（或 board_ids + predecessors）")
    if len({b for b, _ in specs}) != len(specs):
        raise ApiError(400, "同一张运单内板不能重复")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if req:
                hit = idem_lookup(conn, f"tour-wb:{req}")
                if hit:
                    return hit
            t = conn.execute("SELECT * FROM tours WHERE id=?", (tid,)).fetchone()
            if not t:
                raise ApiError(404, "巡展单不存在")
            from_code, _fn, from_kind = resolve_location(conn, body.get("from", body.get("from_loc")))
            to_code, _tn, to_kind = resolve_location(conn, body.get("to", body.get("to_loc")))
            if is_relay:
                if next_tour is None:
                    raise ApiError(400, "接棒运单必须指定预订的下一单 next_tour_id")
                nt = conn.execute("SELECT id FROM tours WHERE id=?", (next_tour,)).fetchone()
                if not nt:
                    raise ApiError(404, f"预订的下一巡展单 #{next_tour} 不存在")
            elif from_code == to_code:
                raise ApiError(400, "普通运输的发出地点和接收地点必须不同（同馆交接请用 RELAY 接棒运单）")
            # 逐板结构校验（全部通过才写运单，整体拒绝）
            for bid, pred in specs:
                b = conn.execute("SELECT code FROM boards WHERE id=?", (bid,)).fetchone()
                if not b:
                    raise ApiError(404, f"展板 #{bid} 不存在")
                tb = tour_member(conn, tid, bid)
                if not tb:
                    raise ApiError(409, f"展板「{b['code']}」不在巡展单#{tid} 的名单中，"
                                        f"不能登记到本单运单")
                if pred["type"] == "START":
                    anchor = tb["relay_venue"] if tb["role"] == T_ROLE_RELAY else TOUR_CLASSROOM
                    if from_code != anchor:
                        av = location_view(conn, anchor)
                        raise ApiError(409, f"板「{b['code']}」引用本单起点时，本段发出地必须是起点"
                                            f"「{av['name']}({anchor})」，实际为「{from_code}」")
                else:
                    pw = conn.execute("SELECT * FROM tour_waybills WHERE id=?",
                                      (pred["waybill_id"],)).fetchone()
                    if not pw or pw["tour_id"] != tid:
                        raise ApiError(409, f"板「{b['code']}」的前序运单 #{pred['waybill_id']} "
                                            f"必须是本巡展单已登记的运单")
                    pbb = conn.execute(
                        "SELECT id FROM tour_waybill_boards WHERE waybill_id=? AND board_id=?",
                        (pw["id"], bid)).fetchone()
                    if not pbb:
                        raise ApiError(409, f"前序运单 #{pw['id']} 的计划板不含展板「{b['code']}」")
                    if pw["to_loc"] != from_code:
                        raise ApiError(409, f"板「{b['code']}」前序运单#{pw['id']} 的接收地点是"
                                            f"「{pw['to_loc']}」，不等于本段发出地「{from_code}」")
                    if pw["to_loc"] == TOUR_CLASSROOM:
                        raise ApiError(409, f"回教室是板「{b['code']}」在本单的终点，"
                                            f"不能从回校运单#{pw['id']} 再开旧单运输段")
                    if pw["kind"] == "RELAY" and pw["next_tour_id"] is not None:
                        raise ApiError(409, f"向下一单交接是板「{b['code']}」在旧单的终点"
                                            f"（接棒运单#{pw['id']}→巡展单#{pw['next_tour_id']}），"
                                            f"不能从该终点再开旧单运输段")
                if is_relay:
                    ntb = tour_member(conn, next_tour, bid)
                    if not ntb or ntb["role"] != T_ROLE_RELAY or ntb["from_tour_id"] != tid:
                        raise ApiError(409, f"接棒运单的板「{b['code']}」必须已在巡展单#{next_tour} "
                                            f"中作为来自本单#{tid} 的接棒板登记")
                    if ntb["state"] != M_WAITING:
                        raise ApiError(409, f"板「{b['code']}」在巡展单#{next_tour} 的接棒预订状态为 "
                                            f"{ntb['state']}，接棒运单不能重复履行")
                    if ntb["relay_venue"] != to_code:
                        tv = location_view(conn, ntb["relay_venue"])
                        raise ApiError(409, f"接棒运单目的地「{to_code}」与约定接棒场馆"
                                            f"「{tv['name']}({ntb['relay_venue']})」不一致")
            seq = conn.execute("SELECT COALESCE(MAX(seq),0)+1 AS s FROM tour_waybills WHERE tour_id=?",
                               (tid,)).fetchone()["s"]
            wid = conn.execute(
                "INSERT INTO tour_waybills(tour_id,seq,code,from_loc,to_loc,kind,next_tour_id,note,"
                "request_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (tid, seq, code, from_code, to_code, "RELAY" if is_relay else "NORMAL",
                 next_tour if is_relay else None, note, req, time.time())).lastrowid
            for ord_i, (bid, pred) in enumerate(specs):
                conn.execute(
                    "INSERT INTO tour_waybill_boards(waybill_id,tour_id,board_id,ord,pred_type,"
                    "pred_waybill_id,confirm_state) VALUES(?,?,?,?,?,?,?)",
                    (wid, tid, bid, ord_i, pred["type"],
                     pred.get("waybill_id") if pred["type"] == "WAYBILL" else None, WB_PENDING))
            add_tour_event(conn, tid, None, "TOUR_WAYBILL_REGISTERED",
                           {"waybill_id": wid, "seq": seq, "from": from_code, "to": to_code,
                            "kind": "RELAY" if is_relay else "NORMAL", "next_tour_id": next_tour,
                            "boards": [b for b, _ in specs]})
            opseq = record_op(conn, "TOUR_WAYBILL_REGISTERED", wid, req,
                              {"tour_id": tid, "seq": seq, "from": from_code, "to": to_code,
                               "kind": "RELAY" if is_relay else "NORMAL",
                               "next_tour_id": next_tour,
                               "boards": [{"board_id": b, "pred": p} for b, p in specs]})
            # 登记不带来新扫描；仍跑一次认定以保持派生状态收敛
            for bid, _p in specs:
                reconcile_board(conn, bid)
            w = conn.execute("SELECT * FROM tour_waybills WHERE id=?", (wid,)).fetchone()
            obj = {"idempotent": False, "op_seq": opseq, "waybill_id": wid, "seq": seq,
                   "waybill": waybill_json(conn, w), "tour": tour_json(conn, tid)}
            if req:
                idem_store(conn, f"tour-wb:{req}", 201, obj)
            conn.commit()
            return 201, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---- 两端补传扫描（消息编号巡展内唯一 + 逐板认定） ----
def act_upload_scans(tid, wid, body):
    msg_id = body.get("msg_id")
    if not isinstance(msg_id, str) or not msg_id.strip():
        raise ApiError(400, "必须提供消息编号 msg_id（巡展内唯一）")
    msg_id = msg_id.strip()[:80]
    end = parse_end_side(body.get("end", body.get("side", body.get("end_side"))))
    raw_boards = body.get("boards", body.get("board_ids"))
    if not isinstance(raw_boards, list) or not raw_boards:
        raise ApiError(400, "必须提供本消息实际扫到的板 boards:[board_id,...]")
    boards = sorted({as_int(x, "boards[]") for x in raw_boards})
    req = body.get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            t = conn.execute("SELECT id FROM tours WHERE id=?", (tid,)).fetchone()
            if not t:
                raise ApiError(404, "巡展单不存在")
            w = conn.execute("SELECT * FROM tour_waybills WHERE id=?", (wid,)).fetchone()
            if not w or w["tour_id"] != tid:
                raise ApiError(404, "运单不存在或不属于该巡展单")
            old = conn.execute(
                "SELECT * FROM tour_scan_messages WHERE tour_id=? AND msg_id=?",
                (tid, msg_id)).fetchone()
            if old:
                same_set = json.loads(old["board_ids_json"]) == boards
                if old["waybill_id"] == wid and old["end_side"] == end and same_set:
                    conn.commit()  # 同号同运单、同端、同板集合：返回原回执
                    return (old["receipt_code"] or 200,
                            json.loads(old["receipt_json"] or "{}"))
                raise ApiError(409, f"消息编号在巡展内唯一：msg_id「{msg_id}」已用于运单#{old['waybill_id']}"
                                    f"/{END_ZH[old['end_side']]}/板集{json.loads(old['board_ids_json'])}；"
                                    f"同号重送必须同运单、同端、同板集合，改内容一律拒绝")
            planned = {r["board_id"] for r in conn.execute(
                "SELECT board_id FROM tour_waybill_boards WHERE waybill_id=?", (wid,)).fetchall()}
            off = [b for b in boards if b not in planned]
            if off:
                raise ApiError(409, f"板 {off} 不在运单#{wid} 的计划清单内，清单外的板不能上报")
            for bid in boards:
                if not conn.execute("SELECT 1 FROM boards WHERE id=?", (bid,)).fetchone():
                    raise ApiError(404, f"展板 #{bid} 不存在")
            now = time.time()
            mid = conn.execute(
                "INSERT INTO tour_scan_messages(tour_id,msg_id,waybill_id,end_side,board_ids_json,"
                "board_count,request_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (tid, msg_id, wid, end, json.dumps(boards), len(boards), req, now)).lastrowid
            for bid in boards:
                conn.execute(
                    "INSERT INTO tour_scan_hits(message_id,tour_id,waybill_id,end_side,board_id,created_at) "
                    "VALUES(?,?,?,?,?,?)", (mid, tid, wid, end, bid, now))
            opseq = record_op(conn, "TOUR_SCAN_MESSAGE", mid, req,
                              {"tour_id": tid, "waybill_id": wid, "msg_id": msg_id,
                               "end": end, "boards": boards})
            settlements = []
            for bid in boards:
                rep = reconcile_board(conn, bid)
                settlements.append({"board_id": bid,
                                    "newly_confirmed": rep["confirmed"],
                                    "newly_blocked": rep["blocked"],
                                    "effects": rep["effects"],
                                    "tour_state": board_tour_summary(conn, bid)})
            mrow = conn.execute("SELECT * FROM tour_scan_messages WHERE id=?", (mid,)).fetchone()
            obj = {"idempotent": False, "op_seq": opseq,
                   "message": tour_message_json(conn, mrow),
                   "settlements": settlements, "tour": tour_json(conn, tid)}
            conn.execute("UPDATE tour_scan_messages SET receipt_code=200,receipt_json=? WHERE id=?",
                         (json.dumps(obj, ensure_ascii=False), mid))
            conn.commit()
            return 200, obj
        except ApiError:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---- 教室起运板无扫描单独撤出 ----
def act_withdraw_tour_board(tid, bid, body):
    req = (body or {}).get("request_id")
    if req is not None and not isinstance(req, str):
        raise ApiError(400, "request_id 必须是字符串")
    with LOCK:
        conn = db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            t = conn.execute("SELECT id,code FROM tours WHERE id=?", (tid,)).fetchone()
            if not t:
                raise ApiError(404, "巡展单不存在")
            tb = tour_member(conn, tid, bid)
            if not tb:
                raise ApiError(404, f"巡展单#{tid} 名单中没有展板 #{bid}")
            b = conn.execute("SELECT code FROM boards WHERE id=?", (bid,)).fetchone()
            if tb["role"] != T_ROLE_CLASS:
                raise ApiError(409, f"展板「{b['code']}」是在外接棒板，不能按教室起运板撤出；"
                                    f"请通过接棒/回校运单确认办理")
            if tb["state"] == M_WITHDRAWN:
                conn.commit()
                return 200, {"idempotent": True, "withdrawn": True, "tour_id": tid, "board_id": bid,
                             "tour": tour_json(conn, tid)}
            scan_n = conn.execute(
                "SELECT COUNT(*) n FROM tour_scan_hits WHERE tour_id=? AND board_id=?",
                (tid, bid)).fetchone()["n"]
            if scan_n > 0:
                msgs = [r["msg_id"] for r in conn.execute(
                    "SELECT DISTINCT m.msg_id FROM tour_scan_hits h JOIN tour_scan_messages m ON m.id=h.message_id "
                    "WHERE h.tour_id=? AND h.board_id=? ORDER BY m.id", (tid, bid)).fetchall()]
                raise ApiError(409, f"展板「{b['code']}」在本单已有 {scan_n} 条扫描命中"
                                    f"（消息 {msgs[:5]}），不能撤出；请补齐两端扫描并按运单确认交接")
            now = time.time()
            conn.execute("UPDATE tour_boards SET state=? WHERE id=?", (M_WITHDRAWN, tb["id"]))
            occ = active_occupancy(conn, bid)
            if occ:
                conn.execute(
                    "UPDATE tour_occupancies SET state='RELEASED', released_at=?, reason='MANUAL_WITHDRAW' "
                    "WHERE id=?", (now, occ["id"]))
            for row in conn.execute(
                    "SELECT * FROM tour_waybill_boards WHERE tour_id=? AND board_id=? "
                    "AND confirm_state=?", (tid, bid, WB_PENDING)).fetchall():
                mark_blocked(conn, row, "BOARD_WITHDRAWN", {"tour_id": tid})
            reconcile_board(conn, bid)
            opseq = record_op(conn, "TOUR_BOARD_WITHDRAWN", f"{tid}:{bid}", req,
                              {"tour_id": tid, "board_id": bid, "board_code": b["code"]})
            add_tour_event(conn, tid, bid, "TOUR_BOARD_WITHDRAWN",
                           {"board_code": b["code"], "op_seq": opseq})
            conn.commit()
            return 200, {"idempotent": False, "withdrawn": True, "op_seq": opseq,
                         "tour_id": tid, "board_id": bid,
                         "board": board_json(conn, bid), "tour": tour_json(conn, tid)}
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
                if path == "/scraps":
                    code, obj = act_list_scraps()
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/scraps/(\d+)", path)
                if m:
                    code, obj = act_get_scrap(int(m.group(1)))
                    return send_json(self, code, obj)
                if path == "/kits":
                    code, obj = act_list_kits()
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/kits/(\d+)", path)
                if m:
                    code, obj = act_get_kit(int(m.group(1)))
                    return send_json(self, code, obj)
                if path == "/ops":
                    code, obj = act_list_ops()
                    return send_json(self, code, obj)
                if path == "/boards":
                    code, obj = act_list_boards()
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/boards/(\d+)", path)
                if m:
                    code, obj = act_get_board(int(m.group(1)))
                    return send_json(self, code, obj)
                if path == "/tours":
                    code, obj = act_list_tours()
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/tours/(\d+)", path)
                if m:
                    code, obj = act_get_tour(int(m.group(1)))
                    return send_json(self, code, obj)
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
                if path in ("/scraps/register", "/scraps"):
                    code, obj = act_register_scrap(body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/scraps/(\d+)/(?:damage|report)", path)
                if m:
                    code, obj = act_scrap_damage(int(m.group(1)), body)
                    return send_json(self, code, obj)
                if path == "/kits":
                    code, obj = act_create_kit_batch(body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/kits/(\d+)/pieces/(\d+)/(?:pick|confirm)", path)
                if m:
                    code, obj = act_pick_piece(int(m.group(1)), int(m.group(2)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/kits/(\d+)/(?:distribute|issue)", path)
                if m:
                    code, obj = act_distribute_kit(int(m.group(1)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/kits/(\d+)/replenish", path)
                if m:
                    code, obj = act_replenish_kit(int(m.group(1)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/kits/(\d+)/recall", path)
                if m:
                    code, obj = act_recall_kit(int(m.group(1)), body)
                    return send_json(self, code, obj)
                if path == "/boards":
                    code, obj = act_create_board(body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/boards/(\d+)/hang", path)
                if m:
                    code, obj = act_hang_board(int(m.group(1)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/boards/(\d+)/withdraw", path)
                if m:
                    code, obj = act_withdraw_board(int(m.group(1)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/boards/(\d+)/paste", path)
                if m:
                    code, obj = act_paste_piece(int(m.group(1)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/boards/(\d+)/move", path)
                if m:
                    code, obj = act_move_layers(int(m.group(1)), body)
                    return send_json(self, code, obj)
                if path == "/tours":
                    code, obj = act_create_tour(body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/tours/(\d+)/waybills", path)
                if m:
                    code, obj = act_create_waybill(int(m.group(1)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/tours/(\d+)/waybills/(\d+)/scans", path)
                if m:
                    code, obj = act_upload_scans(int(m.group(1)), int(m.group(2)), body)
                    return send_json(self, code, obj)
                m = re.fullmatch(r"/tours/(\d+)/boards/(\d+)/withdraw", path)
                if m:
                    code, obj = act_withdraw_tour_board(int(m.group(1)), int(m.group(2)), body)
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
    reconcile_all()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"剪裁单后端已启动: http://{args.host}:{args.port}  (db={args.db})")
    print("剪裁路由: POST /papers | GET /papers/{id} | POST /papers/{id}/sheets | "
          "POST /papers/{id}/restrictions | GET /papers/{id}/events | "
          "GET /sheets/{id} | POST /sheets/{id}/steps/{seq}/confirm")
    print("余料配套: POST /scraps/register | GET /scraps | GET /scraps/{id} | "
          "POST /scraps/{id}/damage | POST /kits | GET /kits | GET /kits/{id} | "
          "POST /kits/{id}/pieces/{ord}/pick | POST /kits/{id}/distribute | "
          "POST /kits/{id}/replenish | POST /kits/{id}/recall | GET /ops")
    print("展板叠贴: POST /boards | GET /boards | GET /boards/{id} | "
          "POST /boards/{id}/paste | POST /boards/{id}/move | "
          "POST /boards/{id}/hang | POST /boards/{id}/withdraw")
    print("巡展交接: POST /tours | GET /tours | GET /tours/{id} | "
          "POST /tours/{id}/waybills | POST /tours/{id}/waybills/{wid}/scans | "
          "POST /tours/{id}/boards/{bid}/withdraw")
    srv.serve_forever()


if __name__ == "__main__":
    main()
