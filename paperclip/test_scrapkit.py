#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
余料配套发放 · 自动化测试（标准库 unittest + 真实 HTTP 子进程）

覆盖：
- 配料求解器：最多整套 + 同数名单靠前优先（含 {0,1} 不可行时退而选 {0,2}）、只旋转不镜像；
- 登记纪律：仅已确认 CUT 步骤可登记、每刀一次幂等、旧单被取代仍可登记；
- 整套配料 HTTP：8 套/4 片上限、格形连通/旋转校验、批次幂等、未配齐不占料、
  后续批次可见既有预约；
- 实取后余料共边拆分，其他预约在碎片上继续办理；同一取料重送不重复耗用；
- 报坏：未取片取消落点并释放完好格 → 补齐（有解才预约）→ 实取发放；
  已取未发判废且原耗用保留 → 补配；无解补配 409 且原子不留预约；
  已发套料报坏 → 待召回并指出受影响片 → 确认召回；
- 并发：8 线程同取料确认只耗用一次；两批并发抢同一块唯一落点只有一批成功；
  同 request_id 并发批次只建一批；
- 重启后凭套料单查看各片来源/状态/发放结果；
- 附带跑通 scrap_demo.py 与原有 demo.py 两个本机示例。

运行：python3 test_scrapkit.py   或   python3 -m unittest -v test_scrapkit
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import server  # noqa: E402
import scrap_demo as sd  # noqa: E402

DOM = {"cells": [[0, 0], [0, 1]], "rotations": [0, 90]}
DOM_H = {"cells": [[0, 0], [0, 1]], "rotations": [0]}
L3 = {"cells": [[0, 0], [1, 0], [1, 1]], "rotations": [0, 90, 180, 270]}
SQ4 = {"cells": [[0, 0], [0, 1], [1, 0], [1, 1]], "rotations": [0]}
LINE4 = {"cells": [[0, 0], [0, 1], [0, 2], [0, 3]], "rotations": [0, 90]}
ONE = {"cells": [[0, 0]], "rotations": [0]}


# ---------------------------------------------------------------- 纯求解器单测
class SolverUnitTests(unittest.TestCase):
    def lot(self, lid, color, cells, free=None):
        cells = {tuple(c) for c in cells}
        return {"id": lid, "color": color, "cells": cells,
                "free": set(cells) if free is None else set(free)}

    def spec(self, color, raw):
        return server.validate_piece_spec({"color": color, **raw})

    def test_rotation_never_mirrors(self):
        # L 四格（长臂 3 + 单侧脚 1）是手性格形：镜像 J 形不在四个旋转朝向内
        base = [(0, 0), (1, 0), (2, 0), (2, 1)]
        rots = {frozenset(server.rotated_shape(base, d)) for d in (0, 90, 180, 270)}
        self.assertEqual(len(rots), 4)  # 四个朝向互不相同
        mirror = server.normalize_cells({(r, -c) for r, c in base})  # 左右镜像
        self.assertNotIn(mirror, rots)
        for d in (0, 90, 180, 270):
            s = server.rotated_shape(base, d)
            self.assertEqual(len(s), 4)
            self.assertEqual(len(server.components(set(s), 128, 128)), 1)
        # 小 L 三格的 90° 旋转坐标（纯旋转，不含反射）
        self.assertEqual(server.rotated_shape([[0, 0], [1, 0], [1, 1]], 90),
                         [(0, 0), (0, 1), (1, 0)])

    def test_max_count_then_earliest_indices(self):
        lots = [self.lot(1, "红", [(0, 0), (0, 1)]),
                self.lot(2, "红", [(0, 0), (0, 1)])]
        kits = [[self.spec("红", DOM_H)], [self.spec("红", DOM_H)],
                [self.spec("红", DOM_H)]]
        chosen, assign = server.solve_kits(kits, lots)
        self.assertEqual(chosen, [0, 1])  # 最多 2 套；字典序最前的 (0,1) 中选
        self.assertEqual(len(assign), 2)

    def test_earliest_preferred_subset_feasibility_tradeoff(self):
        # 套0/套1 都只能用唯一的多米诺料 L1（二者不能共存）；
        # 套2 是单片，可用 L2 单格料。最大数=2，候选组合按序 (0,1) 失败、(0,2) 成功。
        lots = [self.lot(1, "红", [(0, 0), (0, 1)]),
                self.lot(2, "红", [(0, 0)])]
        kits = [[self.spec("红", DOM_H)], [self.spec("红", DOM_H)],
                [self.spec("红", ONE)]]
        chosen, assign = server.solve_kits(kits, lots)
        self.assertEqual(chosen, [0, 2])
        self.assertEqual(assign[(0, 0)]["scrap_id"], 1)
        self.assertEqual(assign[(2, 0)]["scrap_id"], 2)

    def test_no_solution_returns_empty(self):
        lots = [self.lot(1, "蓝", [(0, 0)])]
        kits = [[self.spec("蓝", DOM_H)]]  # 蓝色但形状是两格多米诺，料只有一格
        chosen, assign = server.solve_kits(kits, lots)
        self.assertEqual(chosen, [])
        self.assertEqual(assign, {})

    def test_disconnected_spec_rejected(self):
        with self.assertRaises(server.ApiError) as cm:
            server.validate_piece_spec({"color": "红", "cells": [[0, 0], [2, 2]],
                                        "rotations": [0]})
        self.assertEqual(cm.exception.code, 400)


