"""Pure-Python 2D Overcooked mock kitchen with crisp PNG rendering.

Lets us develop, test, and replay the entire 4-agent multimodal harness end-to-end
before connecting to the real Steam / BepInEx Overcooked! 2 process.
"""

from __future__ import annotations

import base64
import struct
import zlib
from dataclasses import dataclass, field

from ..schemas import (
    ControllerAction,
    Direction,
    EnvConfig,
    GroundTruthTelemetry,
    StepObservation,
)
from .base import OvercookedEnv

# Kitchen grid legend:
# '#' counter, 'O' onion crate, 'C' chopping board, 'P' cooking pot,
# 'D' plate stack, 'S' serving counter, '.' walkable floor
KITCHENS: dict[str, list[str]] = {
    "kitchen_1_onion_soup": [
        "###O##P##D###",
        "#...........#",
        "#..C.....C..#",
        "#...........#",
        "#...........#",
        "#####...#####",
        "#...........#",
        "######S######",
    ],
    "kitchen_2_split_pass": [
        "##O###P###D##",
        "#.....#.....#",
        "#..C..#..C..#",
        "#.....#.....#",
        "#...........#",
        "#.....#.....#",
        "#.....#.....#",
        "######S######",
    ],
}

CHEF_COLORS_RGB: list[tuple[int, int, int]] = [
    (59, 130, 246),   # P0 blue
    (239, 68, 68),    # P1 red
    (34, 197, 94),    # P2 green
    (234, 179, 8),    # P3 yellow
]

TILE_COLORS_RGB: dict[str, tuple[int, int, int]] = {
    ".": (236, 229, 216),  # kitchen tile floor
    "#": (132, 98, 70),    # wood counter
    "O": (214, 158, 46),   # onion crate
    "C": (186, 152, 114),  # chopping board
    "P": (55, 65, 81),     # cooking pot
    "D": (226, 232, 240),  # plate dispenser
    "S": (16, 185, 129),   # serving window
}

ITEM_COLORS_RGB: dict[str, tuple[int, int, int]] = {
    "onion": (245, 194, 66),
    "chopped_onion": (253, 224, 71),
    "plate": (248, 250, 252),
    "soup_plate": (249, 115, 22),
}


@dataclass
class ChefState:
    player_index: int
    x: int
    y: int
    facing: tuple[int, int] = (0, -1)
    holding: str | None = None


@dataclass
class PotState:
    chopped_onions: int = 0
    cook_ticks: int = 0
    required_onions: int = 3
    cook_ticks_needed: int = 6  # 3.0s at 500ms/tick

    @property
    def is_ready(self) -> bool:
        return (
            self.chopped_onions >= self.required_onions
            and self.cook_ticks >= self.cook_ticks_needed
        )


@dataclass
class BoardState:
    item: str | None = None
    chop_progress: int = 0
    chop_needed: int = 2


