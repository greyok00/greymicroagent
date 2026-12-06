from pathlib import Path
from setuptools import setup
from Cython.Build import cythonize

HERE = Path(__file__).resolve().parent
setup(
    ext_modules=cythonize(
        [str(HERE / name) for name in (
            "keys.py", "page_builder.py", "pipeline.py", "research.py")],
        compiler_directives={'language_level': '3',
                             'annotation_typing': False}),
    zip_safe=False)