# ---------------------------------------------------------------- HTTP 端到端基类
class HttpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pc_test_")
        self.db = os.path.join(self.tmp, "test.db")
        self.proc, self.base = sd.launch(self.db)
        self.ctx = sd.bootstrap(self.base)

    def tearDown(self):
        sd.stop(self.proc)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, method, path, body=None):
        return sd.call(self.base, method, path, body)

    def req(self, method, path, body=None, expect=(200,)):
        return sd.req(self.base, method, path, body, expect=expect)

    def kit(self, kid):
        _c, obj = self.req("GET", f"/kits/{kid}")
        return obj

    def scrap(self, key):
        return self.ctx["lots"][key]["id"]

    def submit_batch(self, items, request_id=None, expect=(201,)):
        body = {"items": items}
        if request_id:
            body["request_id"] = request_id
        return self.req("POST", "/kits", body, expect=expect)

    def dom_kit(self, recipient="学员", color="朱红", rotations=(0, 90)):
        return {"recipient": recipient,
                "pieces": [{"color": color, "cells": [[0, 0], [0, 1]],
                            "rotations": list(rotations)}]}


class RegistrationTests(HttpCase):
    def test_register_requires_confirmed_cut_and_is_idempotent(self):
        red = self.ctx["lots"]["red"]
        src = red["source"]
        # 重复登记同一刀 → 幂等
        code, out = self.req("POST", "/scraps/register",
                             {"sheet_id": src["sheet_id"], "seq": src["seq"],
                              "color": "朱红"}, expect=(200,))
        self.assertTrue(out["idempotent"])
        _c, lst = self.req("GET", "/scraps")
        self.assertEqual(len(lst["scraps"]), 5)
        # 不存在的单/步 → 404
        code, _ = self.call("POST", "/scraps/register",
                           {"sheet_id": 9999, "seq": 1, "color": "红"})
        self.assertEqual(code, 404)
        # 颜色为空 → 400
        code, _ = self.call("POST", "/scraps/register",
                           {"sheet_id": src["sheet_id"], "seq": src["seq"], "color": "  "})
        self.assertEqual(code, 400)

    def test_unconfirmed_and_non_cut_steps_cannot_register(self):
        import demo as olddemo  # 原 9×11 双桥样板，含换夹/翻面步骤
        _c, paper = self.req("POST", "/papers", {
            "name": "规则校验纸", "width": 9, "height": 11, "grid": olddemo.GRID,
            "initial_clamps": [{"side": "N", "a": 0, "b": 3}]}, expect=(201,))
        _c, sheet = self.req("POST", f"/papers/{paper['id']}/sheets", {}, expect=(201,))
        _c, detail = self.req("GET", f"/sheets/{sheet['id']}")
        pending_cut = next(s for s in detail["steps"]
                           if s["type"] == "CUT" and s["status"] == "PENDING")
        pending_other = next(s for s in detail["steps"] if s["type"] != "CUT")
        # 未确认的 CUT 步骤 → 409
        code, payload = self.call("POST", "/scraps/register",
                                  {"sheet_id": sheet["id"], "seq": pending_cut["seq"],
                                   "color": "红"})
        self.assertEqual(code, 409, payload)
        # 非 CUT 步骤（换夹等）→ 400
        code, payload = self.call("POST", "/scraps/register",
                                  {"sheet_id": sheet["id"], "seq": pending_other["seq"],
                                   "color": "红"})
        self.assertEqual(code, 400, payload)