def _encode_rgb_png(width: int, height: int, rgb_bytes: bytes) -> bytes:
    """Minimal stdlib PNG encoder (8-bit RGB, no Pillow required)."""

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    raw_rows = bytearray()
    stride = width * 3
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        start = y * stride
        raw_rows.extend(rgb_bytes[start : start + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


class MockOvercookedEnv(OvercookedEnv):
    """Deterministic grid-based kitchen simulator with screenshot rendering."""

    TILE_PX = 36
    HUD_H = 36

    def __init__(self, config: EnvConfig) -> None:
        self.config = config
        self.grid = [list(row) for row in KITCHENS.get(config.kitchen_id, KITCHENS["kitchen_1_onion_soup"])]
        self.rows = len(self.grid)
        self.cols = len(self.grid[0])
        self.tick = 0
        self.score = 0
        self.dishes_delivered = 0
        self.orders_failed = 0
        self.chefs: dict[int, ChefState] = {}
        self.counter_items: dict[tuple[int, int], str] = {}
        self.boards: dict[tuple[int, int], BoardState] = {}
        self.pots: dict[tuple[int, int], PotState] = {}

    async def reset(self, *, num_players: int = 4) -> StepObservation:
        self.tick = 0
        self.score = 0
        self.dishes_delivered = 0
        self.orders_failed = 0
        self.counter_items.clear()
        self.boards.clear()
        self.pots.clear()

        for y, row in enumerate(self.grid):
            for x, cell in enumerate(row):
                if cell == "C":
                    self.boards[(x, y)] = BoardState()
                elif cell == "P":
                    self.pots[(x, y)] = PotState()

        spawn_points = [(2, 1), (10, 1), (2, 4), (10, 4)]
        self.chefs = {}
        for idx in range(num_players):
            sx, sy = spawn_points[idx % len(spawn_points)]
            self.chefs[idx] = ChefState(player_index=idx, x=sx, y=sy)

        return self._make_observation()

    async def step(self, actions: dict[int, ControllerAction]) -> StepObservation:
        self.tick += 1

        # 1. Process movement & interactions in player-index order
        for idx in sorted(self.chefs.keys()):
            action = actions.get(idx, ControllerAction())
            chef = self.chefs[idx]
            self._apply_move(chef, action.move, dash=action.dash)
            if action.pickup_drop:
                self._apply_pickup_drop(chef)
            if action.chop_throw:
                self._apply_chop(chef)

        # 2. Advance simmering pots
        for pot in self.pots.values():
            if pot.chopped_onions >= pot.required_onions and pot.cook_ticks < pot.cook_ticks_needed:
                pot.cook_ticks += 1

        return self._make_observation()

    async def close(self) -> None:
        return None

    def _direction_delta(self, direction: Direction) -> tuple[int, int]:
        mapping: dict[Direction, tuple[int, int]] = {
            Direction.NONE: (0, 0),
            Direction.UP: (0, -1),
            Direction.DOWN: (0, 1),
            Direction.LEFT: (-1, 0),
            Direction.RIGHT: (1, 0),
            Direction.UP_LEFT: (-1, -1),
            Direction.UP_RIGHT: (1, -1),
            Direction.DOWN_LEFT: (-1, 1),
            Direction.DOWN_RIGHT: (1, 1),
        }
        return mapping[direction]

    def _is_walkable(self, x: int, y: int, ignore_player: int) -> bool:
        if not (0 <= x < self.cols and 0 <= y < self.rows):
            return False
        if self.grid[y][x] != ".":
            return False
        for idx, other in self.chefs.items():
            if idx != ignore_player and other.x == x and other.y == y:
                return False
        return True

    def _apply_move(self, chef: ChefState, direction: Direction, *, dash: bool) -> None:
        dx, dy = self._direction_delta(direction)
        if dx == 0 and dy == 0:
            return
        # Update facing to cardinal priority
        if abs(dx) >= abs(dy):
            chef.facing = (1 if dx > 0 else -1, 0)
        else:
            chef.facing = (0, 1 if dy > 0 else -1)

        steps = 2 if dash else 1
        for _ in range(steps):
            nx, ny = chef.x + dx, chef.y + dy
            if self._is_walkable(nx, ny, chef.player_index):
                chef.x, chef.y = nx, ny
            elif dx != 0 and self._is_walkable(chef.x + dx, chef.y, chef.player_index):
                chef.x += dx
            elif dy != 0 and self._is_walkable(chef.x, chef.y + dy, chef.player_index):
                chef.y += dy
            else:
                break

    def _target_tile(self, chef: ChefState) -> tuple[int, int] | None:
        tx, ty = chef.x + chef.facing[0], chef.y + chef.facing[1]
        if 0 <= tx < self.cols and 0 <= ty < self.rows:
            return (tx, ty)
        return None

    def _apply_pickup_drop(self, chef: ChefState) -> None:
        target = self._target_tile(chef)
        if target is None:
            return
        tx, ty = target
        cell = self.grid[ty][tx]

        if cell == "O" and chef.holding is None:
            chef.holding = "onion"
        elif cell == "D" and chef.holding is None:
            chef.holding = "plate"
        elif cell == "C":
            board = self.boards[(tx, ty)]
            if chef.holding is not None and board.item is None:
                board.item = chef.holding
                board.chop_progress = 0
                chef.holding = None
            elif chef.holding is None and board.item is not None:
                chef.holding = board.item
                board.item = None
                board.chop_progress = 0
        elif cell == "P":
            pot = self.pots[(tx, ty)]
            if chef.holding == "chopped_onion" and pot.chopped_onions < pot.required_onions:
                pot.chopped_onions += 1
                chef.holding = None
            elif chef.holding == "plate" and pot.is_ready:
                chef.holding = "soup_plate"
                pot.chopped_onions = 0
                pot.cook_ticks = 0
        elif cell == "S":
            if chef.holding == "soup_plate":
                chef.holding = None
                self.dishes_delivered += 1
                self.score += 20
        elif cell == "#":
            if chef.holding is not None and target not in self.counter_items:
                self.counter_items[target] = chef.holding
                chef.holding = None
            elif chef.holding is None and target in self.counter_items:
                chef.holding = self.counter_items.pop(target)

    def _apply_chop(self, chef: ChefState) -> None:
        target = self._target_tile(chef)
        if target is None or self.grid[target[1]][target[0]] != "C":
            return
        board = self.boards[target]
        if board.item == "onion":
            board.chop_progress += 1
            if board.chop_progress >= board.chop_needed:
                board.item = "chopped_onion"

    def _render_png(self) -> tuple[bytes, int, int]:
        width = self.cols * self.TILE_PX
        height = self.HUD_H + self.rows * self.TILE_PX
        buf = bytearray([24, 24, 30] * (width * height))

        def fill_rect(x0: int, y0: int, w: int, h: int, rgb: tuple[int, int, int]) -> None:
            r, g, b = rgb
            x1 = min(width, max(0, x0 + w))
            y1 = min(height, max(0, y0 + h))
            sx0 = max(0, x0)
            sy0 = max(0, y0)
            for py in range(sy0, y1):
                row_off = py * width * 3
                for px in range(sx0, x1):
                    idx = row_off + px * 3
                    buf[idx] = r
                    buf[idx + 1] = g
                    buf[idx + 2] = b

        # Top HUD bar: time progress bar + delivered dish pips
        elapsed = self.tick * (self.config.tick_duration_ms / 1000.0)
        frac_left = max(0.0, 1.0 - elapsed / max(1.0, self.config.level_duration_sec))
        fill_rect(10, 10, int((width - 140) * frac_left), 14, (56, 189, 248))
        for i in range(min(self.dishes_delivered, 8)):
            fill_rect(width - 120 + i * 14, 10, 10, 14, (34, 197, 94))

        # Kitchen tiles
        tp = self.TILE_PX
        for gy, row in enumerate(self.grid):
            for gx, cell in enumerate(row):
                px = gx * tp
                py = self.HUD_H + gy * tp
                fill_rect(px, py, tp, tp, TILE_COLORS_RGB.get(cell, (100, 100, 100)))
                # Subtle tile border
                fill_rect(px, py, tp, 1, (80, 75, 70))
                fill_rect(px, py, 1, tp, (80, 75, 70))

                if cell == "C":
                    board = self.boards[(gx, gy)]
                    fill_rect(px + 6, py + 6, tp - 12, tp - 12, (240, 224, 196))
                    if board.item:
                        fill_rect(px + 11, py + 11, tp - 22, tp - 22, ITEM_COLORS_RGB[board.item])
                        if board.item == "onion" and board.chop_progress > 0:
                            fill_rect(px + 6, py + tp - 7, int((tp - 12) * board.chop_progress / board.chop_needed), 4, (34, 197, 94))
                elif cell == "P":
                    pot = self.pots[(gx, gy)]
                    pot_color = (249, 115, 22) if pot.is_ready else (31, 41, 55)
                    fill_rect(px + 5, py + 5, tp - 10, tp - 10, pot_color)
                    # Ingredient pips
                    for k in range(pot.chopped_onions):
                        fill_rect(px + 7 + k * 8, py + 9, 6, 6, (253, 224, 71))
                    if pot.chopped_onions >= pot.required_onions:
                        prog = int((tp - 10) * pot.cook_ticks / pot.cook_ticks_needed)
                        fill_rect(px + 5, py + tp - 7, prog, 4, (34, 197, 94))
                elif (gx, gy) in self.counter_items:
                    item = self.counter_items[(gx, gy)]
                    fill_rect(px + 10, py + 10, tp - 20, tp - 20, ITEM_COLORS_RGB[item])

        # Chefs
        for idx, chef in self.chefs.items():
            px = chef.x * tp
            py = self.HUD_H + chef.y * tp
            color = CHEF_COLORS_RGB[idx % len(CHEF_COLORS_RGB)]
            fill_rect(px + 5, py + 5, tp - 10, tp - 10, color)
            # White chef hat
            fill_rect(px + 10, py + 7, tp - 20, 7, (255, 255, 255))
            # Facing indicator
            fx = px + tp // 2 + chef.facing[0] * 10 - 3
            fy = py + tp // 2 + chef.facing[1] * 10 - 3
            fill_rect(fx, fy, 6, 6, (15, 23, 42))
            # Held item badge
            if chef.holding:
                fill_rect(px + tp - 13, py + tp - 13, 10, 10, ITEM_COLORS_RGB[chef.holding])

        return _encode_rgb_png(width, height, bytes(buf)), width, height

    def _make_observation(self) -> StepObservation:
        png_bytes, w, h = self._render_png()
        game_time = self.tick * (self.config.tick_duration_ms / 1000.0)
        remaining = max(0.0, self.config.level_duration_sec - game_time)
        telemetry = GroundTruthTelemetry(
            score=self.score,
            dishes_delivered=self.dishes_delivered,
            orders_failed=self.orders_failed,
            game_time_sec=round(game_time, 3),
            time_remaining_sec=round(remaining, 3),
            done=remaining <= 0.0,
            extra={
                "chefs": {
                    str(i): {"x": c.x, "y": c.y, "holding": c.holding}
                    for i, c in self.chefs.items()
                }
            },
        )
        return StepObservation(
            tick=self.tick,
            frame_png_b64=base64.b64encode(png_bytes).decode("ascii"),
            frame_width=w,
            frame_height=h,
            telemetry=telemetry,
        )
