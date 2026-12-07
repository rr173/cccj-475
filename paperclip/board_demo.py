#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
展板叠贴返修 · 本机 HTTP 走通示例（自起自停 server.py，仅用标准库）

场景（沿用 scrap_demo 的 12×10 剪纸样板与五块余料，另建 4 块 6×6 展板 甲/乙/丙/丁）：
1. 用已发放套料单里“实际交付的纸片”首次贴板：
   - 套料单 K1：朱红多米诺（原余料基准格 (2,3)(2,4)）+ 靛蓝 2×2（(6,1)(6,2)(7,1)(7,2)）；
     红片旋 0° 贴到甲板 (1,1)，蓝方旋 0° 贴到同一左上角 → (1,1)(1,2) 形成两层叠贴。
   - 甲板挂展；挂展中任何贴入/移贴都被 409 拒绝。
2. 返修移贴（本示例的核心动作）：把甲板上 {(1,1),(1,2)} 这一组共边格、每格揭 2 层
   （即把叠贴的红底+蓝面整叠连续揭下），顺时针旋 90°，以外接框左上角 (1,1) 移到乙板：
   横多米诺旋成竖条，来源 (1,1)→乙(1,1)、(1,2)→乙(2,1)；每层保持原底→顶顺序；
   蓝方未被选走的下排两格留在甲板 —— 同一片纸被“分开”，但每格纸层身份不丢。
3. 甲板只剩完好的蓝方下排，重新挂展并保持挂展；对越界/超层数/不连通/同板移贴等
   非法移贴逐一验证整次拒绝、不留半次移贴。
4. 补登原料污损：朱红基准格 (2,3) 正是已移到乙板 (1,1) 最底层、被蓝层盖住的那一格
   → 报坏响应精确给出乙板当前格位与受影响层（从底数第 1、共 2 层）；污损跟着实物走，
   乙板（未挂展隔离板）标记不可挂展，甲板仍挂展不受影响；套料单 K1 的召回记录照常生成。
5. 再在丙板用藤紫 L + 草绿长条叠贴后挂展；补登藤紫 (9,3)（丙板 (1,1) 被绿条盖住的
   底层）→ 丙板挂展中被同一事务自动转为“待撤展”；确认撤回后，把含污损的叠贴组
   旋 90° 移到乙板隔离；丙板只剩全部完好的三层 → 重新申请挂展成功，即使同套料 K3
   的其他材料仍带污损且召回在途。
6. 乙板上第一批红/蓝叠贴再旋 180° 二次移到丁板（纸片再次旋转/换位）；重送最早的
   移贴与贴入 request_id → 返回原回执（原凭证号/原映射），即使纸层后来又移过。
7. 重启同一 db：按板仍可查到每格从底到顶的纸层、原余料编号、基准格位与污损状态，
   以及各板挂展/待撤展/隔离状态；幂等重放依然返回原回执。

