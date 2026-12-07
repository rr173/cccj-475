#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
余料配套发放 · 本机 HTTP 走通示例（自起自停 server.py，仅用标准库）

场景（12×10 样板，五刀共五块余料，颜色各异）：
- 老师按原剪裁单+步骤号登记实际收回的余料与颜色；其中第一刀先在剪裁单#1确认，
  随后新剪裁单#2 取代#1 —— 被取代旧单上已确认的刀仍可登记，且每刀只入库一次。
- 提交一批 6 套有顺序的套料申请（含学员名、颜色、共边格形、允许直角旋转）：
  系统一次为最多的整套申请预约不相交落点，同数时优先名单靠前申请；
  金色单格片在库无同色余料 → 进入未配齐名单且不占料。
- 实取一片“左上桥”红多米诺后，红色 H 形余料被拆成多个共边碎片，
  另一套阿华预约的底部红多米诺仍完好地位于大碎片上，可继续实取。
- 阿琳的紫色 L 片被报污损：未取落点取消、完好格释放；请求补齐 →
  求解器在同块 2×3 紫料上找到避开坏格的新落点，实取后发放。
- 阿芳的绿色长条已实取并发放后补登污损 → 套料标记待召回并指出受影响片。
- 重启服务（同一 db 文件）后，凭套料单仍可查看各片来源、状态与发放/召回结果。

运行：python3 scrap_demo.py
测试：python3 test_scrapkit.py   （或 python3 -m unittest -v test_scrapkit）
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8792

# 12 行 × 10 列；K=保留纸，.=这一刀会被剪下的去除区（即登记的余料形状）
FIXTURE_GRID = [
    "KKKKKKKKKK",  # r0
    "KKKKKKKKKK",  # r1
    "KKK...KKKK",  # r2  红 H 形上横（R）
    "KKKK.KKKKK",  # r3  红 H 形中桥
    "KKK...KKKK",  # r4  红 H 形下横
    "KKKKKK..KK",  # r5  赭石横多米诺（D）
    "K..KKKKKKK",  # r6  靛蓝 2×2 上排（B）
    "K..KK....K",  # r7  靛蓝下排 + 草绿长条（G, c5~8）
    "KKKKKKKKKK",  # r8  间隔行
    "KKK...KKKK",  # r9  藤紫 2×3 上排（P）
    "KKK...KKKK",  # r10 藤紫 2×3 下排
    "KKKKKKKKKK",  # r11
]

LOT_SHAPES = {
    "red":   {"color": "朱红", "cells": [(2, 3), (2, 4), (2, 5), (3, 4),
                                          (4, 3), (4, 4), (4, 5)]},
    "ochre": {"color": "赭石", "cells": [(5, 6), (5, 7)]},
    "blue":  {"color": "靛蓝", "cells": [(6, 1), (6, 2), (7, 1), (7, 2)]},
    "green": {"color": "草绿", "cells": [(7, 5), (7, 6), (7, 7), (7, 8)]},
    "purple": {"color": "藤紫", "cells": [(9, 3), (9, 4), (9, 5),
                                          (10, 3), (10, 4), (10, 5)]},
}

# 常用片形（需求坐标，系统会归一化后再旋转/平移）
DOM = {"cells": [[0, 0], [0, 1]], "rotations": [0, 90]}
L3 = {"cells": [[0, 0], [1, 0], [1, 1]], "rotations": [0, 90, 180, 270]}
SQ4 = {"cells": [[0, 0], [0, 1], [1, 0], [1, 1]], "rotations": [0]}
LINE4 = {"cells": [[0, 0], [0, 1], [0, 2], [0, 3]], "rotations": [0, 90]}
ONE = {"cells": [[0, 0]], "rotations": [0]}


