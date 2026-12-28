#!/usr/bin/env python3
"""cache_folder.py: who may do what in .conductor-cache, the folder next to the state file.

Another user, such as a status page, may pass through it to a name it knows (the note of a pause) and see that the file
is there; it can not list the folder, write in it or read a file. So the folder is 0711 while everything in it is
private by itself, and 0700 while that is not so or not known. hooks/scripts/post-state-write.sh and scripts/lib/skill-mining-helpers.sh run this file; scripts/token-budget.py,
scripts/review-budget.py and hooks/scripts/lib/audit_emitter.py load it.

Usage: cache_folder.py <folder>           creates the folder where it is not there
       cache_folder.py --written <file>   the same for the cache folder a file was just written in; no other folder
exit 0: done, or nothing to change; anything else: the folder could not be created or read.
"""
import fcntl
import os
import stat
import sys
import time

NAME = ".conductor-cache"
OURS = ("conductor-state.json", "workflow-state.json",  # one of these is there
        os.path.join(NAME, "TOKEN-CAP-PAUSED.txt"), os.path.join(NAME, "audit-events.jsonl"))
SECONDS = 1  # a hook waits for this


def _open(folder, name):
    for way in (os.O_RDONLY, os.O_WRONLY):  # a log may be one its owner can only write
        try:
            return os.open(name, way | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except PermissionError:
            pass
    raise PermissionError(name)


def _private(folder, name):
    """Take the rights of others off a file or subfolder. Whether they can use nothing there."""
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if info.st_uid != os.geteuid() or stat.S_ISLNK(info.st_mode):
            return False  # a link is not followed: who can read what it names is not known
        if not info.st_mode & 0o077 and (stat.S_ISDIR(info.st_mode) or not info.st_mode & 0o100):
            return True
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            return False
        item = _open(folder, name)
        try:
            info = os.fstat(item)  # of what was opened: the name can be another file by now
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                return not info.st_mode & 0o077  # it has a name elsewhere too, so it is not changed
            os.fchmod(item, info.st_mode & (0o700 if stat.S_ISDIR(info.st_mode) else 0o600))
            return True
        finally:
            os.close(item)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _alone(folder, until):
    """Wait until no other call looks through the folder: one that saw less must not have the last word."""
    while True:
        try:
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() > until:
                return False
            time.sleep(0.02)
        except OSError:
            return False  # a disk without locks


def _look_through(folder, until, private):
    """Set the mode that fits what is in the folder now. Whether to do it again: something was added or replaced meanwhile."""
    seen = os.fstat(folder).st_mtime_ns
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if time.monotonic() > until:
                    private = False
                    break
                private = _private(folder, entry.name) and private
    except OSError:
        private = False
    now = stat.S_IMODE(os.fstat(folder).st_mode)
    if now & ~stat.S_ISGID not in (0o700, 0o711):
        return False
    os.fchmod(folder, now & stat.S_ISGID | (0o711 if private else 0o700))
    return private and os.fstat(folder).st_mtime_ns != seen


def prepare(path, first=None):
    """Create the folder, make what is in it private, and give a folder of this user that is 0700 or 0711 the one of
    these two that fits. A link is not followed and any other mode stays. first: the name to begin with. Raises OSError."""
    before = os.umask(0o077)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    finally:
        os.umask(before)
    folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(folder)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return  # others can write in it
        until = time.monotonic() + SECONDS
        done = first is None or _private(folder, first)
        done = _alone(folder, until) and done
        while _look_through(folder, until, done):
            pass
    finally:
        os.close(folder)


def written(path):
    """prepare() for the cache folder that the file is in, and for the one that a link there leads to. That is one next
    to a state file or with the note of a pause or the skill log in it, which can come before that. Another of that name is not ours."""
    named = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    for start in dict.fromkeys((named, os.path.realpath(path))):
        folder, inner = os.path.split(start)
        while os.path.dirname(folder) != folder:
            project = os.path.dirname(folder)
            cache = os.path.join(project, NAME)
            if (os.path.basename(folder).lower() == NAME and os.path.lexists(cache) and os.path.samefile(folder, cache)
                    and any(os.path.isfile(os.path.join(project, name)) for name in OURS)):
                prepare(cache, inner)
                break
            folder, inner = project, os.path.basename(folder)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--written":
            written(sys.argv[2])
        else:
            prepare(sys.argv[1])
    except (OSError, IndexError) as exc:
        print(f"cache_folder: {exc}", file=sys.stderr)
        sys.exit(1)
