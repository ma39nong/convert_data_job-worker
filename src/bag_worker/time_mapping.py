"""Shared exact, piecewise clock compaction without ROS imports."""
import bisect


class TimeMap:
    def __init__(self, start_ns, ranges_ns):
        self.ranges = [(start_ns+a, start_ns+b) for a,b in ranges_ns]
        self.starts = [a for a,_ in self.ranges]
        self.totals = [0]
        for a,b in self.ranges:
            self.totals.append(self.totals[-1]+b-a)
        self.compact_starts=[a-self.totals[i] for i,(a,b) in enumerate(self.ranges)]

    def __call__(self, stamp):
        index = bisect.bisect_right(self.starts, stamp)-1
        if index < 0:
            return stamp
        a,b = self.ranges[index]
        return stamp-self.totals[index]-min(stamp-a,b-a)

    def inverse(self, stamp):
        # At a compacted boundary choose the first kept source instant after it.
        index=bisect.bisect_right(self.compact_starts,stamp)
        return stamp+self.totals[index]
