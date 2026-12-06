import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import Station, initial_config, read_simulation_reference


class SimulatorTeachingTests(unittest.TestCase):
    def test_reference_tracks_reteaching_and_preserves_local_edits(self):
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            real_db, sim_db = folder / "hardware.sqlite3", folder / "simulation.sqlite3"
            hw = initial_config()
            hw["points"] = read_simulation_reference(folder)
            with sqlite3.connect(real_db) as db:
                db.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, config TEXT)")
                db.execute("INSERT INTO settings VALUES (1, ?)", (json.dumps(hw),))
            db.close()
            hardware_bytes = real_db.read_bytes()
            sim = Station(sim_db, simulation_data_dir=folder)
            try:
                self.assertEqual(sim.config["points"], hw["points"])
                config = sim.state()["config"]
                config["points"]["P8"] = None
                config["points"]["P12"] = [100, 200, 30, 40]
                config.update(conveyor_do=7, firebase_enabled=False)
                sim.configure(config)
            finally:
                sim.close()
            self.assertEqual(real_db.read_bytes(), hardware_bytes)
            hw["points"]["P11"] = [201, 76, -4, -119]
            hw["points"]["P16"][3] = 71
            with sqlite3.connect(real_db) as db:
                db.execute("UPDATE settings SET config=?", (json.dumps(hw),))
            db.close()
            for offline in [False, True]:
                if offline:
                    real_db.rename(folder / "detached.sqlite3")
                sim = Station(sim_db, simulation_data_dir=folder)
                try:
                    self.assertEqual(sim.config["points"]["P11"], hw["points"]["P11"])
                    self.assertEqual(sim.config["points"]["P17"], [201, 76, -4, 71])
                    self.assertEqual(sim.config["points"]["P12"], [100, 200, 30, 40])
                    self.assertIsNone(sim.config["points"]["P8"])
                    self.assertEqual(sim.config["conveyor_do"], 7)
                    self.assertFalse(sim.config["firebase_enabled"])
                finally:
                    sim.close()
