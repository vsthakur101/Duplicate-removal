"""Terminal launcher for the existing commands."""

import curses
import re
import sys
import textwrap
from contextlib import suppress

COMMANDS = [
    ("scan", "Find exact duplicates", "Count extra copies and confirm automatic cleanup for all groups at once."),
    ("review", "Review exact duplicates", "Choose a copy to keep in each group. Confirm before moving other copies to Trash, or save your selections as a plan."),
    ("apply", "Open a saved cleanup plan", "Preview the files in a saved plan. Applying it requires confirmation before anything moves to Trash."),
    ("restore", "Restore a file from Trash", "List files moved by dupes or restore one by its action ID. Restore stops if the original path is occupied."),
    ("similar", "Find similar files", "Find similar images, videos, or PDFs. Review pairs and open previews without moving any files."),
    ("compare", "Compare source and reference folders", "Find source files already present in a read-only reference. Review verified source copies for cleanup."),
    ("batch", "Review a cleanup batch", "Suggest keepers using a rule, edit individual choices, and confirm the full plan."),
    ("queue", "Open the review queue", "Search, preview, and review duplicate groups. Save progress and resume later."),
    ("folders", "Find duplicate folders", "Find folders with matching contents and structure, compare two folders, or review whole-folder cleanup."),
    ("storage", "Show duplicate storage", "Break down duplicate logical bytes and compare available disk space against a baseline."),
    ("space", "See what is taking up space", "Rank folders by disk usage. Scan one folder or the Mac startup disk without moving any files."),
    ("sizes", "File size categories", "Group files by size, then select and review a whole category for Trash."),
    ("organize-videos", "Organize videos by size", "Preview size folders and move videos into them in one batch."),
    ("transfer", "Transfer to another drive", "Move a file or folder to an existing destination, verifying copied data before source removal."),
    (None, "Quit", "Close the menu."),
]


def draw(screen, selected, choices, heading):
    height, width = screen.getmaxyx()
    screen.erase()

    def write(row, col, value, style=0):
        if row < height and col < width - 1:
            screen.addnstr(row, col, value, width - col - 1, style)

    write(0, 0, heading, curses.A_BOLD)
    write(1, 0, "↑/↓ to select · Enter to open · Esc or q to quit")
    # Scroll on short terminals and leave room for the current description.
    visible = max(1, min(len(choices), height - 7))
    first = min(max(0, selected - visible + 1), len(choices) - visible)
    for index in range(first, first + visible):
        command, title, _ = choices[index]
        style = curses.A_REVERSE if selected == index else 0
        prefix = "›" if selected == index else " "
        write(3 + index - first, 0, f"{prefix} {title} ({command})" if isinstance(command, str) else f"{prefix} {title}", style)
    description = choices[selected][2]
    for offset, line in enumerate(textwrap.wrap(description, max(width - 3, 1))):
        write(4 + visible + offset, 2, line)
    screen.refresh()
    return first, visible


def escape_sequence(screen):
    """Read SGR mouse reports on ncurses versions that only decode legacy mouse input."""
    screen.timeout(50)
    try:
        if screen.getch() != ord("["):
            return ""
        sequence = ""
        for _ in range(24):
            char = screen.getch()
            if not 0 <= char < 128:
                break
            sequence += chr(char)
            if sequence[-1].isalpha():
                break
        return sequence
    finally:
        screen.timeout(-1)


def menu(screen, choices, heading):
    with suppress(curses.error):
        curses.curs_set(0)
    curses.set_escdelay(35)
    mouse = curses.tigetstr("kmous") is not None
    if mouse:
        sys.stdout.write("\x1b[?1003h\x1b[?1006h")
        sys.stdout.flush()
    selected = 0
    try:
        while True:
            first, visible = draw(screen, selected, choices, heading)
            key = screen.getch()
            if key == 27:
                sequence = escape_sequence(screen)
                match = re.fullmatch(r"<(\d+);(\d+);(\d+)([Mm])", sequence)
                if match and mouse:
                    button, x, y = map(int, match.groups()[:3])
                    row = y - 1
                    if (3 <= row < 3 + visible and 1 <= x <= screen.getmaxyx()[1]
                            and button < 64):
                        selected = first + row - 3
                        if match[4] == "M" and (button & 35) == 0:
                            return choices[selected][0]
                    continue
                if sequence == "A":
                    key = curses.KEY_UP
                elif sequence == "B":
                    key = curses.KEY_DOWN
                elif not sequence:
                    return None
            if key in (curses.KEY_UP, ord("k")):
                selected = (selected - 1) % len(choices)
            elif key in (curses.KEY_DOWN, ord("j")):
                selected = (selected + 1) % len(choices)
            elif key in (10, 13, curses.KEY_ENTER):
                return choices[selected][0]
            elif key == ord("q"):
                return None
    finally:
        if mouse:
            sys.stdout.write("\x1b[?1003l\x1b[?1006l")
            sys.stdout.flush()


def ask(message, default=""):
    return input(message + " ").strip() or default


def yes(message):
    return ask(message + " [y/N]").casefold() in {"y", "yes"}


def optional(argv, flag, prompt):
    value = ask(prompt)
    if value:
        argv.append(f"{flag}={value}")


def multiple(argv, prompt, flag=None):
    while True:
        value = ask(prompt)
        if not value:
            break
        argv.append(f"{flag}={value}" if flag else value)


