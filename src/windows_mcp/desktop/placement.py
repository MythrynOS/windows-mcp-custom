"""Screen-pixel layout constraints. Rectangles are half-open, like Win32 RECT."""


def validate(step):
    if "fit" not in step and "avoid" not in step:
        return
    fit, avoid = step.get("fit", False), step.get("avoid", [])
    mode = step.get("mode", "inspect")
    if type(fit) is not bool or mode not in ("inspect", "place") or (fit and mode != "place"):
        raise ValueError("fit=true requires graphic place; avoid requires inspect or place")
    if not isinstance(avoid, list) or len(avoid) > 16 or (fit and not avoid):
        raise ValueError("fit requires 1–16 observed avoid rectangles")
    for box in avoid:
        if (not isinstance(box, list) or len(box) != 4
                or any(type(n) is not int or abs(n) > 10_000_000 for n in box)
                or box[2] <= box[0] or box[3] <= box[1]):
            raise ValueError("avoid=[[left,top,right,bottom],...] in screen pixels")


def clear(box, viewport, avoid):
    x, y, r, b = box
    return (viewport[0] <= x < r <= viewport[2] and viewport[1] <= y < b <= viewport[3]
            and all(r <= l or x >= right or b <= t or y >= bottom
                    for l, t, right, bottom in avoid))


def nearest(viewport, original, goal, avoid):
    """The closest feasible point lies on the goal or an obstacle/viewport edge."""
    w, h = original[2] - original[0], original[3] - original[1]
    x, y = goal
    left, top, right, bottom = viewport
    xs, ys = {x, left, right-w}, {y, top, bottom-h}
    for l, t, r, b in avoid:
        xs.update((l-w, r))
        ys.update((t-h, b))
    return min(((a, c) for a in xs for c in ys
                if clear((a, c, a+w, c+h), viewport, avoid)),
               key=lambda p: ((x-p[0])**2 + (y-p[1])**2, abs(y-p[1]), p),
               default=None)
