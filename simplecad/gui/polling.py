"""Periodic checks whose cost does not grow with the document."""

SHARE = 25


class Rotation:
    """Hands out a share of a document's objects at a time, all of a small one.

    Changes FreeCAD reports are handled as they come. A poll only looks for
    those it does not report, so on a large assembly it may take a few turns
    rather than hold up every frame it falls in.
    """
    def __init__(self):
        self.start = 0

    def take(self, items):
        if len(items) <= SHARE:
            return list(items)
        start = self.start if self.start < len(items) else 0
        self.start = start + SHARE
        return list(items[start:start + SHARE])
