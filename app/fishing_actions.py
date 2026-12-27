"""Fishing actions at MaaFramework's 1280 x 720 controller resolution (BGR)."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import numpy as np
from PIL import Image
from maa.custom_action import CustomAction


KEYS = {
    "up": (237, 438), "down": (237, 620), "left": (146, 529), "right": (329, 529),
    "wind": (1043, 438), "fire": (952, 529), "bolt": (1134, 529), "thunder": (1043, 620),
}
SAMPLES = ("swing_left", "swing_right", "burst", "reel", "gauge", "gauge_edge", "pad", "wind",
           *("key_" + k for k in KEYS))


def gray(a):
    return a[..., 0]*np.float32(.114) + a[..., 1]*np.float32(.587) + a[..., 2]*np.float32(.299)


def normalized(a):
    d = a - a.mean(axis=(-2, -1), keepdims=True)
    return d / np.maximum(1e-7, np.sqrt((d*d).sum(axis=(-2, -1), keepdims=True)))


def score(a, template):
    return float((normalized(gray(a)) * template).sum())


def slide(a, template, axis):
    # The swing graphic bounces horizontally, the burst graphic vertically.
    size = template.shape[axis]
    samples = np.lib.stride_tricks.sliding_window_view(gray(a), size, axis=axis)
    if axis == 0:
        samples = samples.transpose(0, 2, 1)
    else:
        samples = samples.transpose(1, 0, 2)
    return float((normalized(samples[::2, ::4, ::4]) * normalized(template[::4, ::4])).sum((1, 2)).max())


def tension(a):
    # Only the thick upper strip. The thin orange burst meter is independent.
    b, g, r = a[60:75, 394:888].mean(axis=0).T
    filled = (g > 118) & ((r > 180) | (g > 178))
    # Ignore isolated glints and allow for the pole at x=791 obscuring ~9 pixels.
    runs = np.flatnonzero(np.convolve(filled.astype(np.int16), np.ones(6), "valid") >= 5)
    if not runs.size:
        return 0.0 if 55 < g.mean() < 100 and 70 < r.mean() < 125 else None
    if runs[0] > 6 or np.diff(runs).max(initial=0) > 20:
        return None
    return min(1., (int(runs[-1])+6)/len(filled))


class Vision:
    def __init__(self, folder: Path):
        self.ref = {}
        for name in SAMPLES:
            with Image.open(folder / (name + ".png")) as im:
                self.ref[name] = normalized(np.asarray(im.convert("L"), dtype=np.float32))
        self.keys = np.stack([self.ref["key_"+k] for k in KEYS])

    def gauge(self, a):
        # The left cap changes colour as the last green pixels disappear.
        return (score(a[44:92, 366:423], self.ref["gauge"]) > .72 or
                score(a[79:96, 365:504], self.ref["gauge_edge"]) > .76)

    def prompt(self, a, swing_threshold=.57):
        # Restrict all in-fight recognition to the three user-marked boxes.
        if slide(a[448:593, 1046:1114], self.ref["burst"], 0) > .59:
            return "burst"
        button = a[546:583, 143:262]
        if button[..., 2].mean() - button[..., 0].mean() > 43:
            left = slide(a[357:468, 46:272], self.ref["swing_left"], 1)
            right = slide(a[357:468, 112:367], self.ref["swing_right"], 1)
            if max(left, right) >= swing_threshold and abs(left-right) > .05:
                return "left" if left > right else "right"
        label = a[599:648, 1012:1153]
        if label[...,2].mean() > 100 and score(label, self.ref["reel"]) > .66:
            return "tap"
        return "wait"

    def pads(self, a):
        return (score(a[403:472, 204:270], self.ref["pad"]) > .73 and
                score(a[403:472, 1007:1076], self.ref["wind"]) > .73)

    def symbol(self, a, x):
        box = a[105:171, x-33:x+33]
        # A submitted key is coloured. Only classify the remaining grey symbols.
        if np.ptp(box.astype(np.float32), axis=2).mean() > 24:
            return None
        windows = np.lib.stride_tricks.sliding_window_view(gray(box), (58,58))[::2,::2]
        patches = normalized(windows).reshape(-1,58,58)
        scores = np.einsum('ijk,ljk->il', self.keys, patches).max(axis=1)
        second, best = scores.argsort()[-2:]
        if scores[best] < .77 or scores[best]-scores[second] < .065:
            return None
        return tuple(KEYS)[best]

    def sequence(self, a):
        if not self.pads(a):
            return None
        # Even and odd counts are centred half a cell apart. Reject a missing
        # or ambiguous outer symbol instead of silently accepting a shorter row.
        for offset in (0,48):
            cells = []
            for dx in range(-288+offset, 289, 96):
                x = 640 + dx
                box = a[108:168, x-30:x+30]
                neutral = (np.ptp(box, axis=2) < 22).mean()
                if neutral > .80 and box.std() > 24:
                    cells.append(x)
            if not 4 <= len(cells) <= 7:
                continue
            if cells != [640+96*i-48*(len(cells)-1) for i in range(len(cells))]:
                continue
            keys = [self.symbol(a, x) for x in cells]
            if all(keys):
                return list(zip(cells, keys))
        return None


class Fight:
    def __init__(self, vision, params):
        self.vision = vision
        self.stop = min(.94, max(.65, float(params["stop_at"])))
        self.resume = min(self.stop-.04, max(.35, float(params["resume_at"])))
        self.cooling = False
        self.last_gesture = ""
        self.gesture_time = -1.
        self.hold_below = min(.55, self.resume-.08, max(0.,params["hold_below"]))
        self.hold_ms = max(120, min(1200, int(params["hold_ms"])))
        self.interval = max(.032, min(.12,params["tap_ms"]/1000))
        self.batch = max(1, min(5, int(params["tap_batch"])))
        self.swing_threshold = max(.50, min(.95, float(params["swing_threshold"])))
        self.taps = 0

    def decide(self, a, now):
        if not self.vision.gauge(a):
            return "absent"
        value = tension(a)
        if value is None:
            self.cooling = True
            return "wait"
        self.cooling = value >= self.stop or (self.cooling and value > self.resume)
        prompt = self.vision.prompt(a, self.swing_threshold)
        if prompt in ("left","right","burst"):
            # Directional swings do not reel. Leave additional headroom for burst.
            if prompt == "burst" and (self.cooling or value >= .93):
                return "wait"
            if prompt == self.last_gesture and now-self.gesture_time < .50:
                return "wait"
            self.last_gesture, self.gesture_time = prompt, now
            return prompt
        if prompt != "tap" or self.cooling:
            return "wait"
        if value < self.hold_below:
            return "hold"
        # Above the 80% marker, offset decay during the next screenshot.
        # Near full, use a single tap before measuring again.
        self.taps = min(self.batch, max(1, round((self.stop-value)/.037)))
        if value >= .89:
            self.taps = 1
        return "tap"


class FishingControl(CustomAction):
    def __init__(self, folder):
        super().__init__()
        self.vision = Vision(folder)

    def run(self, context, argv):
        try:
            p = json.loads(argv.custom_action_param)
            tasker = context.tasker
            controller = tasker.controller
            stage = p["stage"]
            handler = {"fight": self.fight, "combo": self.combo}[stage]
            return handler(tasker, controller, p)
        except Exception:
            logging.exception("FishingControl failed at %s", argv.node_name)
            return False

    @staticmethod
    def frame(tasker, controller):
        if tasker.stopping:
            return None
        a = controller.post_screencap().wait().get()
        if tasker.stopping or a is None or a.shape[:2] != (720,1280):
            return None
        return a

    @staticmethod
    def tap_batch(tasker, controller, model):
        # Avoid one slow ADB screencap per click. Never enqueue pending taps.
        for i in range(model.taps):
            if tasker.stopping:
                return False
            start = time.monotonic()
            if not controller.post_click(1078,566).wait().succeeded:
                return False
            if i+1 < model.taps:
                time.sleep(max(0., start+model.interval-time.monotonic()))
        return True

    def fight(self, tasker, controller, p):
        model = Fight(self.vision, p)
        until = time.monotonic()+min(180,p["limit_s"])
        missing = None
        misses = 0
        while time.monotonic() < until:
            a = self.frame(tasker, controller)
            if a is None:
                return False
            now = time.monotonic()
            move = model.decide(a, now)
            if tasker.stopping:
                return False
            if move == "absent":
                misses += 1
                if missing is None:
                    missing = now
                elif misses >= 3 and now-missing > .25:
                    # Only the subsequent pad or result recognition can finish.
                    return True
            else:
                missing = None
                misses = 0
            if move == "tap":
                if not self.tap_batch(tasker, controller, model):
                    return False
                continue
            if move == "hold":
                # A stationary swipe gives one bounded long press, including on
                # the AdbShell backend without separate touch_down/up support.
                job = controller.post_swipe(1078,566,1078,566,model.hold_ms)
            elif move in ("left","right"):
                job = controller.post_swipe(201,566,54 if move=="left" else 351,566,p["swing_ms"])
            elif move == "burst":
                # One continuous press, drag upwards, release.
                job = controller.post_swipe(1078,570,1078,323,p["burst_ms"])
            else:
                time.sleep(.012)
                continue
            if not job.wait().succeeded:
                return False
        return False

    def combo(self, tasker, controller, p):
        until = time.monotonic()+5.
        previous = None
        while time.monotonic() < until:
            a = self.frame(tasker, controller)
            if a is None:
                return False
            row = self.vision.sequence(a)
            if row and row == previous:
                break
            previous = row
            time.sleep(.025)
        else:
            return False
        for x, key in row:
            if tasker.stopping or time.monotonic() >= until or not self.vision.pads(a):
                return False
            if self.vision.symbol(a,x) != key:
                return False
            if not controller.post_click(*KEYS[key]).wait().succeeded:
                return False
            time.sleep(min(.30, max(.08,p["key_ms"]/1000)))
            # Do not replay a press while its animation is in flight.
            ack = time.monotonic()+.58
            while time.monotonic() < ack:
                a = self.frame(tasker, controller)
                if a is None:
                    return False
                if not self.vision.pads(a):
                    if x == row[-1][0]:
                        return True
                    time.sleep(.02)
                    continue
                if np.ptp(a[112:164,x-26:x+26],axis=2).mean() > 27:
                    break
                time.sleep(.02)
            else:
                return False
        return True
