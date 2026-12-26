"""Tests for the mock kitchen simulator, PNG rendering, and cooking loop."""

from __future__ import annotations

import asyncio
import base64

from overcooked_bench.env.mock_kitchen import MockOvercookedEnv
from overcooked_bench.schemas import ControllerAction, Direction, EnvConfig


def test_mock_kitchen_renders_valid_png_and_steps():
    async def _run():
        env = MockOvercookedEnv(EnvConfig(backend="mock", kitchen_id="kitchen_1_onion_soup"))
        obs0 = await env.reset(num_players=4)
        raw_png = base64.b64decode(obs0.frame_png_b64)
        assert raw_png[:8] == b"\x89PNG\r\n\x1a\n"
        assert obs0.frame_width > 0 and obs0.frame_height > 0
        assert obs0.telemetry.game_time_sec == 0.0

        obs1 = await env.step({0: ControllerAction(move=Direction.RIGHT)})
        assert obs1.tick == 1
        assert obs1.telemetry.game_time_sec == 0.5
        assert env.chefs[0].x == 3
        await env.close()

    asyncio.run(_run())


def test_mock_kitchen_full_soup_delivery_cycle():
    """Verify a single chef can pick up onions, chop, cook 3 in pot, plate, and serve."""

    async def _run():
        env = MockOvercookedEnv(EnvConfig(backend="mock", kitchen_id="kitchen_1_onion_soup"))
        await env.reset(num_players=1)
        chef = env.chefs[0]

        # Repeat 3 times: onion crate (3,0) -> board (3,2) -> chop x2 -> pot (6,0)
        for _ in range(3):
            chef.x, chef.y, chef.facing = 3, 1, (0, -1)
            await env.step({0: ControllerAction(pickup_drop=True)})
            assert chef.holding == "onion"

            chef.x, chef.y, chef.facing = 3, 1, (0, 1)
            await env.step({0: ControllerAction(pickup_drop=True)})
            assert chef.holding is None

            await env.step({0: ControllerAction(chop_throw=True)})
            await env.step({0: ControllerAction(chop_throw=True)})
            await env.step({0: ControllerAction(pickup_drop=True)})
            assert chef.holding == "chopped_onion"

            chef.x, chef.y, chef.facing = 6, 1, (0, -1)
            await env.step({0: ControllerAction(pickup_drop=True)})
            assert chef.holding is None

        # Simmer for 6 ticks
        for _ in range(6):
            await env.step({0: ControllerAction()})
        assert env.pots[(6, 0)].is_ready

        # Grab plate from (9,0), scoop soup from pot (6,0), serve at (6,7)
        chef.x, chef.y, chef.facing = 9, 1, (0, -1)
        await env.step({0: ControllerAction(pickup_drop=True)})
        assert chef.holding == "plate"

        chef.x, chef.y, chef.facing = 6, 1, (0, -1)
        await env.step({0: ControllerAction(pickup_drop=True)})
        assert chef.holding == "soup_plate"

        chef.x, chef.y, chef.facing = 6, 6, (0, 1)
        obs = await env.step({0: ControllerAction(pickup_drop=True)})
        assert chef.holding is None
        assert obs.telemetry.dishes_delivered == 1
        assert obs.telemetry.score == 20
        await env.close()

    asyncio.run(_run())