def find_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def launch(db_path, port=None):
    port = port or find_free_port()
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py"),
         "--port", str(port), "--db", db_path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            call(base, "GET", "/health")
            return proc, base
        except Exception:
            time.sleep(0.1)
    proc.terminate()
    raise RuntimeError("server 启动失败")


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def call(base, method, path, body=None):
    """不做断言的 HTTP 调用，返回 (code, payload)。"""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    r = urllib.request.Request(base + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def req(base, method, path, body=None, expect=(200,)):
    code, payload = call(base, method, path, body)
    assert code in expect, f"{method} {path} -> {code}（期望 {expect}）：{payload}"
    return code, payload


def bootstrap(base):
    """建纸 → 剪裁单#1 只确认第一刀（红 H）→ 新单#2 取代旧单并确认其余四刀 →
    按 (剪裁单, 步骤号) 登记五块余料。返回各余料 JSON 与来源映射。"""
    _c, paper = req(base, "POST", "/papers", {
        "name": "拼贴余料窗花", "width": 10, "height": 12, "grid": FIXTURE_GRID,
        "initial_clamps": [{"side": "N", "a": 0, "b": 2}]}, expect=(201,))
    pid = paper["id"]
    _c, sheet1 = req(base, "POST", f"/papers/{pid}/sheets", {}, expect=(201,))
    _c, out = req(base, "POST", f"/sheets/{sheet1['id']}/steps/1/confirm",
                  {"expected_version": paper["version"]})
    version = out["paper"]["version"]
    _c, sheet2 = req(base, "POST", f"/papers/{pid}/sheets", {}, expect=(201,))
    assert sheet2["id"] != sheet1["id"], "新剪裁单应取代旧单"
    _c, sd = req(base, "GET", f"/sheets/{sheet2['id']}")
    for st in sd["steps"]:
        if st["status"] == "CONFIRMED":
            continue
        _c, out = req(base, "POST",
                      f"/sheets/{sheet2['id']}/steps/{st['seq']}/confirm",
                      {"expected_version": version})
        version = out["paper"]["version"]
    regs, lots = [], {}
    for sheet in (sheet1, sheet2):
        _c, sd = req(base, "GET", f"/sheets/{sheet['id']}")
        for st in sd["steps"]:
            if st["type"] != "CUT" or st["status"] != "CONFIRMED":
                continue
            cells = {tuple(x) for x in st["canonical"]["cells"]}
            for key, spec in LOT_SHAPES.items():
                if cells == {tuple(x) for x in spec["cells"]}:
                    regs.append((key, sheet["id"], st["seq"], spec["color"]))
    assert len(regs) == 5, f"应映射到五刀，实际 {regs}"
    for key, sheet_id, seq, color in regs:
        _c, out = req(base, "POST", "/scraps/register",
                      {"sheet_id": sheet_id, "seq": seq, "color": color}, expect=(201,))
        lots[key] = out["scrap"]
    return {"pid": pid, "lots": lots, "regs": regs,
            "sheet1": sheet1["id"], "sheet2": sheet2["id"]}


def fragment_brief(scrap):
    lines = []
    for i, f in enumerate(scrap["fragments"], 1):
        marks = []
        for q in f["cells"]:
            tag = "坏" if q["bad"] else ("约" if q["state"] == "RESERVED" else "·")
            marks.append(f"({q['r']},{q['c']}){tag}")
        lines.append(f"      碎片{i}({f['size']}格, 预约{f['reserved_cells']}/坏{f['bad_cells']}): "
                     + " ".join(marks))
    return "\n".join(lines)


def main():
    work = tempfile.mkdtemp(prefix="paperclip_scrap_demo_")
    db_path = os.path.join(work, "scrap.db")
    proc, base = launch(db_path, PORT)
    try:
        print("=" * 78)
        print("纸艺教室 · 窗花余料配套发放演示（登记 → 整套配料 → 实取拆分 → 报坏补配/召回）")
        print("=" * 78)

        print("\n[1] 建纸、出剪裁单；第一刀在旧单#1确认后，新单#2 取代旧单并剪完其余四刀")
        ctx = bootstrap(base)
        for key, sid, seq, color in ctx["regs"]:
            sc = ctx["lots"][key]
            print(f"      余料#{sc['id']} {color:<3} {len(sc['cells'])}格 "
                  f"← 剪裁单#{sid} 步骤{seq}（原单状态 {sc['source']['sheet_status']}，"
                  f"步骤 {sc['source']['step_status']}）")
        assert ctx["lots"]["red"]["source"]["sheet_id"] == ctx["sheet1"] and \
               ctx["lots"]["red"]["source"]["sheet_status"] == "SUPERSEDED", \
            "红料应来自已被取代的剪裁单#1"
        print("      ✔ 被取代旧单上已确认的刀同样可以登记；形状/位置沿用该刀基准坐标")

        print("\n[2] 每刀只入库一次：重复登记红料（同 剪裁单+步骤号）幂等返回")
        red_src = ctx["lots"]["red"]["source"]
        code, out = req(base, "POST", "/scraps/register",
                        {"sheet_id": red_src["sheet_id"], "seq": red_src["seq"],
                         "color": "朱红"}, expect=(200,))
        assert out["idempotent"] is True
        _c, lst = req(base, "GET", "/scraps")
        assert len(lst["scraps"]) == 5
        print(f"      重复登记返回 idempotent={out['idempotent']}，库中仍为 {len(lst['scraps'])} 块余料")

        print("\n[3] 提交第一批有序申请（6 套，最多 8；每套最多 4 片）")
        batch = {
            "request_id": "demo-batch-1",
            "items": [
                {"recipient": "学员·阿明", "pieces": [
                    {"color": "朱红", **DOM}, {"color": "靛蓝", **SQ4}]},
                {"recipient": "学员·阿华", "pieces": [{"color": "朱红", **DOM}]},
                {"recipient": "学员·阿芳", "pieces": [{"color": "草绿", **LINE4}]},
                {"recipient": "学员·阿强", "pieces": [{"color": "赭石",
                                                        "cells": DOM["cells"], "rotations": [0]}]},
                {"recipient": "学员·阿琳", "pieces": [{"color": "藤紫", **L3}]},
                {"recipient": "学员·阿珍", "pieces": [{"color": "金色", **ONE}]},
            ],
        }
        _c, b1 = req(base, "POST", "/kits", batch, expect=(201,))
        print(f"      批次#{b1['batch_id']}：申请 {b1['item_count']} 套，"
              f"整套配齐 {b1['allocated_count']} 套；办理顺序 op#{b1['op_seq']}")
        for a in b1["allocated"]:
            srcs = []
            for p in a["pieces"]:
                pl = p["current_placement"]
                srcs.append(f"{p['color']}片→余料#{pl['source']['scrap_id']}"
                            f" 旋{pl['rotation']}° 平移{pl['translation']} 格{pl['cells']}")
            print(f"      ✔ {a['recipient']}（套料单#{a['kit_id']}，名单序{a['ord']}）：")
            for s in srcs:
                print(f"          {s}")
        for u in b1["unmatched"]:
            print(f"      ✘ 未配齐 {u['recipient']}（申请序{u['ord']}，套料单#{u['kit_id']}）：{u['reason']}")
        assert b1["allocated_count"] == 5
        assert [a["ord"] for a in b1["allocated"]] == [0, 1, 2, 3, 4]
        assert len(b1["unmatched"]) == 1 and b1["unmatched"][0]["ord"] == 5

        kits = {k["ord"]: k for k in b1["kits"]}
        kid_ming = kits[0]["id"]   # 阿明：红 DOM + 蓝方
        kid_hua = kits[1]["id"]    # 阿华：红 DOM（底部）
        kid_fang = kits[2]["id"]   # 阿芳：绿长条
        kid_qiang = kits[3]["id"]  # 阿强：赭多米诺
        kid_lin = kits[4]["id"]    # 阿琳：紫 L

        print("\n[4] 按片实取：先取阿明的红多米诺（落在红 H 左上横，是拆分关键刀）")
        _c, pk = req(base, "POST", f"/kits/{kid_ming}/pieces/0/pick",
                     {"request_id": "pick-ming-red-1"})
        print(f"      阿明红片实取 op#{pk['op_seq']}；阿明套状态={pk['kit']['status']}（蓝片仍待取）")
        _c, red = req(base, "GET", f"/scraps/{ctx['lots']['red']['id']}")
        print(f"      红料#{red['id']} 实取后碎片（PICKED 格已出库，不再计入碎片）：")
        print(fragment_brief(red))
        assert len(red["fragments"]) >= 2, "取走红桥/左上格后红料应拆成多个共边碎片"
        hua_pl = kits[1]["pieces"][0]["current_placement"]
        hua_cells = {tuple(c) for c in hua_pl["cells"]}
        host = [f for f in red["fragments"]
                if hua_cells <= {(q["r"], q["c"]) for q in f["cells"]}]
        assert host, "阿华的预约落点应完整落在某个剩余碎片上"
        reserved_marks = {(q["r"], q["c"]): q for q in host[0]["cells"]
                          if q["state"] == "RESERVED"}
        assert all((r, c) in reserved_marks and
                   reserved_marks[(r, c)]["reservation"]["kit_id"] == kid_hua
                   for r, c in hua_cells)
        print(f"      ✔ 阿华预约的 {sorted(hua_cells)} 仍完好位于碎片"
              f"（预约标记 kit#{kid_hua}），可在该碎片上继续办理")

        print("      重送同一取料确认（相同 request_id）：幂等，不重复耗用")
        _c, replay = req(base, "POST", f"/kits/{kid_ming}/pieces/0/pick",
                         {"request_id": "pick-ming-red-1"})
        assert replay["idempotent"] is True
        _c, red2 = req(base, "GET", f"/scraps/{ctx['lots']['red']['id']}")
        assert red2["counts"]["picked"] == 2, red2["counts"]
        print(f"      幂等返回 idempotent=True；红料实取格数仍为 {red2['counts']['picked']}")

        print("      取齐阿明蓝方片 → 阿明整套 READY → 发放；再取阿华红片并发放")
        _c, pk = req(base, "POST", f"/kits/{kid_ming}/pieces/1/pick", {})
        assert pk["kit"]["status"] == "READY"
        _c, dist = req(base, "POST", f"/kits/{kid_ming}/distribute", {})
        assert dist["kit"]["status"] == "DISTRIBUTED"
        _c, pk2 = req(base, "POST", f"/kits/{kid_hua}/pieces/0/pick",
                      {"request_id": "pick-hua-red"})
        assert pk2["kit"]["status"] == "READY"
        _c, _d = req(base, "POST", f"/kits/{kid_hua}/distribute", {})
        print("      ✔ 阿明、阿华两套均已发放")

        print("\n[5] 报污损（一）：阿琳的紫 L 片尚未实取， damage 命中其预约格")
        lin_pl = kits[4]["pieces"][0]["current_placement"]
        dmg_cell = lin_pl["cells"][0]
        _c, dm = req(base, "POST", f"/scraps/{ctx['lots']['purple']['id']}/damage",
                     {"cells": [dmg_cell], "note": "拼贴前发现一角污损",
                      "request_id": "damage-lin-1"})
        act = dm["affected"][0]
        print(f"      污损格 {dmg_cell} → 处理动作 {act['action']}，"
              f"释放完好格 {act['released_cells']}")
        assert act["action"] == "PLACEMENT_CANCELLED" and act["kit_id"] == kid_lin
        _c, lin = req(base, "GET", f"/kits/{kid_lin}")
        assert lin["pieces"][0]["status"] == "CANCELLED" and lin["missing_pieces"] == [0]
        _c, purp = req(base, "GET", f"/scraps/{ctx['lots']['purple']['id']}")
        assert purp["counts"]["bad"] == 1 and purp["counts"]["reserved"] == 0
        print(f"      套料单#{kid_lin} 第0片状态=CANCELLED，缺片={lin['missing_pieces']}；"
              f"紫料坏格={purp['counts']['bad']}、预约格={purp['counts']['reserved']}")

        print("      阿琳请求补齐缺片：有解才一并预约新落点")
        _c, rp = req(base, "POST", f"/kits/{kid_lin}/replenish",
                    {"request_id": "replenish-lin-1"})
        assert rp["changed"] is True
        new_pl = rp["new_placements"][0]["placement"]
        print(f"      新落点：余料#{new_pl['source']['scrap_id']} 旋{new_pl['rotation']}° "
              f"平移{new_pl['translation']} 格{new_pl['cells']}（已避开坏格 {dmg_cell}）")
        assert tuple(dmg_cell) not in {tuple(c) for c in new_pl["cells"]}
        _c, pk = req(base, "POST", f"/kits/{kid_lin}/pieces/0/pick",
                     {"request_id": "pick-lin-new"})
        assert pk["kit"]["status"] == "READY"
        _c, _d = req(base, "POST", f"/kits/{kid_lin}/distribute", {})
        print("      ✔ 补配片实取齐全，阿琳套料已发放（旧落点/取消记录仍在套料单可查）")

        print("\n[6] 报污损（二）：阿芳的草绿长条已实取且已发放，补登中间格污损")
        fang_pl = kits[2]["pieces"][0]["current_placement"]
        _c, pk = req(base, "POST", f"/kits/{kid_fang}/pieces/0/pick",
                     {"request_id": "pick-fang-green"})
        assert pk["kit"]["status"] == "READY"
        _c, _d = req(base, "POST", f"/kits/{kid_fang}/distribute",
                     {"request_id": "dist-fang"})
        hit = fang_pl["cells"][1]
        _c, dm2 = req(base, "POST", f"/scraps/{ctx['lots']['green']['id']}/damage",
                      {"cells": [hit], "note": "发放后学员反馈该格有污损"})
        assert dm2["affected"][0]["action"] == "KIT_RECALL"
        _c, fang = req(base, "GET", f"/kits/{kid_fang}")
        print(f"      套料单#{kid_fang}（{fang['recipient']}）状态={fang['status']}；"
              f"受影响片={fang['affected_pieces']}；召回记录={json.dumps(fang['recall'], ensure_ascii=False)}")
        assert fang["status"] == "RECALL_PENDING" and fang["affected_pieces"] == [0]
        assert fang["recall"]["affected"][0]["piece_ord"] == 0
        _c, rc = req(base, "POST", f"/kits/{kid_fang}/recall", {})
        assert rc["kit"]["status"] == "RECALLED"
        print("      ✔ 已确认召回（RECALLED）；其他套料的有效落点与实取记录未受影响")

        print("\n[7] 全局一致办理顺序台账（最近 12 条 ops）")
        _c, ops = req(base, "GET", "/ops")
        for e in ops["ops"][-12:]:
            print(f"      op#{e['seq']:>3} {e['kind']:<26} ref={e['ref']}")
        assert [e["seq"] for e in ops["ops"]] == sorted(e["seq"] for e in ops["ops"])

        print("\n[8] 重启服务（沿用同一 db 文件）：凭套料单核对来源/状态/发放结果")
        stop(proc)
        proc, base = launch(db_path, PORT)
        _c, k_all = req(base, "GET", "/kits")
        by_id = {k["id"]: k for k in k_all["kits"]}
        assert by_id[kid_ming]["status"] == "DISTRIBUTED"
        assert by_id[kid_hua]["status"] == "DISTRIBUTED"
        assert by_id[kid_lin]["status"] == "DISTRIBUTED"
        assert by_id[kid_fang]["status"] == "RECALLED"
        ming = by_id[kid_ming]
        src_red = ming["pieces"][0]["current_placement"]["source"]
        src_blue = ming["pieces"][1]["current_placement"]["source"]
        print(f"      阿明套料#{kid_ming} 重启后状态={ming['status']}；"
              f"红片来源 剪裁单#{src_red['sheet_id']} 步骤{src_red['seq']}/余料#{src_red['scrap_id']}，"
              f"蓝片来源 余料#{src_blue['scrap_id']}")
        _c, sc_list = req(base, "GET", "/scraps")
        assert len(sc_list["scraps"]) == 5
        print(f"      余料库重启后仍为 {len(sc_list['scraps'])} 块，碎片/预约/坏格标记保留")
        print("      ✔ 重启后套料单可完整查看各片来源、当前状态与发放/召回结果")

        print("\n" + "=" * 78)
        print("示例完成：整套配料（含顺序优先/未配齐名单）、实取拆分、幂等取料、")
        print("报坏取消+补配、已发报坏召回、重启持久化均已走通。")
        print("运行自动化测试：python3 test_scrapkit.py")
        print("=" * 78)
    finally:
        stop(proc)


if __name__ == "__main__":
    main()