class BatchAllocationTests(HttpCase):
    BATCH_ITEMS = [
        {"recipient": "阿明", "pieces": [{"color": "朱红", **DOM}, {"color": "靛蓝", **SQ4}]},
        {"recipient": "阿华", "pieces": [{"color": "朱红", **DOM}]},
        {"recipient": "阿芳", "pieces": [{"color": "草绿", **LINE4}]},
        {"recipient": "阿强", "pieces": [{"color": "赭石", **DOM_H}]},
        {"recipient": "阿琳", "pieces": [{"color": "藤紫", **L3}]},
        {"recipient": "阿珍", "pieces": [{"color": "金色", **ONE}]},
    ]

    def test_limits_and_spec_validation(self):
        code, p = self.call("POST", "/kits", {"items": [self.dom_kit() for _ in range(9)]})
        self.assertEqual(code, 400, p)
        code, p = self.call("POST", "/kits",
                            {"items": [{"recipient": "x", "pieces": [ONE] * 5}]})
        self.assertEqual(code, 400, p)
        code, p = self.call("POST", "/kits",
                            {"items": [{"recipient": "x",
                                        "pieces": [{"color": "红", "cells": [[0, 0], [3, 3]],
                                                    "rotations": [0]}]}]})
        self.assertEqual(code, 400, p)
        code, p = self.call("POST", "/kits",
                            {"items": [{"recipient": "x",
                                        "pieces": [{"color": "红", "cells": [[0, 0], [0, 1]],
                                                    "rotations": [45]}]}]})
        self.assertEqual(code, 400, p)
        code, p = self.call("POST", "/kits", {"items": []})
        self.assertEqual(code, 400, p)

    def test_full_batch_allocation_roster_and_idempotent_submit(self):
        code, b1 = self.submit_batch(self.BATCH_ITEMS, request_id="batch-full")
        self.assertEqual(code, 201)
        self.assertEqual(b1["allocated_count"], 5)
        self.assertEqual([a["ord"] for a in b1["allocated"]], [0, 1, 2, 3, 4])
        self.assertEqual([u["ord"] for u in b1["unmatched"]], [5])
        self.assertIn("金色", b1["unmatched"][0]["reason"])
        # 每个落点都确实落在同色余料的形状格内，且全库预约格两两不相交
        _c, slist = self.req("GET", "/scraps")
        reserved = {}
        for sc in slist["scraps"]:
            for f in sc["fragments"]:
                for q in f["cells"]:
                    if q["state"] == "RESERVED":
                        key = (sc["id"], q["r"], q["c"])
                        self.assertNotIn(key, reserved, "预约格重复占用")
                        reserved[key] = q["reservation"]["kit_id"]
        self.assertEqual(len(reserved), 17)  # 红 2套×2 + 蓝4 + 绿4 + 赭2 + 紫3
        # 批次 request_id 重放 → 同一批次、同一结果
        code, b2 = self.submit_batch(self.BATCH_ITEMS, request_id="batch-full", expect=(201,))
        self.assertEqual(b2["batch_id"], b1["batch_id"])
        self.assertEqual(b2["allocated_count"], 5)
        _c, kits = self.req("GET", "/kits")
        self.assertEqual(len(kits["kits"]), 6)  # 重放没有再建一套

    def test_existing_reservations_visible_to_next_batch_and_unmatched_uses_nothing(self):
        _c, b1 = self.submit_batch(self.BATCH_ITEMS, request_id="batch1")
        self.assertEqual(b1["allocated_count"], 5)
        red_id = self.scrap("red")
        # 红料上 T 与底左两对已被预约，剩余三格互不共边 → 再来两个红多米诺整套失败
        _c, b2 = self.submit_batch([self.dom_kit("后到甲"), self.dom_kit("后到乙")],
                                    request_id="batch2")
        self.assertEqual(b2["allocated_count"], 0)
        self.assertEqual(len(b2["unmatched"]), 2)
        _c, red = self.req("GET", f"/scraps/{red_id}")
        self.assertEqual(red["counts"]["reserved"], 4)  # 仍只有第一批的 4 个红预约格
        self.assertEqual(red["counts"]["picked"], 0)