运行：python3 board_demo.py
测试：python3 test_boards.py
"""
import json
import os
import tempfile

import scrap_demo as sd

HERE = os.path.dirname(os.path.abspath(__file__))

DOM = {"cells": [[0, 0], [0, 1]], "rotations": [0, 90]}
SQ4 = {"cells": [[0, 0], [0, 1], [1, 0], [1, 1]], "rotations": [0]}
L3 = {"cells": [[0, 0], [1, 0], [1, 1]], "rotations": [0, 90, 180, 270]}
LINE4 = {"cells": [[0, 0], [0, 1], [0, 2], [0, 3]], "rotations": [0, 90]}


def must_call(base, method, path, body=None, expect=(200,)):
    code, payload = sd.call(base, method, path, body)
    assert code in expect, f"{method} {path} -> {code}（期望 {expect}）：{json.dumps(payload, ensure_ascii=False)}"
    return code, payload


def expect_reject(base, method, path, body, code, fragment=None):
    got, payload = sd.call(base, method, path, body)
    assert got == code, f"{method} {path} 期望 {code}，实际 {got}：{payload}"
    if fragment:
        assert fragment in payload.get("error", ""), f"错误信息应含 {fragment!r}：{payload}"
    return payload


def layer_line(ly):
    bad = "污损" if ly["bad"] else "完好"
    return (f"L#{ly['layer_id']} 余料#{ly['scrap_id']}({ly['scrap_color']}) "
            f"基准{ly['base_cell']} [{bad}] 套K{ly['kit_id']}片{ly['piece_ord']} "
            f"底{ly['from_bottom']}/顶{ly['from_top']}")


def print_board(base, bid, title):
    _c, b = must_call(base, "GET", f"/boards/{bid}")
    print(f"      ┌─ 展板#{b['id']}「{b['code']}」{b['width']}×{b['height']} "
          f"状态={b['status_zh']}({b['status']}) 可挂展={b['can_hang']} "
          f"格位={b['counts']['occupied_cells']} 纸层={b['counts']['layers']} "
          f"污损层={b['counts']['bad_layers']}")
    print(f"      │  速览（·空 数字=叠层高度 !=污损）：")
    for row in b["grid_view"]:
        print(f"      │    {row}")
    for cell in b["cells"]:
        print(f"      │  格 ({cell['r']},{cell['c']}) 从底到顶：")
        for ly in cell["layers"]:
            print(f"      │    {layer_line(ly)}")
    print(f"      └─ {title}")
    return b


def submit_pick_distribute(base, items, request_id):
    _c, batch = must_call(base, "POST", "/kits",
                          {"request_id": request_id, "items": items}, expect=(201,))
    kits = {k["ord"]: k for k in batch["kits"]}
    for a in batch["allocated"]:
        kid = a["kit_id"]
        for p in a["pieces"]:
            must_call(base, "POST", f"/kits/{kid}/pieces/{p['ord']}/pick",
                      {"request_id": f"{request_id}-pick-k{kid}-p{p['ord']}"})
        must_call(base, "POST", f"/kits/{kid}/distribute",
                  {"request_id": f"{request_id}-dist-k{kid}"})
    return batch


def main():
    work = tempfile.mkdtemp(prefix="paperclip_board_demo_")
    db_path = os.path.join(work, "board.db")
    proc, base = sd.launch(db_path)
    port = int(base.rsplit(":", 1)[1])
    try:
        print("=" * 86)
        print("纸艺教室 · 展板叠贴返修 HTTP 演示（首次贴入 → 揭层旋转移贴 → 补登污损 → 挂展/撤展/隔离）")
        print("=" * 86)

        print("\n[0] 复用余料配套夹具：建 12×10 窗花、确认剪裁刀、登记五块原余料并发放套料")
        ctx = sd.bootstrap(base)
        red_id = ctx["lots"]["red"]["id"]
        blue_id = ctx["lots"]["blue"]["id"]
        purple_id = ctx["lots"]["purple"]["id"]
        green_id = ctx["lots"]["green"]["id"]
        print(f"      原余料：朱红#{red_id} 靛蓝#{blue_id} 藤紫#{purple_id} 草绿#{green_id}")

        print("\n[1] 登记四块固定格面展板（新板为空）：甲=甲板 乙=隔离/中转 丙=作品板 丁=二次移板")
        boards = {}
        for code, w, h in (("甲", 6, 6), ("乙", 6, 6), ("丙", 6, 6), ("丁", 6, 6)):
            _c, out = must_call(base, "POST", "/boards",
                                {"code": code, "name": f"{code}板", "width": w, "height": h},
                                expect=(201,))
            boards[code] = out["board"]["id"]
        A, B, C, D = boards["甲"], boards["乙"], boards["丙"], boards["丁"]
        _c, lst = must_call(base, "GET", "/boards")
        print(f"      展板编号 {[(b['id'], b['code'], b['status']) for b in lst['boards']]}；"
              f"空板可挂展名单={lst['hangable_ids']}（空板不能挂展）")
        assert lst["hangable_ids"] == []

        print("\n[2] 第一批套料：K1=朱红多米诺+靛蓝2×2；实取、整套发放（实际交付纸片）")
        b1 = submit_pick_distribute(base, [
            {"recipient": "拼贴课·甲板作品", "pieces": [
                {"color": "朱红", **DOM}, {"color": "靛蓝", **SQ4}]}], "board-batch-1")
        K1 = b1["allocated"][0]["kit_id"]
        print(f"      套料单 K1=#{K1} 已发放；红片当前落点格={b1['kits'][0]['pieces'][0]['current_placement']['cells']}，"
              f"蓝片={b1['kits'][0]['pieces'][1]['current_placement']['cells']}")

        print("\n[3] 新贴（一）：朱红多米诺旋 0°，目标=旋转后外接框左上角 [1,1] → 甲板 (1,1)(1,2)")
        _c, p_red = must_call(base, "POST", f"/boards/{A}/paste", {
            "request_id": "paste-k1-red", "kit_id": K1, "piece_ord": 0,
            "rotation": 0, "position": [1, 1]}, expect=(201,))
        print(f"      贴入凭证 paste#{p_red['paste_id']} op#{p_red['op_seq']}；逐格映射：")
        for m in p_red["receipt"]["mapping"]:
            print(f"        原余料#{m['scrap_id']} 基准 {m['base_cell']} → 甲板格 {m['board_cell']} "
                  f"（layer L#{m['layer_id']}）")

        print("      新贴（二）：靛蓝 2×2 旋 0°，同一左上角 [1,1] → 与红片在 (1,1)(1,2) 叠成两层")
        _c, p_blue = must_call(base, "POST", f"/boards/{A}/paste", {
            "request_id": "paste-k1-blue", "kit_id": K1, "piece_ord": 1,
            "rotation": 0, "position": [1, 1]}, expect=(201,))
        print_board(base, A, "甲板：(1,1)/(1,2) 底=朱红层、顶=靛蓝层；(2,1)/(2,2) 只有蓝层")
        a_obj = p_blue["board"]
        assert a_obj["counts"]["layers"] == 6 and a_obj["counts"]["occupied_cells"] == 4
        stack_11 = next(c for c in a_obj["cells"] if c["r"] == 1 and c["c"] == 1)["layers"]
        assert [ly["scrap_id"] for ly in stack_11] == [red_id, blue_id]

        print("\n[4] 核心移贴（挂展前的返修编排）：甲板 {(1,1),(1,2)} 共边格组、每格从最上层揭 2 层")
        print("    （整叠揭下），顺时针旋 90°、外接框左上角 [1,1] → 乙板；横多米诺旋成竖条并保持底→顶顺序")
        _c, mv1 = must_call(base, "POST", f"/boards/{A}/move", {
            "request_id": "move-A-B-1", "target_board_id": B,
            "cells": [[1, 1], [1, 2]], "peel": [2, 2],
            "rotation": 90, "position": [1, 1]}, expect=(201,))
        r1 = mv1["receipt"]
        print(f"      移贴凭证 move#{r1['move_id']} op#{mv1['op_seq']}；映射：")
        for m in r1["mapping"]:
            print(f"        来源格 {m['src_cell']} 揭 {m['peel']} 层 "
                  f"layer_ids(底→顶)={m['layer_ids']} → 目标格 {m['dst_cell']}")
        assert [m["dst_cell"] for m in r1["mapping"]] == [[1, 1], [2, 1]]
        print_board(base, A, "甲板：红两片+蓝上排已移走，只剩蓝方下排 (2,1)(2,2) 两个单层")
        print_board(base, B, "乙板：(1,1)=[朱红基准(2,3) 底, 靛蓝(6,1) 顶]；"
                             "(2,1)=[朱红(2,4) 底, 靛蓝(6,2) 顶]，原上下顺序保持")
        b_obj = mv1["target_board"]
        s_b11 = next(c for c in b_obj["cells"] if c["r"] == 1 and c["c"] == 1)["layers"]
        assert [(ly["scrap_id"], ly["base_cell"]) for ly in s_b11] == [
            (red_id, [2, 3]), (blue_id, [6, 1])]
        a_obj2 = mv1["source_board"]
        assert {(c["r"], c["c"]) for c in a_obj2["cells"]} == {(2, 1), (2, 2)}
        print("      ✔ 靛蓝 2×2 被这一刀“分开”：上排随叠移到乙板，下排留在甲板；"
              "每个纸层仍带着原余料编号与基准格位")

        print("\n[5] 甲板剩余材料全部完好 → 申请挂展 HANGING；老师查到可挂展板名单含甲板")
        _c, h = must_call(base, "POST", f"/boards/{A}/hang", {"request_id": "hang-A-1"},
                          expect=(200,))
        assert h["board"]["status"] == "HANGING"
        _c, lst = must_call(base, "GET", "/boards")
        print(f"      挂展成功 op#{h['op_seq']}；当前可挂展/在展名单 hangable_ids={lst['hangable_ids']}")
        assert A in lst["hangable_ids"]
        _c, h2 = must_call(base, "POST", f"/boards/{A}/hang", {})
        assert h2["idempotent"] is True
        print("      重复挂展调用幂等返回 idempotent=True")

        print("\n[6] 挂展中的板不得改动纸层：重复贴同一片 / 发起移贴均 409，纸层不变")
        rej = expect_reject(base, "POST", f"/boards/{A}/paste",
                            {"request_id": "guard-paste", "kit_id": K1, "piece_ord": 0,
                             "rotation": 0, "position": [3, 3]}, 409, "挂展中")
        print(f"      重复贴入被拒：{rej['error']}")
        expect_reject(base, "POST", f"/boards/{A}/move", {
            "target_board_id": B, "cells": [[2, 1]], "peel": [1],
            "rotation": 0, "position": [0, 0]}, 409, "挂展中")
        _c, a_now = must_call(base, "GET", f"/boards/{A}")
        assert a_now["counts"]["layers"] == 2
        print("      移贴被拒且甲板仍为移贴后的 2 层蓝下排，无任何改动")

        print("\n[7] 非法移贴全部整次拒绝（乙板当前 4 层不变、ops 不新增移动）")
        _c, ops_before = must_call(base, "GET", "/ops")
        n_moves_before = sum(1 for e in ops_before["ops"] if e["kind"] == "BOARD_MOVED")
        expect_reject(base, "POST", f"/boards/{B}/move", {
            "target_board_id": C, "cells": [[1, 1]], "peel": [9],
            "rotation": 0, "position": [0, 0]}, 409, "取不到指定层")
        expect_reject(base, "POST", f"/boards/{B}/move", {
            "target_board_id": C, "cells": [[1, 1], [2, 1]], "peel": [1, 1],
            "rotation": 90, "position": [5, 5]}, 409, "越界")
        expect_reject(base, "POST", f"/boards/{B}/move", {
            "target_board_id": C, "cells": [[1, 1], [4, 1]], "peel": [1, 1],
            "rotation": 0, "position": [0, 0]}, 409, "共边相连")
        expect_reject(base, "POST", f"/boards/{B}/move", {
            "target_board_id": B, "cells": [[1, 1]], "peel": [1],
            "rotation": 0, "position": [0, 0]}, 400, "不同的板")
        _c, b_after_bad = must_call(base, "GET", f"/boards/{B}")
        _c, ops_after = must_call(base, "GET", "/ops")
        n_moves_after = sum(1 for e in ops_after["ops"] if e["kind"] == "BOARD_MOVED")
        assert b_after_bad["counts"]["layers"] == 4
        assert n_moves_after == n_moves_before == 1
        print(f"      ✔ 超层数/越界/不连通/同板均拒绝；乙板仍 {b_after_bad['counts']['layers']} 层，"
              f"BOARD_MOVED 台账仍为 {n_moves_after} 条（无半次移贴）")

        print("\n[8] 第二批套料：KP=藤紫 L、KG=草绿长条；在丙板叠贴（绿条旋 90° 成竖条）后挂展")
        b2 = submit_pick_distribute(base, [
            {"recipient": "拼贴课·丙作品", "pieces": [{"color": "藤紫", **L3}]},
            {"recipient": "拼贴课·绿条", "pieces": [{"color": "草绿", **LINE4}]}],
            "board-batch-2")
        KP = next(a["kit_id"] for a in b2["allocated"] if a["ord"] == 0)
        KG = next(a["kit_id"] for a in b2["allocated"] if a["ord"] == 1)
        print(f"      藤紫套料单 KP=#{KP}（落点 {b2['kits'][0]['pieces'][0]['current_placement']['cells']}）；"
              f"草绿套料单 KG=#{KG}")
        _c, p_purp = must_call(base, "POST", f"/boards/{C}/paste", {
            "request_id": "paste-kp-purple", "kit_id": KP, "piece_ord": 0,
            "rotation": 0, "position": [1, 1]}, expect=(201,))
        _c, p_green = must_call(base, "POST", f"/boards/{C}/paste", {
            "request_id": "paste-kg-green", "kit_id": KG, "piece_ord": 0,
            "rotation": 90, "position": [1, 1]}, expect=(201,))
        print_board(base, C, "丙板：紫 L 占 (1,1)(2,1)(2,2)；绿条旋90° 占 (1,1)~(4,1)；"
                             "(1,1)(2,1) 为紫底绿顶叠层")
        c_obj = p_green["board"]
        c11 = next(c for c in c_obj["cells"] if c["r"] == 1 and c["c"] == 1)["layers"]
        assert [(ly["scrap_id"], ly["base_cell"]) for ly in c11] == [
            (purple_id, [9, 3]), (green_id, [7, 5])]
        _c, hc = must_call(base, "POST", f"/boards/{C}/hang", {"request_id": "hang-C-1"})
        assert hc["board"]["status"] == "HANGING"
        print(f"      丙板挂展成功 op#{hc['op_seq']}（全板各层完好）")

        print("\n[9] 补登朱红原余料基准格 (2,3) 污损 —— 该格实物已随移贴在乙板 (1,1) 最底层、被蓝层盖住")
        _c, dm = must_call(base, "POST", f"/scraps/{red_id}/damage", {
            "cells": [[2, 3]], "note": "返修时发现原余料 (2,3) 一角污损（现被上层盖住）",
            "request_id": "damage-red-23"}, expect=(200,))
        print(f"      报坏 op#{dm['op_seq']}；既有套料召回联动 affected="
              f"{[a['action'] for a in dm['affected']]}")
        bi = dm["board_impacts"]
        assert len(bi) == 1 and bi[0]["board_id"] == B
        hit = bi[0]["hits"][0]
        print(f"      展板联动：板#{bi[0]['board_id']}「{bi[0]['code']}」"
              f"{bi[0]['status_before']}→{bi[0]['status_after']} "
              f"auto_withdrawn={bi[0]['auto_withdrawn']}")
        print(f"      受影响层：当前板格 {hit['cell']}，layer#{hit['layer_id']} "
              f"原余料#{hit['scrap_id']} 基准格 {hit['base_cell']}，"
              f"层位 从底{hit['pos_from_bottom']}/共{hit['stack_height']}（被盖住）")
        assert hit["cell"] == [1, 1] and hit["base_cell"] == [2, 3]
        assert hit["pos_from_bottom"] == 1 and hit["stack_height"] == 2
        assert bi[0]["status_after"] == "IDLE"  # 乙板本就未挂展，不触发自动撤展
        _c, b_obj2 = must_call(base, "GET", f"/boards/{B}")
        assert b_obj2["counts"]["bad_layers"] == 1 and b_obj2["can_hang"] is False
        _c, k1 = must_call(base, "GET", f"/kits/{K1}")
        assert k1["status"] == "RECALL_PENDING" and k1["recall"]["affected"]
        print(f"      ✔ 乙板标记不可挂展（污损隔离板）；套料单#{K1} 仍按原入口生成召回记录 "
              f"status={k1['status']}")
        _c, a_check = must_call(base, "GET", f"/boards/{A}")
        assert a_check["status"] == "HANGING" and a_check["counts"]["bad_layers"] == 0
        print("      ✔ 污损跟着实物走：仍挂展的甲板只含靛蓝下排，未被误伤、继续挂展")

        print("\n[10] 补登藤紫基准格 (9,3) 污损 —— 该层在挂展中的丙板 (1,1) 底层、被绿条盖住")
        _c, dm2 = must_call(base, "POST", f"/scraps/{purple_id}/damage", {
            "cells": [[9, 3]], "note": "丙板挂展后补登：紫 L 左上格污损",
            "request_id": "damage-purple-93"}, expect=(200,))
        bi2 = dm2["board_impacts"]
        assert len(bi2) == 1 and bi2[0]["board_id"] == C and bi2[0]["auto_withdrawn"] is True
        hit2 = bi2[0]["hits"][0]
        print(f"      展板联动：丙板 {bi2[0]['status_before']}→{bi2[0]['status_after']}（同事务自动待撤展）")
        print(f"      受影响层：丙板当前格 {hit2['cell']}，layer#{hit2['layer_id']} "
              f"基准 {hit2['base_cell']}，从底{hit2['pos_from_bottom']}/共{hit2['stack_height']}")
        assert hit2["cell"] == [1, 1] and hit2["pos_from_bottom"] == 1
        _c, c_check = must_call(base, "GET", f"/boards/{C}")
        assert c_check["status"] == "WITHDRAW_PENDING" and c_check["can_hang"] is False
        expect_reject(base, "POST", f"/boards/{C}/hang", {}, 409, "待撤展")
        expect_reject(base, "POST", f"/boards/{C}/move", {
            "target_board_id": B, "cells": [[1, 1]], "peel": [1],
            "rotation": 0, "position": [0, 0]}, 409, "待撤展")
        print("      ✔ 待撤展的丙板不能挂展、不能返修移贴")

        print("\n[11] 老师先确认撤回丙板，再返修：把含污损的叠贴组 {(1,1),(2,1)} 每格揭 2 层，")
        print("     旋 90°、左上角 [3,1] 移到未挂展的乙板隔离；顺时针旋转后竖组变横组，")
        print("     原上格 (1,1) 落到横条右端 (3,2)、原下格 (2,1) 落到左端 (3,1)")
        _c, wd = must_call(base, "POST", f"/boards/{C}/withdraw",
                           {"request_id": "withdraw-C-1"}, expect=(200,))
        assert wd["previous_status"] == "WITHDRAW_PENDING" and wd["board"]["status"] == "IDLE"
        print(f"      确认撤回 op#{wd['op_seq']}；丙板转为未挂展，可返修")
        _c, mv2 = must_call(base, "POST", f"/boards/{C}/move", {
            "request_id": "move-C-B-repair", "target_board_id": B,
            "cells": [[1, 1], [2, 1]], "peel": [2, 2],
            "rotation": 90, "position": [3, 1]}, expect=(201,))
        for m in mv2["receipt"]["mapping"]:
            print(f"        丙来源 {m['src_cell']} 揭{m['peel']}层 {m['layer_ids']} → 乙目标 {m['dst_cell']}")
        m2map = {tuple(m["src_cell"]): m for m in mv2["receipt"]["mapping"]}
        assert m2map[(1, 1)]["dst_cell"] == [3, 2] and m2map[(2, 1)]["dst_cell"] == [3, 1]
        _c, b_iso = must_call(base, "GET", f"/boards/{B}")
        bcell = {(c["r"], c["c"]): c["layers"] for c in b_iso["cells"]}
        # 污损紫层 L#7（基准 (9,3)）随原上格到乙 (3,2) 底层；层序保持
        assert [(ly["layer_id"], ly["base_cell"], ly["bad"]) for ly in bcell[(3, 2)]] == [
            (7, [9, 3], True), (10, [7, 5], False)]
        assert [(ly["layer_id"], ly["base_cell"], ly["bad"]) for ly in bcell[(3, 1)]] == [
            (8, [10, 3], False), (11, [7, 6], False)]
        print_board(base, C, "丙板：紫左上/中桥与绿条上两节随叠移走；"
                             "剩紫格 (2,2) 与绿格 (3,1)(4,1)，三层全部完好")
        print_board(base, B, "乙板（隔离板）：同时收纳红/蓝叠贴（行1-2）与紫/绿污损叠贴（行3）")

        print("\n[12] 受影响材料已移走：丙板剩余各层均完好 → 重新申请挂展成功；")
        print(f"     即使同一套料 KP=#{KP} 的紫片仍带污损（已隔离在乙板）且召回在途")
        _c, hc2 = must_call(base, "POST", f"/boards/{C}/hang",
                            {"request_id": "hang-C-2"}, expect=(200,))
        assert hc2["board"]["status"] == "HANGING"
        _c, kp = must_call(base, "GET", f"/kits/{KP}")
        assert kp["status"] == "RECALL_PENDING"
        _c, lst2 = must_call(base, "GET", "/boards")
        status_map = {b["id"]: b["status"] for b in lst2["boards"]}
        print(f"      丙板重新挂展 op#{hc2['op_seq']}；当前各板状态："
              f"{[(b['code'], b['status_zh'], '可挂' if b['can_hang'] else '不可挂') for b in lst2['boards']]}")
        assert status_map[A] == "HANGING" and status_map[C] == "HANGING"
        assert status_map[B] == "IDLE" and B not in lst2["hangable_ids"]

        print("\n[13] 乙板上最早的红/蓝叠贴再旋 180° 二次移到丁板（纸片再次旋转、再次换位）")
        _c, mv3 = must_call(base, "POST", f"/boards/{B}/move", {
            "request_id": "move-B-D-hop", "target_board_id": D,
            "cells": [[1, 1], [2, 1]], "peel": [2, 2],
            "rotation": 180, "position": [1, 1]}, expect=(201,))
        for m in mv3["receipt"]["mapping"]:
            print(f"        乙来源 {m['src_cell']} → 丁目标 {m['dst_cell']}（180° 后格位上下互换）")
        d_obj = mv3["target_board"]
        d11 = next(c for c in d_obj["cells"] if c["r"] == 1 and c["c"] == 1)["layers"]
        d21 = next(c for c in d_obj["cells"] if c["r"] == 2 and c["c"] == 1)["layers"]
        assert [(ly["scrap_id"], ly["base_cell"], ly["bad"]) for ly in d11] == [
            (red_id, [2, 4], False), (blue_id, [6, 2], False)]
        assert [(ly["scrap_id"], ly["base_cell"], ly["bad"]) for ly in d21] == [
            (red_id, [2, 3], True), (blue_id, [6, 1], False)]
        red_bad_layer = d21[0]
        assert len(red_bad_layer["trail"]) == 2
        print(f"      ✔ 污损红层 L#{red_bad_layer['layer_id']} 轨迹："
              f"{[(t['move_id'], t['from_cell'], '→', t['to_cell']) for t in red_bad_layer['trail']]}")
        _c, red_scrap = must_call(base, "GET", f"/scraps/{red_id}")
        loc = [x for x in red_scrap["board_locations"] if x["base_cell"] == [2, 3]][0]
        assert loc["board_id"] == D and loc["cell"] == [2, 1]
        print(f"      ✔ 从原余料#{red_id} 反查：基准格 (2,3) 实物当前在丁板 {loc['cell']}（污损标记随层走）")

        print("\n[14] 幂等重送：用相同 request_id 重放最早的移贴与贴入确认 → 返回原回执")
        code, replay_mv = sd.call(base, "POST", f"/boards/{A}/move", {
            "request_id": "move-A-B-1", "target_board_id": B,
            "cells": [[1, 1], [1, 2]], "peel": [2, 2],
            "rotation": 90, "position": [1, 1]})
        assert code == 201 and replay_mv["move_id"] == r1["move_id"] \
            and replay_mv["op_seq"] == mv1["op_seq"], (code, replay_mv)
        assert replay_mv["receipt"]["mapping"] == r1["mapping"]  # 仍是 A→B 的原始映射
        print(f"      移贴重放 HTTP {code}：返回原 move#{replay_mv['move_id']} "
              f"op#{replay_mv['op_seq']} 与原始 A→B 映射（纸层后来已二次移到丁板）")
        code, replay_p = sd.call(base, "POST", f"/boards/{A}/paste", {
            "request_id": "paste-k1-red", "kit_id": K1, "piece_ord": 0,
            "rotation": 0, "position": [1, 1]})
        assert code == 201 and replay_p["paste_id"] == p_red["paste_id"] \
            and replay_p["op_seq"] == p_red["op_seq"]
        print(f"      贴入重放 HTTP {code}：返回原 paste#{replay_p['paste_id']} "
              f"op#{replay_p['op_seq']}（一片只首次贴入一次，重放不产生新层）")
        _c, ops = must_call(base, "GET", "/ops")
        seqs = [e["seq"] for e in ops["ops"]]
        assert seqs == sorted(seqs)
        kinds = [e["kind"] for e in ops["ops"]]
        print(f"      全局办理台账 /ops 共 {len(seqs)} 条且 seq 单调；展板类操作："
              f"{[k for k in kinds if k.startswith('BOARD')]}")

        print("\n[15] 重启服务（同一 db、同一端口）：按板核对当前结果")
        sd.stop(proc)
        proc, base = sd.launch(db_path, port)
        _c, boards_after = must_call(base, "GET", "/boards")
        bm = {b["id"]: b for b in boards_after["boards"]}
        assert bm[A]["status"] == "HANGING" and bm[A]["counts"]["layers"] == 2
        assert bm[C]["status"] == "HANGING" and bm[C]["counts"]["layers"] == 3
        assert bm[B]["status"] == "IDLE" and bm[B]["counts"]["bad_layers"] == 1
        assert bm[D]["status"] == "IDLE" and bm[D]["counts"]["bad_layers"] == 1
        _c, d_after = must_call(base, "GET", f"/boards/{D}")
        d_bad = [ly for cell in d_after["cells"] for ly in cell["layers"] if ly["bad"]]
        assert len(d_bad) == 1 and d_bad[0]["base_cell"] == [2, 3] and d_bad[0]["cell"] == [2, 1]
        _c, k1_after = must_call(base, "GET", f"/kits/{K1}")
        assert k1_after["status"] == "RECALL_PENDING" and k1_after["recall"]["affected"]
        code, replay_after = sd.call(base, "POST", f"/boards/{A}/move", {
            "request_id": "move-A-B-1", "target_board_id": B,
            "cells": [[1, 1], [1, 2]], "peel": [2, 2],
            "rotation": 90, "position": [1, 1]})
        assert code == 201 and replay_after["move_id"] == r1["move_id"]
        print(f"      ✔ 重启后：甲板/丙板=挂展中（2/3 层完好）；乙板隔离紫污损、丁板隔离红污损；")
        print(f"        K1 召回记录保留；幂等键仍命中原回执 move#{r1['move_id']}")

        print("\n" + "=" * 86)
        print("展板叠贴演示完成：首次贴入唯一凭证、按层揭取的共边组旋转移贴、层序与身份")
        print("（原余料编号+基准格+轨迹）、报坏逐层定位并自动撤展、确认撤回→隔离移贴→")
        print("完好板重新挂展、request_id 原回执重放（含事后再移）、重启持久化均已走通。")
        print("运行自动化测试：python3 test_boards.py")
        print("=" * 86)
    finally:
        sd.stop(proc)


if __name__ == "__main__":
    main()
