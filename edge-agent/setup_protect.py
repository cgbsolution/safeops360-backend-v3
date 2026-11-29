"""Compile every `edge_agent` module (including package `__init__`s) to a native extension with
Cython, for the protected container image. The shipped image contains ONLY the compiled
extension modules (`*.so`) of edge_agent - no `.py`, no `.pyc`, no generated `.c`.

    python setup_protect.py build_ext --inplace            # compile next to the sources (dev check)
    python setup_protect.py build_ext --build-lib /out     # compile into a separate tree (Dockerfiles)

Excluded: `edge_agent/testing/**` (test-only FixtureDetector) - it is neither compiled nor
shipped. Compiler directives: language_level 3, `annotation_typing=False` (type hints must stay
hints: compiled code has to accept the same values the interpreted code does), `binding=True`,
no embedded signatures or docstrings beyond what Python needs, `always_allow_keywords=True`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from setuptools import setup
from setuptools.extension import Extension

ROOT = Path(__file__).resolve().parent
PKG = ROOT / "edge_agent"
EXCLUDE_DIRS = {"testing", "__pycache__"}


def module_files() -> list[Path]:
    out = []
    for p in sorted(PKG.rglob("*.py")):
        rel = p.relative_to(PKG)
        if any(part in EXCLUDE_DIRS for part in rel.parts[:-1]):
            continue
        out.append(p)
    return out


def extensions() -> list[Extension]:
    exts = []
    for p in module_files():
        rel = p.relative_to(ROOT).with_suffix("")
        name = ".".join(rel.parts)
        exts.append(Extension(name, [str(p.relative_to(ROOT))]))
    return exts


if __name__ == "__main__":
    from Cython.Build import cythonize

    os.chdir(ROOT)
    if "--list" in sys.argv:
        for p in module_files():
            print(p.relative_to(ROOT))
        sys.exit(0)
    setup(
        name="edge_agent_protected",
        ext_modules=cythonize(
            extensions(),
            compiler_directives={
                "language_level": "3",
                "annotation_typing": False,
                "binding": True,
                "embedsignature": False,
                "always_allow_keywords": True,
            },
            build_dir="build/cython",
            nthreads=os.cpu_count() or 1,
            quiet=True,
        ),
        zip_safe=False,
    )