class FragmentationAndPickTests(HttpCase):
    def test_pick_splits_lot_and_other_reservation_continues(self):
        _c, b = self.submit_batch([self.dom_kit("阿明"), self.dom_kit("阿华")],
                                  request_id="frag-batch")
        self.assertEqual(b["allocated_count"], 2)
        km, kh = b["allocated"][0]["kit_id"], b["allocated"][1]["kit_id"]
        # 求解器确定性的首选落点：阿明=红 H 左上横，阿华=底部左横
        self.assertEqual(b["kits"][0]["pieces"][0]["current_placement"]["cells"],
                         [[2, 3], [2, 4]])
        self.assertEqual(b["kits"][1]["pieces"][0]["current_placement"]["cells"],
                         [[4, 3], [4, 4]])
        # 实取阿明片（request_id 幂等键）
        code, pk = self.req("POST", f"/kits/{km}/pieces/0/pick",
                            {"request_id": "pick-ming"})
        self.assertFalse(pk["idempotent"])
        # 红料拆分：至少两个碎片，阿华预约完整位于其中一个碎片且带预约标记
        _c, red = self.req("GET", f"/scraps/{self.scrap('red')}")
        self.assertGreaterEqual(len(red["fragments"]), 2)
        hua_cells = {(4, 3), (4, 4)}
        host = [f for f in red["fragments"]
                if hua_cells <= {(q["r"], q["c"]) for q in f["cells"]}]
        self.assertEqual(len(host), 1)
        marks = {(q["r"], q["c"]): q for q in host[0]["cells"]
                 if q["state"] == "RESERVED"}
        for cell in hua_cells:
            self.assertEqual(marks[cell]["reservation"]["kit_id"], kh)
        # 重送同一取料确认：幂等且不重复耗用
        code, replay = self.req("POST", f"/kits/{km}/pieces/0/pick",
                                {"request_id": "pick-ming"})
        self.assertTrue(replay["idempotent"])
        _c, red2 = self.req("GET", f"/scraps/{self.scrap('red')}")
        self.assertEqual(red2["counts"]["picked"], 2)
        _c, ops = self.req("GET", "/ops")
        picks = [e for e in ops["ops"] if e["kind"] == "PIECE_PICKED" and e["ref"] == f"{km}:0"]
        self.assertEqual(len(picks), 1)
        # 阿华的预约仍可正常实取 → 整套 READY
        _c, pk2 = self.req("POST", f"/kits/{kh}/pieces/0/pick", {})
        self.assertEqual(pk2["kit"]["status"], "READY")
        # 未知片 → 404
        code, _ = self.call("POST", f"/kits/{kh}/pieces/7/pick", {})
        self.assertEqual(code, 404)

    def test_distribute_requires_all_pieces_picked(self):
        items = [{"recipient": "两套片", "pieces": [{"color": "朱红", **DOM},
                                                     {"color": "靛蓝", **SQ4}]}]
        _c, b = self.submit_batch(items)
        kid = b["allocated"][0]["kit_id"]
        code, p = self.call("POST", f"/kits/{kid}/distribute", {})
        self.assertEqual(code, 409)
        self.assertIn("未实际取齐", p["error"])
        self.req("POST", f"/kits/{kid}/pieces/0/pick", {})
        code, p = self.call("POST", f"/kits/{kid}/distribute", {})
        self.assertEqual(code, 409)  # 蓝片仍未取
        self.req("POST", f"/kits/{kid}/pieces/1/pick", {})
        _c, d = self.req("POST", f"/kits/{kid}/distribute", {})
        self.assertEqual(d["kit"]["status"], "DISTRIBUTED")
        # 发放幂等
        _c, d2 = self.req("POST", f"/kits/{kid}/distribute", {})
        self.assertTrue(d2["idempotent"])


