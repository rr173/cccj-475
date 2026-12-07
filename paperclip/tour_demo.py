#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
巡展交接 · 本机 HTTP 走通示例（自起自停 server.py，仅用标准库）

场景（沿用 scrap_demo 的 12×10 剪纸样板与五块余料，另建 4 块已贴纸层的 6×6 展板
甲/乙/丙/丁；地点：CLASSROOM 纸艺教室、V_A 城东文化馆、V_B 河西社区馆、V_C 南山艺术馆）：

1. 开第一轮巡展单 T1：甲、乙、丙、丁四块“未挂展 + 有纸层 + 未被占用”的板整体受理，
   开单即占用；占用期间申请挂展被 409 拒绝。
2. 运单 W1（教室→城东馆，甲+乙，前序=本单起点）登记后，**先传后段**：
   乙的后续段 W3（城东馆→河西馆，前序 W1）两端扫描先补齐，因前序 W1 尚未确认而
   保留并显示“待确认前序”；W1 两端扫描一到，W1 与已就绪的 W3 同事务级联认定。
3. **分板回校**：甲的回校运单 W2（城东馆→教室）补齐两端扫描 → 甲单独确认回校，
   只解除甲的占用，甲立刻可重新挂展；丁经 W4→WD 也单独回校。
4. 丙从教室登记两个同前序备选 W5（→河西馆，登记在先）/W6（→南山馆，改道备选）：
   W5 先确认，起点被使用，后来的 W6 支路显示“起点已被更早运单使用”。
5. **在外接棒 + 同一次补传的备选裁决**：丙在河西馆确认到达后，开第二轮 T2 把丙作为
   RELAY 板（指定 T1 + 约定接棒场馆 V_B）；T2 登记两个同起点备选 W7（→南山馆，在先）
   /W8（→城东馆，在后）与回校段 W10（前序 W7），并**先把 W7/W8/W10 的两端扫描全部
   补齐**；T1 的同馆接棒运单 W9（V_B→V_B，指定下一单 T2）两端扫描确认后，T2 起点
   立即生效，W7/W8 同时就绪 → 按登记先后只确认 W7，W8 判无法接续；W10 随之级联确认，
   丙经 T2 回校、占用解除。
6. 乙在外时预订第三轮 T3（V_B 接棒），并预登记下游 W11、旧单接棒运单 W15；
   老师改让乙回校：回校段 W12 确认 → 只解除乙的占用，同时关闭未履行的接棒预订 T3、
   阻断 W15 与下游 W11（扫描保留、原因可查）；乙随后可重新挂展。
7. 消息编号幂等：同 msg_id 同运单/端/板集重送返回原回执；同号改板集 → 409；
   清单外板上报 → 409。
8. 重启同一 db：三张巡展单、逐板路径/保管方/占用状态、阻断原因与原扫描、幂等回执均保持。

