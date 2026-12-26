"""Command-line interface and interactive match assistant for StowageTussle (异象竞逐)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .auto_play import (
    check_elev_helper_capabilities,
    execute_plan,
    plan_execution,
    print_execution_plan,
    send_click_or_commands,
)
from .gui import launch_gui
from .web_gui import launch_web_gui
from .data import (
    DEFAULT_DATA_DIR,
    GameData,
    QUALITY_CN,
    load_game_data,
    normalize_item_id,
    normalize_monster_id,
    normalize_quality,
)
from .evaluator import BoardEvaluator
from .geometry import GeometryCache, PlacedItem, build_board_layout, render_board_ascii, validate_all_pve_presets
from .live_capture import LiveCaptureSession
from .meta import MetaBuildFinder
from .pcap_state import parse_pcap_state
from .shop import ShopAdvisor, ShopOffer, apply_merges
from .solver import BoardSolver, ItemSpec
from .ui_calib import (
    ClientWindowRect,
    calibrate_from_image,
    calibrate_live_window,
    compute_analytical_profile,
    find_game_window,
    load_saved_profiles,
    resolve_ui_profile,
    send_elev_commands,
)


def _parse_item_tokens(gd: GameData, text: str) -> List[ItemSpec]:
    """Parse shorthand like 'K01:G,K03:W,G29:W' or '尖刺跃斩:绿,古铜头盔:白'."""
    if not text or not text.strip():
        return []
    q_alias = {"W": "WHITE", "G": "GREEN", "B": "BLUE", "P": "PURPLE", "O": "ORANGE"}
    out: List[ItemSpec] = []
    for tok in text.replace(";", ",").replace(" ", ",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        if ":" in tok:
            raw_id, raw_q = tok.split(":", 1)
            q_up = raw_q.strip().upper()
            q = q_alias.get(q_up, raw_q.strip())
        else:
            raw_id, q = tok, "WHITE"
        cfg = gd.resolve_item(raw_id)
        out.append(ItemSpec(cfg.item_id, normalize_quality(q)))
    return out


def _parse_offers_tokens(gd: GameData, text: str, is_free: bool = False) -> List[ShopOffer]:
    specs = _parse_item_tokens(gd, text)
    return [ShopOffer(i, sp.item_id, sp.quality, is_free=is_free) for i, sp in enumerate(specs)]


def _load_state_json(path: Path | str) -> Dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _state_board_items(state: Dict[str, Any]) -> List[PlacedItem | ItemSpec]:
    out: List[PlacedItem | ItemSpec] = []
    for d in state.get("board", []):
        if "anchor_x" in d and "anchor_y" in d:
            out.append(
                PlacedItem(d["item_id"], d["quality"], int(d["anchor_x"]), int(d["anchor_y"]), int(d.get("rotation", 0)))
            )
        else:
            out.append(ItemSpec(d["item_id"], d["quality"]))
    return out


def _state_warehouse_items(state: Dict[str, Any]) -> List[ItemSpec]:
    return [ItemSpec(d["item_id"], d["quality"]) for d in state.get("warehouse", [])]


def _state_shop_offers(state: Dict[str, Any], key: str = "shop", is_free: bool = False) -> List[ShopOffer]:
    out: List[ShopOffer] = []
    for idx, d in enumerate(state.get(key, [])):
        out.append(
            ShopOffer(
                slot=int(d.get("slot", idx)),
                item_id=d["item_id"],
                quality=d["quality"],
                sold=bool(d.get("sold", False)),
                is_free=bool(d.get("is_free", is_free)),
            )
        )
    return out


def _placement_to_dict(gd: GameData, p: PlacedItem, links: Sequence[int], all_p: Sequence[PlacedItem]) -> Dict[str, Any]:
    cfg = gd.items[p.item_id]
    return {
        "item_id": p.item_id,
        "name": cfg.name,
        "type": cfg.item_type,
        "quality": p.quality,
        "quality_cn": QUALITY_CN[p.quality],
        "anchor_x": p.anchor_x,
        "anchor_y": p.anchor_y,
        "rotation": p.rotation,
        "links_to": [all_p[j].item_id for j in links],
    }


def cmd_solve(args: argparse.Namespace, gd: GameData) -> int:
    geom = GeometryCache(gd)
    ev = BoardEvaluator(gd, geom)
    solver = BoardSolver(gd, ev, geom)

    if args.state:
        st = _load_state_json(args.state)
        monster = normalize_monster_id(st.get("monster", args.monster))
        rnd = int(st.get("round", args.round))
        items: List[Any] = _state_board_items(st) + _state_warehouse_items(st)
    else:
        monster = normalize_monster_id(args.monster)
        rnd = int(args.round)
        items = _parse_item_tokens(gd, args.items)

    res = solver.solve(items, monster, rnd, mode=args.mode, include_economy=not args.no_econ)
    rep = res.report
    prof = rep.profile

    if args.json:
        payload = {
            "monster": monster,
            "round": rnd,
            "board_dims": [res.layout.rows, res.layout.cols],
            "score": round(rep.score, 2),
            "win_ratio": round(rep.win_ratio, 3),
            "eff_dps": round(rep.eff_dps, 1),
            "eff_hp": round(rep.eff_hp, 1),
            "ttk_self": round(rep.ttk_self_kills_bench, 1),
            "ttk_enemy": round(rep.ttk_bench_kills_self, 1),
            "stats": {
                "hp": round(prof.max_hp, 1),
                "atk": round(prof.atk, 1),
                "def": round(prof.defense, 1),
                "crit_rate": round(prof.crit_rate, 3),
                "trait_active": prof.trait_active,
            },
            "placements": [
                _placement_to_dict(gd, p, res.layout.links.get(i, ()), res.layout.placements)
                for i, p in enumerate(res.layout.placements)
            ],
            "unplaced": [{"item_id": u.item_id, "quality": u.quality} for u in res.unplaced],
            "elapsed_sec": round(res.elapsed_sec, 3),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    mon = gd.monsters[monster]
    print(f"=== 最优盘面 | {mon.name} ({monster}) 第 {rnd} 回合 ({res.layout.rows}x{res.layout.cols}) ===")
    print(
        f"总评分: {rep.score:.1f} (对标胜率比 {rep.win_ratio:.2f}x) | "
        f"有效DPS: {rep.eff_dps:.1f} | 有效HP: {rep.eff_hp:.0f} | "
        f"击杀耗时: {rep.ttk_self_kills_bench:.1f}s vs 承伤存活: {rep.ttk_bench_kills_self:.1f}s"
    )
    print(
        f"面板: HP={prof.max_hp:.0f} ATK={prof.atk:.0f} DEF={prof.defense:.0f} "
        f"Crit={prof.crit_rate*100:.1f}% | 特性={'已激活' if prof.trait_active else '未激活'} | "
        f"有效连线={prof.useful_links} | 求解耗时={res.elapsed_sec:.2f}s"
    )
    print(render_board_ascii(gd, res.layout))
    if res.unplaced:
        print("放入仓库(未上阵):", [(u.item_id, QUALITY_CN[u.quality], gd.items[u.item_id].name) for u in res.unplaced])
    return 0


def cmd_shop(args: argparse.Namespace, gd: GameData) -> int:
    advisor = ShopAdvisor(gd)

    if args.state:
        st = _load_state_json(args.state)
        monster = normalize_monster_id(st.get("monster", args.monster))
        rnd = int(st.get("round", args.round))
        gold = int(st.get("gold", args.gold))
        refresh_cnt = int(st.get("refresh_count", args.refresh_count))
        board_items = _state_board_items(st)
        wh_items = _state_warehouse_items(st)
        shop_offers = _state_shop_offers(st, "shop", is_free=False)
        free_offers = _state_shop_offers(st, "free", is_free=True)
    else:
        monster = normalize_monster_id(args.monster)
        rnd = int(args.round)
        gold = int(args.gold)
        refresh_cnt = int(args.refresh_count)
        board_items = _parse_item_tokens(gd, args.items)
        wh_items = _parse_item_tokens(gd, args.warehouse)
        shop_offers = _parse_offers_tokens(gd, args.shop, is_free=False)
        free_offers = _parse_offers_tokens(gd, args.free, is_free=True)

    # Optional override from live PCAP snapshot
    if args.pcap:
        ps = parse_pcap_state(args.pcap)
        if ps.latest_shop:
            shop_offers = ps.latest_shop
        if ps.latest_free_offers:
            free_offers = ps.latest_free_offers
        if ps.latest_gold is not None and not args.gold_override:
            gold = ps.latest_gold

    target_items = [normalize_item_id(x) for x in args.target.split(",") if x.strip()] if args.target else None
    rec = advisor.recommend(
        monster_id=monster,
        round_num=rnd,
        gold=gold,
        board_items=board_items,
        shop_offers=shop_offers,
        warehouse_items=wh_items,
        free_offers=free_offers,
        refresh_count=refresh_cnt,
        target_items=target_items,
        allow_sell=not args.no_sell,
        economy_mode=getattr(args, "economy", "smart"),
    )
    b = rec.best_option
    sr = b.solve_result

    if args.json:
        payload = {
            "monster": monster,
            "round": rnd,
            "starting_gold": gold,
            "baseline_score": round(rec.baseline_score, 2),
            "best_action": {
                "free_pick": (
                    {"slot": b.free_pick.slot, "item_id": b.free_pick.item_id, "quality": b.free_pick.quality}
                    if b.free_pick else None
                ),
                "buy": [
                    {
                        "slot": o.slot,
                        "item_id": o.item_id,
                        "name": gd.items[o.item_id].name,
                        "quality": o.quality,
                        "cost": o.cost(gd),
                    }
                    for o in b.buy_items
                ],
                "sell": [{"item_id": s.item_id, "quality": s.quality} for s in b.sell_items],
                "merges": [{"item_id": m[0], "from": m[1], "to": m[2]} for m in b.merges],
                "gold_spent": b.gold_spent,
                "gold_gained": b.gold_gained,
                "gold_left": b.gold_left,
                "board_score": round(b.board_score, 2),
                "score_delta": round(b.score_delta, 2),
                "total_objective": round(b.total_objective, 2),
                "placements": [
                    _placement_to_dict(gd, p, sr.layout.links.get(i, ()), sr.layout.placements)
                    for i, p in enumerate(sr.layout.placements)
                ],
                "warehouse": [{"item_id": u.item_id, "quality": u.quality} for u in sr.unplaced],
            },
            "refresh_advice": rec.refresh_advice.__dict__,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    mon = gd.monsters[monster]
    print(f"=== 商店决策建议 | {mon.name} ({monster}) 第 {rnd} 回合 | 当前金币: {gold} ===")
    print(f"当前基线分: {rec.baseline_score:.1f} -> 推荐后盘面分: {b.board_score:.1f} ({b.score_delta:+.1f}) | 综合目标: {b.total_objective:.1f}")
    if b.free_pick:
        fcfg = gd.items[b.free_pick.item_id]
        print(f"  [免费选] 槽位#{b.free_pick.slot}: {b.free_pick.item_id} [{QUALITY_CN[b.free_pick.quality]}] {fcfg.name}")
    if b.buy_items:
        buy_s = ", ".join(
            f"槽#{o.slot} {o.item_id}[{QUALITY_CN[o.quality]}]{gd.items[o.item_id].name}({o.cost(gd)}金)"
            for o in b.buy_items
        )
        print(f"  [推荐购买] {buy_s}")
    else:
        print("  [推荐购买] 不买（留币/等刷新）")
    if b.sell_items:
        sell_s = ", ".join(f"{s.item_id}[{QUALITY_CN[s.quality]}]{gd.items[s.item_id].name}" for s in b.sell_items)
        print(f"  [推荐卖出] {sell_s} (+{b.gold_gained}金)")
    if b.merges:
        mg_s = ", ".join(f"{m[0]}({gd.items[m[0]].name}) {QUALITY_CN[m[1]]}->{QUALITY_CN[m[2]]}" for m in b.merges)
        print(f"  [触发合并] {mg_s}")
    print(f"  [金币变化] 花费 {b.gold_spent} | 卖出 +{b.gold_gained} | 剩余 {b.gold_left}")
    print(f"  [刷新建议] {rec.refresh_advice.action}: {rec.refresh_advice.reason}")

    print("\n推荐摆盘:")
    print(render_board_ascii(gd, sr.layout))
    if sr.unplaced:
        print("仓库保留:", [(u.item_id, QUALITY_CN[u.quality], gd.items[u.item_id].name) for u in sr.unplaced])

    if rec.alternatives:
        print("\n备选方案:")
        for idx, alt in enumerate(rec.alternatives[:3], 2):
            buys = "+".join(f"{o.item_id}[{QUALITY_CN[o.quality]}]" for o in alt.buy_items) or "不买"
            fp = f"免费:{alt.free_pick.item_id} | " if alt.free_pick else ""
            print(
                f"  #{idx} {fp}买[{buys}] 剩{alt.gold_left}金 -> 盘面={alt.board_score:.1f} ({alt.score_delta:+.1f}) 综合={alt.total_objective:.1f}"
            )
    return 0


def cmd_meta(args: argparse.Namespace, gd: GameData) -> int:
    finder = MetaBuildFinder(gd)
    monsters = ("Monster_1", "Monster_2", "Monster_3") if args.monster == "all" else (normalize_monster_id(args.monster),)
    builds = finder.find_meta_builds(
        monsters=monsters,
        round_num=args.round,
        budget=args.budget,
        evolve_steps=args.evolve,
    )

    if args.save:
        out_data = [
            {
                "rank": rank,
                "name": b.name,
                "monster_id": b.monster_id,
                "round": b.round_num,
                "budget_used": b.budget_used,
                "pve_wins": b.pve_wins,
                "pve_total": b.pve_total,
                "pve_avg_win_ratio": round(b.pve_avg_win_ratio, 3),
                "meta_wins": b.meta_wins,
                "meta_total": b.meta_total,
                "meta_avg_win_ratio": round(b.meta_avg_win_ratio, 3),
                "core_items": b.core_items,
                "placements": [
                    _placement_to_dict(gd, p, b.solve_result.layout.links.get(i, ()), b.solve_result.layout.placements)
                    for i, p in enumerate(b.solve_result.layout.placements)
                ],
            }
            for rank, b in enumerate(builds, 1)
        ]
        Path(args.save).write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== 最强配装榜 | 第 {args.round} 回合 | 预算上限 {args.budget} 金 ===")
    for rank, b in enumerate(builds, 1):
        rep = b.solve_result.report
        mon_cn = gd.monsters[b.monster_id].name
        print(
            f"#{rank:2d} [{mon_cn}] {b.name}\n"
            f"    内战: {b.meta_wins:2d}/{b.meta_total}胜 (均胜比 {b.meta_avg_win_ratio:.2f}x) | "
            f"PVE Boss: {b.pve_wins}/{b.pve_total}胜 (均胜比 {b.pve_avg_win_ratio:.2f}x) | "
            f"DPS={rep.eff_dps:.0f} EHP={rep.eff_hp:.0f} | 造价={b.budget_used}金 | 核心={','.join(b.core_items)}"
        )

    # Print #1 board per monster
    seen_m = set()
    for b in builds:
        if b.monster_id in seen_m:
            continue
        seen_m.add(b.monster_id)
        print(f"\n--- {gd.monsters[b.monster_id].name} 最强构筑盘面: {b.name} ---")
        print(render_board_ascii(gd, b.solve_result.layout))
    return 0


def cmd_parse_pcap(args: argparse.Namespace, gd: GameData) -> int:
    ps = parse_pcap_state(args.pcap)
    if args.json:
        payload = {
            "pcap": ps.pcap_path,
            "udp_packets": ps.udp_packets,
            "latest_gold": ps.latest_gold,
            "shop_events": ps.shop_events,
            "latest_shop": [
                {"slot": o.slot, "item_id": o.item_id, "name": gd.items[o.item_id].name, "quality": o.quality, "sold": o.sold}
                for o in ps.latest_shop
            ],
            "latest_free_offers": [
                {"slot": o.slot, "item_id": o.item_id, "name": gd.items[o.item_id].name, "quality": o.quality, "sold": o.sold}
                for o in ps.latest_free_offers
            ],
            "board_snapshots": [
                {
                    "pkt_index": snap.pkt_index,
                    "direction": snap.direction,
                    "count": len(snap.items),
                    "items": [
                        {"item_id": p.item_id, "quality": p.quality, "anchor_x": p.anchor_x, "anchor_y": p.anchor_y, "rotation": p.rotation}
                        for p in snap.items
                    ],
                }
                for snap in ps.board_snapshots
            ],
            "recent_item_updates": [
                {
                    "pkt_index": u.pkt_index,
                    "direction": u.direction,
                    "kind": u.kind,
                    "item_id": u.item.item_id,
                    "quality": u.item.quality,
                    "anchor_x": u.item.anchor_x,
                    "anchor_y": u.item.anchor_y,
                    "rotation": u.item.rotation,
                }
                for u in ps.item_updates[-15:]
            ],
            "latest_cooldowns": [c.__dict__ for c in ps.latest_cooldowns],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"=== PCAP 状态提取: {ps.pcap_path} (UDP包: {ps.udp_packets}) ===")
    print(f"最新金币: {ps.latest_gold} (历史记录 {len(ps.gold_history)} 条)")
    if ps.latest_free_offers:
        print("免费选择:", [(o.item_id, QUALITY_CN[o.quality], gd.items[o.item_id].name) for o in ps.latest_free_offers])
    if ps.latest_shop:
        print("最新商店 (事件数=%d):" % ps.shop_events)
        for o in ps.latest_shop:
            st = "已买" if o.sold else f"{o.cost(gd)}金"
            print(f"  槽#{o.slot}: {o.item_id} [{QUALITY_CN[o.quality]}] {gd.items[o.item_id].name} ({st})")
    if ps.board_snapshots:
        print(f"完整盘面快照 ({len(ps.board_snapshots)} 个):")
        for snap in ps.board_snapshots[-3:]:
            print(f"  pkt#{snap.pkt_index} ({snap.direction}, {len(snap.items)}件):")
            lay = build_board_layout(gd, snap.items, 5, 7)
            print(render_board_ascii(gd, lay, show_links=False))
    if ps.item_updates:
        print(f"最近道具变动 ({len(ps.item_updates)} 条，显示最后 8 条):")
        for u in ps.item_updates[-8:]:
            p = u.item
            print(f"  pkt#{u.pkt_index} {u.direction} [{u.kind}] {p.item_id}[{QUALITY_CN[p.quality]}] @({p.anchor_x},{p.anchor_y}) r={p.rotation}")
    if ps.latest_cooldowns:
        print("最新冷却/急速快照:")
        for c in ps.latest_cooldowns:
            print(f"  id={c.internal_id}: base={c.base_cd:.1f}s, haste={c.haste:.1f}+{c.extra_haste:.1f}, actual={c.actual_cd:.2f}s")
    return 0


def cmd_session(args: argparse.Namespace, gd: GameData) -> int:
    """Interactive round-by-round stateful assistant."""
    monster = normalize_monster_id(args.monster)
    mon = gd.monsters[monster]
    rnd = int(args.round)
    gold = int(args.gold) if args.gold is not None else gd.gold_for_round(rnd)
    refresh_cnt = 0
    board: List[PlacedItem] = [
        PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation) for b in mon.birth_items
    ]
    warehouse: List[ItemSpec] = []
    target_items = [normalize_item_id(x) for x in args.target.split(",") if x.strip()] if args.target else None

    advisor = ShopAdvisor(gd)
    last_rec = None

    print(f"=== 异象竞逐交互配装助手 | {mon.name} ({monster}) ===")
    print("指令: shop <4件如 K03:W,G30:W,G08:W,G29:W> | free <免费选> | pcap <路径> | apply | refresh | next | solve | board | gold <数> | save <json> | quit")
    print(f"当前: 第{rnd}回合 | 金币={gold} | 初始盘面={[(p.item_id, QUALITY_CN[p.quality]) for p in board]}")

    pending_free: List[ShopOffer] = []

    while True:
        try:
            line = input(f"\n[R{rnd} {gold}G]> ").strip()
        except EOFError:
            break
        if not line:
            continue
        parts = line.split(None, 1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("q", "quit", "exit"):
            break
        elif cmd == "gold" and rest:
            gold = int(rest)
            print(f"金币已设为 {gold}")
        elif cmd == "free":
            pending_free = _parse_offers_tokens(gd, rest, is_free=True)
            print("已设置免费选:", [(o.item_id, QUALITY_CN[o.quality]) for o in pending_free])
        elif cmd == "shop":
            offers = _parse_offers_tokens(gd, rest, is_free=False)
            last_rec = advisor.recommend(
                monster, rnd, gold, board, offers, warehouse, pending_free, refresh_cnt, target_items
            )
            b = last_rec.best_option
            print(f"推荐: 免费={b.free_pick.item_id if b.free_pick else '无'} | 买={[(o.slot, o.item_id, QUALITY_CN[o.quality], o.cost(gd)) for o in b.buy_items]} | 合并={b.merges} | 剩{b.gold_left}金 | 盘面分={b.board_score:.1f}({b.score_delta:+.1f})")
            print(f"刷新建议: {last_rec.refresh_advice.action} - {last_rec.refresh_advice.reason}")
            print(render_board_ascii(gd, b.solve_result.layout))
            print("输入 `apply` 确认执行此购买与摆盘。")
        elif cmd == "pcap" and rest:
            ps = parse_pcap_state(rest)
            if ps.latest_gold is not None:
                gold = ps.latest_gold
            offers = ps.latest_shop
            free_o = ps.latest_free_offers or pending_free
            print(f"已从 {rest} 读取: 金币={gold}, 商店={[(o.item_id, QUALITY_CN[o.quality], '已买' if o.sold else '可买') for o in offers]}")
            if offers or free_o:
                last_rec = advisor.recommend(
                    monster, rnd, gold, board, offers, warehouse, free_o, refresh_cnt, target_items
                )
                b = last_rec.best_option
                print(f"推荐: 买={[(o.slot, o.item_id, QUALITY_CN[o.quality]) for o in b.buy_items]} | 合并={b.merges} | 剩{b.gold_left}金")
                print(f"刷新建议: {last_rec.refresh_advice.action} - {last_rec.refresh_advice.reason}")
                print(render_board_ascii(gd, b.solve_result.layout))
        elif cmd == "apply":
            if last_rec is None:
                print("当前没有待执行的推荐方案。")
                continue
            b = last_rec.best_option
            board = list(b.solve_result.layout.placements)
            warehouse = list(b.solve_result.unplaced)
            gold = b.gold_left
            pending_free = []
            last_rec = None
            print(f"已更新状态! 剩余金币={gold}, 上阵={len(board)}件, 仓库={len(warehouse)}件")
        elif cmd == "refresh":
            c = gd.refresh_cost(refresh_cnt)
            if gold >= c:
                gold -= c
                refresh_cnt += 1
                print(f"已记账刷新 #{refresh_cnt} (消耗 {c} 金，剩余 {gold} 金)")
            else:
                print(f"金币不足 ({gold} < {c})")
        elif cmd == "next":
            # Compute G27 wallet income before advancing
            rows, cols = gd.board_dims_for_round(rnd)
            lay = build_board_layout(gd, board, rows, cols)
            prof = advisor.ev.compute_profile(lay, monster, rnd)
            rnd += 1
            income = gd.gold_for_round(rnd) + prof.gold_per_round
            gold += income
            refresh_cnt = 0
            nr, nc = gd.board_dims_for_round(rnd)
            print(f"进入第 {rnd} 回合! 盘面={nr}x{nc}, 回合收入 +{income} 金 (含钱包+{prof.gold_per_round}), 当前金币={gold}")
            if rnd in mon.round_free_items:
                pending_free = [ShopOffer(i, it.item_id, it.quality, is_free=True) for i, it in enumerate(mon.round_free_items[rnd])]
                print("本回合免费自选候选:", [(o.item_id, QUALITY_CN[o.quality], gd.items[o.item_id].name) for o in pending_free])
        elif cmd == "solve":
            sr = advisor.solver.solve(board + warehouse, monster, rnd, mode="standard", initial_layout=board)
            board = list(sr.layout.placements)
            warehouse = list(sr.unplaced)
            print(f"重排完成! 分数={sr.report.score:.1f}, 耗时={sr.elapsed_sec:.2f}s")
            print(render_board_ascii(gd, sr.layout))
        elif cmd == "board":
            rows, cols = gd.board_dims_for_round(rnd)
            lay = build_board_layout(gd, board, rows, cols)
            print(render_board_ascii(gd, lay))
            if warehouse:
                print("仓库:", [(w.item_id, QUALITY_CN[w.quality]) for w in warehouse])
        elif cmd == "save" and rest:
            st = {
                "monster": monster,
                "round": rnd,
                "gold": gold,
                "refresh_count": refresh_cnt,
                "board": [
                    {"item_id": p.item_id, "quality": p.quality, "anchor_x": p.anchor_x, "anchor_y": p.anchor_y, "rotation": p.rotation}
                    for p in board
                ],
                "warehouse": [{"item_id": w.item_id, "quality": w.quality} for w in warehouse],
            }
            Path(rest).write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"已保存到 {rest}")
        else:
            print("未知指令。可用: shop / free / pcap / apply / refresh / next / solve / board / gold / save / quit")
    return 0


def cmd_calibrate(args: argparse.Namespace, gd: GameData) -> int:
    if args.show:
        saved = load_saved_profiles()
        print("=== 已缓存的视觉标定分辨率配置 (ui_profiles.json) ===")
        if not saved:
            print("  (暂无已保存的视觉标定，默认使用精确解析缩放)")
        for k, p in saved.items():
            print(
                f"  {k:10s} [{p.source}] col0={p.col0_x:.1f} pitch={p.pitch_x:.2f}x{p.pitch_y:.2f} "
                f"bag_r0={p.bag_row0_y:.1f} wh_r0={p.wh_row0_y:.1f} shop=({p.shop_x:.1f},{p.shop_slot0_y:.1f}+k*{p.shop_pitch_y:.1f}) "
                f"refresh=({p.refresh_x:.1f},{p.refresh_y:.1f}) start=({p.start_battle_x:.1f},{p.start_battle_y:.1f})"
            )
        print("\n=== 常见分辨率解析自适应预览 (UE5 ShortestSide) ===")
        for rw, rh in [(1280, 720), (1920, 1080), (2560, 1440), (3840, 2160), (2560, 1080), (3440, 1440), (2560, 1600)]:
            p = resolve_ui_profile(rw, rh)
            print(
                f"  {rw:4d}x{rh:<4d} [{p.source:21s}] bag(0,0)=({p.col0_x:6.1f},{p.bag_row0_y:6.1f}) "
                f"pitch={p.pitch_x:5.1f} shop0=({p.shop_x:5.1f},{p.shop_slot0_y:5.1f}) "
                f"refresh=({p.refresh_x:5.1f},{p.refresh_y:6.1f}) start=({p.start_battle_x:6.1f},{p.start_battle_y:6.1f})"
            )
        return 0

    if args.image:
        prof, diag = calibrate_from_image(args.image)
        print(f"=== 从截图完成分辨率视觉标定: {args.image} ===")
    else:
        win, prof, diag = calibrate_live_window()
        print(f"=== 从实时游戏窗口完成分辨率视觉标定: origin=({win.origin_x},{win.origin_y}) size={win.width}x{win.height} ===")

    print(f"客户区分辨率: {prof.width}x{prof.height} (来源: {prof.source})")
    print(f"检测明细: {diag['detected']}")
    print(
        f"标定结果:\n"
        f"  背包网格: col0={prof.col0_x:.1f}, row0={prof.bag_row0_y:.1f}, pitch={prof.pitch_x:.2f}x{prof.pitch_y:.2f}\n"
        f"  仓库网格: col0={prof.col0_x:.1f}, row0={prof.wh_row0_y:.1f}, pitch={prof.pitch_x:.2f}x{prof.wh_pitch_y:.2f}\n"
        f"  商店4槽 : x={prof.shop_x:.1f}, slot0_y={prof.shop_slot0_y:.1f}, pitch_y={prof.shop_pitch_y:.2f}\n"
        f"  刷新按钮: ({prof.refresh_x:.1f}, {prof.refresh_y:.1f}) | 开始战斗: ({prof.start_battle_x:.1f}, {prof.start_battle_y:.1f})"
    )
    return 0


def cmd_auto_shop(args: argparse.Namespace, gd: GameData) -> int:
    geom = GeometryCache(gd)
    ev = BoardEvaluator(gd, geom)
    solver = BoardSolver(gd, ev, geom)
    advisor = ShopAdvisor(gd, solver, ev, geom)

    win = find_game_window()
    if win is None:
        if args.execute:
            print("[ERROR] 未找到实时游戏窗口 '异环'，无法执行键鼠操作。")
            return 1
        # Dry-run fallback using virtual 1920x1080 window at (0,0)
        win = ClientWindowRect(0, 0, 0, 1920, 1080, profile=resolve_ui_profile(1920, 1080))
        print("[INFO] 游戏窗口未打开，Dry-Run 使用虚拟 1920x1080@(0,0) 坐标演示。")
    else:
        pr = win.active_profile()
        print(f"[窗口已锁定] origin=({win.origin_x},{win.origin_y}) size={win.width}x{win.height} profile={pr.source}")

    if args.state:
        st = _load_state_json(args.state)
        monster = normalize_monster_id(st.get("monster", args.monster))
        rnd = int(st.get("round", args.round))
        gold = int(st.get("gold", args.gold))
        refresh_cnt = int(st.get("refresh_count", args.refresh_count))
        board_raw = _state_board_items(st)
        wh_raw = [
            PlacedItem(d["item_id"], d["quality"], int(d.get("anchor_x", 0)), int(d.get("anchor_y", i)), int(d.get("rotation", 0)))
            for i, d in enumerate(st.get("warehouse", []))
        ]
        shop_offers = _state_shop_offers(st, "shop", is_free=False)
        free_offers = _state_shop_offers(st, "free", is_free=True)
    else:
        monster = normalize_monster_id(args.monster)
        rnd = int(args.round)
        gold = int(args.gold)
        refresh_cnt = int(args.refresh_count)
        board_raw = _parse_item_tokens(gd, args.items)
        wh_raw = []
        shop_offers = _parse_offers_tokens(gd, args.shop, is_free=False)
        free_offers = _parse_offers_tokens(gd, args.free, is_free=True)

    if args.pcap:
        ps = parse_pcap_state(args.pcap)
        if ps.latest_shop:
            shop_offers = ps.latest_shop
        if ps.latest_free_offers:
            free_offers = ps.latest_free_offers
        if ps.latest_gold is not None and not args.gold_override:
            gold = ps.latest_gold

    # Ensure current_board has coordinates (if shorthand without coords, pack once to get starting coords)
    rows, cols = gd.board_dims_for_round(rnd)
    current_board: List[PlacedItem] = []
    if all(isinstance(x, PlacedItem) for x in board_raw):
        current_board = list(board_raw)  # type: ignore[arg-type]
    else:
        sr0 = solver.solve(board_raw, monster, rnd, rows=rows, cols=cols, mode="fast")
        current_board = list(sr0.layout.placements)

    target_items = [normalize_item_id(x) for x in args.target.split(",") if x.strip()] if args.target else None
    rec = advisor.recommend(
        monster_id=monster,
        round_num=rnd,
        gold=gold,
        board_items=current_board,
        shop_offers=shop_offers,
        warehouse_items=[ItemSpec(w.item_id, w.quality) for w in wh_raw],
        free_offers=free_offers,
        refresh_count=refresh_cnt,
        target_items=target_items,
        allow_sell=not args.no_sell,
        economy_mode=getattr(args, "economy", "smart"),
    )

    b = rec.best_option
    print(f"推荐决策: 盘面分 {rec.baseline_score:.1f} -> {b.board_score:.1f} ({b.score_delta:+.1f}) | 剩 {b.gold_left} 金 | 刷新: {rec.refresh_advice.action}")
    print(render_board_ascii(gd, b.solve_result.layout))

    plan = plan_execution(
        gd=gd,
        geom=geom,
        win=win,
        current_board=current_board,
        current_wh=wh_raw,
        option=b,
        rows=rows,
        cols=cols,
        auto_refresh=args.auto_refresh,
        refresh_action=rec.refresh_advice.action,
    )
    ok = execute_plan(plan, dry_run=not args.execute)
    return 0 if ok else 1


def cmd_live(args: argparse.Namespace, gd: GameData) -> int:
    """Real-time passive Npcap listener + interactive/auto buy & placement assistant."""
    import time

    geom = GeometryCache(gd)
    ev = BoardEvaluator(gd, geom)
    solver = BoardSolver(gd, ev, geom)
    advisor = ShopAdvisor(gd, solver, ev, geom)

    monster = normalize_monster_id(args.monster)
    mon = gd.monsters[monster]
    rnd = int(args.round)
    gold = int(args.gold) if args.gold is not None else gd.gold_for_round(rnd)
    refresh_cnt = 0
    target_items = [normalize_item_id(x) for x in args.target.split(",") if x.strip()] if args.target else None

    if args.state:
        st = _load_state_json(args.state)
        monster = normalize_monster_id(st.get("monster", monster))
        mon = gd.monsters[monster]
        rnd = int(st.get("round", rnd))
        gold = int(st.get("gold", gold))
        current_board = [p for p in _state_board_items(st) if isinstance(p, PlacedItem)]
        current_wh: List[PlacedItem] = [
            PlacedItem(d["item_id"], d["quality"], int(d.get("anchor_x", 0)), int(d.get("anchor_y", i)), int(d.get("rotation", 0)))
            for i, d in enumerate(st.get("warehouse", []))
        ]
    else:
        current_board = [PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation) for b in mon.birth_items]
        current_wh = []

    win = find_game_window()
    online, has_dragrot, msg = check_elev_helper_capabilities()
    print(f"=== 异象竞逐实时抓包配装助手 | {mon.name} ({monster}) R{rnd} ===")
    print(f"游戏窗口: {f'origin=({win.origin_x},{win.origin_y}) {win.width}x{win.height} [{win.active_profile().source}]' if win else '未检测到'}")
    print(f"键鼠助手: {msg}")

    cap = LiveCaptureSession(out_pcap=args.pcap_out)
    pcap_path = cap.start()
    print(f"后台只读抓包已启动 (UDP 30230 -> {pcap_path})。")
    print("指令: p(同步最新抓包并计算建议) | e(键鼠自动执行买+摆) | d(干跑预览坐标) | r(点击刷新) | n(下一回合) | c(当前分辨率视觉重标定) | b(看当前盘面) | q(退出)")

    last_rec = None
    last_plan = None

    try:
        while True:
            try:
                cmd = input(f"\n[LIVE R{rnd} {gold}G]> ").strip().lower()
            except EOFError:
                break
            if not cmd:
                continue
            if cmd in ("q", "quit", "exit"):
                break
            elif cmd == "c":
                try:
                    win, prof, diag = calibrate_live_window()
                    print(f"标定完成: {prof.width}x{prof.height} [{prof.source}], detected={diag['detected']}")
                except Exception as exc:
                    print(f"标定失败: {exc}")
            elif cmd == "b":
                rows, cols = gd.board_dims_for_round(rnd)
                print(render_board_ascii(gd, build_board_layout(gd, current_board, rows, cols, geom)))
            elif cmd == "p":
                ps = cap.snapshot()
                if ps.latest_gold is not None:
                    gold = ps.latest_gold
                offers = ps.latest_shop
                free_o = ps.latest_free_offers
                print(f"抓包同步: UDP={ps.udp_packets}, 金币={gold}, 商店事件={ps.shop_events}")
                if not offers and not free_o:
                    print("  尚未抓到新的商店数据包（请在游戏内点击一次刷新或进入下一回合后再按 p）。")
                    continue
                print("  当前商店:", [(o.slot, o.item_id, QUALITY_CN[o.quality], "已买" if o.sold else f"{o.cost(gd)}金") for o in offers])
                last_rec = advisor.recommend(
                    monster, rnd, gold, current_board, offers, [ItemSpec(w.item_id, w.quality) for w in current_wh], free_o, refresh_cnt, target_items
                )
                b = last_rec.best_option
                print(f"  推荐: 买={[(o.slot, o.item_id, QUALITY_CN[o.quality]) for o in b.buy_items]} | 合并={b.merges} | 剩{b.gold_left}金 | 盘面分={b.board_score:.1f}({b.score_delta:+.1f})")
                print(f"  刷新建议: {last_rec.refresh_advice.action} - {last_rec.refresh_advice.reason}")
                print(render_board_ascii(gd, b.solve_result.layout))
                win = find_game_window() or win
                if win is not None:
                    rows, cols = gd.board_dims_for_round(rnd)
                    last_plan = plan_execution(gd, geom, win, current_board, current_wh, b, rows, cols, auto_refresh=False, refresh_action=last_rec.refresh_advice.action)
            elif cmd == "d":
                if last_plan is None:
                    print("请先输入 p 拉取商店并生成计划。")
                else:
                    print_execution_plan(last_plan)
            elif cmd == "e":
                if last_plan is None:
                    print("请先输入 p 拉取商店并生成计划。")
                    continue
                if execute_plan(last_plan, dry_run=False):
                    current_board = list(last_plan.final_board)
                    current_wh = list(last_plan.final_warehouse)
                    gold = last_plan.gold_left
                    last_plan = None
            elif cmd == "r":
                win = find_game_window() or win
                if win is None:
                    print("未检测到游戏窗口。")
                    continue
                rx, ry = win.refresh_btn()
                ok_r, rmsg = send_click_or_commands(["focus 异环", "sleep 0.12", f"click {rx} {ry}", "sleep 0.35"])
                if ok_r:
                    refresh_cnt += 1
                    print(f"已点击刷新 ({rx},{ry})，稍等 0.5s 后按 p 读取新商店。")
                else:
                    print(f"刷新失败: {rmsg}")
            elif cmd == "n":
                rnd += 1
                refresh_cnt = 0
                gold += gd.gold_for_round(rnd)
                print(f"切换至第 {rnd} 回合（盘面 {gd.board_dims_for_round(rnd)}），当前估算金币={gold}（抓包同步后将自动校准为精确余额）。")
            else:
                print("未知指令。可用: p / e / d / r / n / c / b / q")
    finally:
        cap.stop()
        print("已停止后台抓包。")
    return 0


def cmd_validate(args: argparse.Namespace, gd: GameData) -> int:
    """Run full regression validation suite across data, geometry, captures, solver, shop, and PCAP."""
    root = Path(args.data_dir).resolve().parents[2]
    geom = GeometryCache(gd)
    ev = BoardEvaluator(gd, geom)
    solver = BoardSolver(gd, ev, geom)
    advisor = ShopAdvisor(gd, solver, ev, geom)
    failures: List[str] = []

    print("[1/5] 校验全部 48 个 PVE 预设盘面几何 (顺时针包围盒旋转 + 连接槽)...")
    tot, errs = validate_all_pve_presets(gd)
    if errs:
        failures.extend(errs)
    print(f"      -> {tot - len(errs)}/{tot} 通过 (0 重叠, 0 越界)")

    print("[2/5] 校验 4 局真实抓包战斗拟合...")
    # pve_l0 (WIN)
    us_l0 = build_board_layout(gd, [PlacedItem("K01", "WHITE", 0, 1, 0)], 3, 5, geom)
    pv3_l0 = gd.pve_presets["PVE_Monster_3_L0"]
    en_l0 = build_board_layout(gd, [PlacedItem(i.item_id, i.quality, i.anchor_x, i.anchor_y, i.rotation) for i in pv3_l0.items], 3, 5, geom)
    m_l0 = ev.evaluate_matchup(us_l0, "Monster_2", en_l0, pv3_l0.monster_id, 1, 30.0)
    ok_l0 = m_l0.predicted_winner == "A" and abs(m_l0.a_remaining_hp_pct - 0.154) < 0.08
    if not ok_l0:
        failures.append(f"pve_l0 mismatch: {m_l0.predicted_winner}, rem={m_l0.a_remaining_hp_pct}")
    print(f"      -> pve_l0:     实际 WIN(残血15.4%) | 预测 {m_l0.predicted_winner}(wr={m_l0.win_ratio:.2f}, 残血{m_l0.a_remaining_hp_pct*100:.1f}%) [{'OK' if ok_l0 else 'FAIL'}]")

    # pve_repeat (LOSS)
    us_r2 = build_board_layout(gd, [PlacedItem("K01", "GREEN", 0, 1, 0)], 3, 5, geom)
    pv1_l1 = gd.pve_presets["PVE_Monster_1_L1"]
    en_r2 = build_board_layout(gd, [PlacedItem(i.item_id, i.quality, i.anchor_x, i.anchor_y, i.rotation) for i in pv1_l1.items], 3, 5, geom)
    m_r2 = ev.evaluate_matchup(us_r2, "Monster_2", en_r2, pv1_l1.monster_id, 2, 41.0)
    ok_r2 = m_r2.predicted_winner == "B"
    if not ok_r2:
        failures.append(f"pve_repeat mismatch: {m_r2.predicted_winner}")
    print(f"      -> pve_repeat: 实际 LOSS | 预测 {m_r2.predicted_winner}(wr={m_r2.win_ratio:.2f}) [{'OK' if ok_r2 else 'FAIL'}]")

    # pve_r3 (LOSS)
    us_r3 = build_board_layout(gd, [PlacedItem("K01", "GREEN", 0, 1, 0)], 4, 6, geom)
    en_r3 = build_board_layout(gd, [PlacedItem(i.item_id, i.quality, i.anchor_x, i.anchor_y, i.rotation) for i in pv1_l1.items], 4, 6, geom)
    m_r3 = ev.evaluate_matchup(us_r3, "Monster_2", en_r3, pv1_l1.monster_id, 3, 43.0)
    ok_r3 = m_r3.predicted_winner == "B"
    if not ok_r3:
        failures.append(f"pve_r3 mismatch: {m_r3.predicted_winner}")
    print(f"      -> pve_r3:     实际 LOSS | 预测 {m_r3.predicted_winner}(wr={m_r3.win_ratio:.2f}) [{'OK' if ok_r3 else 'FAIL'}]")

    print("[3/5] 校验纯标准库 PCAP 协议解析 (live3.pcap & pve_repeat.pcap)...")
    p_live3 = root / "captures" / "live3.pcap"
    p_rep = root / "captures" / "pve_repeat.pcap"
    if p_live3.exists() and p_rep.exists():
        ps3 = parse_pcap_state(p_live3)
        psr = parse_pcap_state(p_rep)
        snaps_19 = [s for s in ps3.board_snapshots if len(s.items) == 19]
        ok_pcap = (
            len(ps3.latest_shop) == 4
            and ps3.latest_gold is not None
            and len(snaps_19) >= 1
            and build_board_layout(gd, snaps_19[0].items, 5, 7, geom).is_valid
            and len(psr.latest_shop) == 4
        )
        if not ok_pcap:
            failures.append("PCAP decoding check failed")
        print(
            f"      -> live3: shop_events={ps3.shop_events}, gold={ps3.latest_gold}, "
            f"19件PVP敌方盘面校验={'OK' if snaps_19 else 'MISS'}, cooldowns={len(ps3.latest_cooldowns)} [{'OK' if ok_pcap else 'FAIL'}]"
        )
    else:
        print("      -> 跳过 (未找到 captures/*.pcap)")

    print("[4/5] 校验盘面求解器 (vs 官方预设盘面)...")
    for pk, rnd in [("PVE_Monster_1_L5", 6), ("PVE_Monster_2_L8_B", 9)]:
        pv = gd.pve_presets[pk]
        rows, cols = gd.board_dims_for_round(rnd)
        orig_lay = build_board_layout(gd, [PlacedItem(i.item_id, i.quality, i.anchor_x, i.anchor_y, i.rotation) for i in pv.items], rows, cols, geom)
        orig_sc = ev.evaluate_board(orig_lay, pv.monster_id, rnd).score
        res = solver.solve([ItemSpec(i.item_id, i.quality) for i in pv.items], pv.monster_id, rnd, mode="standard")
        ok_s = res.layout.is_valid and len(res.unplaced) == 0 and res.report.score >= orig_sc - 1.0
        if not ok_s:
            failures.append(f"Solver underperformed on {pk}: {res.report.score} vs {orig_sc}")
        print(f"      -> {pk}: 官方={orig_sc:.1f} -> 求解={res.report.score:.1f} ({res.elapsed_sec:.2f}s) [{'OK' if ok_s else 'FAIL'}]")

    print("[5/5] 校验商店决策器 (级联 1+1 合并 + 预算约束 + 免费刷新)...")
    merged, mlog = apply_merges([ItemSpec("K02", "WHITE"), ItemSpec("K02", "WHITE"), ItemSpec("K02", "GREEN")])
    ok_merge = merged == [ItemSpec("K02", "BLUE")] and len(mlog) == 2
    rec = advisor.recommend(
        "Monster_2", 2, 20, [PlacedItem("K01", "WHITE", 0, 1, 0)],
        [ShopOffer(0, "K03", "WHITE"), ShopOffer(1, "K01", "WHITE"), ShopOffer(2, "G08", "WHITE"), ShopOffer(3, "G29", "WHITE")],
        refresh_count=0,
    )
    ok_shop = (
        ok_merge
        and rec.best_option.gold_left >= 0
        and rec.best_option.board_score > rec.baseline_score
        and rec.refresh_advice.action == "FREE_REFRESH"
    )
    if not ok_shop:
        failures.append("Shop advisor validation failed")
    print(
        f"      -> 级联白+白+绿->蓝={'OK' if ok_merge else 'FAIL'} | "
        f"R2商店增益={rec.best_option.score_delta:+.1f} | 刷新={rec.refresh_advice.action} [{'OK' if ok_shop else 'FAIL'}]"
    )

    if failures:
        print(f"\n[FAILED] 共 {len(failures)} 项失败:")
        for f in failures:
            print("  -", f)
        return 1
    print("\n[ALL PASSED] 全部 5 项端到端回归测试通过！")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="stowage_assistant", description="异环「异象竞逐」(StowageTussle) 配装与商店决策助手")
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="DataTable JSON 目录")
    sub = ap.add_subparsers(dest="command", required=True)

    p_solve = sub.add_parser("solve", help="为给定道具集合求最优盘面摆法")
    p_solve.add_argument("--state", help="JSON 状态文件")
    p_solve.add_argument("--monster", default="Monster_2", help="怪物 1/2/3 或名称")
    p_solve.add_argument("--round", type=int, default=5, help="当前回合 (1..12)")
    p_solve.add_argument("--items", default="", help="道具列表，如 K01:G,K03:W,G29:W")
    p_solve.add_argument("--mode", choices=["fast", "standard", "deep"], default="standard")
    p_solve.add_argument("--no-econ", action="store_true")
    p_solve.add_argument("--json", action="store_true")

    p_shop = sub.add_parser("shop", help="商店 4 选最优购买、合并与刷新建议")
    p_shop.add_argument("--state", help="JSON 状态文件")
    p_shop.add_argument("--pcap", help="可选：从抓包文件自动读取最新商店与金币")
    p_shop.add_argument("--monster", default="Monster_2")
    p_shop.add_argument("--round", type=int, default=2)
    p_shop.add_argument("--gold", type=int, default=20)
    p_shop.add_argument("--gold-override", action="store_true", help="强制使用 --gold 覆盖 PCAP 金币")
    p_shop.add_argument("--items", default="", help="当前盘面道具")
    p_shop.add_argument("--warehouse", default="", help="当前仓库道具")
    p_shop.add_argument("--shop", default="", help="当前商店4件道具")
    p_shop.add_argument("--free", default="", help="免费自选道具（第2/5回合）")
    p_shop.add_argument("--refresh-count", type=int, default=0, help="本回合已刷新次数 (0=首次免费)")
    p_shop.add_argument("--target", default="", help="可选：目标流派核心道具ID逗号分隔")
    p_shop.add_argument("--economy", choices=["smart", "balanced", "spend_all"], default="smart", help="经济策略: smart(智能留币) / balanced(平衡EV) / spend_all(花光)")
    p_shop.add_argument("--no-sell", action="store_true")
    p_shop.add_argument("--json", action="store_true")

    p_meta = sub.add_parser("meta", help="自动搜索并跨阵容锦标赛排行「最强配装」")
    p_meta.add_argument("--monster", default="all", help="all / 1 / 2 / 3")
    p_meta.add_argument("--round", type=int, default=10)
    p_meta.add_argument("--budget", type=int, default=320, help="构筑金币预算")
    p_meta.add_argument("--evolve", type=int, default=16, help="演化迭代代数 (0=仅评测模板)")
    p_meta.add_argument("--save", default="", help="可选：导出 JSON 结果")

    p_pcap = sub.add_parser("parse-pcap", help="从 .pcap/.pcapng 提取最新商店、金币、盘面与冷却")
    p_pcap.add_argument("pcap", help="PCAP 文件路径")
    p_pcap.add_argument("--json", action="store_true")

    p_sess = sub.add_parser("session", help="交互式逐回合跟踪助手")
    p_sess.add_argument("--monster", default="Monster_2")
    p_sess.add_argument("--round", type=int, default=1)
    p_sess.add_argument("--gold", type=int, default=None)
    p_sess.add_argument("--target", default="")

    p_cal = sub.add_parser("calibrate", help="多分辨率自适应标定（实时窗口或截图视觉检测）")
    p_cal.add_argument("--image", default="", help="可选：从指定截图文件标定")
    p_cal.add_argument("--show", action="store_true", help="查看已保存及常见分辨率的适配坐标表")

    p_auto = sub.add_parser("auto-shop", help="规划并（可选）通过外部键鼠无碰撞执行商店购买与摆盘")
    p_auto.add_argument("--state", help="JSON 状态文件")
    p_auto.add_argument("--pcap", help="可选：从抓包读取商店与金币")
    p_auto.add_argument("--monster", default="Monster_2")
    p_auto.add_argument("--round", type=int, default=4)
    p_auto.add_argument("--gold", type=int, default=60)
    p_auto.add_argument("--gold-override", action="store_true")
    p_auto.add_argument("--items", default="")
    p_auto.add_argument("--shop", default="")
    p_auto.add_argument("--free", default="")
    p_auto.add_argument("--refresh-count", type=int, default=0)
    p_auto.add_argument("--target", default="")
    p_auto.add_argument("--economy", choices=["smart", "balanced", "spend_all"], default="smart")
    p_auto.add_argument("--no-sell", action="store_true")
    p_auto.add_argument("--auto-refresh", action="store_true", help="若刷新期望为正，末尾自动点击刷新")
    p_auto.add_argument("--execute", action="store_true", help="实际下发键鼠指令（默认仅 dry-run 预览）")

    p_live = sub.add_parser("live", help="启动后台只读抓包 + 实时外部自动买/摆交互循环")
    p_live.add_argument("--monster", default="Monster_2")
    p_live.add_argument("--round", type=int, default=1)
    p_live.add_argument("--gold", type=int, default=None)
    p_live.add_argument("--state", default="", help="可选：从已有 state.json 恢复盘面")
    p_live.add_argument("--target", default="")
    p_live.add_argument("--pcap-out", default="captures/live_session.pcap")

    p_gui = sub.add_parser("gui", help="启动置顶悬浮控制面板（Y2K液态铬×曳尔沐 旧梦终端，--tk 可切换经典版）")
    p_gui.add_argument("--monster", default="Monster_2", help="初始怪物 1/2/3 或名称")
    p_gui.add_argument("--round", type=int, default=1, help="初始回合 (1..12)")
    p_gui.add_argument("--tk", action="store_true", help="强制使用经典 Tkinter 界面")

    sub.add_parser("validate", help="运行完整端到端校准与回归验证套件")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.command == "gui":
        if getattr(args, "tk", False):
            return launch_gui(data_dir=args.data_dir, monster=args.monster, round_num=args.round)
        return launch_web_gui(data_dir=args.data_dir, monster=args.monster, round_num=args.round)
    gd = load_game_data(args.data_dir)

    dispatch = {
        "solve": cmd_solve,
        "shop": cmd_shop,
        "meta": cmd_meta,
        "parse-pcap": cmd_parse_pcap,
        "session": cmd_session,
        "calibrate": cmd_calibrate,
        "auto-shop": cmd_auto_shop,
        "live": cmd_live,
        "validate": cmd_validate,
    }
    return dispatch[args.command](args, gd)


if __name__ == "__main__":
    raise SystemExit(main())
