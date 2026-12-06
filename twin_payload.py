"""Visual estimate of an order's payloads. The station owns synchronization."""

from time import monotonic


PICK_POINTS = frozenset(f"P{number}" for number in range(1, 10))


class TwinPayload:
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.begin(None)

    def begin(self, order_seq):
        self.order_seq = order_seq
        self.held = None
        self.placements = {}
        self.drops = []
        self.bow = "P15"
        self.bow_on_bag = False
        self.uncertain_location = False
        self.belt_started = None
        self.belt_seconds = 0.0

    def pulse(self, point, channel, index):
        if channel == 9 and point in PICK_POINTS:
            self.held = point
            self.placements[point] = "tool"
        elif channel == 10 and point == "P10" and self.held in PICK_POINTS:
            self.placements[self.held] = point
            self.drops.append({"point": self.held, "index": index})
            self.held = None
        elif point == "P15" and channel == 9:
            self.bow = "tool"
            self.held = "bow"
        elif point == "P15" and channel == 10:
            self.bow = "P15"
            self.held = None

    def uncertain(self, point, channel):
        if channel == 9 and point in PICK_POINTS:
            self.placements[point] = "unknown"
        elif point == "P15" and channel in (9, 10):
            self.bow = "unknown"
        elif channel == 10 and self.held in PICK_POINTS:
            self.placements[self.held] = "unknown"
        self.held = None
        self.uncertain_location = True

    def attach_bow(self):
        if self.held == "bow":
            self.bow_on_bag = True

    def interrupt(self):
        if self.held:
            self.uncertain(self.held if self.held in PICK_POINTS else "P15", 9)
        self.belt(False)

    def belt(self, on):
        if on and self.belt_started is None:
            self.belt_started = self.clock()
        elif not on and self.belt_started is not None:
            self.belt_seconds += self.clock() - self.belt_started
            self.belt_started = None

    def snapshot(self):
        elapsed = self.belt_seconds
        if self.belt_started is not None:
            elapsed += self.clock() - self.belt_started
        return {
            "order_seq": self.order_seq, "held": self.held, "bow": self.bow,
            "bow_on_bag": self.bow_on_bag, "uncertain": self.uncertain_location,
            "placements": self.placements.copy(), "drops": self.drops.copy(),
            "belt_elapsed_s": elapsed,
        }
