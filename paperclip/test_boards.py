#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
展板叠贴子系统 · 自动化测试（标准库 unittest + 真实 HTTP 子进程）

复用 test_scrapkit 的夹具（12×10 样板 → 五块余料）与 HTTP 启动器，覆盖：
- 展板登记/查询：编号唯一、固定整数格面、空板不可挂展、can_hang 实时计算；
- 首次贴入：只能用已发放套料单中实际交付(PICKED+DISTRIBUTED)的片；一片唯一一次；
  已报坏片拒绝；旋转/位置校验与越界原子拒绝；逐格记录原余料编号+基准格+污损；
- 移贴：两块不同板、共边格组、每格正数揭层、超层/越界/不连通/同板整次拒绝且无半成品；
  顺时针直角旋转的逐格对应（与 rotated_shape 同一矩阵约定）、顶层连续揭取、
  目标格已有层之上追加并保持底→顶顺序；同一片被分开后各格身份可追踪、可再次旋转；
- 挂展/撤展/待撤展：挂展冻结纸层；报坏命中任一层（含被盖住）精确到板格与层位；
  挂展板报坏同事务转 WITHDRAW_PENDING；确认撤回后才能返修；移走受影响材料后
  完好板可重新挂展（同套其他材料仍污损/召回在途也允许）；污损随实物到隔离板；
  既有套料召回记录继续可用；
- 幂等：相同 request_id 重放贴入/移贴返回原回执，即使纸层事后又移过；
- 并发：同移贴键 8 线程只办一次；报坏与移贴并发的一致顺序与层台账守恒；
- 重启后按板查到当前结果，幂等键仍有效；
- 附带跑通 board_demo.py 本机 HTTP 示例。

