"""StowageTussle (异象竞逐) Build, Shop & Meta Assistant for Neverness to Everness (1.6.9)."""

from .auto_play import ExecutionPlan, ExecutionStep, execute_plan, plan_execution
from .data import GameData, load_game_data
from .evaluator import BoardEvaluator, EvaluationReport, MatchupResult
from .geometry import BoardLayout, GeometryCache, PlacedItem, build_board_layout, render_board_ascii
from .gui import launch_gui
from .web_gui import launch_web_gui
from .live_capture import LiveCaptureSession
from .meta import MetaBuild, MetaBuildFinder
from .pcap_state import IncrementalPcapReader, PcapStateSummary, parse_pcap_state
from .shop import ShopAdvisor, ShopOffer, ShopRecommendation, apply_merges
from .solver import BoardSolver, ItemSpec, SolveResult
from .ui_calib import (
    ClientWindowRect,
    UIProfile,
    calibrate_from_image,
    calibrate_live_window,
    compute_analytical_profile,
    find_game_window,
    resolve_ui_profile,
)

__all__ = [
    "GameData",
    "load_game_data",
    "PlacedItem",
    "BoardLayout",
    "GeometryCache",
    "build_board_layout",
    "render_board_ascii",
    "BoardEvaluator",
    "EvaluationReport",
    "MatchupResult",
    "BoardSolver",
    "ItemSpec",
    "SolveResult",
    "ShopAdvisor",
    "ShopOffer",
    "ShopRecommendation",
    "apply_merges",
    "MetaBuild",
    "MetaBuildFinder",
    "IncrementalPcapReader",
    "PcapStateSummary",
    "parse_pcap_state",
    "LiveCaptureSession",
    "launch_gui",
    "launch_web_gui",
    "UIProfile",
    "ClientWindowRect",
    "compute_analytical_profile",
    "resolve_ui_profile",
    "calibrate_from_image",
    "calibrate_live_window",
    "find_game_window",
    "ExecutionStep",
    "ExecutionPlan",
    "plan_execution",
    "execute_plan",
]
