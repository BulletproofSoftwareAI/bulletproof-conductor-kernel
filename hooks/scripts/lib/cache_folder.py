#!/usr/bin/env python3
"""cache_folder.py: who may do what in .conductor-cache, the folder next to the state file.

Another user, such as a status page, may pass through it to a name it knows (the note of a pause) and see that the file
is there; it can not list the folder, write in it or read a file. So the folder is 0711 and what is in it is private by
itself. hooks/scripts/post-state-write.sh and scripts/lib/skill-mining-helpers.sh run this file; scripts/token-budget.py
and scripts/review-budget.py load it.

Usage: cache_folder.py <folder>           creates the folder where it is not there
       cache_folder.py --written <file>   the same for the cache folder a file was just written in; no other folder
exit 0: done, or nothing to change; anything else: the folder could not be created or read.
"""
import os
import stat
import sys
import time

NAME = ".conductor-cache"
STATE_FILES = ("conductor-state.json", "workflow-state.json")
SECONDS = 1  # a pause waits for this, and its hook has ten


def _private(folder, name):
    """Take the rights of others off a file or subfolder. Whether they can use nothing there."""
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            return not os.stat(name, dir_fd=folder).st_mode & 0o077  # what it names is not ours to change
        if info.st_uid != os.geteuid():
            return False
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            keep = 0o600
        elif stat.S_ISDIR(info.st_mode):
            keep = 0o700
        else:  # a file that has a name elsewhere too is not changed
            return not info.st_mode & 0o077
        if info.st_mode & 0o777 & ~keep:
            os.chmod(name, info.st_mode & keep, dir_fd=folder)  # by name: only this user can put another file there
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def prepare(path, first=None):
    """Create the folder, make what is in it private, and open a private folder of this user to 0711 once nothing in it
    is left for others. A link is not followed and any other mode stays. first: the name to begin with. Raises OSError."""
    try:
        os.mkdir(path, 0o700)
        made = True
    except FileExistsError:
        made = False
    folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(folder)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return  # others can write in it
        until = time.monotonic() + SECONDS
        private = first is None or _private(folder, first)
        with os.scandir(folder) as entries:
            for entry in entries:
                if time.monotonic() > until:
                    private = False
                    break
                private = _private(folder, entry.name) and private
        if private and (made or info.st_mode & 0o777 == 0o700):
            os.fchmod(folder, stat.S_IMODE(info.st_mode) & ~0o777 | 0o711)
    finally:
        os.close(folder)


def written(path):
    """prepare() for the cache folder that the file is in, if that is the one next to a state file."""
    inner, folder = os.path.split(os.path.realpath(path))[::-1]
    while os.path.dirname(folder) != folder:
        project = os.path.dirname(folder)
        cache = os.path.join(project, NAME)
        if os.path.basename(folder).lower() == NAME and os.path.lexists(cache) and os.path.samefile(folder, cache):
            if any(os.path.isfile(os.path.join(project, name)) for name in STATE_FILES):
                prepare(cache, inner)
            return
        inner, folder = os.path.basename(folder), project


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--written":
            written(sys.argv[2])
        else:
            prepare(sys.argv[1])
    except (OSError, IndexError) as exc:
        print(f"cache_folder: {exc}", file=sys.stderr)
        sys.exit(1)