class DamageAndReplenishTests(HttpCase):
    def test_cancel_unpicked_placement_then_replenish_and_issue(self):
        _c, b = self.submit_batch([{"recipient": "阿琳",
                                    "pieces": [{"color": "藤紫", **L3}]}],
                                  request_id="lin-batch")
        kid = b["allocated"][0]["kit_id"]
        q = b["kits"][0]["pieces"][0]["current_placement"]
        self.assertEqual(q["cells"], [[9, 3], [10, 3], [10, 4]])
        bad = q["cells"][0]
        code, dm = self.req("POST", f"/scraps/{self.scrap('purple')}/damage",
                            {"cells": [bad], "note": "污损", "request_id": "d1"})
        self.assertEqual(dm["affected"][0]["action"], "PLACEMENT_CANCELLED")
        k = self.kit(kid)
        self.assertEqual(k["pieces"][0]["status"], "CANCELLED")
        self.assertEqual(k["missing_pieces"], [0])
        _c, sc = self.req("GET", f"/scraps/{self.scrap('purple')}")
        self.assertEqual(sc["counts"]["bad"], 1)
        self.assertEqual(sc["counts"]["reserved"], 0)
        states = {(q["r"], q["c"]): q for f in sc["fragments"] for q in f["cells"]}
        self.assertTrue(states[(10, 3)]["state"] == "FREE")   # 完好格已释放
        self.assertTrue(states[(10, 4)]["state"] == "FREE")
        self.assertTrue(states[(9, 3)]["bad"])                # 坏格保留标记
        # 补齐：求解器找到避开坏格的新落点
        _c, rp = self.req("POST", f"/kits/{kid}/replenish", {"request_id": "r1"})
        self.assertTrue(rp["changed"])
        new_pl = rp["new_placements"][0]["placement"]
        self.assertEqual(new_pl["cells"], [[9, 4], [10, 4], [10, 5]])
        self.assertNotIn(tuple(bad), {tuple(c) for c in new_pl["cells"]})
        _c, pk = self.req("POST", f"/kits/{kid}/pieces/0/pick", {})
        self.assertEqual(pk["kit"]["status"], "READY")
        _c, d = self.req("POST", f"/kits/{kid}/distribute", {})
        self.assertEqual(d["kit"]["status"], "DISTRIBUTED")
        k = self.kit(kid)
        self.assertEqual([p["state"] for p in k["pieces"][0]["placements"]],
                         ["CANCELLED", "PICKED"])  # 旧落点与新来源都可查

    def test_picked_piece_scrapped_consumption_kept_then_replenish(self):
        _c, b = self.submit_batch([self.dom_kit("阿明")], request_id="scrap-batch")
        kid = b["allocated"][0]["kit_id"]
        _c, pk = self.req("POST", f"/kits/{kid}/pieces/0/pick",
                          {"request_id": "pick-old"})
        self.assertEqual(pk["kit"]["status"], "READY")
        code, dm = self.req("POST", f"/scraps/{self.scrap('red')}/damage",
                            {"cells": [[2, 3]]})
        self.assertEqual(dm["affected"][0]["action"], "PIECE_SCRAPPED")
        k = self.kit(kid)
        self.assertEqual(k["pieces"][0]["status"], "SCRAPPED")
        self.assertEqual(k["status"], "SHORT")
        _c, red = self.req("GET", f"/scraps/{self.scrap('red')}")
        self.assertEqual(red["counts"]["picked"], 2)  # 原耗用保留
        self.assertEqual(red["counts"]["bad"], 1)
        # 补配新多米诺（底部左横）
        _c, rp = self.req("POST", f"/kits/{kid}/replenish", {})
        self.assertTrue(rp["changed"])
        self.assertEqual(rp["new_placements"][0]["placement"]["cells"],
                         [[4, 3], [4, 4]])
        _c, pk2 = self.req("POST", f"/kits/{kid}/pieces/0/pick",
                           {"request_id": "pick-new"})
        self.assertEqual(pk2["kit"]["status"], "READY")
        _c, _d = self.req("POST", f"/kits/{kid}/distribute", {})
        _c, red2 = self.req("GET", f"/scraps/{self.scrap('red')}")
        self.assertEqual(red2["counts"]["picked"], 4)  # 旧2 + 新2，耗用都保留

    def test_replenish_without_solution_is_atomic(self):
        _c, b = self.submit_batch([{"recipient": "无解",
                                    "pieces": [{"color": "朱红", **L3}]}])
        kid = b["allocated"][0]["kit_id"]
        red_id = self.scrap("red")
        _c, red = self.req("GET", f"/scraps/{red_id}")
        all_cells = [[c[0], c[1]] for c in red["cells"]]
        # 把整块红料全部补登污损 → 既有落点取消，且再无可用红格
        code, dm = self.req("POST", f"/scraps/{red_id}/damage", {"cells": all_cells})
        self.assertEqual(dm["affected"][0]["action"], "PLACEMENT_CANCELLED")
        code, p = self.call("POST", f"/kits/{kid}/replenish", {})
        self.assertEqual(code, 409)
        self.assertIn("未预约任何新落点", p["error"])
        k = self.kit(kid)
        self.assertEqual(k["pieces"][0]["status"], "CANCELLED")
        self.assertEqual(len(k["pieces"][0]["placements"]), 1)  # 没有预约任何新落点
        _c, red2 = self.req("GET", f"/scraps/{red_id}")
        self.assertEqual(red2["counts"]["reserved"], 0)

    def test_damage_on_one_shared_lot_preserves_other_reservation(self):
        # 两块红多米诺预约同一块红 H 料：阿明=T 左上横，阿华=底部左横
        _c, b = self.submit_batch([self.dom_kit("阿明"), self.dom_kit("阿华")],
                                  request_id="shared-lot")
        ka, kh = b["allocated"][0]["kit_id"], b["allocated"][1]["kit_id"]
        red_id = self.scrap("red")
        # 只报坏阿明落点中的 (2,3)
        code, dm = self.req("POST", f"/scraps/{red_id}/damage", {"cells": [[2, 3]]})
        self.assertEqual(len(dm["affected"]), 1)
        self.assertEqual(dm["affected"][0]["kit_id"], ka)
        self.assertEqual(dm["affected"][0]["action"], "PLACEMENT_CANCELLED")
        # 阿明片取消、其完好格 (2,4) 释放；坏格 (2,3) 保留
        ka_obj = self.kit(ka)
        self.assertEqual(ka_obj["pieces"][0]["status"], "CANCELLED")
        _c, red = self.req("GET", f"/scraps/{red_id}")
        self.assertEqual(red["counts"]["bad"], 1)
        self.assertEqual(red["counts"]["reserved"], 2)  # 只剩阿华的两格
        cells = {(q["r"], q["c"]): q for f in red["fragments"] for q in f["cells"]}
        self.assertEqual(cells[(2, 4)]["state"], "FREE")
        self.assertEqual(cells[(4, 3)]["reservation"]["kit_id"], kh)
        self.assertEqual(cells[(4, 4)]["reservation"]["kit_id"], kh)
        # 阿华的有效落点不受影响，可继续实取并发放
        _c, pk = self.req("POST", f"/kits/{kh}/pieces/0/pick", {})
        self.assertEqual(pk["kit"]["status"], "READY")
        self.req("POST", f"/kits/{kh}/distribute", {})
        # 阿明补齐：在释放出的上横 (2,4)-(2,5) 找到新落点
        _c, rp = self.req("POST", f"/kits/{ka}/replenish", {})
        self.assertTrue(rp["changed"])
        self.assertEqual(rp["new_placements"][0]["placement"]["cells"], [[2, 4], [2, 5]])
        _c, pk2 = self.req("POST", f"/kits/{ka}/pieces/0/pick", {})
        self.assertEqual(pk2["kit"]["status"], "READY")
        _c, d = self.req("POST", f"/kits/{ka}/distribute", {})
        self.assertEqual(d["kit"]["status"], "DISTRIBUTED")

    def test_distributed_kit_damage_triggers_recall(self):
        _c, b = self.submit_batch([{"recipient": "阿芳",
                                    "pieces": [{"color": "草绿", **LINE4}]}],
                                  request_id="fang-batch")
        kid = b["allocated"][0]["kit_id"]
        _c, _pk = self.req("POST", f"/kits/{kid}/pieces/0/pick",
                           {"request_id": "pick-fang"})
        _c, _d = self.req("POST", f"/kits/{kid}/distribute", {})
        code, dm = self.req("POST", f"/scraps/{self.scrap('green')}/damage",
                            {"cells": [[7, 6]], "note": "发放后污损"})
        self.assertEqual(dm["affected"][0]["action"], "KIT_RECALL")
        k = self.kit(kid)
        self.assertEqual(k["status"], "RECALL_PENDING")
        self.assertEqual(k["affected_pieces"], [0])
        self.assertEqual(k["recall"]["affected"][0]["piece_ord"], 0)
        # 待召回套料不能再次发放
        code, p = self.call("POST", f"/kits/{kid}/distribute", {})
        self.assertEqual(code, 409)
        # 确认召回；重复确认幂等
        _c, rc = self.req("POST", f"/kits/{kid}/recall", {})
        self.assertEqual(rc["kit"]["status"], "RECALLED")
        _c, rc2 = self.req("POST", f"/kits/{kid}/recall", {})
        self.assertTrue(rc2["idempotent"])
        # 其他余料库状态不受影响
        _c, blue = self.req("GET", f"/scraps/{self.scrap('blue')}")
        self.assertEqual(blue["counts"]["total"], 4)
        self.assertEqual(blue["counts"]["bad"], 0)


