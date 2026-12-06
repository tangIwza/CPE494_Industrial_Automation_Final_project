import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from twin_payload import TwinPayload


class TwinPayloadTests(unittest.TestCase):
    def test_gems_and_bow_follow_distinct_release_sites(self):
        payload = TwinPayload()
        payload.begin(41)
        for index, point in enumerate(("P1", "P2", "P1"), 1):
            payload.pulse(point, 9, index)
            self.assertEqual(payload.snapshot()["held"], point)
            payload.pulse("P10", 10, index)
        snapshot = payload.snapshot()
        self.assertIsNone(snapshot["held"])
        self.assertEqual([d["point"] for d in snapshot["drops"]], ["P1", "P2", "P1"])
        self.assertEqual(snapshot["placements"], {"P1": "P10", "P2": "P10"})
        payload.pulse("P15", 9, 3)
        self.assertEqual(payload.snapshot()["held"], "bow")
        payload.pulse("P15", 10, 3)
        self.assertEqual(payload.snapshot()["bow"], "P15")
        self.assertEqual(len(payload.snapshot()["drops"]), 3)

    def test_conveyor_elapsed_survives_late_join_and_interruption(self):
        now = [5.]
        payload = TwinPayload(clock=lambda: now[0])
        payload.begin(18)
        payload.pulse("P15", 9, 2)
        payload.belt(True)
        now[0] += 2.5
        payload.belt(True)
        self.assertEqual(payload.snapshot()["belt_elapsed_s"], 2.5)
        payload.interrupt()
        now[0] += 100
        self.assertEqual(payload.snapshot()["belt_elapsed_s"], 2.5)
        self.assertTrue(payload.snapshot()["uncertain"])
        self.assertEqual(payload.snapshot()["bow"], "unknown")
        payload.begin(19)
        self.assertEqual(payload.snapshot()["belt_elapsed_s"], 0)

    def test_failed_pick_does_not_create_a_drop(self):
        payload = TwinPayload()
        payload.uncertain("P7", 9)
        self.assertEqual(payload.snapshot()["placements"], {"P7": "unknown"})
        payload.pulse("P10", 10, 1)
        self.assertEqual(payload.snapshot()["drops"], [])

    def test_bow_decoration_belongs_to_one_bag_after_successful_pick(self):
        payload = TwinPayload()
        payload.begin(1)
        payload.uncertain("P15", 9)
        payload.attach_bow()
        self.assertFalse(payload.snapshot()["bow_on_bag"])
        payload.pulse("P15", 9, 1)
        self.assertFalse(payload.snapshot()["bow_on_bag"])
        payload.attach_bow()
        payload.belt(True)
        payload.interrupt()
        self.assertTrue(payload.snapshot()["bow_on_bag"])
        payload.begin(2)
        self.assertFalse(payload.snapshot()["bow_on_bag"])
