#!/usr/bin/env python3
"""cache_folder.py: who may do what in .conductor-cache, the folder next to the state file.

Another user, such as a status page, may pass through it to a name it knows (the note of a pause) and see that the file
is there; it can not list the folder, write in it or read a file. So the folder is 0711 and each file is private by
itself. hooks/scripts/post-state-write.sh and scripts/lib/skill-mining-helpers.sh run this file; scripts/token-budget.py
and scripts/review-budget.py load it.

Usage: cache_folder.py <folder>   creates the folder where it is not there. exit 0: done, or it is not ours to change;
anything else: the folder could not be created or read.
"""
import os
import stat
import sys

OTHERS = 0o077


def _private(folder, name):
    """Take the rights of others off a file. Whether nothing is left there that they could use."""
    try:
        seen = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if stat.S_ISLNK(seen.st_mode) or not stat.S_IMODE(seen.st_mode) & OTHERS:
            return True  # what a link names has a mode of its own
        if not stat.S_ISREG(seen.st_mode) or seen.st_nlink != 1:
            return False  # a folder, or a file that has a name elsewhere too: not ours to change
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        try:
            now = os.fstat(fd)
            if not stat.S_ISREG(now.st_mode) or now.st_nlink != 1:
                return False
            os.fchmod(fd, stat.S_IMODE(now.st_mode) & ~OTHERS)
        finally:
            os.close(fd)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def prepare(path):
    """Create the folder, make the files in it private, and open a private folder of this user to 0711 once nothing in it
    is readable for others. A link is not followed and any other mode stays. Raises OSError."""
    try:
        os.mkdir(path, 0o700)  # opened below: the umask can not narrow that, and it is never wider
    except FileExistsError:
        pass
    folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(folder)
        if info.st_uid != os.geteuid():
            return
        private = [_private(folder, name) for name in os.listdir(folder)]
        if stat.S_IMODE(info.st_mode) == 0o700 and all(private):
            os.fchmod(folder, 0o711)
    finally:
        os.close(folder)


if __name__ == "__main__":
    try:
        prepare(sys.argv[1])
    except (OSError, IndexError) as exc:
        print(f"cache_folder: {exc}", file=sys.stderr)
        sys.exit(1)
