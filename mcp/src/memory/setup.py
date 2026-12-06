from pathlib import Path
from setuptools import setup
from Cython.Build import cythonize

HERE = Path(__file__).resolve().parent
setup(
    ext_modules=cythonize(
        [str(HERE / name) for name in (
            "manager.py", "db.py", "memory.py")],
        compiler_directives={'language_level': '3',
                             'annotation_typing': False}),
    zip_safe=False)
