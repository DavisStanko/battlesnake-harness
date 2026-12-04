import unittest

from battlesnake_harness.ab_test import _setup_pool_initial_board


class TestPoolInitialBoard(unittest.TestCase):
    def test_spawn_bodies_match_official_overlapping_layout(self):
        for num_snakes in (2, 4):
            game_numbers = (1, 5)
            for game_num in game_numbers:
                with self.subTest(num_snakes=num_snakes, game_num=game_num):
                    _, snakes, _ = _setup_pool_initial_board(
                        seed=42000,
                        game_num=game_num,
                        num_snakes=num_snakes,
                        mode="constrictor",
                        pool_opponents=[
                            {"slug": f"pool-{index}", "url": "http://localhost"}
                            for index in range(3)
                        ],
                    )

                    spawn_cells = set()
                    for snake in snakes:
                        body = [(segment["x"], segment["y"]) for segment in snake["body"]]
                        head = (snake["head"]["x"], snake["head"]["y"])
                        self.assertEqual(len(body), 3)
                        self.assertEqual(body, [head, head, head])
                        self.assertNotIn(head, spawn_cells)
                        spawn_cells.add(head)


if __name__ == "__main__":
    unittest.main()
