"""Keep setuptools from reusing files left in build/lib by a different checkout."""
from tempfile import TemporaryDirectory

from setuptools import setup


with TemporaryDirectory(prefix='pixiv-build-') as build_base:
    setup(options={'build': {'build_base': build_base}})
