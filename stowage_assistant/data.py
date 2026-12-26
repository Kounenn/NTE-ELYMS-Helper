"""Data loading and normalization layer for StowageTussle (异象竞逐) 1.6.9 DataTables."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .paths import resolve_data_dir

DEFAULT_DATA_DIR = resolve_data_dir()

QUALITY_ORDER = ("WHITE", "GREEN", "BLUE", "PURPLE", "ORANGE")
QUALITY_TO_INT = {q: i for i, q in enumerate(QUALITY_ORDER)}
INT_TO_QUALITY = {i: q for i, q in enumerate(QUALITY_ORDER)}
QUALITY_CN = {
    "WHITE": "白",
    "GREEN": "绿",
    "BLUE": "蓝",
    "PURPLE": "紫",
    "ORANGE": "橙",
}

# Verified multi-hit counts for the 6 active SkillClass abilities (from ST_StowageTussle + PCAP captures)
SKILL_HIT_COUNTS: Dict[str, int] = {
    "D01": 1,   # 腐蚀斩击: 造成攻击力{0}%伤害
    "D04": 14,  # 分解射线: 造成14段攻击力{0}%的伤害
    "K01": 1,   # 尖刺跃斩: 造成攻击力{0}%伤害
    "K05": 4,   # 破甲连击: 造成4段攻击力{0}%的伤害
    "M01": 3,   # 鲁莽挥击: 造成3段攻击力{0}%伤害
    "M02": 6,   # 碎甲风暴: 造成6段攻击力{0}%的伤害
}


def normalize_quality(q: Any) -> str:
    """Normalize quality representations ('EItemQuality::ITEM_QUALITY_WHITE', 'WHITE', 0, '白') -> 'WHITE'."""
    if type(q) is str and q in QUALITY_TO_INT:
        return q
    if isinstance(q, int):
        return INT_TO_QUALITY.get(q, "WHITE")
    s = str(q).strip()
    cn_map = {"白": "WHITE", "绿": "GREEN", "蓝": "BLUE", "紫": "PURPLE", "橙": "ORANGE"}
    if s in cn_map:
        return cn_map[s]
    s_up = s.upper()
    short_map = {"W": "WHITE", "G": "GREEN", "B": "BLUE", "P": "PURPLE", "O": "ORANGE"}
    if s_up in short_map:
        return short_map[s_up]
    if s_up.isdigit():
        return INT_TO_QUALITY.get(int(s_up), "WHITE")
    for tail in QUALITY_ORDER:
        if s_up == tail or s_up.endswith("_" + tail) or s_up.endswith("::" + tail):
            return tail
    raise ValueError(f"Unknown quality: {q!r}")


def normalize_item_id(iid: str) -> str:
    """Normalize 'StowageTussleItem_D01' or 'd01' -> 'D01'."""
    if len(iid) <= 4 and iid.isupper() and " " not in iid:
        return iid
    s = iid.strip()
    if s.startswith("StowageTussleItem_"):
        s = s[len("StowageTussleItem_"):]
    elif s.startswith("TussleItem_"):
        s = s[len("TussleItem_"):]
    return s.upper()


def normalize_monster_id(mid: str) -> str:
    """Normalize 'StowageTussle_Monster_2', 'Monster_2', '2', '空铠甲' -> 'Monster_2'."""
    if mid in ("Monster_1", "Monster_2", "Monster_3"):
        return mid
    s = str(mid).strip()
    aliases = {
        "1": "Monster_1",
        "分解者": "Monster_1",
        "腐烂食客": "Monster_1",
        "2": "Monster_2",
        "空铠甲": "Monster_2",
        "锈铁卫兵": "Monster_2",
        "3": "Monster_3",
        "棉绒绒": "Monster_3",
        "筋肉绵绵": "Monster_3",
    }
    if s in aliases:
        return aliases[s]
    if s.startswith("StowageTussle_"):
        s = s[len("StowageTussle_"):]
    return s


def _strip_enum(val: str) -> str:
    return val.split("::")[-1] if isinstance(val, str) and "::" in val else str(val)


def _parse_qmap(entries: Optional[List[Dict[str, Any]]], default: Any = 0.0) -> Dict[str, Any]:
    out: Dict[str, Any] = {q: default for q in QUALITY_ORDER}
    if not entries:
        return out
    for e in entries:
        q = normalize_quality(e["Key"])
        v = e["Value"]
        if isinstance(v, dict) and "IntList" in v:
            out[q] = list(v["IntList"])
        else:
            out[q] = v
    return out


@dataclass(frozen=True)
class ShapeConfig:
    shape_id: str
    size_rows: int  # X extent (vertical, top-to-bottom)
    size_cols: int  # Y extent (horizontal, left-to-right)
    cells: Tuple[Tuple[int, int], ...]  # Raw (x, y) in [0..size_rows-1] x [0..size_cols-1]
    center_anchor: Tuple[int, int]  # UI grab point when b_shape_center is False
    b_shape_center: bool = True     # True => drag snaps to bounding-box center

    @property
    def area(self) -> int:
        return len(self.cells)


@dataclass(frozen=True)
class ItemEffect:
    index: int
    kind: str  # 'attribute', 'convert_attr', 'skill', 'damage', 'heal', 'buff', 'haste_link', 'retrigger', 'currency'
    raw: Dict[str, Any]
    link_item_type: str = "None"
    one_link_add: Dict[str, float] = field(default_factory=dict)
    active_immediately: bool = False
    can_active_count: int = -1  # -1 = unlimited
    # Specific payloads
    attribute_id: str = ""
    base_value: Dict[str, float] = field(default_factory=dict)
    from_attribute_id: str = ""
    target_attribute_id: str = ""
    from_value: Dict[str, float] = field(default_factory=dict)
    target_value: Dict[str, float] = field(default_factory=dict)
    global_effect: bool = False
    skill_class: str = ""
    damage_data: Dict[str, float] = field(default_factory=dict)
    self_damage: bool = False
    health_data: Dict[str, float] = field(default_factory=dict)
    scale_buff_id: str = "None"
    scale_self_buff: bool = False
    buff_ids: Tuple[str, ...] = ()
    add_buff: bool = False
    self_monster: bool = False
    steal_enemy_gain: bool = False
    remove_valid_buff: bool = False
    remove_gain_buff: bool = False
    least_stack_buff: bool = False
    stack_data: Dict[str, int] = field(default_factory=dict)
    currency_data: Dict[str, int] = field(default_factory=dict)
    item_cost: bool = False


@dataclass(frozen=True)
class ItemCondition:
    index: int
    kind: str  # 'link_trigger', 'attacked', 'hp_threshold', 'buff_stack', 'buff_extra_stack', 'timing', 'battle_start'
    assign_effect_indices: Tuple[int, ...]  # empty => applies to all non-immediate effects
    link_item_type: str = "None"
    bind_link_item: bool = False
    link_item_extra_effect: bool = False  # G01 / G30 double trigger food!
    attach_link_haste: bool = False
    attach_link_haste_map: Dict[str, float] = field(default_factory=dict)
    attacked_count: int = 0
    hp_threshold: float = 0.0
    enemy_hp_threshold: float = 0.0
    buff_stack_count: int = 0
    gain_buff_type: bool = False
    buff_extra_stack_map: Dict[str, int] = field(default_factory=dict)
    extra_stack_buff_id: str = "None"
    timing_value: float = 0.0
    item_cost: bool = False


@dataclass(frozen=True)
class ItemConfig:
    item_id: str          # Short ID e.g. 'D01'
    full_id: str          # 'StowageTussleItem_D01'
    name: str
    item_type: str        # Skill, Food, Equipment, Jewelry, Furniture, Medicine
    shape_id: str
    price: Dict[str, int]
    sell_price: Dict[str, int]
    mount_points: Tuple[Tuple[int, int], ...]  # Raw (x, y) offsets in shape box coordinates
    base_cooldown: Dict[str, float]            # empty/0 if no cooldown
    cd_link_item_type: str                     # e.g. 'Food', 'Equipment', 'Jewelry', 'Skill', 'Medicine', 'None'
    cd_link_buff_id: str                       # e.g. 'Buff_Thorns' for K02
    cd_one_link_haste: Dict[str, float]
    cd_is_internal: bool                       # True for H10/H15/H18 internal trigger CD
    cd_can_active_count: int
    skill_desc_params: Dict[str, List[int]]    # From ItemCoolDown.DescParams
    passive_desc_params: Dict[str, List[int]]  # From DescParams
    passive_desc: str
    active_desc: str
    effects: Tuple[ItemEffect, ...]
    conditions: Tuple[ItemCondition, ...]
    # Cached O(1) derived metadata populated in __post_init__ (avoids 80k+ repeated loops in solver)
    _has_active_cd: bool = field(init=False, repr=False, compare=False)
    _is_skill_ability: bool = field(init=False, repr=False, compare=False)
    _wanted_link_types: Tuple[str, ...] = field(init=False, repr=False, compare=False)
    _is_poison_inflicter: bool = field(init=False, repr=False, compare=False)
    _is_equip_debuffer: bool = field(init=False, repr=False, compare=False)
    _has_trigger_events: bool = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        has_cd = bool(self.base_cooldown) and (not self.cd_is_internal) and any(v > 0 for v in self.base_cooldown.values())
        object.__setattr__(self, "_has_active_cd", has_cd)
        object.__setattr__(self, "_is_skill_ability", self.item_id in SKILL_HIT_COUNTS)
        types = set()
        if self.cd_link_item_type not in ("None", ""):
            types.add(self.cd_link_item_type)
        for ef in self.effects:
            if ef.link_item_type not in ("None", ""):
                types.add(ef.link_item_type)
        for co in self.conditions:
            if co.link_item_type not in ("None", ""):
                types.add(co.link_item_type)
        object.__setattr__(self, "_wanted_link_types", tuple(sorted(types)))
        is_pois = any(
            ef.kind == "buff" and ef.add_buff and (not ef.self_monster) and ("Buff_Poison" in ef.buff_ids)
            for ef in self.effects
        )
        object.__setattr__(self, "_is_poison_inflicter", is_pois)
        is_eq_deb = self.item_type == "Equipment" and any(
            ef.kind == "buff" and ef.add_buff and (not ef.self_monster)
            for ef in self.effects
        )
        object.__setattr__(self, "_is_equip_debuffer", is_eq_deb)
        has_trig = has_cd or any(
            co.kind in ("attacked", "hp_threshold", "battle_start", "buff_stack")
            for co in self.conditions
        )
        object.__setattr__(self, "_has_trigger_events", has_trig)

    @property
    def has_active_cd(self) -> bool:
        return self._has_active_cd

    @property
    def is_skill_ability(self) -> bool:
        return self._is_skill_ability

    @property
    def is_poison_inflicter(self) -> bool:
        return self._is_poison_inflicter

    @property
    def is_equip_debuffer(self) -> bool:
        return self._is_equip_debuffer

    @property
    def has_trigger_events(self) -> bool:
        return self._has_trigger_events

    def skill_hit_count(self) -> int:
        return SKILL_HIT_COUNTS.get(self.item_id, 0)

    def skill_atk_pct_per_hit(self, quality: str) -> float:
        """Return ATK multiplier per hit (e.g. 4.0 for 400%, 3.5 for 350%)."""
        if not self._is_skill_ability:
            return 0.0
        params = self.skill_desc_params.get(quality)
        return (params[0] / 100.0) if params else 0.0

    def wanted_link_types(self) -> Tuple[str, ...]:
        """Item types this item benefits from pointing its mount points at."""
        return self._wanted_link_types


@dataclass(frozen=True)
class PresetItemSpec:
    item_id: str
    quality: str
    anchor_x: int
    anchor_y: int
    rotation: int


@dataclass(frozen=True)
class MonsterConfig:
    monster_id: str  # 'Monster_1', 'Monster_2', 'Monster_3'
    name: str
    desc: str
    trait_item_type: str
    trait_item_amount: int
    trait_attr_coeff: float
    base_hp: float
    base_atk: float
    base_def: float
    round_hp_add: Dict[int, float]
    birth_items: Tuple[PresetItemSpec, ...]
    round_must_items: Dict[int, Tuple[PresetItemSpec, ...]]
    round_free_items: Dict[int, Tuple[PresetItemSpec, ...]]
    pool_prefix: str
    # Empirically calibrated basic-attack stats (from 4 PCAP captures)
    basic_atk_ratio: float
    basic_atk_interval: float

    def hp_for_round(self, round_num: int) -> float:
        if round_num <= 1:
            return self.base_hp
        # Table defines keys 2..12; clamp higher rounds to max defined key
        add = self.round_hp_add.get(round_num)
        if add is None:
            max_k = max(self.round_hp_add.keys()) if self.round_hp_add else 1
            add = self.round_hp_add.get(min(round_num, max_k), 0.0)
        return self.base_hp + add


@dataclass(frozen=True)
class PvePreset:
    preset_id: str
    player_name: str
    monster_id: str
    level: int
    items: Tuple[PresetItemSpec, ...]


@dataclass(frozen=True)
class ShopPoolEntry:
    pool_id: str
    quality_weights: Dict[str, float]
    item_weights: Dict[str, float]  # short item_id -> weight

    def item_prob(self, item_id: str) -> float:
        tot = sum(self.item_weights.values())
        return self.item_weights.get(item_id, 0.0) / tot if tot > 0 else 0.0

    def quality_prob(self, quality: str) -> float:
        tot = sum(self.quality_weights.values())
        return self.quality_weights.get(quality, 0.0) / tot if tot > 0 else 0.0


@dataclass
class HasteCurve:
    keys: Tuple[Tuple[float, float], ...]  # sorted (haste, cdr_percent)

    def cdr_fraction(self, haste: float) -> float:
        """Piecewise linear lookup matching UE CurveFloat StowageTussleItemHasteCurve."""
        if haste <= 0.0:
            return 0.0
        if not self.keys:
            return min(0.70, haste / (80.0 + haste))
        if haste <= self.keys[0][0]:
            return max(0.0, self.keys[0][1] / 100.0)
        if haste >= self.keys[-1][0]:
            return min(0.75, self.keys[-1][1] / 100.0)
        for i in range(len(self.keys) - 1):
            t0, v0 = self.keys[i]
            t1, v1 = self.keys[i + 1]
            if t0 <= haste <= t1:
                if t1 == t0:
                    return max(0.0, v1 / 100.0)
                alpha = (haste - t0) / (t1 - t0)
                return max(0.0, (v0 + alpha * (v1 - v0)) / 100.0)
        return min(0.70, haste / (80.0 + haste))

    def effective_cd(self, base_cd: float, haste: float) -> float:
        if base_cd <= 0.0:
            return 0.0
        return base_cd * (1.0 - self.cdr_fraction(haste))


@dataclass
class GameData:
    items: Dict[str, ItemConfig]
    shapes: Dict[str, ShapeConfig]
    monsters: Dict[str, MonsterConfig]
    pve_presets: Dict[str, PvePreset]
    shop_pools: Dict[str, ShopPoolEntry]
    haste_curve: HasteCurve
    round_board_size: Dict[int, Tuple[int, int]]  # round -> (rows, cols) i.e. (X_max, Y_max)
    warehouse_size: Tuple[int, int]               # (rows, cols) = (3, 7)
    round_shop_currency: Dict[int, int]
    shop_refresh_costs: Tuple[int, ...]
    buff_descriptions: Dict[str, str]
    string_table: Dict[str, str]

    def board_dims_for_round(self, round_num: int) -> Tuple[int, int]:
        """Return (rows, cols) for given round (1-based). E.g. R1-2: (3, 5), R3-4: (4, 6), R5+: (5, 7)."""
        if round_num in self.round_board_size:
            return self.round_board_size[round_num]
        if round_num <= 1:
            return (3, 5)
        return (5, 7)

    def refresh_cost(self, refresh_index: int) -> int:
        """Cost of the N-th refresh in a round (0-based: 0th refresh is free=0, 1st..5th=1, 6th..10th=2, ...)."""
        if not self.shop_refresh_costs:
            return 1
        idx = max(0, min(refresh_index, len(self.shop_refresh_costs) - 1))
        return self.shop_refresh_costs[idx]

    def gold_for_round(self, round_num: int) -> int:
        if round_num in self.round_shop_currency:
            return self.round_shop_currency[round_num]
        max_k = max(self.round_shop_currency.keys()) if self.round_shop_currency else 1
        return self.round_shop_currency.get(min(max(0, round_num), max_k), 60)

    def shop_pool_for(self, monster_id: str, round_num: int) -> Optional[ShopPoolEntry]:
        mid = normalize_monster_id(monster_id)
        # Pool keys are Monster_1_0 .. Monster_1_11 (level = round - 1)
        lvl = max(0, min(11, round_num - 1))
        return self.shop_pools.get(f"{mid}_{lvl}")

    def pve_presets_for_round(self, round_num: int) -> List[PvePreset]:
        lvl = max(0, min(11, round_num - 1))
        return [p for p in self.pve_presets.values() if p.level == lvl]

    def resolve_item(self, query: str) -> ItemConfig:
        """Resolve item by short ID ('D01'), full ID, or Chinese name ('腐蚀斩击')."""
        q = query.strip()
        short = normalize_item_id(q)
        if short in self.items:
            return self.items[short]
        for cfg in self.items.values():
            if cfg.name == q:
                return cfg
        for cfg in self.items.values():
            if q in cfg.name:
                return cfg
        raise KeyError(f"Item not found: {query!r}")


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _parse_effect(idx: int, raw: Dict[str, Any]) -> ItemEffect:
    lt = _strip_enum(raw.get("LinkItemType", "None"))
    per_link = _parse_qmap(raw.get("OneLinkAddValueMap"), 0.0)
    imm = bool(raw.get("bActiveImmediately", False))
    cnt = int(raw.get("CanActiveCount", -1))

    if "AttributeID" in raw:
        return ItemEffect(
            index=idx,
            kind="attribute",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            attribute_id=str(raw["AttributeID"]),
            base_value=_parse_qmap(raw.get("BaseValueData"), 0.0),
        )
    if "FromAttributeID" in raw:
        return ItemEffect(
            index=idx,
            kind="convert_attr",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            from_attribute_id=str(raw["FromAttributeID"]),
            target_attribute_id=str(raw["TargetAttributeID"]),
            from_value=_parse_qmap(raw.get("FromValueData"), 0.0),
            target_value=_parse_qmap(raw.get("TargetValueData"), 0.0),
            global_effect=bool(raw.get("bGlobalEffect", False)),
        )
    if "SkillClass" in raw:
        sc = raw["SkillClass"]
        sc_name = sc["ObjectName"].split("'")[1] if isinstance(sc, dict) and "'" in sc.get("ObjectName", "") else ""
        return ItemEffect(
            index=idx,
            kind="skill",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            skill_class=sc_name,
        )
    if "DamageData" in raw:
        return ItemEffect(
            index=idx,
            kind="damage",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            damage_data=_parse_qmap(raw.get("DamageData"), 0.0),
            self_damage=bool(raw.get("bSelfDamage", False)),
        )
    if "HealthData" in raw:
        return ItemEffect(
            index=idx,
            kind="heal",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            health_data=_parse_qmap(raw.get("HealthData"), 0.0),
            scale_buff_id=str(raw.get("BuffID", "None")),
            scale_self_buff=bool(raw.get("bSelfBuff", False)),
        )
    if "BuffID" in raw:
        bids = raw["BuffID"]
        if isinstance(bids, str):
            bids = [bids]
        return ItemEffect(
            index=idx,
            kind="buff",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            buff_ids=tuple(bids or ()),
            add_buff=bool(raw.get("bAddBuff", False)),
            self_monster=bool(raw.get("bSelfMonster", False)),
            steal_enemy_gain=bool(raw.get("bStealEnemyGainBuff", False)),
            remove_valid_buff=bool(raw.get("bRemoveValidBuff", False)),
            remove_gain_buff=bool(raw.get("bRemoveGainBuff", False)),
            least_stack_buff=bool(raw.get("bLeastStackBuff", False)),
            stack_data=_parse_qmap(raw.get("StackData"), 0),
        )
    if "CurrencyData" in raw:
        return ItemEffect(
            index=idx,
            kind="currency",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            currency_data=_parse_qmap(raw.get("CurrencyData"), 0),
        )
    if "LinkBuffID" in raw or "LinkItemTag" in raw:
        return ItemEffect(
            index=idx,
            kind="haste_link",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
        )
    if "bItemCost" in raw:
        return ItemEffect(
            index=idx,
            kind="retrigger",
            raw=raw,
            link_item_type=lt,
            one_link_add=per_link,
            active_immediately=imm,
            can_active_count=cnt,
            item_cost=bool(raw.get("bItemCost", False)),
        )
    return ItemEffect(
        index=idx,
        kind="unknown",
        raw=raw,
        link_item_type=lt,
        one_link_add=per_link,
        active_immediately=imm,
        can_active_count=cnt,
    )


def _parse_condition(idx: int, raw: Dict[str, Any]) -> ItemCondition:
    assign = tuple(int(x) for x in (raw.get("AssignEffectIndex") or []))
    item_cost = bool(raw.get("bItemCost", False))
    if "BuffExtraStackMap" in raw:
        return ItemCondition(
            index=idx,
            kind="buff_extra_stack",
            assign_effect_indices=assign,
            link_item_type=_strip_enum(raw.get("LinkItemType", "None")),
            buff_extra_stack_map=_parse_qmap(raw.get("BuffExtraStackMap"), 0),
            extra_stack_buff_id=str(raw.get("BuffID", "None")),
            item_cost=item_cost,
        )
    if "AttackedCount" in raw:
        return ItemCondition(
            index=idx,
            kind="attacked",
            assign_effect_indices=assign,
            attacked_count=int(raw["AttackedCount"]),
            item_cost=item_cost,
        )
    if "HealthValueCondition" in raw or "EnemyHealthValueCondition" in raw:
        return ItemCondition(
            index=idx,
            kind="hp_threshold",
            assign_effect_indices=assign,
            hp_threshold=float(raw.get("HealthValueCondition", 0.0)),
            enemy_hp_threshold=float(raw.get("EnemyHealthValueCondition", 0.0)),
            item_cost=item_cost,
        )
    if "BuffStackCount" in raw:
        return ItemCondition(
            index=idx,
            kind="buff_stack",
            assign_effect_indices=assign,
            buff_stack_count=int(raw["BuffStackCount"]),
            gain_buff_type=bool(raw.get("bGainBuffType", False)),
            item_cost=item_cost,
        )
    if "TimingValue" in raw:
        return ItemCondition(
            index=idx,
            kind="timing",
            assign_effect_indices=assign,
            timing_value=float(raw["TimingValue"]),
            item_cost=item_cost,
        )
    if "LinkItemType" in raw:
        return ItemCondition(
            index=idx,
            kind="link_trigger",
            assign_effect_indices=assign,
            link_item_type=_strip_enum(raw.get("LinkItemType", "None")),
            bind_link_item=bool(raw.get("bBindLinkItem", False)),
            link_item_extra_effect=bool(raw.get("bLinkItemExtraEffect", False)),
            attach_link_haste=bool(raw.get("bAttachLinkItemHaste", False)),
            attach_link_haste_map=_parse_qmap(raw.get("AttachLinkItemHasteMap"), 0.0),
            item_cost=item_cost,
        )
    return ItemCondition(
        index=idx,
        kind="battle_start",
        assign_effect_indices=assign,
        item_cost=item_cost,
    )


def _parse_preset_item(d: Dict[str, Any]) -> PresetItemSpec:
    return PresetItemSpec(
        item_id=normalize_item_id(d["ItemID"]),
        quality=normalize_quality(d["ItemQuality"]),
        anchor_x=int(d["Anchor"]["X"]),
        anchor_y=int(d["Anchor"]["Y"]),
        rotation=int(d["RotationState"]) % 4,
    )


_CACHED_DATA: Dict[Path, GameData] = {}


def load_game_data(data_dir: Path | str = DEFAULT_DATA_DIR) -> GameData:
    """Load and cache all StowageTussle 1.6.9 DataTables."""
    dpath = Path(data_dir).resolve()
    if dpath in _CACHED_DATA:
        return _CACHED_DATA[dpath]

    da = _load_json(dpath / "DA_StowageTussle.json")[0]["Properties"]
    st = _load_json(dpath / "ST_StowageTussle.json")[0]["StringTable"]["KeysToEntries"]
    raw_shapes = _load_json(dpath / "DT_StowageTussleItemShapeConfig.json")[0]["Rows"]
    raw_items = _load_json(dpath / "DT_StowageTussleItemConfig.json")[0]["Rows"]
    raw_buffs = _load_json(dpath / "DT_StowageTussleBuff.json")[0]["Rows"]
    raw_monsters = _load_json(dpath / "DT_StowageTussleMonster.json")[0]["Rows"]
    raw_pves = _load_json(dpath / "DT_StowageTussleWarehouseSetting.json")[0]["Rows"]
    raw_pools = _load_json(dpath / "DT_StowageTussleItemRandomPool.json")[0]["Rows"]
    raw_haste = _load_json(dpath / "StowageTussleItemHasteCurve.json")[0]["Properties"]["FloatCurve"]["Keys"]

    # 1. Shapes
    shapes: Dict[str, ShapeConfig] = {}
    for sid, s in raw_shapes.items():
        rows_n = int(s["SizeRows"])
        cols_n = int(s["SizeCols"])
        if s["SpecificShapeArray"]:
            cells = tuple((int(p["X"]), int(p["Y"])) for p in s["SpecificShapeArray"])
        else:
            cells = tuple((x, y) for x in range(rows_n) for y in range(cols_n))
        ca = (int(s["CenterAnchor"]["X"]), int(s["CenterAnchor"]["Y"]))
        shapes[sid] = ShapeConfig(
            shape_id=sid,
            size_rows=rows_n,
            size_cols=cols_n,
            cells=cells,
            center_anchor=ca,
            b_shape_center=bool(s.get("bShapeCenter", True)),
        )

    # 2. Items
    items: Dict[str, ItemConfig] = {}
    for full_id, r in raw_items.items():
        short = normalize_item_id(full_id)
        cd = r.get("ItemCoolDown") or {}
        base_cd_raw = r.get("ItemBaseCoolData") or []
        base_cd = _parse_qmap(base_cd_raw, 0.0) if base_cd_raw else {}
        effects = tuple(_parse_effect(i, e) for i, e in enumerate(r.get("ItemEffectArray") or []))
        conditions = tuple(_parse_condition(i, c) for i, c in enumerate(r.get("ItemActiveConditionArray") or []))
        items[short] = ItemConfig(
            item_id=short,
            full_id=full_id,
            name=(r["ItemName"].get("SourceString") or short),
            item_type=_strip_enum(r["ItemType"]),
            shape_id=r["ItemShapeId"],
            price=_parse_qmap(r.get("PriceMap"), 0),
            sell_price=_parse_qmap(r.get("SellPriceMap"), 0),
            mount_points=tuple((int(p["X"]), int(p["Y"])) for p in (r.get("ItemMountPointArray") or [])),
            base_cooldown=base_cd,
            cd_link_item_type=_strip_enum(cd.get("LinkItemType", "None")) if cd else "None",
            cd_link_buff_id=str(cd.get("LinkBuffID", "None")) if cd else "None",
            cd_one_link_haste=_parse_qmap(cd.get("OneLinkAddValueMap"), 0.0) if cd else {q: 0.0 for q in QUALITY_ORDER},
            cd_is_internal=bool(cd.get("bInternalCoolDown", False)) if cd else False,
            cd_can_active_count=int(cd.get("CanActiveCount", -1)) if cd else -1,
            skill_desc_params=_parse_qmap(cd.get("DescParams"), []) if cd else {q: [] for q in QUALITY_ORDER},
            passive_desc_params=_parse_qmap(r.get("DescParams"), []),
            passive_desc=(r.get("Description") or {}).get("SourceString") or "",
            active_desc=(cd.get("Description") or {}).get("SourceString") or "" if cd else "",
            effects=effects,
            conditions=conditions,
        )

    # 3. Monsters (with empirically calibrated basic attack cadence from 4 captures)
    # Monster_1 (腐烂食客): ~90 dmg / 2.18s at 100 ATK -> ratio 0.90, interval 2.18s
    # Monster_2 (空铠甲):   ~98 dmg / 1.90s at 100 ATK -> ratio 0.98, interval 1.90s
    # Monster_3 (棉绒绒):   ~85 dmg / 1.31s at 110 ATK -> ratio 0.773, interval 1.31s
    basic_atk_calib = {
        "Monster_1": (0.90, 2.18),
        "Monster_2": (0.98, 1.90),
        "Monster_3": (85.0 / 110.0, 1.31),
    }
    monsters: Dict[str, MonsterConfig] = {}
    for mk, mv in raw_monsters.items():
        mid = normalize_monster_id(mk)
        attrs = {a["PropName"]: float(a["PropValue"]) for a in mv["BaseAttribute"]}
        round_hp = {int(e["Key"]): float(e["Value"]["PropValue"]) for e in (mv.get("RoundBaseMaxHP_Add") or [])}
        must_map = {
            int(e["Key"]): tuple(_parse_preset_item(x) for x in e["Value"]["ItemData"])
            for e in (mv.get("RoundMustItemData") or [])
        }
        free_map = {
            int(e["Key"]): tuple(_parse_preset_item(x) for x in e["Value"]["ItemData"])
            for e in (mv.get("RoundFreeItemData") or [])
        }
        ratio, interval = basic_atk_calib.get(mid, (0.90, 1.90))
        monsters[mid] = MonsterConfig(
            monster_id=mid,
            name=mv["MonsterName"].get("SourceString", mid),
            desc=mv["MonsterDescription"].get("SourceString", ""),
            trait_item_type=_strip_enum(mv["LinkItemType"]),
            trait_item_amount=int(mv["LinkItemAmount"]),
            trait_attr_coeff=float(mv["BaseAttributeCoefficient"]),
            base_hp=attrs.get("HPMaxBase", 2500.0),
            base_atk=attrs.get("AtkBase", 100.0),
            base_def=attrs.get("DefBase", 100.0),
            round_hp_add=round_hp,
            birth_items=tuple(_parse_preset_item(x) for x in (mv.get("BirthItemData") or [])),
            round_must_items=must_map,
            round_free_items=free_map,
            pool_prefix=str(mv.get("ItemRandomPoolID", mid)),
            basic_atk_ratio=ratio,
            basic_atk_interval=interval,
        )

    # 4. PVE Presets
    pve_presets: Dict[str, PvePreset] = {}
    for pk, pv in raw_pves.items():
        pve_presets[pk] = PvePreset(
            preset_id=pk,
            player_name=(pv.get("PlayerName") or {}).get("SourceString", pk),
            monster_id=normalize_monster_id(pv["MonsterID"]),
            level=int(pv["Level"]),
            items=tuple(_parse_preset_item(x) for x in pv["ItemData"]),
        )

    # 5. Shop Random Pools
    shop_pools: Dict[str, ShopPoolEntry] = {}
    for rk, rv in raw_pools.items():
        qw = {normalize_quality(q["Quality"]): float(q["Weight"]) for q in rv["QualityData"]}
        iw = {normalize_item_id(it["PropName"]): float(it["WeightValue"]) for it in rv["ItemPoolData"]}
        shop_pools[rk] = ShopPoolEntry(pool_id=rk, quality_weights=qw, item_weights=iw)

    # 6. Global Config
    # Note: In DA_StowageTussle.RoundWarehouseSizeMap, Value.X = cols (5/6/7), Value.Y = rows (3/4/5)
    round_board: Dict[int, Tuple[int, int]] = {}
    for entry in da["RoundWarehouseSizeMap"]:
        rnd = int(entry["Key"])
        cols_n = int(entry["Value"]["X"])
        rows_n = int(entry["Value"]["Y"])
        round_board[rnd] = (rows_n, cols_n)

    wh_size = (3, 7)
    for entry in da["WarehouseSizeMap"]:
        if "PlayerCommon" in entry["Key"]:
            wh_size = (int(entry["Value"]["Y"]), int(entry["Value"]["X"]))

    round_gold = {int(e["Key"]): int(e["Value"]) for e in da["RoundShopCurrencyMap"]}
    refresh_costs = tuple(int(x) for x in da["ShopRefreshCostSetting"])

    haste_keys = tuple(sorted((float(k["Time"]), float(k["Value"])) for k in raw_haste))
    buff_descs = {
        bk: (bv.get("BuffTitle") or {}).get("SourceString") or st.get(bk, "")
        for bk, bv in raw_buffs.items()
    }

    gd = GameData(
        items=items,
        shapes=shapes,
        monsters=monsters,
        pve_presets=pve_presets,
        shop_pools=shop_pools,
        haste_curve=HasteCurve(haste_keys),
        round_board_size=round_board,
        warehouse_size=wh_size,
        round_shop_currency=round_gold,
        shop_refresh_costs=refresh_costs,
        buff_descriptions=buff_descs,
        string_table=st,
    )
    _CACHED_DATA[dpath] = gd
    return gd
