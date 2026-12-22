"""Check a local folder and listed filename in the same Explorer view via UIA."""
import ntpath
import re
import time


def split_path(path):
    if (not isinstance(path, str) or not re.fullmatch(r"[A-Za-z]:\\[^:/?*<>|\"]+", path)
            or len(path) > 1024 or not path.isprintable()
            or any(not p or p.endswith((" ", ".")) for p in path[3:].split("\\"))):
        raise ValueError("verify_path needs an absolute local file path including extension")
    return ntpath.split(path)


def visible_entry(root, directory, filename, check):
    """Reject search views, ambiguous folders, hidden extensions and truncated scans."""
    stack = [(root, False)]
    locations, matches = [], []
    active_folders = []
    budget = 640
    end = time.monotonic() + 2
    while stack:
        if budget % 12 == 0:
            check()
        if not budget or time.monotonic() > end:
            return False
        budget -= 1
        node, in_view = stack.pop()
        kind = node.ControlTypeName
        if kind == "PaneControl" and node.ClassName == "ShellTabWindowClass" and not node.IsOffscreen:
            active_folders.append(node.Name.casefold())
        if kind == "EditControl" and not node.IsOffscreen and not node.IsPassword:
            parent = node.GetParentControl()
            if parent and parent.AutomationId == "PART_AutoSuggestBox":
                if node.HasKeyboardFocus or any(c.HasKeyboardFocus for c in node.GetChildren()):
                    return False  # Uncommitted address text is not the displayed directory.
                pattern = node.GetValuePattern()
                if pattern and pattern.Value:
                    locations.append(pattern.Value.rstrip("\\").casefold())
            if parent and parent.AutomationId == "FileExplorerSearchBox":
                pattern = node.GetValuePattern()
                if pattern and pattern.Value:
                    return False
        if kind == "ToolBarControl" and not node.IsOffscreen:
            name = node.Name or ""
            address = re.fullmatch(r"[^:\\/]{1,32}[:：]\s*([a-zA-Z]:\\.*)", name)
            if address:
                locations.append(address[1].rstrip("\\").casefold())
        if kind in ("ListItemControl", "DataItemControl"):
            if in_view and node.Name == filename:
                runtime = node.GetRuntimeId()
                if not runtime:
                    return False
                matches.append((tuple(runtime), bool(node.IsOffscreen)))
            continue
        if kind in ("TreeControl", "DocumentControl", "MenuControl", "EditControl"):
            continue
        if kind == "ListControl" and (node.AutomationId == "ItemsView" or node.ClassName == "UIItemsView"):
            in_view = not node.IsOffscreen
        children = node.GetChildren()
        if len(children) + len(stack) > budget:
            return False
        stack.extend((child, in_view) for child in children)
    check()
    leaf = ntpath.basename(directory).casefold()
    if leaf and active_folders and active_folders not in ([leaf], [directory.casefold()]):
        return False
    if locations == [directory.rstrip("\\").casefold()] and len(matches) == 1 and matches[0]:
        return matches[0]
    return False
