"""Where one task's developer files live, and taking them away when it ends.

``{user_temp_dir}/.developer`` belongs to the user, and that user's tasks run at
the same time, a module's five-minute job beside a long conversation. What the
developer skill's ``setup_env`` writes depends on the task: which Git accounts
it loaded, whether it may develop at all. So each attempt gets a directory of
its own below it, and no task writes or deletes another's. The sandbox's
read-only bind and the native tools' denied root are on ``.developer`` and cover
everything in it.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from istota.db import Task

logger = logging.getLogger("istota.sandbox.developer_dir")

DEVELOPER_DIR_NAME = ".developer"


def task_developer_dir(user_temp_dir: Path | str, task: Task) -> Path:
    """The directory of this attempt, not created here.

    The attempt is in the name because one whose row was reclaimed can still be
    running when the next starts.
    """
    name = f"task_{task.id}_{task.attempt_count + 1}"
    return Path(user_temp_dir) / DEVELOPER_DIR_NAME / name


def remove_task_developer_dir(path: Path) -> None:
    """Remove what :func:`task_developer_dir` named. Never raises.

    ``temp_dir`` is memory on the stack and jobs run all day, so this is not left
    to the age sweep.
    """
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("developer_dir_release_failed path=%s error=%s", path, exc)
