"""Small, literal Batch aliases. No shell, interpolation or implicit targets."""


def expand(line: str) -> dict:
    if not line or len(line) > 1600 or not line.isprintable() or line != line.strip():
        raise ValueError("One short printable instruction per array item")
    verb, _, arg = line.partition(" ")
    if not arg or arg.startswith(" "):
        raise ValueError("Missing argument")
    if verb == "key":
        keys = [k.strip() for k in arg.split(",")]
        if any(not k or any(c.isspace() for c in k) for k in keys):
            raise ValueError("Use key ctrl+s or key alt+f,a")
        return {"op": "shortcut", "shortcut": keys}
    if verb == "dialog":
        title, sep, control = arg.partition(" | ")
        role, space, label = control.partition(" ")
        if (not sep or not space or not role or not title or not label or "|" in title
                or title != title.strip() or label != label.strip() or " | " in label):
            raise ValueError("Use dialog Exact title | Role Exact label")
        return dict(op="await_window", name=title, owned=True, check=dict(role=role, text=label))
    if verb == "resume":
        return {"op": "resume", "ticket": arg}
    if verb in ("go", "see", "next"):
        role, _, label = arg.partition(" ")
        if not label or label.startswith(" "):
            raise ValueError("Expected role and exact label")
        op = {"go": "activate", "see": "verify", "next": "prefetch"}[verb]
        return {"op": op, "role": role, "text": label}
    raise ValueError("Unknown short step. Use key, dialog, go, see, next or resume.")


def boundaries(steps):
    """Yield 1-based starts of local rechecks, never divide a chord sequence."""
    cost = 0
    transition = False
    previous = None
    for i, step in enumerate(steps, 1):
        op = step["op"]
        target = step.get("window")
        keys = step.get("shortcut") if op == "shortcut" else None
        keys = keys if isinstance(keys, list) else [keys] if keys else []
        weight = max(1, len(keys))
        if i > 1 and (transition or target != previous or cost + weight > 8):
            yield i
            cost = 0
        cost += weight
        transition = (
            op in ("activate", "switch", "ensure_window", "click", "click_idx",
                   "click_text", "invoke_text", "pick_item", "expand_text")
            or any(k.lower() in ("enter", "return", "esc", "escape", "tab")
                   or "+" in k for k in keys)
        )
        if op in ("verify", "read_cells", "resume"):
            cost = 0
        previous = target
