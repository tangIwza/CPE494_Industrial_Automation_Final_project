"""Apply the left Quest controller's maintained Y switch to the station's control mode."""

from time import monotonic

if __package__:
    from .maintenance_robot import LEASE
else:
    from maintenance_robot import LEASE


def quest_stop_observation(sample):
    """Return the capture time and stop reason carried by a validated safety frame."""
    if sample.get("status") == "ready" and sample["control"]["estop"] is True:
        return sample["control"].get("timestamp_ms"), "ได้รับ E-stop จากจอย Quest"
    if sample.get("status") == "untracked":
        return sample.get("timestamp_ms"), "Quest ติดตามจอยไม่ครบทั้งสองข้าง"
    return None


class QuestModeSwitch:
    """Use advancing raw frames from a live sender; a local stop requires a fresh OFF."""

    def __init__(self):
        self.last_frame = None
        self.received_at = None
        self.require_off = False

    def update(self, sample, now):
        if (sample.get("status") != "ready" or sample.get("input_format") != "quest_sticks"
                or type(sample.get("quest_y")) is not bool or sample["control"]["estop"]):
            self.last_frame = None
            return None
        control = sample["control"]
        frame = (control["seq"], control["timestamp_ms"])
        if frame == self.last_frame:
            return None
        previous = self.last_frame
        previous_time = self.received_at
        self.last_frame, self.received_at = frame, now
        if (previous is None or frame[0] <= previous[0] or frame[1] <= previous[1]
                or frame[1] - previous[1] >= LEASE * 1000 or now - previous_time >= LEASE):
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
            switch.require_off = True
            switch.last_frame = None
            epoch = current_epoch
        try:
            sample = station.quest_sample()
            now = monotonic()
            requested = switch.update(sample, now)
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
                    station.arm_quest(valid_until=now + 2.5, expected_epoch=epoch)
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