运行：python3 test_boards.py   或   python3 -m unittest -v test_boards
"""
import json
import os
import subprocess
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import server  # noqa: E402
import scrap_demo as sd  # noqa: E402
import test_scrapkit as ts  # noqa: E402


# ---------------------------------------------------------------- 纯几何单测
class BoardGeometryUnitTests(unittest.TestCase):
    def test_cw90_vertical_pair_correspondence(self):
        # 竖组（上格 (1,1)、下格 (2,1)）顺时针 90°：上格→横条右端，下格→左端
        m = server.rotation_point_map([(1, 1), (2, 1)], 90)
        self.assertEqual(m[(0, 0)], (0, 1))
        self.assertEqual(m[(1, 0)], (0, 0))

    def test_horizontal_domino_cw90_becomes_vertical(self):
        out = server.map_shape_to_board([(2, 3), (2, 4)], 90, 5, 5)
        self.assertEqual(out, [((2, 3), (5, 5)), ((2, 4), (6, 5))])

    def test_180_swaps_correspondence(self):
        out = dict(server.map_shape_to_board([(1, 1), (2, 1)], 180, 1, 1))
        self.assertEqual(out, {(1, 1): (2, 1), (2, 1): (1, 1)})

    def test_270_matches_three_cw_and_never_mirrors(self):
        cells = [(0, 0), (0, 1), (1, 0), (1, 1), (2, 2)]
        m270 = server.rotation_point_map(cells, 270)
        self.assertEqual(set(m270.values()), set(server.rotated_shape(cells, 270)))
        # 270° 与 90° 是不同朝向（手性格形）
        m90 = server.rotation_point_map(cells, 90)
        self.assertNotEqual(set(m270.values()), set(m90.values()))

    def test_validate_rotation(self):
        for deg in (0, 90, 180, 270):
            self.assertEqual(server._validate_rotation({"rotation": deg}), deg)
        for deg in (45, -90, 360, "90", None, True):
            with self.assertRaises(server.ApiError) as cm:
                server._validate_rotation({"rotation": deg})
            self.assertEqual(cm.exception.code, 400)


# ---------------------------------------------------------------- HTTP 基类
class BoardHttpCase(ts.HttpCase):
    def create_board(self, code="甲", w=6, h=6, body_extra=None, expect=(201,)):
        body = {"code": code, "width": w, "height": h}
        if body_extra:
            body.update(body_extra)
        _c, out = self.req("POST", "/boards", body, expect=expect)
        return out["board"]

    def get_board(self, bid):
        _c, b = self.req("GET", f"/boards/{bid}")
        return b

    def layer_at(self, b, r, c):
        cell = next((x for x in b["cells"] if x["r"] == r and x["c"] == c), None)
        return cell["layers"] if cell else []

    def issue_kit(self, items, request_id):
        _c, batch = self.submit_batch(items, request_id=request_id)
        self.assertEqual(batch["allocated_count"], len(items), batch)
        for a in batch["allocated"]:
            for p in a["pieces"]:
                self.req("POST", f"/kits/{a['kit_id']}/pieces/{p['ord']}/pick",
                         {"request_id": f"{request_id}-pick-k{a['kit_id']}-p{p['ord']}"})
            self.req("POST", f"/kits/{a['kit_id']}/distribute",
                     {"request_id": f"{request_id}-dist-k{a['kit_id']}"})
        return {a["ord"]: a["kit_id"] for a in batch["allocated"]}, batch

    def dom_kit(self, color="朱红", rid="dom"):
        kids, _b = self.issue_kit(
            [{"recipient": "板测", "pieces": [
                {"color": color, "cells": [[0, 0], [0, 1]], "rotations": [0, 90]}]}], rid)
        return kids[0]

    def stack_kit(self, rid="stack"):
        """一套两片：朱红多米诺(落点 (2,3)(2,4)) + 靛蓝 2×2(落点 (6,1)..(7,2))。"""
        kids, _b = self.issue_kit([
            {"recipient": "叠贴班", "pieces": [
                {"color": "朱红", "cells": [[0, 0], [0, 1]], "rotations": [0, 90]},
                {"color": "靛蓝", "cells": [[0, 0], [0, 1], [1, 0], [1, 1]],
                 "rotations": [0]}]}], rid)
        return kids[0]

    def paste(self, bid, kid, ordinal=0, rotation=0, pos=(1, 1), request_id=None, expect=(201,)):
        body = {"kit_id": kid, "piece_ord": ordinal, "rotation": rotation,
                "position": [pos[0], pos[1]]}
        if request_id is not None:
            body["request_id"] = request_id
        return self.req("POST", f"/boards/{bid}/paste", body, expect=expect)

    def move(self, src, dst, cells, peel, rotation=0, pos=(0, 0), request_id=None,
             expect=(201,)):
        body = {"target_board_id": dst,
                "cells": [list(c) for c in cells],
                "peel": list(peel), "rotation": rotation,
                "position": [pos[0], pos[1]]}
        if request_id is not None:
            body["request_id"] = request_id
        return self.req("POST", f"/boards/{src}/move", body, expect=expect)

    def deny(self, method, path, body, code, fragment=None):
        got, payload = self.call(method, path, body)
        self.assertEqual(got, code, f"{method} {path} 期望 {code}，实际 {got}：{payload}")
        if fragment:
            self.assertIn(fragment, payload.get("error", ""), payload)
        return payload

    def board_ops(self, kind=None, request_id=None):
        _c, ops = self.req("GET", "/ops")
        out = ops["ops"]
        if kind is not None:
            out = [e for e in out if e["kind"] == kind]
        if request_id is not None:
            out = [e for e in out if e["request_id"] == request_id]
        return out

    def damage(self, scrap_key, cells, request_id=None, note="测试污损"):
        body = {"cells": cells, "note": note}
        if request_id:
            body["request_id"] = request_id
        return self.req("POST", f"/scraps/{self.scrap(scrap_key)}/damage", body)


class BoardRegistrationTests(BoardHttpCase):
    def test_create_board_validation_and_unique_code(self):
        b = self.create_board("甲", 6, 6)
        self.assertEqual((b["code"], b["width"], b["height"], b["status"]),
                         ("甲", 6, 6, "IDLE"))
        # 省略编号 → 自动编号
        _c, out = self.req("POST", "/boards", {"width": 3, "height": 4}, expect=(201,))
        b2 = out["board"]
        self.assertTrue(b2["code"].startswith("板#"))
        self.assertEqual((b2["width"], b2["height"]), (3, 4))
        # 编号重复 → 409
        self.deny("POST", "/boards", {"code": "甲", "width": 2, "height": 2}, 409, "已存在")
        # 尺寸非法
        self.deny("POST", "/boards", {"code": "坏", "width": 0, "height": 3}, 400)
        self.deny("POST", "/boards", {"code": "坏", "width": 81, "height": 3}, 400)
        self.deny("POST", "/boards", {"code": "坏", "width": 3.5, "height": 3}, 400)
        # 查询列表与 404
        _c, lst = self.req("GET", "/boards")
        self.assertEqual({x["code"] for x in lst["boards"]}, {"甲", b2["code"]})
        self.assertEqual(lst["hangable_ids"], [])  # 全空板
        self.deny("GET", "/boards/9999", None, 404)

    def test_empty_board_cannot_hang(self):
        b = self.create_board("空", 4, 4)
        code, p = self.call("POST", f"/boards/{b['id']}/hang", {})
        self.assertEqual(code, 409)
        self.assertIn("空板", p["error"])
        # 撤空板幂等
        _c, w = self.req("POST", f"/boards/{b['id']}/withdraw", {})
        self.assertTrue(w["idempotent"])


class PasteTests(BoardHttpCase):
    def test_paste_records_provenance_and_live_bad_state(self):
        kid = self.dom_kit(rid="paste-provenance")
        b = self.create_board("甲", 6, 6)
        _c, out = self.paste(b["id"], kid, 0, 0, (1, 1), request_id="p1")
        self.assertEqual(out["paste_id"], out["receipt"]["paste_id"])
        mapping = out["receipt"]["mapping"]
        self.assertEqual([(m["base_cell"], m["board_cell"]) for m in mapping],
                         [([2, 3], [1, 1]), ([2, 4], [1, 2])])
        gb = self.get_board(b["id"])
        self.assertEqual(gb["counts"], {"occupied_cells": 2, "layers": 2, "bad_layers": 0})
        l11 = self.layer_at(gb, 1, 1)
        self.assertEqual(len(l11), 1)
        ly = l11[0]
        self.assertEqual(ly["scrap_id"], self.scrap("red"))
        self.assertEqual(ly["base_cell"], [2, 3])
        self.assertFalse(ly["bad"])
        self.assertEqual((ly["kit_id"], ly["piece_ord"]), (kid, 0))
        self.assertEqual(ly["from_bottom"], 1)
        self.assertEqual(ly["from_top"], 1)
        # 原余料详情可反查板位
        _c, red = self.req("GET", f"/scraps/{self.scrap('red')}")
        loc = [x for x in red["board_locations"] if x["base_cell"] == [2, 3]][0]
        self.assertEqual((loc["board_id"], loc["cell"]), (b["id"], [1, 1]))

    def test_paste_requires_actual_delivered_piece(self):
        _c, batch = self.submit_batch(
            [{"recipient": "未取", "pieces": [
                {"color": "朱红", "cells": [[0, 0], [0, 1]], "rotations": [0]}]}],
            request_id="not-picked")
        kid = batch["allocated"][0]["kit_id"]
        b = self.create_board("甲", 5, 5)
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 0, "position": [0, 0]},
                  409, "实际交付")
        # 实取但未发放 → 仍不能贴
        self.req("POST", f"/kits/{kid}/pieces/0/pick", {"request_id": "np-pick"})
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 0, "position": [0, 0]},
                  409, "尚未发放")
        self.req("POST", f"/kits/{kid}/distribute", {})
        _c, out = self.paste(b["id"], kid, 0, 0, (0, 0), request_id="ok")
        self.assertEqual(out["paste_id"], 1)

    def test_one_piece_pastes_once(self):
        kid = self.dom_kit(rid="once")
        b = self.create_board("甲", 5, 5)
        self.paste(b["id"], kid, 0, 0, (0, 0), request_id="first")
        # 不同幂等键的第二次贴入 → 409，且不新增层
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 90, "position": [2, 2]},
                  409, "只能首次贴入一次")
        gb = self.get_board(b["id"])
        self.assertEqual(gb["counts"]["layers"], 2)
        # 同 request_id 重放 → 原回执
        _c, replay = self.paste(b["id"], kid, 0, 0, (0, 0), request_id="first")
        self.assertEqual(replay["paste_id"], 1)
        self.assertEqual(len(self.board_ops("BOARD_PASTED")), 1)

    def test_paste_rejects_already_damaged_piece(self):
        kid = self.dom_kit(rid="bad-piece")
        b = self.create_board("甲", 6, 6)
        self.damage("red", [[2, 3]], request_id="dp-dmg")
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 0, "position": [1, 1]},
                  409, "已报污损")
        gb = self.get_board(b["id"])
        self.assertEqual(gb["counts"]["layers"], 0)

    def test_paste_validation_and_out_of_bounds_atomic(self):
        kid = self.dom_kit(rid="geom")
        b = self.create_board("甲", 6, 6)
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 45, "position": [1, 1]}, 400)
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 0, "position": [1]}, 400)
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": 9999, "piece_ord": 0, "rotation": 0, "position": [0, 0]}, 404)
        # 越界（旋转后外接框超出格面）→ 409 且不留层
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 0, "position": [6, 0]}, 409, "越界")
        self.deny("POST", f"/boards/{b['id']}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 0, "position": [0, 5]}, 409, "越界")
        gb = self.get_board(b["id"])
        self.assertEqual(gb["counts"]["layers"], 0)
        self.assertEqual(self.board_ops("BOARD_PASTED"), [])

    def test_paste_rotation_maps_cells_cw(self):
        kid = self.dom_kit(rid="rot-paste")
        b = self.create_board("甲", 6, 6)
        _c, out = self.paste(b["id"], kid, 0, 90, (1, 1), request_id="p90")
        cells = {tuple(m["board_cell"]): m["base_cell"]
                 for m in out["receipt"]["mapping"]}
        self.assertEqual(cells, {(1, 1): [2, 3], (2, 1): [2, 4]})


class MoveGeometryTests(BoardHttpCase):
    def setUp(self):
        super().setUp()
        self.A = self.create_board("甲", 6, 6)["id"]
        self.B = self.create_board("乙", 6, 6)["id"]
        self.kid = self.stack_kit("move-stack")
        self.paste(self.A, self.kid, 0, 0, (1, 1), request_id="m-paste-red")
        self.paste(self.A, self.kid, 1, 0, (1, 1), request_id="m-paste-blue")

    def test_rotated_move_preserves_order_identity_and_splits_piece(self):
        _c, mv = self.move(self.A, self.B, [(1, 1), (1, 2)], [2, 2], 90, (1, 1),
                           request_id="mv-1")
        r = mv["receipt"]
        self.assertEqual([m["dst_cell"] for m in r["mapping"]], [[1, 1], [2, 1]])
        # 来源 (1,1) 的两层 id 顺序（底→顶）[红L1, 蓝L3] 落到乙 (1,1)
        m11 = next(m for m in r["mapping"] if m["src_cell"] == [1, 1])
        self.assertEqual(m11["layer_ids"], [1, 3])
        gb = self.get_board(self.B)
        l11 = self.layer_at(gb, 1, 1)
        self.assertEqual([(ly["layer_id"], ly["scrap_id"], ly["base_cell"]) for ly in l11],
                         [(1, self.scrap("red"), [2, 3]),
                          (3, self.scrap("blue"), [6, 1])])
        l21 = self.layer_at(gb, 2, 1)
        self.assertEqual([(ly["layer_id"], ly["base_cell"]) for ly in l21],
                         [(2, [2, 4]), (4, [6, 2])])
        # 轨迹记录一次移贴；layer id 稳定（同一物理层实例）
        self.assertEqual(len(l11[0]["trail"]), 1)
        self.assertEqual(l11[0]["trail"][0]["move_id"], r["move_id"])
        # 甲板只剩蓝方下排，蓝片被分开
        ga = self.get_board(self.A)
        self.assertEqual({(c["r"], c["c"]) for c in ga["cells"]}, {(2, 1), (2, 2)})
        self.assertEqual(ga["counts"]["layers"], 2)
        ops = self.board_ops("BOARD_MOVED")
        self.assertEqual(len(ops), 1)

    def test_partial_peel_top_only_stacks_above_existing(self):
        # 乙板先贴赭石多米诺于 (0,0)(0,1)
        ochre = self.dom_kit(color="赭石", rid="ochre-first")
        self.paste(self.B, ochre, 0, 0, (0, 0), request_id="ochre-on-b")
        # 只揭甲板 (1,1) 最上层（靛蓝 L3），旋 0° 落到乙 (0,0)，叠在赭石层之上
        _c, mv = self.move(self.A, self.B, [(1, 1)], [1], 0, (0, 0),
                           request_id="partial-top")
        self.assertEqual(mv["receipt"]["mapping"][0]["layer_ids"], [3])
        gb = self.get_board(self.B)
        stack00 = self.layer_at(gb, 0, 0)
        self.assertEqual([(ly["scrap_id"], ly["base_cell"]) for ly in stack00],
                         [(self.scrap("ochre"), [5, 6]),
                          (self.scrap("blue"), [6, 1])])
        # 甲板 (1,1) 剩下朱红底层
        ga = self.get_board(self.A)
        self.assertEqual([(ly["scrap_id"], ly["base_cell"]) for ly in self.layer_at(ga, 1, 1)],
                         [(self.scrap("red"), [2, 3])])
        # 甲板 (1,2) 两层未动
        self.assertEqual(len(self.layer_at(ga, 1, 2)), 2)

    def test_invalid_moves_rejected_atomically(self):
        before_a = self.get_board(self.A)["counts"]["layers"]
        # 同板
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.A, "cells": [[1, 1]], "peel": [1],
                   "rotation": 0, "position": [0, 0]}, 400, "不同的板")
        # 不共边
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1], [4, 1]], "peel": [1, 1],
                   "rotation": 0, "position": [0, 0]}, 409, "共边相连")
        # 揭取层数超过栈高
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1]], "peel": [3],
                   "rotation": 0, "position": [0, 0]}, 409, "取不到指定层")
        # 非正数 / 类型错 / 缺 peel / 非法旋转
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1]], "peel": [0],
                   "rotation": 0, "position": [0, 0]}, 400)
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1]], "peel": ["一"],
                   "rotation": 0, "position": [0, 0]}, 400)
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1]],
                   "rotation": 0, "position": [0, 0]}, 400)
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1]], "peel": [1],
                   "rotation": 45, "position": [0, 0]}, 400)
        # 目标越界
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1], [1, 2]], "peel": [2, 2],
                   "rotation": 0, "position": [6, 0]}, 409, "越界")
        # 不存在的目标板
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": 9999, "cells": [[1, 1]], "peel": [1],
                   "rotation": 0, "position": [0, 0]}, 404)
        after_a = self.get_board(self.A)["counts"]["layers"]
        self.assertEqual(before_a, after_a, "失败移贴不得改动来源板")
        self.assertEqual(self.board_ops("BOARD_MOVED"), [])
        # 失败的请求不占幂等键：同 request_id 随后成功
        _c, ok = self.move(self.A, self.B, [(1, 1)], [1], 0, (0, 0), request_id="after-fail")
        self.assertEqual(ok["move_id"], 1)

    def test_locked_boards_reject_moves_as_source_and_target(self):
        # 甲板挂展 → 来源冻结
        self.req("POST", f"/boards/{self.A}/hang", {})
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[1, 1]], "peel": [1],
                   "rotation": 0, "position": [0, 0]}, 409, "挂展中")
        # 先把甲板上排整叠移到乙板（需先撤展），乙板挂展；再从仍有蓝下排的甲板移向乙板 → 目标冻结
        self.req("POST", f"/boards/{self.A}/withdraw", {})
        self.move(self.A, self.B, [(1, 1), (1, 2)], [2, 2], 90, (1, 1), request_id="to-b")
        self.req("POST", f"/boards/{self.B}/hang", {})
        self.deny("POST", f"/boards/{self.A}/move",
                  {"target_board_id": self.B, "cells": [[2, 1]], "peel": [1],
                   "rotation": 0, "position": [0, 0]}, 409, "作为目标板")

    def test_move_idempotent_returns_original_receipt_after_later_move(self):
        _c, mv1 = self.move(self.A, self.B, [(1, 1), (1, 2)], [2, 2], 90, (1, 1),
                            request_id="mv-key")
        mid1 = mv1["move_id"]
        # 纸层后来再从乙板旋 180° 移到新板 C
        C = self.create_board("丙", 6, 6)["id"]
        _c, mv2 = self.move(self.B, C, [(1, 1), (2, 1)], [2, 2], 180, (1, 1),
                            request_id="mv-key-2")
        self.assertNotEqual(mv2["move_id"], mid1)
        # 重放最早确认 → 原回执（原 move_id / 原 A→B 映射）
        _c, replay = self.move(self.A, self.B, [(1, 1), (1, 2)], [2, 2], 90, (1, 1),
                               request_id="mv-key")
        self.assertEqual(replay["move_id"], mid1)
        self.assertEqual(replay["op_seq"], mv1["op_seq"])
        self.assertEqual(replay["receipt"]["mapping"], mv1["receipt"]["mapping"])
        self.assertEqual(len(self.board_ops("BOARD_MOVED", request_id="mv-key")), 1)
        # 当前实物已在 C：红坏? 此处无污损；校验 C 收到 4 层且 B 原格清空
        gc = self.get_board(C)
        self.assertEqual(gc["counts"]["layers"], 4)
        gb = self.get_board(self.B)
        self.assertEqual({(c["r"], c["c"]) for c in gb["cells"]}, set())


class HangDamageRepairTests(BoardHttpCase):
    def _stacked_board(self, code="甲", rid="hd-stack"):
        A = self.create_board(code, 6, 6)["id"]
        B = self.create_board("乙", 6, 6)["id"]
        kid = self.stack_kit(rid)
        self.paste(A, kid, 0, 0, (1, 1), request_id=f"{rid}-red")
        self.paste(A, kid, 1, 0, (1, 1), request_id=f"{rid}-blue")
        return A, B, kid

    def test_damage_covered_layer_auto_withdraw_repair_and_rehang(self):
        A, B, kid = self._stacked_board()
        self.req("POST", f"/boards/{A}/hang", {"request_id": "hang-A"})
        # 挂展中改动被拒
        self.deny("POST", f"/boards/{A}/paste",
                  {"kit_id": kid, "piece_ord": 0, "rotation": 0, "position": [3, 3]},
                  409, "挂展中")
        # 补登朱红 (2,3)：它是 A(1,1) 底层、被蓝层盖住
        _c, dm = self.damage("red", [[2, 3]], request_id="hd-dmg")
        self.assertEqual(dm["affected"][0]["action"], "KIT_RECALL")  # 既有召回入口继续可用
        bi = dm["board_impacts"]
        self.assertEqual(len(bi), 1)
        self.assertEqual(bi[0]["board_id"], A)
        self.assertTrue(bi[0]["auto_withdrawn"])
        self.assertEqual(bi[0]["status_before"], "HANGING")
        self.assertEqual(bi[0]["status_after"], "WITHDRAW_PENDING")
        hit = bi[0]["hits"][0]
        self.assertEqual((hit["cell"], hit["base_cell"]), ([1, 1], [2, 3]))
        self.assertEqual((hit["pos_from_bottom"], hit["stack_height"]), (1, 2))
        # 板状态/名单
        ga = self.get_board(A)
        self.assertEqual(ga["status"], "WITHDRAW_PENDING")
        self.assertFalse(ga["can_hang"])
        _c, lst = self.req("GET", "/boards")
        self.assertNotIn(A, lst["hangable_ids"])
        # 待撤展：不能挂展/返修
        self.deny("POST", f"/boards/{A}/hang", {}, 409, "待撤展")
        self.deny("POST", f"/boards/{A}/move",
                  {"target_board_id": B, "cells": [[1, 1]], "peel": [1],
                   "rotation": 0, "position": [0, 0]}, 409, "待撤展")
        # 确认撤回
        _c, wd = self.req("POST", f"/boards/{A}/withdraw", {"request_id": "wd-A"})
        self.assertEqual(wd["previous_status"], "WITHDRAW_PENDING")
        self.assertEqual(wd["board"]["status"], "IDLE")
        # 返修移贴：整叠旋 90° 到乙板隔离
        _c, mv = self.move(A, B, [(1, 1), (1, 2)], [2, 2], 90, (1, 1),
                           request_id="repair-mv")
        self.assertEqual([m["dst_cell"] for m in mv["receipt"]["mapping"]],
                         [[1, 1], [2, 1]])
        # 甲板只剩完好蓝下排 → 重新挂展，即使套料 K 已 RECALL_PENDING
        _c, rh = self.req("POST", f"/boards/{A}/hang", {"request_id": "rehang-A"})
        self.assertEqual(rh["board"]["status"], "HANGING")
        _c, kit = self.req("GET", f"/kits/{kid}")
        self.assertEqual(kit["status"], "RECALL_PENDING")
        self.assertTrue(kit["recall"]["affected"])
        # 乙板是隔离板：污损随实物到 B(1,1) 底层，不可挂展
        gb = self.get_board(B)
        self.assertFalse(gb["can_hang"])
        bad = [ly for c in gb["cells"] for ly in c["layers"] if ly["bad"]]
        self.assertEqual(len(bad), 1)
        self.assertEqual((bad[0]["board_id"], bad[0]["cell"], bad[0]["base_cell"]),
                         (B, [1, 1], [2, 3]))

    def test_damage_on_idle_board_follows_material_to_isolation(self):
        A = self.create_board("甲", 6, 6)["id"]
        B = self.create_board("乙", 6, 6)["id"]
        kid = self.dom_kit(rid="idle-dmg")
        self.paste(A, kid, 0, 0, (1, 1), request_id="p")
        _c, dm = self.damage("red", [[2, 4]], request_id="d")  # 落在 A(1,2)
        self.assertEqual(dm["board_impacts"][0]["board_id"], A)
        self.assertFalse(dm["board_impacts"][0]["auto_withdrawn"])
        self.assertEqual(dm["board_impacts"][0]["status_after"], "IDLE")
        ga = self.get_board(A)
        self.assertFalse(ga["can_hang"])
        # 把污损片移到未挂展乙板隔离（每格 1 层）
        self.move(A, B, [(1, 1), (1, 2)], [1, 1], 0, (0, 0), request_id="iso")
        gb = self.get_board(B)
        bad = [ly for c in gb["cells"] for ly in c["layers"] if ly["bad"]]
        self.assertEqual([(ly["cell"], ly["base_cell"]) for ly in bad],
                         [([0, 1], [2, 4])])
        self.assertFalse(gb["can_hang"])
        self.assertEqual(self.get_board(A)["counts"]["layers"], 0)

    def test_damage_without_board_has_empty_impacts_but_kit_recall_works(self):
        kid = self.dom_kit(rid="no-board-dmg")
        _c, dm = self.damage("red", [[2, 3]], request_id="d-nb")
        self.assertEqual(dm["board_impacts"], [])
        self.assertEqual(dm["affected"][0]["action"], "KIT_RECALL")
        _c, kit = self.req("GET", f"/kits/{kid}")
        self.assertEqual(kit["status"], "RECALL_PENDING")

    def test_damage_request_id_replay_returns_original_impact(self):
        A, B, kid = self._stacked_board(rid="idem-dmg")
        self.req("POST", f"/boards/{A}/hang", {})
        body = {"cells": [[2, 3]], "request_id": "d-key", "note": "x"}
        c1, d1 = self.call("POST", f"/scraps/{self.scrap('red')}/damage", body)
        self.assertEqual(c1, 200)
        c2, d2 = self.call("POST", f"/scraps/{self.scrap('red')}/damage", body)
        self.assertEqual(c2, 200)
        self.assertEqual(d2["damage_id"], d1["damage_id"])
        self.assertEqual(d2["board_impacts"], d1["board_impacts"])
        self.assertEqual(len(self.board_ops("SCRAP_DAMAGE_REPORTED", request_id="d-key")), 1)
        self.assertEqual(self.get_board(A)["status"], "WITHDRAW_PENDING")

    def test_normal_withdraw_allows_repair(self):
        A = self.create_board("甲", 5, 5)["id"]
        kid = self.dom_kit(rid="normal-wd")
        self.paste(A, kid, 0, 0, (0, 0), request_id="p")
        self.req("POST", f"/boards/{A}/hang", {})
        _c, w = self.req("POST", f"/boards/{A}/withdraw", {})
        self.assertEqual(w["previous_status"], "HANGING")
        self.assertEqual(w["board"]["status"], "IDLE")
        # 撤回后可再贴一片（同一套料的另一? 同片已贴过 → 用新套料）
        kid2 = self.dom_kit(color="赭石", rid="normal-wd2")
        _c, out = self.paste(A, kid2, 0, 0, (2, 2), request_id="p2")
        self.assertEqual(out["board"]["counts"]["layers"], 4)


class BoardConcurrencyTests(BoardHttpCase):
    def test_parallel_same_move_key_executes_once(self):
        A = self.create_board("甲", 6, 6)["id"]
        B = self.create_board("乙", 6, 6)["id"]
        kid = self.dom_kit(rid="conc-mv")
        self.paste(A, kid, 0, 0, (1, 1), request_id="cm-p")
        barrier = threading.Barrier(8)
        results = []

        def worker():
            barrier.wait()
            code, payload = sd.call(self.base, "POST", f"/boards/{A}/move", {
                "request_id": "same-move-key", "target_board_id": B,
                "cells": [[1, 1], [1, 2]], "peel": [1, 1],
                "rotation": 0, "position": [0, 0]})
            results.append((code, payload.get("move_id")))

        ts_threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in ts_threads:
            t.start()
        for t in ts_threads:
            t.join(timeout=30)
        self.assertEqual(len(results), 8)
        self.assertTrue(all(c == 201 for c, _ in results), results)
        self.assertEqual(len({mid for _, mid in results}), 1, results)
        self.assertEqual(len(self.board_ops("BOARD_MOVED", request_id="same-move-key")), 1)
        # 两层都在乙板
        gb = self.get_board(B)
        self.assertEqual(gb["counts"]["layers"], 2)
        self.assertEqual(self.get_board(A)["counts"]["layers"], 0)

    def test_concurrent_damage_and_move_have_consistent_order(self):
        A = self.create_board("甲", 6, 6)["id"]
        B = self.create_board("乙", 6, 6)["id"]
        kid = self.dom_kit(rid="race-dm")
        self.paste(A, kid, 0, 0, (1, 1), request_id="rd-p")
        red_id = self.scrap("red")
        barrier = threading.Barrier(2)
        outcomes = {}

        def damage_worker():
            barrier.wait()
            code, payload = sd.call(self.base, "POST", f"/scraps/{red_id}/damage",
                                    {"cells": [[2, 3]], "request_id": "race-dmg"})
            outcomes["damage"] = (code, payload)

        def move_worker():
            barrier.wait()
            code, payload = sd.call(self.base, "POST", f"/boards/{A}/move", {
                "request_id": "race-mv", "target_board_id": B,
                "cells": [[1, 1], [1, 2]], "peel": [1, 1],
                "rotation": 0, "position": [0, 0]})
            outcomes["move"] = (code, payload)

        t1 = threading.Thread(target=damage_worker)
        t2 = threading.Thread(target=move_worker)
        t1.start(); t2.start()
        t1.join(timeout=30); t2.join(timeout=30)
        self.assertEqual(outcomes["damage"][0], 200, outcomes)
        self.assertEqual(outcomes["move"][0], 201, outcomes)
        # 层台账守恒：2 层，全部在乙板 (0,0)(0,1)
        ga = self.get_board(A)
        gb = self.get_board(B)
        self.assertEqual(ga["counts"]["layers"], 0)
        self.assertEqual(gb["counts"]["layers"], 2)
        stack00 = self.layer_at(gb, 0, 0)
        self.assertEqual([ly["base_cell"] for ly in stack00], [[2, 3]])
        self.assertTrue(stack00[0]["bad"])  # 无论哪种顺序，污损标记随层到达乙板
        # 报坏响应指出的板必须与该层最终所在板一致（两种一致顺序之一）
        imp = outcomes["damage"][1]["board_impacts"]
        self.assertEqual(len(imp), 1)
        self.assertIn(imp[0]["board_id"], (A, B))
        if imp[0]["board_id"] == B:
            self.assertEqual(imp[0]["hits"][0]["cell"], [0, 0])
        _c, ops = self.req("GET", "/ops")
        seqs = [e["seq"] for e in ops["ops"]]
        self.assertEqual(seqs, sorted(seqs))


class BoardRestartTests(BoardHttpCase):
    def test_board_state_and_idempotency_survive_restart(self):
        A = self.create_board("甲", 6, 6)["id"]
        B = self.create_board("乙", 6, 6)["id"]
        kid = self.stack_kit(rid="restart-board")
        self.paste(A, kid, 0, 0, (1, 1), request_id="r-p1")
        self.paste(A, kid, 1, 0, (1, 1), request_id="r-p2")
        self.req("POST", f"/boards/{A}/hang", {})
        self.damage("red", [[2, 3]], request_id="r-dmg")
        self.req("POST", f"/boards/{A}/withdraw", {})
        _c, mv = self.move(A, B, [(1, 1), (1, 2)], [2, 2], 90, (1, 1),
                           request_id="r-mv")
        self.req("POST", f"/boards/{A}/hang", {})
        mid = mv["move_id"]
        port = int(self.base.rsplit(":", 1)[1])
        sd.stop(self.proc)
        self.proc, self.base = sd.launch(self.db, port)
        bm = {b["id"]: b for b in self.req("GET", "/boards")[1]["boards"]}
        self.assertEqual(bm[A]["status"], "HANGING")
        self.assertEqual(bm[A]["counts"]["layers"], 2)  # 蓝方下排
        self.assertEqual(bm[B]["status"], "IDLE")
        self.assertEqual(bm[B]["counts"]["layers"], 4)
        self.assertEqual(bm[B]["counts"]["bad_layers"], 1)
        gb = self.get_board(B)
        bad = [ly for c in gb["cells"] for ly in c["layers"] if ly["bad"]]
        self.assertEqual((bad[0]["cell"], bad[0]["base_cell"]), ([1, 1], [2, 3]))
        _c, kit = self.req("GET", f"/kits/{kid}")
        self.assertEqual(kit["status"], "RECALL_PENDING")
        # 重启后幂等键仍返回原回执
        code, replay = sd.call(self.base, "POST", f"/boards/{A}/move", {
            "request_id": "r-mv", "target_board_id": B,
            "cells": [[1, 1], [1, 2]], "peel": [2, 2],
            "rotation": 90, "position": [1, 1]})
        self.assertEqual(code, 201)
        self.assertEqual(replay["move_id"], mid)


class BoardDemoScriptTests(unittest.TestCase):
    def test_board_demo_script_end_to_end(self):
        proc = subprocess.run([sys.executable, os.path.join(HERE, "board_demo.py")],
                               cwd=HERE, capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0,
                         f"board_demo.py 失败：\nSTDOUT:\n{proc.stdout[-4000:]}\n"
                         f"STDERR:\n{proc.stderr[-4000:]}")
        self.assertIn("展板叠贴演示完成", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