def scan_settings(argv, command, kind):
    if yes("Set filters or output options?"):
        if yes("Bypass the fingerprint cache?"):
            argv.append("--no-cache")
        if yes("Only scan files directly in the selected folders?"):
            argv.append("--no-recursive")
        if yes("Include hidden files and folders?"):
            argv.append("--include-hidden")
        optional(argv, "--type", "File types (image,video,document, or Enter for all):")
        optional(argv, "--ext", "Extensions (e.g. jpg,pdf, or Enter for all):")
        optional(argv, "--min-size", "Minimum size (e.g. 10MB, or Enter for none):")
        multiple(argv, "Exclude path pattern (e.g. Exports/**, or Enter to finish):", "--exclude")
        if command == "similar":
            optional(argv, "--threshold", "Similarity threshold (0–1, or Enter for default):")
            if kind == "video":
                optional(argv, "--duration-tolerance", "Video duration tolerance (0–1, or Enter for default):")
        if (command in {"similar", "storage", "compare"}
                and "--review" not in argv and not any(a.startswith("--save-plan=") for a in argv)
                and yes("Output JSON?")):
            argv.append("--json")


def command_line(command):
    if command is None:
        return []
    argv = [command]
    kind = None
    if command == "transfer":
        source = ask("Source file or folder (Enter to cancel):")
        target = ask("Existing destination folder (Enter to cancel):") if source else ""
        return argv + ["--", source, target] if target else []
    if command == "apply":
        path = ask("Saved plan path (Enter to cancel):")
        if not path:
            return []
        if not yes("Continue to plan confirmation and allow Trash moves if approved?"):
            argv.append("--dry-run")
        return argv + ["--", path]
    if command == "restore":
        identifier = ask("Action ID (Enter to list recorded files):")
        return argv + (["--", identifier] if identifier else [])
    if command == "similar":
        while kind not in {"image", "video", "pdf"}:
            kind = ask("Compare image, video, or pdf [image]:", "image").casefold()
        argv.append(kind)
    if command == "queue":
        optional(argv, "--session", "Session file (Enter for the default session):")
    if command in {"sizes", "organize-videos"}:
        root = ask("Folder to scan (Enter to cancel):")
        if not root:
            return []
        argv = ["sizes", "--organize-videos" if command == "organize-videos" else "--review"]
        optional(argv, "--bucket-size", "Category width (Enter for 100 MB):")
        if yes("Include hidden files and folders?"):
            argv.append("--include-hidden")
        return argv + ["--", root]
    if command == "space":
        whole = yes("Scan the whole Mac startup disk?")
        root = "" if whole else ask("Folder to scan (Enter for current folder):")
        if whole:
            argv.append("--whole-mac")
        optional(argv, "--depth", "Folder depth (number or all, Enter for 1):")
        optional(argv, "--top", "Number of results (Enter for 20):")
        if yes("Rank by logical file size?"):
            argv.append("--logical")
        return argv + (["--", root] if root else [])
    if command == "folders":
        root = ask("Root folder (Enter to cancel):")
        if not root:
            return []
        mode = ask("Find groups, diff two folders, or clean a duplicate? [find]", "find")
        if mode in {"diff", "clean"}:
            left = ask("First subfolder (keeper for cleanup, Enter to cancel):")
            right = ask("Second subfolder (duplicate for cleanup, Enter to cancel):") if left else ""
            return argv + [f"--{mode}", left, right, "--", root] if right else []
        if mode != "find":
            print("Choose find, diff, or clean.")
            return []
        return argv + ["--", root]
    prompt = ("Folder to start a new queue (Enter to resume):" if command == "queue"
              else "Folder to scan (Enter to cancel):")
    directory = ask(prompt)
    if not directory:
        return argv if command == "queue" else []
    directories = [directory]
    if command != "compare":
        multiple(directories, "Another folder (Enter to continue):")
    if command == "compare":
        reference = ask("Read-only reference folder (Enter to cancel):")
        if not reference:
            return []
        argv.append(f"--against={reference}")
        optional(argv, "--save-plan", "Save verified source selections to a plan file (optional):")
        if not any(a.startswith("--save-plan=") for a in argv) and yes("Review matches for cleanup?"):
            argv.append("--review")
    if command in {"batch", "queue"}:
        optional(argv, "--keep", "Keeper rule (path, oldest, clean-name, or Enter for path):")
        multiple(argv, "Folder to protect (Enter to continue):", "--prefer-dir")
        optional(argv, "--save-plan", "Save reviewed choices to a plan file (optional):")
    if command == "storage":
        baseline = ask("Save an availability baseline or compare to one? [save/compare/Enter]")
        if baseline in {"save", "compare"}:
            optional(argv, "--baseline" if baseline == "save" else "--since", "Baseline file path:")
    if command == "review":
        multiple(argv, "Folder to protect (Enter to continue):", "--prefer-dir")
        optional(argv, "--save-plan", "Save selections to a plan file (Enter for interactive cleanup):")
    if command == "similar" and yes("Step through pairs with previews?"):
        argv.append("--review")
    scan_settings(argv, command, kind)
    return argv + ["--", *directories]


def select(choices, heading):
    try:
        return curses.wrapper(menu, choices, heading)
    except curses.error:
        print(heading)
        for index, (_, title, detail) in enumerate(choices, 1):
            print(f"{index}. {title}\n   {detail}")
        while True:
            choice = ask("Choose a number (Enter to quit):")
            if not choice:
                return None
            if choice in {str(index) for index in range(1, len(choices) + 1)}:
                return choices[int(choice) - 1][0]


def launch():
    return command_line(select(COMMANDS, "dupes"))