class ConcurrencyTests(HttpCase):
    def test_parallel_duplicate_pick_consumes_once(self):
        _c, b = self.submit_batch([self.dom_kit("并发学员")], request_id="c-pick-batch")
        kid = b["allocated"][0]["kit_id"]
        barrier = threading.Barrier(8)
        results = []

        def worker():
            barrier.wait()
            code, payload = sd.call(self.base, "POST",
                                    f"/kits/{kid}/pieces/0/pick",
                                    {"request_id": "same-pick-key"})
            results.append((code, payload.get("idempotent")))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(results), 8)
        self.assertTrue(all(code == 200 for code, _ in results), results)
        self.assertEqual(sum(1 for _, idem in results if not idem), 1, results)
        _c, ops = self.req("GET", "/ops")
        picks = [e for e in ops["ops"] if e["kind"] == "PIECE_PICKED"
                 and e["request_id"] == "same-pick-key"]
        self.assertEqual(len(picks), 1)  # 一致办理顺序中只有一次真实耗用
        _c, red = self.req("GET", f"/scraps/{self.scrap('red')}")
        self.assertEqual(red["counts"]["picked"], 2)

    def test_concurrent_batches_on_unique_lot_only_one_wins(self):
        item = {"recipient": "抢料", "pieces": [{"color": "赭石", **DOM_H}]}
        barrier = threading.Barrier(2)
        results = []

        def worker(rid):
            barrier.wait()
            code, payload = sd.call(self.base, "POST", "/kits",
                                    {"request_id": f"race-batch-{rid}", "items": [item]})
            results.append((code, payload.get("allocated_count")))

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        self.assertEqual(sorted(c for c, _ in results), [201, 201], results)
        self.assertEqual(sorted(n for _, n in results), [0, 1], results)
        _c, ochre = self.req("GET", f"/scraps/{self.scrap('ochre')}")
        self.assertEqual(ochre["counts"]["reserved"], 2)  # 唯一落点只被一套预约

    def test_concurrent_same_batch_request_id_creates_one_batch(self):
        body = {"request_id": "same-batch-key", "items": [self.dom_kit("幂等批次")]}
        barrier = threading.Barrier(4)
        batch_ids = []

        def worker():
            barrier.wait()
            code, payload = sd.call(self.base, "POST", "/kits", body)
            if code == 201:
                batch_ids.append(payload["batch_id"])

        ts = [threading.Thread(target=worker) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        self.assertEqual(len(batch_ids), 4)
        self.assertEqual(len(set(batch_ids)), 1)
        _c, kits = self.req("GET", "/kits")
        self.assertEqual(len(kits["kits"]), 1)


class RestartPersistenceTests(HttpCase):
    def test_restart_keeps_kit_sources_status_and_result(self):
        # 套A：红 DOM + 蓝方，取齐发放
        _c, ba = self.submit_batch([{"recipient": "重启阿明", "pieces": [
            {"color": "朱红", **DOM}, {"color": "靛蓝", **SQ4}]}],
            request_id="restart-a")
        ka = ba["allocated"][0]["kit_id"]
        self.req("POST", f"/kits/{ka}/pieces/0/pick", {"request_id": "ra-red"})
        self.req("POST", f"/kits/{ka}/pieces/1/pick", {"request_id": "ra-blue"})
        self.req("POST", f"/kits/{ka}/distribute", {})
        # 套B：绿长条发放后报坏 → 待召回
        _c, bb = self.submit_batch([{"recipient": "重启阿芳",
                                    "pieces": [{"color": "草绿", **LINE4}]}],
                                   request_id="restart-b")
        kb = bb["allocated"][0]["kit_id"]
        self.req("POST", f"/kits/{kb}/pieces/0/pick", {"request_id": "rb-green"})
        self.req("POST", f"/kits/{kb}/distribute", {})
        self.req("POST", f"/scraps/{self.scrap('green')}/damage",
                 {"cells": [[7, 7]], "request_id": "rb-dmg"})
        port = int(self.base.rsplit(":", 1)[1])
        sd.stop(self.proc)
        self.proc, self.base = sd.launch(self.db, port)  # 同一 db、同一端口重启
        _c, kits = self.req("GET", "/kits")
        by_id = {k["id"]: k for k in kits["kits"]}
        self.assertEqual(by_id[ka]["status"], "DISTRIBUTED")
        self.assertEqual(by_id[kb]["status"], "RECALL_PENDING")
        ka2 = self.kit(ka)
        red_src = ka2["pieces"][0]["current_placement"]["source"]
        blue_src = ka2["pieces"][1]["current_placement"]["source"]
        self.assertEqual((red_src["sheet_id"], red_src["seq"]),
                         (self.ctx["sheet1"], 1))
        self.assertEqual(red_src["scrap_id"], self.ctx["lots"]["red"]["id"])
        self.assertEqual(ka2["pieces"][0]["status"], "PICKED")
        self.assertEqual(blue_src["scrap_id"], self.ctx["lots"]["blue"]["id"])
        kb2 = self.kit(kb)
        self.assertEqual(kb2["affected_pieces"], [0])
        self.assertIsNotNone(kb2["recall"])
        _c, slist = self.req("GET", "/scraps")
        self.assertEqual(len(slist["scraps"]), 5)
        # 唯一约束在重启后仍生效：同一刀不能二次入库
        src = self.ctx["lots"]["red"]["source"]
        code, out = self.call("POST", "/scraps/register",
                              {"sheet_id": src["sheet_id"], "seq": src["seq"],
                               "color": "朱红"})
        self.assertEqual(code, 200)
        self.assertTrue(out["idempotent"])


class ExampleScriptTests(unittest.TestCase):
    def _run_script(self, name, marker):
        proc = subprocess.run([sys.executable, os.path.join(HERE, name)],
                              cwd=HERE, capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0,
                         f"{name} 失败：\nSTDOUT:\n{proc.stdout[-4000:]}\nSTDERR:\n{proc.stderr[-4000:]}")
        self.assertIn(marker, proc.stdout)

    def test_scrap_demo_script_end_to_end(self):
        self._run_script("scrap_demo.py", "示例完成")

    def test_legacy_demo_script_still_passes(self):
        self._run_script("demo.py", "演示完成")


if __name__ == "__main__":
    unittest.main(verbosity=2)
