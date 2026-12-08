"""Apply the left Quest controller's maintained Y switch to the station's control mode."""

from time import monotonic, time_ns


def quest_stop_observation(sample):
    """Return the capture time and stop reason carried by a validated safety frame."""
    if sample.get("status") == "ready" and sample["control"]["estop"] is True:
        return sample["control"].get("timestamp_ms"), "ได้รับ E-stop จากจอย Quest"
    if sample.get("status") == "untracked":
        return sample.get("timestamp_ms"), "Quest ติดตามจอยไม่ครบทั้งสองข้าง"
    return None


class QuestModeSwitch:
    """Apply each fresh Quest capture once. Firebase may repeat or reset its counter."""

    def __init__(self):
        self.last_capture_ms = -1
        self.require_off = False

    def local_stop(self):
        self.require_off = True
        self.last_capture_ms = max(self.last_capture_ms, time_ns() // 1_000_000)

    def update(self, sample):
        if sample.get("input_format") != "quest_sticks" or sample.get("status") not in ("ready", "untracked"):
            return None
        # The station has already checked the capture against its physical freshness window.
        stamp = sample["timestamp_ms"] if sample["status"] == "untracked" else sample["control"]["timestamp_ms"]
        if stamp <= self.last_capture_ms:
            return None
        self.last_capture_ms = stamp
        if sample["status"] == "untracked" or sample["control"]["estop"] or type(sample.get("quest_y")) is not bool:
            return None
        if not sample["quest_y"]:
            self.require_off = False
            return False
        return None if self.require_off else True


def run_quest_supervisor(station, stop_event):
    switch = QuestModeSwitch()
    epoch = station.quest_stop_epoch()
    next_arm = next_order_check = 0.0
    while not stop_event.is_set():
        owner = station.quest_session_id()
        current_epoch = station.quest_stop_epoch()
        if epoch != current_epoch:
            switch.local_stop()
            epoch = current_epoch
        try:
            sample = station.quest_sample()
            now = monotonic()
            requested = switch.update(sample)
            if stop_event.is_set() or station.quest_stop_epoch() != epoch:
                continue
            stop_observation = quest_stop_observation(sample)
            if owner is not None and stop_observation is not None:
                station.fault_quest(owner, *stop_observation)
            elif owner is None:
                if requested is False:
                    next_arm = 0.0
                elif requested is True and now >= next_arm:
                    # A held ON can take over after the current paid order finishes.
                    # arm_quest also checks the live order immediately before granting.
                    next_arm = now + 1.0
                    station.arm_quest(valid_until=now + 2.5, expected_epoch=epoch,
                                      requested_capture_ms=switch.last_capture_ms)
                    next_order_check = 0.0
            elif requested is False:
                station.release_quest(owner, resume_orders=True)
            elif now >= next_order_check:
                next_order_check = now + 0.45
                try:
                    status = station.quest_order_status()
                except (OSError, ValueError, RecursionError):
                    status = None
                if status != "finish":
                    healthy = (sample.get("status") == "ready" and sample.get("input_format") == "quest_sticks"
                               and type(sample.get("quest_y")) is bool and not sample["control"]["estop"])
                    station.release_quest(owner, resume_orders=status == "paid" and healthy)
        except (OSError, ValueError, RuntimeError) as exc:
            station.set_quest_message(str(exc))
        stop_event.wait(0.10)