运行：python3 tour_demo.py
测试：python3 test_tours.py
"""
import json
import os
import tempfile

import scrap_demo as sd

HERE = os.path.dirname(os.path.abspath(__file__))

CL = {"code": "CLASSROOM", "name": "纸艺教室"}
VA = {"code": "V_A", "name": "城东文化馆"}
VB = {"code": "V_B", "name": "河西社区馆"}
VC = {"code": "V_C", "name": "南山艺术馆"}

DOM = {"cells": [[0, 0], [0, 1]], "rotations": [0, 90]}
SQ4 = {"cells": [[0, 0], [0, 1], [1, 0], [1, 1]], "rotations": [0]}
L3 = {"cells": [[0, 0], [1, 0], [1, 1]], "rotations": [0, 90, 180, 270]}
DOMH = {"cells": [[0, 0], [0, 1]], "rotations": [0]}


def must(base, method, path, body=None, expect=(200,)):
    code, payload = sd.call(base, method, path, body)
    assert code in expect, f"{method} {path} -> {code}（期望 {expect}）：" \
                           f"{json.dumps(payload, ensure_ascii=False)[:1200]}"
    return code, payload


def reject(base, method, path, body, code, fragment=None):
    got, payload = sd.call(base, method, path, body)
    assert got == code, f"{method} {path} 期望 {code}，实际 {got}：{payload}"
    if fragment:
        assert fragment in payload.get("error", ""), \
            f"错误信息应含 {fragment!r}：{payload}"
    return payload


def make_board_with_piece(base, code, color_spec, rid):
    """登记一块 6×6 展板，发放并贴入一片纸（返回 board_id）。"""
    _c, b = must(base, "POST", "/boards",
                  {"code": code, "name": f"{code}巡展板", "width": 6, "height": 6},
                  expect=(201,))
    bid = b["board"]["id"]
    spec = dict(color_spec[1])
    spec["color"] = color_spec[0]
    _c, batch = must(base, "POST", "/kits",
                    {"request_id": f"{rid}-batch",
                     "items": [{"recipient": "巡展布展班", "pieces": [spec]}]},
                    expect=(201,))
    allocated = batch["allocated"]
    assert len(allocated) == 1 and allocated[0]["pieces"], batch
    kid = allocated[0]["kit_id"]
    for p in allocated[0]["pieces"]:
        must(base, "POST", f"/kits/{kid}/pieces/{p['ord']}/pick",
             {"request_id": f"{rid}-pick-k{kid}-p{p['ord']}"})
    must(base, "POST", f"/kits/{kid}/distribute",
         {"request_id": f"{rid}-dist-k{kid}"})
    _c, out = must(base, "POST", f"/boards/{bid}/paste",
                   {"kit_id": kid, "piece_ord": 0, "rotation": 0,
                    "position": [1, 1], "request_id": f"{rid}-paste"}, expect=(201,))
    assert out["receipt"]["mapping"], out
    return bid


def open_tour(base, code, name, boards, rid):
    _c, out = must(base, "POST", "/tours",
                   {"request_id": rid, "code": code, "name": name, "boards": boards},
                   expect=(201,))
    return out["tour"]


def register_wb(base, tid, body, rid=None):
    if rid:
        body = dict(body)
        body["request_id"] = rid
    _c, out = must(base, "POST", f"/tours/{tid}/waybills", body, expect=(201,))
    return out["waybill_id"], out


def scan(base, tid, wid, msg_id, end, boards):
    return must(base, "POST", f"/tours/{tid}/waybills/{wid}/scans",
                {"msg_id": msg_id, "end": end, "boards": boards})[1]


def get_tour(base, tid):
    return must(base, "GET", f"/tours/{tid}")[1]


def get_board(base, bid):
    return must(base, "GET", f"/boards/{bid}")[1]


def member(tour, bid):
    return next(m for m in tour["boards"] if m["board_id"] == bid)


def seg(tour, bid, wid):
    return next(s for m in tour["boards"] if m["board_id"] == bid
                for s in m["segments"] if s["waybill_id"] == wid)


def print_tour_report(base, tid, title):
    t = get_tour(base, tid)
    print(f"      ┌─ 巡展单#{t['id']}「{t['code']}」{t['name']} "
          f"状态={t['status_zh']} 汇总={json.dumps(t['summary'], ensure_ascii=False)}")
    for m in t["boards"]:
        cust = m["custodian"]
        print(f"      │  板#{m['board_id']}「{m['board_code']}」{m['role_zh']} "
              f"名单状态={m['state_zh']}｜最后保管方=「{cust['name']}」({cust['code']}) "
              f"可回教室复用={m['reusable_in_classroom']}")
        if m["from_tour"]:
            print(f"      │    指定当前单=#{m['from_tour']['id']}「{m['from_tour']['code']}」 "
                  f"约定接棒场馆=「{m['relay_venue']['name']}」 起点生效={m['start']['effective']}")
        for s in m["segments"]:
            ends = "/".join(f"{k}:{'✓' if v['scanned'] else '缺'}"
                            for k, v in s["scan_ends"].items())
            kind_zh = "接棒" if s["kind"] == "RELAY" else "普通"
            print(f"      │    运单#{s['waybill_id']} 序{s['waybill_seq']} "
                  f"{kind_zh} {s['from']['code']}→{s['to']['code']} "
                  f"[{ends}] => {s['state_zh']}｜{s['diagnosis']['code']} "
                  f"{s['diagnosis']['message'][:64]}")
    print(f"      └─ {title}")
    return t


def main():
    work = tempfile.mkdtemp(prefix="paperclip_tour_demo_")
    db_path = os.path.join(work, "tour.db")
    proc, base = sd.launch(db_path)
    port = int(base.rsplit(":", 1)[1])
    try:
        print("=" * 92)
        print("纸艺教室 · 展板巡展交接 HTTP 演示（开单 → 运单前序 → 两端补传 → 逐板认定 → "
              "分板回校 → 在外接棒/备选裁决 → 重启持久化）")
        print("=" * 92)

        print("\n[0] 复用余料夹具（12×10 样板 → 五块余料 → 套料发放 → 贴板），建四块有纸层展板")
        ctx = sd.bootstrap(base)
        print(f"      余料：朱红#{ctx['lots']['red']['id']} 靛蓝#{ctx['lots']['blue']['id']} "
              f"藤紫#{ctx['lots']['purple']['id']} 赭石#{ctx['lots']['ochre']['id']}")
        jia = make_board_with_piece(base, "甲", ("朱红", DOM), "tour-jia")
        yi = make_board_with_piece(base, "乙", ("靛蓝", SQ4), "tour-yi")
        bing = make_board_with_piece(base, "丙", ("藤紫", L3), "tour-bing")
        ding = make_board_with_piece(base, "丁", ("赭石", DOMH), "tour-ding")
        print(f"      展板：甲=#{jia}（朱红多米诺） 乙=#{yi}（靛蓝方） 丙=#{bing}（藤紫L） "
              f"丁=#{ding}（赭石多米诺），均 IDLE 且有纸层")

        print("\n[1] 开第一轮巡展单 T1：四块教室起运板同单受理（开单整体校验，失败整体拒绝）")
        t1 = open_tour(base, "T1-2026秋", "2026 秋季巡展·第一轮", [
            {"board_id": jia, "kind": "CLASSROOM"},
            {"board_id": yi, "kind": "CLASSROOM"},
            {"board_id": bing, "kind": "CLASSROOM"},
            {"board_id": ding, "kind": "CLASSROOM"},
        ], "tour-t1-open")
        T1 = t1["id"]
        assert t1["summary"]["board_count"] == 4 and t1["summary"]["occupied_count"] == 4
        print(f"      ✔ 巡展单#{T1}「{t1['code']}」受理，op_seq 见 /ops；四块板即刻处于巡展占用")
        reject(base, "POST", f"/boards/{jia}/hang", {}, 409, "巡展交接中")
        print(f"      ✔ 占用期间 POST /boards/{jia}/hang 被 409 拒绝（贴新纸/移层同理，测试覆盖）")

        print("\n[2] 登记运单：W1 教室→城东馆(甲+乙,前序=起点)；W2 甲回校；W3 乙续赴河西馆；")
        print("    W4 丁→河西馆；W5/W6 丙的两个同前序备选（→河西馆/→南山馆，登记先后裁决）")
        w1, _ = register_wb(base, T1, {
            "code": "YD-W1", "from": CL, "to": VA,
            "boards": [{"board_id": jia, "pred": {"type": "START"}},
                       {"board_id": yi, "pred": {"type": "START"}}]}, "tour-w1")
        w2, _ = register_wb(base, T1, {
            "code": "YD-W2-甲回校", "from": VA, "to": CL,
            "boards": [{"board_id": jia, "pred": {"type": "WAYBILL", "waybill_id": w1}}]}, "tour-w2")
        w3, _ = register_wb(base, T1, {
            "code": "YD-W3-乙赴河西", "from": VA, "to": VB,
            "boards": [{"board_id": yi, "pred": {"type": "WAYBILL", "waybill_id": w1}}]}, "tour-w3")
        w4, _ = register_wb(base, T1, {
            "code": "YD-W4-丁赴河西", "from": CL, "to": VB,
            "boards": [{"board_id": ding, "pred": {"type": "START"}}]}, "tour-w4")
        wd, _ = register_wb(base, T1, {
            "code": "YD-WD-丁回校", "from": VB, "to": CL,
            "boards": [{"board_id": ding, "pred": {"type": "WAYBILL", "waybill_id": w4}}]}, "tour-wd")
        w5, _ = register_wb(base, T1, {
            "code": "YD-W5-丙首选河西", "from": CL, "to": VB,
            "boards": [{"board_id": bing, "pred": {"type": "START"}}]}, "tour-w5")
        w6, _ = register_wb(base, T1, {
            "code": "YD-W6-丙改道南山", "from": CL, "to": VC,
            "boards": [{"board_id": bing, "pred": {"type": "START"}}]}, "tour-w6")
        print(f"      运单号：W1=#{w1} W2=#{w2} W3=#{w3} W4=#{w4} WD=#{wd} W5=#{w5} W6=#{w6}")

        print("\n[3] 先传后段：W3（乙的后段）两端扫描先补齐——此时 W1 尚无扫描，认定被保留")
        r = scan(base, T1, w3, "m-w3-from", "FROM", [yi])
        r = scan(base, T1, w3, "m-w3-to", "TO", [yi])
        t = get_tour(base, T1)
        s3 = seg(t, yi, w3)
        assert s3["state"] == "PENDING" and s3["diagnosis"]["code"] == "WAIT_PREDECESSOR", s3
        print(f"      W3/乙 状态={s3['state_zh']}，诊断={s3['diagnosis']['code']}："
              f"{s3['diagnosis']['message'][:70]}")
        print("      再补 W1 两端扫描（发出端一次扫甲+乙，接收端分次/同集均可）")
        scan(base, T1, w1, "m-w1-from", "FROM", [jia, yi])
        out = scan(base, T1, w1, "m-w1-to", "TO", [jia, yi])
        t = get_tour(base, T1)
        assert seg(t, jia, w1)["state"] == "CONFIRMED"
        assert seg(t, yi, w1)["state"] == "CONFIRMED"
        s3 = seg(t, yi, w3)
        assert s3["state"] == "CONFIRMED", s3
        print(f"      ✔ W1 对甲/乙同时确认；已补齐扫描的 W3/乙 在同一补传事务内级联确认"
              f"（路径 W1→W3，op 顺序递增）")

        print("\n[4] 分板回校（一）：甲的 W2 两端扫描 → 只解除甲的占用，甲立刻可重新挂展")
        scan(base, T1, w2, "m-w2-from", "FROM", [jia])
        out = scan(base, T1, w2, "m-w2-to", "TO", [jia])
        assert any(e["type"] == "RETURNED" and e["waybill_id"] == w2
                   for s in out["settlements"] for e in s["effects"]), out
        bj = get_board(base, jia)
        assert bj["tour"]["occupied"] is False and bj["tour"]["reusable_in_classroom"] is True
        assert bj["tour"]["custodian"]["code"] == "CLASSROOM"
        _c, h = must(base, "POST", f"/boards/{jia}/hang", {"request_id": "jia-rehang"},
                     expect=(200,))
        print(f"      ✔ 甲最后保管方=纸艺教室，占用已解除；重新申请挂展成功"
              f"（board status={h['board']['status']}）；乙/丙/丁仍占用，互不阻挡")

        print("\n[5] 丁分板回校：W4→WD 两段补齐后丁回校，同样单独解除占用")
        scan(base, T1, w4, "m-w4-from", "FROM", [ding])
        scan(base, T1, w4, "m-w4-to", "TO", [ding])
        scan(base, T1, wd, "m-wd-from", "FROM", [ding])
        scan(base, T1, wd, "m-wd-to", "TO", [ding])
        bd = get_board(base, ding)
        assert bd["tour"]["occupied"] is False and bd["tour"]["custodian"]["code"] == "CLASSROOM"
        print("      ✔ 丁确认回校并解除占用（其他板的路径与扫描不受影响）")

        print("\n[6] 丙的教室备选裁决：W5 两端扫描确认到达河西馆 → 同起点后登记的 W6 失去起点")
        scan(base, T1, w5, "m-w5-from", "FROM", [bing])
        out = scan(base, T1, w5, "m-w5-to", "TO", [bing])
        t = get_tour(base, T1)
        assert seg(t, bing, w5)["state"] == "CONFIRMED"
        s6 = seg(t, bing, w6)
        assert s6["state"] == "BLOCKED" and s6["block_reason"] == "START_ALREADY_USED", s6
        print(f"      ✔ W5/丙 确认（最后保管方=河西社区馆 V_B）；W6/丙 保留登记但判"
              f"「{s6['diagnosis']['code']}」：{s6['diagnosis']['message'][:60]}")

        print("\n[7] 在外接棒：开第二轮 T2，把丙指定 T1 + 约定接棒场馆 V_B 纳入下一单等待接棒")
        t2 = open_tour(base, "T2-2026冬", "2026 冬季巡展·第二轮（河西接棒）", [
            {"board_id": bing, "kind": "RELAY", "from_tour_id": T1,
             "relay_venue": VB}], "tour-t2-open")
        T2 = t2["id"]
        m_bing_t2 = member(get_tour(base, T2), bing)
        assert m_bing_t2["state"] == "WAITING_RELAY" and m_bing_t2["start"]["effective"] is False
        print(f"      ✔ T2=#{T2} 受理：丙为在外接棒板，T2 起点「河西社区馆」待旧单接棒运单生效")

        print("\n[8] T2 登记两个同起点备选 W7(→南山,登记在先)/W8(→城东,在后) 与回校段 W10(前序 W7)，")
        print("    并把 W7/W8/W10 的两端扫描全部先补齐（先传后段，跨接棒生效等待）")
        w7, _ = register_wb(base, T2, {
            "code": "YD-T2-W7-丙赴南山", "from": VB, "to": VC,
            "boards": [{"board_id": bing, "pred": {"type": "START"}}]}, "tour-t2-w7")
        w8, _ = register_wb(base, T2, {
            "code": "YD-T2-W8-丙改道城东", "from": VB, "to": VA,
            "boards": [{"board_id": bing, "pred": {"type": "START"}}]}, "tour-t2-w8")
        w10, _ = register_wb(base, T2, {
            "code": "YD-T2-W10-丙回校", "from": VC, "to": CL,
            "boards": [{"board_id": bing, "pred": {"type": "WAYBILL", "waybill_id": w7}}]},
            "tour-t2-w10")
        for wid, tag in ((w7, "w7"), (w8, "w8"), (w10, "w10")):
            scan(base, T2, wid, f"m-{tag}-from", "FROM", [bing])
            scan(base, T2, wid, f"m-{tag}-to", "TO", [bing])
        t2now = get_tour(base, T2)
        assert seg(t2now, bing, w7)["diagnosis"]["code"] == "WAIT_START_EFFECTIVE"
        assert seg(t2now, bing, w8)["diagnosis"]["code"] == "WAIT_START_EFFECTIVE"
        assert seg(t2now, bing, w10)["diagnosis"]["code"] == "WAIT_PREDECESSOR"
        print("      ✔ 6 条扫描全部保留：W7/W8 等待 T2 起点生效，W10 等待前序 W7 确认")

        print("\n[9] T1 登记同馆接棒运单 W9（V_B→V_B，指定预订下一单 T2，目的地=约定 V_B；")
        print("    可由两轮巡展负责人在同一场馆分别扫发出端/接收端）")
        w9, _ = register_wb(base, T1, {
            "code": "YD-T1-W9-河西同馆接棒", "from": VB, "to": VB, "kind": "RELAY",
            "next_tour_id": T2,
            "boards": [{"board_id": bing, "pred": {"type": "WAYBILL", "waybill_id": w5}}]},
            "tour-t1-w9")
        scan(base, T1, w9, "m-w9-from", "FROM", [bing])
        out = scan(base, T1, w9, "m-w9-to", "TO", [bing])
        conf = out["settlements"][0]
        chain = [c["waybill_id"] for c in conf["newly_confirmed"]]
        blocked = {b["waybill_id"]: b["reason"] for b in conf["newly_blocked"]}
        print(f"      接棒补传一次事务内新确认链（按办理序）：{chain}；阻断：{blocked}")
        assert chain == [w9, w7, w10], chain
        assert blocked.get(w8) == "ALTERNATIVE_NOT_SELECTED", blocked
        t1f, t2f = get_tour(base, T1), get_tour(base, T2)
        assert seg(t1f, bing, w9)["state"] == "CONFIRMED"
        assert member(t1f, bing)["state"] == "HANDED_RELAY"
        assert member(t2f, bing)["state"] == "RETURNED"
        assert seg(t2f, bing, w7)["state"] == "CONFIRMED"
        assert seg(t2f, bing, w8)["state"] == "BLOCKED"
        assert seg(t2f, bing, w8)["block_reason"] == "ALTERNATIVE_NOT_SELECTED"
        assert seg(t2f, bing, w10)["state"] == "CONFIRMED"
        bb = get_board(base, bing)
        assert bb["tour"]["occupied"] is False and bb["tour"]["custodian"]["code"] == "CLASSROOM"
        path_codes = [(e["tour_id"], e["waybill_id"], e["to"]["code"])
                      for e in bb["tour"]["confirmed_path"]]
        print(f"      ✔ W9 确认 → 旧单 T1 对丙到此结束、W9 成为 T2 起点凭据并立即生效；")
        print(f"        W7/W8 同次就绪按登记序选 W7（W8 显示无法接续且不改判）；W10 级联确认；")
        print(f"        丙全程占用直到 W10 回校才解除。确认路径：{path_codes}")

        print("\n[10] 乙的“预订接棒后改道回校”：开 T3 预订 V_B 接棒，预登记下游 W11 与")
        print("     旧单未履行接棒 W15；回校段 W12 先确认 → 回校释放占用并关闭预订及其下游")
        t3 = open_tour(base, "T3-2027春", "2027 迎春巡展·第三轮（乙预订）", [
            {"board_id": yi, "kind": "RELAY", "from_tour_id": T1,
             "relay_venue": VB}], "tour-t3-open")
        T3 = t3["id"]
        w11, _ = register_wb(base, T3, {
            "code": "YD-T3-W11-乙赴城东", "from": VB, "to": VA,
            "boards": [{"board_id": yi, "pred": {"type": "START"}}]}, "tour-t3-w11")
        scan(base, T3, w11, "m-w11-from", "FROM", [yi])
        scan(base, T3, w11, "m-w11-to", "TO", [yi])
        w15, _ = register_wb(base, T1, {
            "code": "YD-T1-W15-乙接棒T3(未履行)", "from": VB, "to": VB, "kind": "RELAY",
            "next_tour_id": T3,
            "boards": [{"board_id": yi, "pred": {"type": "WAYBILL", "waybill_id": w3}}]},
            "tour-t1-w15")
        w12, _ = register_wb(base, T1, {
            "code": "YD-T1-W12-乙改道回校", "from": VB, "to": CL,
            "boards": [{"board_id": yi, "pred": {"type": "WAYBILL", "waybill_id": w3}}]},
            "tour-t1-w12")
        reject(base, "POST", f"/boards/{yi}/hang", {}, 409, "巡展交接中")
        scan(base, T1, w12, "m-w12-from", "FROM", [yi])
        out = scan(base, T1, w12, "m-w12-to", "TO", [yi])
        effects = [e["type"] for s in out["settlements"] for e in s["effects"]]
        assert "RETURNED" in effects and "RELAY_BOOKING_CANCELLED" in effects, effects
        t1f, t3f = get_tour(base, T1), get_tour(base, T3)
        assert member(t1f, yi)["state"] == "RETURNED"
        assert member(t3f, yi)["state"] == "CANCELLED"
        s11 = seg(t3f, yi, w11)
        s15 = seg(t1f, yi, w15)
        assert s11["state"] == "BLOCKED" and s11["block_reason"] == "RESERVATION_CANCELLED"
        assert s11["scan_ends"]["FROM"]["scanned"] and s11["scan_ends"]["TO"]["scanned"]
        assert s15["state"] == "BLOCKED" and s15["block_reason"] == "BOOKING_CANCELLED"
        by = get_board(base, yi)
        assert by["tour"]["occupied"] is False and by["tour"]["reusable_in_classroom"] is True
        must(base, "POST", f"/boards/{yi}/hang", {"request_id": "yi-rehang"}, expect=(200,))
        print(f"      ✔ W12/乙 确认回校 → 乙占用解除；T3 接棒预订置 CANCELLED，")
        print(f"        未履行接棒运单 W15={s15['diagnosis']['code']}、下游 W11="
              f"{s11['diagnosis']['code']}（两端原扫描保留）；乙已重新挂展")

        print("\n[11] 消息编号纪律：同号重送返回原回执；同号改内容 409；清单外板 409")
        msgs_before = len(get_tour(base, T1)["messages"])
        code, replay = sd.call(base, "POST", f"/tours/{T1}/waybills/{w1}/scans", {
            "msg_id": "m-w1-from", "end": "FROM", "boards": [jia, yi]})
        assert code == 200 and replay["message"]["msg_id"] == "m-w1-from", (code, replay)
        assert len(get_tour(base, T1)["messages"]) == msgs_before
        reject(base, "POST", f"/tours/{T1}/waybills/{w1}/scans",
               {"msg_id": "m-w1-from", "end": "FROM", "boards": [jia]}, 409, "唯一")
        reject(base, "POST", f"/tours/{T1}/waybills/{w1}/scans",
               {"msg_id": "m-bad-offlist", "end": "FROM", "boards": [bing]}, 409, "清单外")
        reject(base, "POST", f"/tours/{T1}/waybills/{w1}/scans",
               {"msg_id": "m-w1-from", "end": "TO", "boards": [jia, yi]}, 409, "唯一")
        print("      ✔ 原回执重放不新增消息/认定；改板集/改端一律 409；清单外板不能上报")

        print("\n[12] 按单查询（每板路径/保管方/占用接棒状态/各段缺扫与原因）")
        print_tour_report(base, T1, "T1 第一轮（历史路径完整保留）")
        print_tour_report(base, T2, "T2 第二轮（丙接棒→备选裁决→回校）")
        print_tour_report(base, T3, "T3 第三轮（预订被回校关闭的支路）")

        print("\n[13] 重启服务（同一 db、同一端口）后核对持久化与幂等回执")
        sd.stop(proc)
        proc, base = sd.launch(db_path, port)
        tours = must(base, "GET", "/tours")[1]["tours"]
        by_code = {t["code"]: t for t in tours}
        assert set(by_code) == {"T1-2026秋", "T2-2026冬", "T3-2027春"}, by_code.keys()
        bm = {b["id"]: b for b in must(base, "GET", "/boards")[1]["boards"]}
        for bid in (jia, yi, bing, ding):
            assert bm[bid]["tour"]["occupied"] is False, (bid, bm[bid]["tour"])
        t1r, t2r, t3r = by_code["T1-2026秋"], by_code["T2-2026冬"], by_code["T3-2027春"]
        assert member(t1r, jia)["state"] == "RETURNED"
        assert member(t1r, ding)["state"] == "RETURNED"
        assert member(t1r, bing)["state"] == "HANDED_RELAY"
        assert member(t1r, yi)["state"] == "RETURNED"
        assert member(t2r, bing)["state"] == "RETURNED"
        assert member(t3r, yi)["state"] == "CANCELLED"
        assert seg(t2r, bing, w8)["block_reason"] == "ALTERNATIVE_NOT_SELECTED"
        assert seg(t3r, yi, w11)["block_reason"] == "RESERVATION_CANCELLED"
        code, replay = sd.call(base, "POST", f"/tours/{T1}/waybills/{w9}/scans", {
            "msg_id": "m-w9-to", "end": "TO", "boards": [bing]})
        assert code == 200 and replay["message"]["msg_id"] == "m-w9-to"
        # 重启后同号重送仍返回首次的原回执（原确认链快照），不重新认定、不改历史
        assert [c["waybill_id"] for c in replay["settlements"][0]["newly_confirmed"]] == \
               [w9, w7, w10]
        _c, ops = must(base, "GET", "/ops")
        kinds = [e["kind"] for e in ops["ops"]]
        for k in ("TOUR_OPENED", "TOUR_WAYBILL_REGISTERED", "TOUR_SCAN_MESSAGE",
                  "TOUR_SEGMENT_CONFIRMED", "TOUR_RELAY_HANDOVER",
                  "TOUR_BOARD_RETURNED", "TOUR_RELAY_BOOKING_CANCELLED"):
            assert k in kinds, k
        print(f"      ✔ 重启后三张单状态、逐板路径、阻断原因、扫描与原回执全部保持；"
              f"/ops 中巡展办理序共 {sum(k.startswith('TOUR_') for k in kinds)} 条")

        print("\n" + "=" * 92)
        print("巡展交接演示完成：先传后段级联认定、分板回校逐板释放与复用、在外同馆接棒、")
        print("同前序备选按登记先后裁决、回校关闭未履行接棒及下游、消息幂等/冲突、重启持久化均走通。")
        print("运行自动化测试：python3 test_tours.py")
        print("HTTP 用法见 README「巡展交接（多场馆巡展 · 两端扫码补传 · 逐板交接认定）」一节。")
        print("=" * 92)
    finally:
        sd.stop(proc)


if __name__ == "__main__":
    main()
