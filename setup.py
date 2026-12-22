"""Copy the repository's skills into built distributions.

They live at the top level for agents that read the checkout. The MCP adapter
serves them too, so an installed package needs its own copy. Everything else is
configured in pyproject.toml; an editable install reads the checkout directly.
"""

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithSkills(build_py):
    def run(self):
        super().run()
        if not self.editable_mode:
            shutil.copytree(
                "skills",
                Path(self.build_lib, "virtuoso_bridge", "skills"),
                ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"),
                dirs_exist_ok=True,
            )


setup(cmdclass={"build_py": BuildWithSkills})
