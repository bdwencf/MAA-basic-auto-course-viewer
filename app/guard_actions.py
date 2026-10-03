from __future__ import annotations

import json
import time

from maa.custom_action import CustomAction


class FindNextLesson(CustomAction):
    """Search a completed lesson list with a bounded number of upward swipes."""

    def run(self, context, argv) -> bool:
        # This callback is the boundary between Python logic and the native engine.
        try:
            params = json.loads(argv.custom_action_param or "{}")
            return self._search(context, argv.node_name, params)
        except (ValueError, TypeError, KeyError, RuntimeError):
            return False

    def _search(self, context, node_name: str, params: dict) -> bool:
        max_swipes = min(50, max(1, int(params.get("max_swipes", 6))))
        duration = min(2000, max(100, int(params.get("swipe_duration", 400))))
        settle_ms = min(5000, max(0, int(params.get("settle_ms", 650))))
        controller = context.tasker.controller

        for attempt in range(max_swipes + 1):
            if context.tasker.stopping:
                return False
            image = controller.post_screencap().wait().get()
            if image is None or image.size == 0:
                return False
            if any(self._hit(context, name, image) for name in params.get("interrupt_nodes", [])):
                return self._route(context, node_name, params["return_node"])
            if not self._hit(context, params["course_node"], image):
                return self._route(context, node_name, params["return_node"])

            # Wait for the current lesson; clicking the next item would cut it off.
            if self._hit(context, params["playing_node"], image):
                return self._route(context, node_name, params["return_node"])

            # Chapter rows move as the list scrolls. Recognition supplies the
            # current arrow box, so the click never depends on a fixed y value.
            collapsed = context.run_recognition(params.get("chapter_node", ""), image)
            if collapsed is not None and collapsed.hit:
                box = collapsed.best_result.box
                x, y = int(box[0] + box[2] / 2), int(box[1] + box[3] / 2)
                if not controller.post_click(x, y).wait().succeeded:
                    return False
                time.sleep(settle_ms / 1000)
                continue

            play = context.run_recognition(params["play_node"], image)
            if play is not None and play.hit:
                box = play.best_result.box
                x, y = int(box[0] + box[2] / 2), int(box[1] + box[3] / 2)
                if context.tasker.stopping:
                    return False
                if not controller.post_click(x, y).wait().succeeded:
                    return False
                return self._route(context, node_name, params["return_node"])

            # Only scroll a recognized course list that contains completed rows.
            if attempt == 0 and not self._hit(context, params["check_node"], image):
                return self._route(context, node_name, params["return_node"])
            if attempt == max_swipes:
                return self._route(context, node_name, params["end_node"])

            height, width = image.shape[:2]
            if not controller.post_swipe(
                int(width * 0.65), int(height * 0.87),
                int(width * 0.65), int(height * 0.49), duration,
            ).wait().succeeded:
                return False
            until = time.monotonic() + settle_ms / 1000
            while time.monotonic() < until:
                if context.tasker.stopping:
                    return False
                time.sleep(min(0.05, max(0, until - time.monotonic())))
        return False

    @staticmethod
    def _hit(context, node: str, image) -> bool:
        result = context.run_recognition(node, image)
        return result is not None and result.hit

    @staticmethod
    def _route(context, node_name: str, target: str) -> bool:
        return bool(context.override_next(node_name, [target]))
